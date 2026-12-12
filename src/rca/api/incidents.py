"""Incident endpoints: create, get, list, investigate. Backed by Postgres through
rca.db.incidents; investigations run in the arq worker (rca.jobs)."""

import uuid
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError

from rca import events
from rca.api.deps import AppSettings, DbSession, GraphDriver, JobQueue, OptionalGraphDriver, OptionalJobQueue
from rca.core.models import (
    IncidentCreate,
    IncidentOut,
    IncidentPage,
    IncidentStatus,
    IncidentSummary,
    InvestigationRequested,
)
from rca.correlate import suspects
from rca.db import incidents as incident_queries
from rca.db import runtime as db
from rca.db import runtime as runtime_queries
from rca.db.models import Incident
from rca.graph import runtime
from rca.jobs import BUILD_CONTEXT, INVESTIGATE, context_job_id, investigation_job_id

router = APIRouter(prefix="/incidents", tags=["incidents"])

MAX_PAGE_SIZE = 100
logger = structlog.get_logger(__name__)


@router.post("", response_model=IncidentOut, status_code=status.HTTP_201_CREATED)
async def create_incident(body: IncidentCreate, session: DbSession, driver: OptionalGraphDriver,
                          queue: OptionalJobQueue, response: Response) -> Incident:
    """Open an incident. Its context pack (ranked suspects, no LLM) is built in the background."""
    incident = await incident_queries.create_incident(session, body)
    await session.commit()
    if driver is not None:  # mirror it to the graph now (the worker's periodic mirror would, too)
        repo_ids = await runtime_queries.repo_ids_by_name(session)
        await runtime.try_upsert(driver, runtime.origin_of(session),
                                 incidents=[runtime.incident_row(incident, repo_ids)])
    if queue is not None:
        request_id = structlog.contextvars.get_contextvars().get("request_id")
        try:
            await queue.enqueue_job(BUILD_CONTEXT, str(incident.id), request_id=request_id,
                                    _job_id=context_job_id(incident.id))
        except (OSError, RedisError) as e:
            logger.warning("context pack not queued", incident_id=str(incident.id), error=e.__class__.__name__)
    response.headers["Location"] = f"/incidents/{incident.id}"  # where the new resource lives
    return incident


@router.get("/{incident_id}/context-pack")
async def get_context_pack(incident_id: uuid.UUID, session: DbSession) -> dict[str, Any]:
    """The incident's context pack: ranked suspects, the deploy timeline and an error summary."""
    incident = await incident_queries.get_incident(session, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"incident {incident_id} not found")
    if not incident.context_pack:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "context pack not built yet: POST to build it")
    return incident.context_pack


@router.post("/{incident_id}/context-pack", response_model=suspects.ContextPack)
async def build_context_pack(incident_id: uuid.UUID, session: DbSession, driver: GraphDriver,
                             settings: AppSettings) -> suspects.ContextPack:
    """Build (or rebuild) the context pack now and store it."""
    incident = await incident_queries.get_incident(session, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"incident {incident_id} not found")
    try:
        return await suspects.save_context_pack(session, driver, settings, incident)
    except db.UnknownService:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"no service named {incident.service!r}: register it with POST /services") from None


@router.get("/{incident_id}/events", response_class=StreamingResponse,
            responses={200: {"content": {"text/event-stream": {}}}})
async def incident_events(incident_id: uuid.UUID, session: DbSession, queue: JobQueue,
                          after: Annotated[int, Query(ge=0)] = 0, follow: bool = False,
                          last_event_id: Annotated[str | None, Header()] = None) -> StreamingResponse:
    """The investigation's steps as Server-Sent Events (`curl -N`): started, tool_call, evidence,
    text (the model's reasoning), report, budget_exceeded, finished. Recorded events come first;
    `after` (or the Last-Event-ID header on reconnect) skips those already seen. The stream ends
    after `finished` unless `follow=true`."""
    if await session.get(Incident, incident_id) is None:
        raise HTTPException(404, "incident not found")
    if last_event_id and last_event_id.isdigit():
        after = max(after, int(last_event_id))
    return StreamingResponse(events.stream(queue, incident_id, after=after, follow=follow),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/{incident_id}", response_model=IncidentOut)
async def get_incident(incident_id: uuid.UUID, session: DbSession) -> Incident:
    # incident_id: uuid.UUID makes a malformed id a 422 before any query runs.
    incident = await incident_queries.get_incident(session, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"incident {incident_id} not found")
    return incident


@router.get("", response_model=IncidentPage)
async def list_incidents(
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE, description="Page size")] = 20,
    offset: Annotated[int, Query(ge=0, description="Incidents to skip")] = 0,
    service: Annotated[str | None, Query(max_length=100)] = None,
    status_: Annotated[IncidentStatus | None, Query(alias="status")] = None,
) -> IncidentPage:
    """Newest started_at first. Next page: offset + limit, until offset >= total."""
    items, total = await incident_queries.list_incidents(
        session, limit=limit, offset=offset, service=service, status=status_
    )
    return IncidentPage(
        items=[IncidentSummary.model_validate(i) for i in items], total=total, limit=limit, offset=offset
    )


@router.post(
    "/{incident_id}/investigate",
    response_model=InvestigationRequested,
    status_code=status.HTTP_202_ACCEPTED,
    responses={200: {"model": InvestigationRequested, "description": "Already queued, running or done"}},
)
async def investigate_incident(
    incident_id: uuid.UUID, session: DbSession, queue: JobQueue, response: Response,
    rerun: Annotated[bool, Query(description="Start again even if one finished (a new run; the old one is kept)")]
    = False,
) -> InvestigationRequested:
    """Start a background investigation. Safe to call repeatedly: while one is queued or
    running, or once it is done, this changes nothing and returns 200. A failed one is retried.
    `rerun=true` also starts a finished one again, e.g. after raising a budget it ran out of."""
    incident, previous, started = await incident_queries.request_investigation(session, incident_id, rerun=rerun)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"incident {incident_id} not found")
    job_id = investigation_job_id(incident_id)
    if not started:
        response.status_code = status.HTTP_200_OK
        return InvestigationRequested(incident_id=incident_id, job_id=job_id,
                                      investigation_status=incident.investigation_status, enqueued=False)

    # Commit `queued` before enqueueing, so the worker can never see the old status.
    await session.commit()
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    try:
        # _job_id: arq skips the enqueue if this id is already queued or running (returns None).
        await queue.enqueue_job(INVESTIGATE, str(incident_id), request_id=request_id, _job_id=job_id)
    except (OSError, RedisError) as e:
        # Not queued after all: put the status back so the client can simply try again.
        await incident_queries.set_investigation_status(session, incident_id, previous)
        await session.commit()
        logger.error("enqueue failed", incident_id=str(incident_id), error=e.__class__.__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from e

    logger.info("investigation enqueued", incident_id=str(incident_id), job_id=job_id)
    return InvestigationRequested(incident_id=incident_id, job_id=job_id,
                                  investigation_status=incident.investigation_status, enqueued=True)
