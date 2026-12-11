"""Background jobs run by the arq worker (see rca.worker). Importing this module has no side
effects, so tests can call the job functions directly with their own ctx.

ctx is arq's per-worker dict: our startup() puts the session factory in it, and arq adds
job_id and job_try for each job.
"""

import asyncio
import uuid
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca.core.models import IncidentStatus, InvestigationStatus
from rca.db.models import Incident

QUEUE_NAME = "rca:queue"  # shared by the API (enqueue) and the worker (consume)
INVESTIGATE = "investigate_incident"
BUILD_CONTEXT = "build_context_pack"
SIMULATED_WORK_SECONDS = 3.0  # without an investigator in ctx (tests): stand-in for the agent

logger = structlog.get_logger(__name__)


def investigation_job_id(incident_id: uuid.UUID | str) -> str:
    """One fixed job id per incident. arq won't enqueue a job whose id is already queued or
    running, which makes asking twice harmless."""
    return f"investigate:{incident_id}"


def context_job_id(incident_id: uuid.UUID | str) -> str:
    return f"context:{incident_id}"


async def build_context_pack(ctx: dict[str, Any], incident_id: str, request_id: str | None = None) -> str:
    """Rank suspects and save the incident's context pack (rca.correlate.suspects). Queued when an
    incident is opened; no LLM involved."""
    from rca.correlate.suspects import save_context_pack  # imports the connectors; keep this module light

    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(job_id=ctx.get("job_id"), incident_id=incident_id, request_id=request_id)
    async with ctx["session_factory"]() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        if incident is None:
            logger.warning("context pack skipped: incident not found")
            return "missing"
        pack = await save_context_pack(session, ctx["neo4j"], ctx["settings"], incident)
    return pack.suspects[0].symbol if pack.suspects else "no suspects"


async def investigate_incident(ctx: dict[str, Any], incident_id: str, request_id: str | None = None) -> str:
    # Like request_id in the API: every log line from this job carries these.
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        job_id=ctx.get("job_id"), incident_id=incident_id, request_id=request_id
    )
    session_factory = ctx["session_factory"]
    work_seconds = ctx.get("work_seconds", SIMULATED_WORK_SECONDS)

    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        if incident is None:
            logger.warning("investigation skipped: incident not found")
            return "missing"
        if incident.investigation_status is InvestigationStatus.DONE:
            # A duplicate delivery of a finished job: don't redo the work.
            logger.info("investigation skipped: already done")
            return "already done"
        incident.investigation_status = InvestigationStatus.RUNNING
        if incident.status is IncidentStatus.OPEN:
            incident.status = IncidentStatus.INVESTIGATING
        await session.commit()
    logger.info("investigation started", attempt=ctx.get("job_try"))

    investigator = ctx.get("investigator")  # the worker sets it (rca.worker); without it, simulated work
    try:
        if investigator is None:
            await asyncio.sleep(work_seconds)
        else:
            outcome = await investigator(uuid.UUID(incident_id))
            if outcome.status.value == "failed":
                await _set_investigation_status(session_factory, incident_id, InvestigationStatus.FAILED)
                logger.error("investigation failed", stop_reason=outcome.stop_reason)
                return "failed"
    except BaseException:  # includes cancellation, e.g. the job timing out
        await _set_investigation_status(session_factory, incident_id, InvestigationStatus.FAILED)
        logger.exception("investigation failed")
        raise

    await _set_investigation_status(session_factory, incident_id, InvestigationStatus.DONE)
    logger.info("investigation done")
    return "done"


async def _set_investigation_status(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str, status: InvestigationStatus
) -> None:
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        if incident is not None:
            incident.investigation_status = status
            await session.commit()
