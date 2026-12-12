"""Inbound webhooks: Alertmanager opens incidents (and starts their investigation)."""

import hmac
from datetime import timedelta
from typing import Annotated

import structlog
from fastapi import APIRouter, Header, HTTPException, status
from redis.exceptions import RedisError

from rca.api.deps import AppSettings, DbSession, OptionalJobQueue
from rca.core.models import AlertmanagerPayload, AlertmanagerResult, AlertOutcome
from rca.db import incidents as incident_queries
from rca.db.alerts import ingest_alert
from rca.jobs import INVESTIGATE, investigation_job_id

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


logger = structlog.get_logger(__name__)


def check_bearer(expected: str | None, authorization: str | None) -> None:
    if expected is None:
        return
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {expected}".encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad or missing bearer token",
                            headers={"WWW-Authenticate": "Bearer"})


@router.post("/alertmanager", response_model=AlertmanagerResult)
async def alertmanager(payload: AlertmanagerPayload, session: DbSession, settings: AppSettings,
                       queue: OptionalJobQueue,
                       authorization: Annotated[str | None, Header()] = None) -> AlertmanagerResult:
    """Alertmanager webhook receiver (payload version 4). Each firing alert (it needs a `service`
    label) opens an incident or joins an open one of the same service; repeats of an alert are
    merged, never duplicated. A new incident's investigation is queued at once."""
    token = settings.alertmanager_token
    check_bearer(token.get_secret_value() if token else None, authorization)
    window = timedelta(minutes=settings.alert_merge_minutes)
    outcomes = []
    # One service at a time, always in the same order: the per-service locks can't deadlock.
    for alert in sorted(payload.alerts, key=lambda a: (a.labels.get("service", ""), a.startsAt)):
        action, incident, reason = await ingest_alert(session, alert, merge_window=window)
        outcomes.append(AlertOutcome(alertname=alert.labels.get("alertname", ""), fingerprint=alert.fingerprint,
                                     action=action, incident_id=incident.id if incident else None, reason=reason))
    await session.commit()

    created = {o.incident_id for o in outcomes if o.action == "created" and o.incident_id is not None}
    for incident_id in created:
        _incident, previous, started = await incident_queries.request_investigation(session, incident_id)
        await session.commit()
        if not started or queue is None:
            continue
        try:
            await queue.enqueue_job(INVESTIGATE, str(incident_id), _job_id=investigation_job_id(incident_id))
        except (OSError, RedisError) as e:
            await incident_queries.set_investigation_status(session, incident_id, previous)
            await session.commit()
            logger.warning("investigation not queued", incident_id=str(incident_id), error=e.__class__.__name__)
            continue
        for o in outcomes:
            if o.incident_id == incident_id and o.action == "created":
                o.investigation_enqueued = True
    logger.info("alertmanager", received=len(payload.alerts), status=payload.status,
                actions=[o.action for o in outcomes])
    return AlertmanagerResult(received=len(payload.alerts), outcomes=outcomes)

