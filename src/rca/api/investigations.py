"""Investigation runs and their evidence: what the agent looked at, as it saw it."""

import uuid

from fastapi import APIRouter, HTTPException, status

from rca.agent.evidence import EvidenceItem, get_evidence, list_evidence
from rca.api.deps import DbSession
from rca.core.models import InvestigationOut, InvestigationSummary
from rca.db import incidents as incident_queries
from rca.db import investigations as runs
from rca.db.models import Investigation

router = APIRouter(tags=["investigations"])


async def _run(session: DbSession, investigation_id: uuid.UUID) -> Investigation:
    run = await runs.get_investigation(session, investigation_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"investigation {investigation_id} not found")
    return run


@router.get("/incidents/{incident_id}/investigations", response_model=list[InvestigationSummary])
async def list_investigations(incident_id: uuid.UUID, session: DbSession) -> list[Investigation]:
    """The incident's investigation runs, newest first."""
    if await incident_queries.get_incident(session, incident_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"incident {incident_id} not found")
    return await runs.list_investigations(session, incident_id)


@router.get("/investigations/{investigation_id}", response_model=InvestigationOut)
async def get_investigation(investigation_id: uuid.UUID, session: DbSession) -> Investigation:
    return await _run(session, investigation_id)


@router.get("/investigations/{investigation_id}/evidence", response_model=list[EvidenceItem])
async def evidence(investigation_id: uuid.UUID, session: DbSession) -> list[EvidenceItem]:
    """Every tool call of the run in order (E1, E2, ...): tool, arguments, the output the model got."""
    await _run(session, investigation_id)
    return await list_evidence(session, investigation_id)


@router.get("/investigations/{investigation_id}/evidence/{evidence_id}", response_model=EvidenceItem)
async def one_evidence(investigation_id: uuid.UUID, evidence_id: str, session: DbSession) -> EvidenceItem:
    await _run(session, investigation_id)
    item = await get_evidence(session, investigation_id, evidence_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no evidence {evidence_id!r} in this investigation")
    return item
