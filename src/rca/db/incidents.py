"""Incident queries. Routes call these instead of writing SQL themselves.

These functions don't commit: the caller decides when the unit of work is done
(`await session.commit()`), so several changes can succeed or fail together.
"""

import uuid

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from rca.core.models import IncidentCreate, IncidentStatus, InvestigationStatus
from rca.db.models import Incident


async def create_incident(session: AsyncSession, data: IncidentCreate) -> Incident:
    incident = Incident(**data.model_dump())
    session.add(incident)
    await session.flush()  # send the INSERT now, inside the open transaction
    await session.refresh(incident)  # load what Postgres filled in: created_at, updated_at
    return incident


async def get_incident(session: AsyncSession, incident_id: uuid.UUID) -> Incident | None:
    return await session.get(Incident, incident_id)


async def list_incidents(
    session: AsyncSession,
    *,
    limit: int,
    offset: int,
    service: str | None = None,
    status: IncidentStatus | None = None,
) -> tuple[list[Incident], int]:
    """One page of incidents, newest started_at first, and the total across all pages."""
    filters = []
    if service is not None:
        filters.append(Incident.service == service)
    if status is not None:
        filters.append(Incident.status == status)

    total = await session.scalar(select(func.count()).select_from(Incident).where(*filters))
    page = await session.scalars(
        select(Incident)
        .where(*filters)
        # id as a tie-breaker: without a unique last key, rows with the same started_at could
        # swap between pages, so a row might show up twice or never.
        .order_by(Incident.started_at.desc(), Incident.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return list(page), total or 0


async def request_investigation(
    session: AsyncSession, incident_id: uuid.UUID, *, rerun: bool = False
) -> tuple[Incident | None, InvestigationStatus | None, bool]:
    """Atomically mark an incident's investigation `queued` if it may start.

    May start from: never investigated (NULL), or `failed` (a retry). Not from `queued` or
    `running` (one is in progress) or `done` (asking again changes nothing: idempotent), unless
    `rerun`: then a finished one starts again (e.g. after it ran out of budget and the budget was raised).

    Returns (incident, previous status, started). incident is None if it doesn't exist.
    One UPDATE ... WHERE does the check and the change together, so two requests at the same
    moment can't both start an investigation.
    """
    previous = await session.scalar(
        select(Incident.investigation_status).where(Incident.id == incident_id)
    )
    result = await session.execute(
        update(Incident)
        .where(
            Incident.id == incident_id,
            or_(
                Incident.investigation_status.is_(None),
                Incident.investigation_status.in_(
                    [InvestigationStatus.FAILED, *([InvestigationStatus.DONE] if rerun else [])]
                ),
            ),
        )
        .values(investigation_status=InvestigationStatus.QUEUED)
        .returning(Incident.id)
    )
    started = result.scalar_one_or_none() is not None
    incident = await session.get(Incident, incident_id, populate_existing=True)  # reload fresh values
    return incident, previous, started


async def set_investigation_status(
    session: AsyncSession, incident_id: uuid.UUID, status: InvestigationStatus | None
) -> None:
    await session.execute(
        update(Incident).where(Incident.id == incident_id).values(investigation_status=status)
    )
