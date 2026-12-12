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


class RunStatus(StrEnum):
    """One investigation run (rca.agent): `incomplete` = stopped by a budget, with a partial report."""

    RUNNING = "running"
    DONE = "done"
    INCOMPLETE = "incomplete"
    FAILED = "failed"


class ReviewStatus(StrEnum):
    """A finished investigation's report, as people have checked it (rca.review)."""

    DRAFT = "draft"  # as the agent wrote it; verdicts can be set
    REVIEWED = "reviewed"  # every hypothesis accepted or rejected
    PUBLISHED = "published"


class Verdict(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class InvestigationStatus(StrEnum):
    """State of the background investigation job, separate from the incident's own status:
    an incident can be `open` while its investigation is `done`."""

    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class SuspectRef(BaseModel):
    """A piece of code suspected of causing an incident."""

    model_config = ConfigDict(extra="forbid")

    repo: str = Field(min_length=1, max_length=63)  # the registered repo's name
    symbol: str = Field(min_length=1, max_length=500)  # a qualname, e.g. samples/shop/app.py::charge_card


class IncidentCreate(BaseModel):
    """Body of POST /incidents. id, created_at and updated_at are set by the server."""

    model_config = ConfigDict(extra="forbid")  # a typo like "titel" is a 422, not silently dropped

    title: str = Field(min_length=1, max_length=200)
    service: str = Field(min_length=1, max_length=100)
    # AwareDatetime: must include a timezone (e.g. ...Z or +05:30), so the stored instant is exact.
    started_at: AwareDatetime
    status: IncidentStatus = IncidentStatus.OPEN
    context_pack: dict[str, Any] = Field(default_factory=dict)
    suspects: list[SuspectRef] = Field(default_factory=list, max_length=50)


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
    suspects: list[SuspectRef]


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


class InvestigationSummary(BaseModel):
    """One agent run, without its transcript."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    status: RunStatus
    model: str
    cost_usd: float
    usage: dict[str, Any]
    stop_reason: str | None
    error: str | None
    review_status: ReviewStatus
    started_at: datetime
    finished_at: datetime | None


class InvestigationOut(InvestigationSummary):
    """GET /investigations/{id}: with the transcript and the report."""

    transcript: list[dict[str, Any]]
    report: dict[str, Any] | None


# --- Review (rca.review) -----------------------------------------------------------------------

HYPOTHESIS_KEY_PATTERN = r"^(root_cause|contributing_factors\[\d{1,3}\]|ruled_out\[\d{1,3}\])$"


class VerdictIn(BaseModel):
    """Body of PUT /investigations/{id}/review/hypotheses/{key}."""

    verdict: Verdict
    note: str = Field(min_length=1, max_length=2000, description="Why: what the reviewer checked")


class StatusChangeIn(BaseModel):
    """Body of POST /investigations/{id}/review/status."""

    to: ReviewStatus
    note: str | None = Field(default=None, max_length=2000, description="Required to reopen a report")
    expected: ReviewStatus | None = Field(default=None, description="The status you saw; 409 if it changed since")


class HypothesisOut(BaseModel):
    key: str  # root_cause, contributing_factors[0], ruled_out[1], ...
    text: str
    verdict: Verdict | None
    note: str | None
    reviewer: str | None
    reviewed_at: datetime | None


class ReviewEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    actor: str
    action: str  # verdict | status
    hypothesis: str | None
    from_value: str | None
    to_value: str
    note: str | None
    at: datetime


class PublicationOut(BaseModel):
    """Where the incident's report was published (rca.publish)."""

    model_config = ConfigDict(from_attributes=True)

    target: str  # github | slack
    investigation_id: uuid.UUID | None  # the run whose report was published last
    external_id: str | None  # the GitHub issue number
    url: str | None
    publish_count: int
    last_published_at: datetime | None
    last_error: str | None


class ReviewOut(BaseModel):
    investigation_id: uuid.UUID
    status: ReviewStatus
    hypotheses: list[HypothesisOut]
    history: list[ReviewEventOut]  # oldest first
    publications: list[PublicationOut] = []  # the incident's, whichever run was published


# --- Repos -------------------------------------------------------------------------------------

REPO_NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"  # also the checkout's folder name, so kept safe
AUTH_REF_PATTERN = r"^RCA_GIT_TOKEN_[A-Z0-9_]{1,50}$"  # only these env vars can be read as tokens
REMOTE_URL_PREFIXES = ("https://", "ssh://", "git@", "file://")


class RepoSyncStatus(StrEnum):
    PENDING = "pending"  # registered, never synced
    SYNCING = "syncing"
    READY = "ready"  # checkout is at synced_sha
    FAILED = "failed"  # see sync_error


class RepoCreate(BaseModel):
    """Body of POST /repos."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=REPO_NAME_PATTERN, description="Short unique id, e.g. 'shop'")
    url: str = Field(
        min_length=1, max_length=500,
        description="https://, ssh://, git@host:path or file:// URL; or an absolute local path (not in prod)",
    )
    default_branch: str = Field(default="main", pattern=r"^[A-Za-z0-9._/-]{1,200}$")
    # A folder inside the repo to index instead of the whole repo, e.g. "samples/shop".
    subdir: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$", max_length=300)
    # Which git tags are releases, as a glob, e.g. "shop-v*". None: every tag.
    release_pattern: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._/*?-]{1,100}$")
    # The NAME of an env var holding an access token for private repos, never the token itself.
    auth_ref: str | None = Field(default=None, pattern=AUTH_REF_PATTERN)

    @model_validator(mode="after")
    def _check_url(self) -> "RepoCreate":
        url = self.url
        if url.startswith(REMOTE_URL_PREFIXES):
            scheme_rest = url.split("://", 1)[-1]
            host_part = scheme_rest.split("/", 1)[0]
            # https://user:token@host leaks the token into logs and git config; use auth_ref.
            if "@" in host_part and not url.startswith(("git@", "ssh://")):
                raise ValueError("url must not contain credentials; put the token's env var name in auth_ref")
        elif not url.startswith("/"):
            raise ValueError("url must be https://, ssh://, git@host:path, file:// or an absolute local path")
        if any(part == ".." for part in (self.subdir or "").split("/")):
            raise ValueError("subdir must not contain '..'")
        return self

    @property
    def is_local(self) -> bool:
        return self.url.startswith(("/", "file://"))


class RepoOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    url: str
    default_branch: str
    subdir: str | None
    release_pattern: str | None
    auth_ref: str | None
    sync_status: RepoSyncStatus
    synced_sha: str | None  # commit the checkout (and later the graph) is at
    sync_error: str | None
    last_synced_at: datetime | None
    created_at: datetime
    updated_at: datetime


class RepoPage(BaseModel):
    items: list[RepoOut]
    total: int
    limit: int
    offset: int


class SyncRequested(BaseModel):
    """POST /repos/{id}/sync."""

    repo_id: uuid.UUID
    job_id: str
    enqueued: bool  # False: a sync for this repo is already queued or running


# --- Code graph queries ------------------------------------------------------------------------


class GraphSymbol(BaseModel):
    qualname: str  # for an interface (route/topic/database): its name, e.g. "POST /checkout"
    kind: str  # function, class, ... or HttpRoute / Topic / Database
    repo: str | None = None  # repo name; None for interfaces, which are shared
    path: str | None = None
    start_line: int | None = None
    end_line: int | None = None


class Neighbor(BaseModel):
    symbol: GraphSymbol
    depth: int  # hops from the starting symbol (a hop through a route or topic counts)
    via: list[str]  # the chain from this symbol to the starting one (callers) or from it (callees)


class NeighborList(BaseModel):
    release: str  # the commit the query was answered at
    symbol: GraphSymbol
    direction: str  # "callers" | "callees"
    depth: int
    items: list[Neighbor]
    truncated: bool  # True if the row limit cut the result short


class GraphPath(BaseModel):
    release: str
    found: bool
    nodes: list[GraphSymbol]  # from -> ... -> to, including routes/topics crossed on the way


class Flow(BaseModel):
    entry: GraphSymbol
    triggers: list[str]  # what starts it: "POST /checkout", "topic orders.created", or "main"
    steps: list[Neighbor]
    truncated: bool


class FlowList(BaseModel):
    release: str
    flows: list[Flow]
    truncated: bool


class Impact(BaseModel):
    release: str
    symbol: GraphSymbol
    callers: list[Neighbor]  # everything that reaches it, across services
    entry_points: list[str]  # routes/topics through which a request can reach it
    tests: list[GraphSymbol]  # tests of it or of its callers
    truncated: bool


class Change(BaseModel):
    change: str  # "added" | "removed" | "modified"
    symbol: GraphSymbol


class ChangeList(BaseModel):
    from_release: str
    to_release: str
    items: list[Change]
    truncated: bool


class SourceLines(BaseModel):
    release: str
    path: str
    start_line: int
    end_line: int
    lines: list[str]  # lines start_line..end_line of the file at that release


class SearchHit(BaseModel):
    symbol: GraphSymbol
    score: float  # cosine similarity of the question and the symbol's code, 0..1


class SearchResults(BaseModel):
    release: str
    model: str
    items: list[SearchHit]


class ServiceCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    repo: str = Field(min_length=1, max_length=63)  # a registered repo's name


class ServiceOut(BaseModel):
    id: uuid.UUID
    name: str
    repo: str
    created_at: datetime


class DeploymentCreate(BaseModel):
    """Body of POST /deployments, sent by CI/CD after a rollout."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(min_length=1, max_length=100)
    env: str = Field(default="prod", min_length=1, max_length=50)
    ref: str = Field(min_length=1, max_length=200)  # a release tag, a commit sha (or prefix), or a branch
    deployed_at: AwareDatetime | None = None  # default: now


class DeploymentOut(BaseModel):
    id: uuid.UUID
    service: str
    env: str
    ref: str
    sha: str | None  # None: not (yet) a release in the code graph
    deployed_at: datetime


class SimilarIncident(BaseModel):
    id: uuid.UUID
    title: str
    service: str
    started_at: datetime
    status: str
    score: float  # 2 per shared suspect symbol, 1 for the same service
    shared_suspects: list[str]
    same_service: bool


class SimilarIncidents(BaseModel):
    items: list[SimilarIncident]


class AlertmanagerAlert(BaseModel):
    """One alert of an Alertmanager webhook notification (payload version 4)."""

    status: str  # firing | resolved
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: AwareDatetime  # noqa: N815  (Alertmanager's field names)
    endsAt: datetime | None = None  # noqa: N815
    generatorURL: str | None = None  # noqa: N815
    fingerprint: str = Field(min_length=1, max_length=64)


class AlertmanagerPayload(BaseModel):
    version: str = "4"
    groupKey: str = ""  # noqa: N815
    status: str = "firing"
    receiver: str = ""
    commonLabels: dict[str, str] = Field(default_factory=dict)  # noqa: N815
    externalURL: str = ""  # noqa: N815
    alerts: list[AlertmanagerAlert] = Field(max_length=500)


class AlertOutcome(BaseModel):
    alertname: str
    fingerprint: str
    action: str  # created | merged | repeat | resolved | ignored
    incident_id: uuid.UUID | None = None
    investigation_enqueued: bool = False
    reason: str | None = None


class AlertmanagerResult(BaseModel):
    received: int
    outcomes: list[AlertOutcome]
