"""Incident queries. Routes call these instead of writing SQL themselves.

These functions don't commit: the caller decides when the unit of work is done
(`await session.commit()`), so several changes can succeed or fail together.
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rca.core.models import IncidentCreate, IncidentStatus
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
