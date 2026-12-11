"""Investigation runs (rca.agent) in Postgres. Evidence queries live in rca.agent.evidence."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rca.core.models import RunStatus
from rca.db.models import Investigation


async def create_investigation(session: AsyncSession, incident_id: uuid.UUID, model: str) -> Investigation:
    run = Investigation(incident_id=incident_id, model=model, status=RunStatus.RUNNING)
    session.add(run)
    await session.flush()
    await session.refresh(run)
    return run


async def get_investigation(session: AsyncSession, investigation_id: uuid.UUID) -> Investigation | None:
    return await session.get(Investigation, investigation_id)


async def list_investigations(session: AsyncSession, incident_id: uuid.UUID) -> list[Investigation]:
    rows = await session.scalars(select(Investigation).where(Investigation.incident_id == incident_id)
                                 .order_by(Investigation.started_at.desc()))
    return list(rows)


async def latest_investigation(session: AsyncSession, incident_id: uuid.UUID) -> Investigation | None:
    runs = await list_investigations(session, incident_id)
    return runs[0] if runs else None


def finish(run: Investigation, status: RunStatus, *, stop_reason: str | None = None, error: str | None = None
           ) -> None:
    run.status, run.stop_reason, run.error, run.finished_at = status, stop_reason, error, datetime.now(UTC)
