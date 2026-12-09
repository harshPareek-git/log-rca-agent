"""Pydantic models: API request/response bodies and domain types. No database or web code."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class RCARequest(BaseModel):
    """Body of POST /rca: the time window to investigate."""

    start: datetime
    end: datetime

    @model_validator(mode="after")
    def check_window(self) -> "RCARequest":
        if self.start.tzinfo or self.end.tzinfo:
            raise ValueError("use local times without a timezone, like the log, e.g. 2026-12-07T14:30:00")
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class LLMVerdict(BaseModel):
    """What the model must return. Untrusted until this validates."""

    root_cause: str = Field(min_length=1)
    evidence_line_numbers: list[int] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)


class EvidenceLine(BaseModel):
    line_no: int
    text: str


class RCAResponse(BaseModel):
    """What POST /rca returns to the caller."""

    root_cause: str
    evidence_lines: list[EvidenceLine]
    confidence: float


# --- Incidents ---------------------------------------------------------------------------------


class IncidentStatus(StrEnum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"


class InvestigationStatus(StrEnum):
    """State of the background investigation job, separate from the incident's own status:
    an incident can be `open` while its investigation is `done`."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class IncidentCreate(BaseModel):
    """Body of POST /incidents. id, created_at and updated_at are set by the server."""

    model_config = ConfigDict(extra="forbid")  # a typo like "titel" is a 422, not silently dropped

    title: str = Field(min_length=1, max_length=200)
    service: str = Field(min_length=1, max_length=100)
    # AwareDatetime: must include a timezone (e.g. ...Z or +05:30), so the stored instant is exact.
    started_at: AwareDatetime
    status: IncidentStatus = IncidentStatus.OPEN
    context_pack: dict[str, Any] = Field(default_factory=dict)


class IncidentSummary(BaseModel):
    """One row in GET /incidents. Leaves out context_pack, which can be large."""

    # from_attributes: build straight from an ORM object (IncidentSummary.model_validate(incident)).
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    service: str
    started_at: datetime
    status: IncidentStatus
    investigation_status: InvestigationStatus | None  # None: never investigated
    created_at: datetime
    updated_at: datetime


class IncidentOut(IncidentSummary):
    """GET /incidents/{id} and POST /incidents: the full incident."""

    context_pack: dict[str, Any]


class IncidentPage(BaseModel):
    """GET /incidents: one page of incidents, newest started_at first."""

    items: list[IncidentSummary]
    total: int  # matching incidents across all pages
    limit: int
    offset: int


class InvestigationRequested(BaseModel):
    """POST /incidents/{id}/investigate."""

    incident_id: uuid.UUID
    job_id: str
    investigation_status: InvestigationStatus
    enqueued: bool  # False: one was already queued/running/done, so nothing new was started
