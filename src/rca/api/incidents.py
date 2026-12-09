"""Incident endpoints: create, get, list. Backed by Postgres through rca.db.incidents."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from rca.api.deps import DbSession
from rca.core.models import IncidentCreate, IncidentOut, IncidentPage, IncidentStatus, IncidentSummary
from rca.db import incidents as incident_queries

router = APIRouter(prefix="/incidents", tags=["incidents"])

MAX_PAGE_SIZE = 100


@router.post("", response_model=IncidentOut, status_code=status.HTTP_201_CREATED)
async def create_incident(body: IncidentCreate, session: DbSession, response: Response):
    incident = await incident_queries.create_incident(session, body)
    await session.commit()
    response.headers["Location"] = f"/incidents/{incident.id}"  # where the new resource lives
    return incident


@router.get("/{incident_id}", response_model=IncidentOut)
async def get_incident(incident_id: uuid.UUID, session: DbSession):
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
):
    """Newest started_at first. Next page: offset + limit, until offset >= total."""
    items, total = await incident_queries.list_incidents(
        session, limit=limit, offset=offset, service=service, status=status_
    )
    return IncidentPage(
        items=[IncidentSummary.model_validate(i) for i in items], total=total, limit=limit, offset=offset
    )
