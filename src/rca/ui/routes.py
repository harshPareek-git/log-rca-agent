"""Server-rendered UI (Jinja + htmx): the incident list, and an incident's page with the live step
trace (SSE from /incidents/{id}/events), the evidence panel and the report.

Pages render with Jinja (autoescaped); htmx swaps in partials (`/ui/.../rows`, `/run`, evidence
items) so the page refreshes in place. Nothing here holds state of its own: every value comes
from the same queries the JSON API uses.
"""

import uuid
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from redis.exceptions import RedisError

from rca.agent.evidence import get_evidence, list_evidence
from rca.api.deps import DbSession, OptionalJobQueue
from rca.core.models import IncidentStatus
from rca.db import incidents as incident_queries
from rca.db import investigations as runs
from rca.db import reviews
from rca.db.alerts import alerts_of
from rca.jobs import INVESTIGATE, investigation_job_id

HERE = Path(__file__).parent
STATIC_DIR = HERE / "static"
templates = Jinja2Templates(directory=HERE / "templates")
router = APIRouter(prefix="/ui", include_in_schema=False)
logger = structlog.get_logger(__name__)
PAGE = 50


def _fmt_time(value: Any) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S UTC") if value is not None else ""


templates.env.filters["t"] = _fmt_time


@router.get("", response_class=RedirectResponse)
async def home() -> RedirectResponse:
    return RedirectResponse("/ui/incidents")


async def _rows(session: DbSession, status: IncidentStatus | None, offset: int) -> dict[str, Any]:
    items, total = await incident_queries.list_incidents(session, status=status, limit=PAGE, offset=offset)
    return {"incidents": items, "total": total, "offset": offset, "page": PAGE,
            "status": status.value if status else ""}


@router.get("/incidents", response_class=HTMLResponse)
async def incidents_page(request: Request, session: DbSession, status: IncidentStatus | None = None,
                         offset: int = Query(0, ge=0)) -> HTMLResponse:
    return templates.TemplateResponse(request, "incidents.html", await _rows(session, status, offset))


@router.get("/incidents/rows", response_class=HTMLResponse)
async def incident_rows(request: Request, session: DbSession, status: IncidentStatus | None = None,
                        offset: int = Query(0, ge=0)) -> HTMLResponse:
    return templates.TemplateResponse(request, "_incident_rows.html", await _rows(session, status, offset))


async def _run_context(session: DbSession, incident_id: uuid.UUID) -> dict[str, Any]:
    incident = await incident_queries.get_incident(session, incident_id)
    if incident is None:
        raise HTTPException(404, "incident not found")
    run = await runs.latest_investigation(session, incident_id)
    evidence = await list_evidence(session, run.id) if run is not None else []
    report = (run.report or {}) if run is not None else {}
    review = await reviews.review_of(session, run) if run is not None and report.get("report") else None
    return {"incident": incident, "run": run, "evidence": evidence, "report": report.get("report"),
            "report_meta": report, "review": review}


@router.get("/incidents/{incident_id}", response_class=HTMLResponse)
async def incident_page(request: Request, incident_id: uuid.UUID, session: DbSession) -> HTMLResponse:
    context = await _run_context(session, incident_id)
    pack = context["incident"].context_pack or {}
    context.update(pack=pack, suspects=(pack.get("suspects") or [])[:5], timeline=(pack.get("timeline") or [])[-12:],
                   alerts=await alerts_of(session, incident_id))
    return templates.TemplateResponse(request, "incident.html", context)


@router.get("/incidents/{incident_id}/run", response_class=HTMLResponse)
async def run_panel(request: Request, incident_id: uuid.UUID, session: DbSession) -> HTMLResponse:
    """The latest investigation: status, report and evidence list (refreshed as events arrive)."""
    return templates.TemplateResponse(request, "_run.html", await _run_context(session, incident_id))


@router.post("/incidents/{incident_id}/investigate", response_class=HTMLResponse)
async def investigate(request: Request, incident_id: uuid.UUID, session: DbSession,
                      queue: OptionalJobQueue) -> HTMLResponse:
    """The page's Investigate button: same rules as POST /incidents/{id}/investigate."""
    incident, previous, started = await incident_queries.request_investigation(session, incident_id)
    if incident is None:
        raise HTTPException(404, "incident not found")
    message = "already queued, running or done"
    if started:
        await session.commit()
        try:
            if queue is None:
                raise OSError("no job queue")
            await queue.enqueue_job(INVESTIGATE, str(incident_id), _job_id=investigation_job_id(incident_id))
            message = "queued"
        except (OSError, RedisError):
            await incident_queries.set_investigation_status(session, incident_id, previous)
            await session.commit()
            message = "job queue unavailable: try again"
    await session.refresh(incident)
    return templates.TemplateResponse(request, "_investigate.html", {"incident": incident, "message": message})


@router.get("/investigations/{investigation_id}/evidence/{evidence_id}", response_class=HTMLResponse)
async def evidence_item(request: Request, investigation_id: uuid.UUID, evidence_id: str,
                        session: DbSession) -> HTMLResponse:
    item = await get_evidence(session, investigation_id, evidence_id)
    if item is None:
        raise HTTPException(404, "evidence not found")
    return templates.TemplateResponse(request, "_evidence.html", {"item": item})
