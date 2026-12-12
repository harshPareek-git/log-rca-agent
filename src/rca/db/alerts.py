"""Alerts to incidents (Alertmanager webhook). Callers commit.

An alert is identified by its fingerprint plus startsAt: Alertmanager re-sends the same alert on
every group_interval / repeat_interval and on retries, always with the same pair, so those are
`repeat`s of one row. The same alert firing again after it resolved has a new startsAt and is a
new alert.

A new firing alert joins (`merged`) an open incident of the same service that started within
`merge_window` of it (another alert of the same outage, or one opened by hand); otherwise it
opens a new incident (`created`). A per-service advisory lock makes concurrent deliveries
for one service take turns, so two of them can't both create an incident.
"""

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rca.core.models import AlertmanagerAlert, IncidentStatus
from rca.db.models import Incident, IncidentAlert


def alert_key(alert: AlertmanagerAlert) -> str:
    return hashlib.sha256(f"{alert.fingerprint}|{alert.startsAt.isoformat()}".encode()).hexdigest()


def incident_title(alert: AlertmanagerAlert, service: str) -> str:
    name = alert.labels.get("alertname", "alert")
    summary = alert.annotations.get("summary") or alert.annotations.get("description")
    return (summary or f"{name} on {service}")[:200]


async def ingest_alert(session: AsyncSession, alert: AlertmanagerAlert, *, merge_window: timedelta,
                       now: datetime | None = None) -> tuple[str, Incident | None, str | None]:
    """(action, incident, reason): created | merged | repeat | resolved | ignored."""
    now = now or datetime.now(UTC)
    service = alert.labels.get("service")
    if not service:
        return "ignored", None, "the alert has no `service` label"
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"rca:alerts:{service}"))))

    key = alert_key(alert)
    seen = await session.scalar(select(IncidentAlert).where(IncidentAlert.alert_key == key))
    resolved = alert.status == "resolved"
    if seen is not None:
        action = "resolved" if resolved and seen.status != "resolved" else "repeat"
        seen.notifications += 1
        seen.last_seen_at = now
        seen.status = alert.status
        if resolved:
            seen.ends_at = alert.endsAt
        return action, await session.get(Incident, seen.incident_id), None
    if resolved:
        return "ignored", None, "resolved, and never seen firing"

    starts = alert.startsAt
    incident = await session.scalar(
        select(Incident)
        .where(Incident.service == service, Incident.status != IncidentStatus.RESOLVED,
               Incident.started_at >= starts - merge_window, Incident.started_at <= starts + merge_window)
        .order_by(func.abs(func.extract("epoch", Incident.started_at) - starts.timestamp()))
        .limit(1)
    )
    action = "merged"
    if incident is None:
        action = "created"
        incident = Incident(title=incident_title(alert, service), service=service, started_at=starts)
        session.add(incident)
        await session.flush()
    session.add(IncidentAlert(
        incident_id=incident.id, alert_key=key, fingerprint=alert.fingerprint,
        alertname=alert.labels.get("alertname", "")[:200], service=service, labels=alert.labels,
        annotations=alert.annotations, status=alert.status, starts_at=starts, ends_at=None,
        generator_url=(alert.generatorURL or "")[:1000] or None, first_seen_at=now, last_seen_at=now))
    await session.flush()
    return action, incident, None


async def alerts_of(session: AsyncSession, incident_id: object) -> list[IncidentAlert]:
    rows = await session.scalars(select(IncidentAlert).where(IncidentAlert.incident_id == incident_id)
                                 .order_by(IncidentAlert.starts_at))
    return list(rows)
