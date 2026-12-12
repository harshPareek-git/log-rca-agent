"""ORM models (database tables). The Pydantic API models live in rca.core.models."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from rca.core.models import IncidentStatus, InvestigationStatus, RepoSyncStatus, ReviewStatus, RunStatus, Verdict
from rca.db.base import Base

__all__ = ["Deployment", "Incident", "IncidentStatus", "InvestigationStatus", "Repo", "RepoSyncStatus", "Service"]


def _text_enum(enum_cls: type[StrEnum], name: str) -> Enum:
    """An enum stored as text + a CHECK constraint, not a native Postgres ENUM type: native enums
    need extra migration steps to add a value and are left behind when the table is dropped."""
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        name=name,
        length=20,
        values_callable=lambda e: [m.value for m in e],  # store "open", not "OPEN"
    )


class Incident(Base):
    __tablename__ = "incidents"

    # Mapped[...] types drive both the column type and NULL-ability: Mapped[str] is NOT NULL,
    # Mapped[str | None] would be nullable.
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    title: Mapped[str] = mapped_column(String(200))
    service: Mapped[str] = mapped_column(String(100), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[IncidentStatus] = mapped_column(
        _text_enum(IncidentStatus, "status"),
        default=IncidentStatus.OPEN,
        server_default=IncidentStatus.OPEN.value,
    )
    # The background investigation job's state; NULL until the first investigation is requested.
    investigation_status: Mapped[InvestigationStatus | None] = mapped_column(
        _text_enum(InvestigationStatus, "investigation_status")
    )
    # Everything gathered for the RCA (log lines, metrics, deploys, ...). JSONB: binary JSON
    # that Postgres can index and query inside.
    context_pack: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    # Code suspected of causing it: [{"repo": "shop", "symbol": "samples/shop/app.py::charge_card"}]
    suspects: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return f"<Incident {self.id} {self.service} {self.status}>"


class Repo(Base):
    """A git repository the agent knows the code of. The worker clones it into
    settings.repo_cache_dir/<name> and keeps that checkout at synced_sha."""

    __tablename__ = "repos"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(String(63), unique=True)  # also the checkout's folder name
    url: Mapped[str] = mapped_column(String(500))
    default_branch: Mapped[str] = mapped_column(String(200), default="main", server_default="main")
    subdir: Mapped[str | None] = mapped_column(String(300))
    release_pattern: Mapped[str | None] = mapped_column(String(100))
    auth_ref: Mapped[str | None] = mapped_column(String(64))  # env var NAME, never the token

    sync_status: Mapped[RepoSyncStatus] = mapped_column(
        _text_enum(RepoSyncStatus, "sync_status"),
        default=RepoSyncStatus.PENDING,
        server_default=RepoSyncStatus.PENDING.value,
    )
    synced_sha: Mapped[str | None] = mapped_column(String(64))
    sync_error: Mapped[str | None] = mapped_column(Text)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return f"<Repo {self.name} {self.sync_status} {self.synced_sha}>"


class Service(Base):
    """A running service, built from one repo. Incidents name their service by `name`."""

    __tablename__ = "services"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    name: Mapped[str] = mapped_column(String(100), unique=True)
    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repos.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        return f"<Service {self.name}>"


class Deployment(Base):
    """One rollout of a service version to an environment (recorded by CI/CD via POST /deployments)."""

    __tablename__ = "deployments"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    service_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("services.id", ondelete="CASCADE"), index=True)
    env: Mapped[str] = mapped_column(String(50))
    ref: Mapped[str] = mapped_column(String(200))  # what was deployed, as given: a tag, branch or sha
    sha: Mapped[str | None] = mapped_column(String(64))  # the commit, once known to the code graph
    deployed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        return f"<Deployment {self.service_id} {self.env} {self.ref}>"


class ConfigSnapshot(Base):
    """One version of a Kubernetes ConfigMap, as the worker saw it. Kubernetes keeps no history of
    ConfigMaps, so consecutive snapshots are how the deploy timeline shows what changed and when."""

    __tablename__ = "config_snapshots"
    __table_args__ = (UniqueConstraint("namespace", "name", "resource_version",
                                       name="uq_config_snapshots_namespace_name_resource_version"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    namespace: Mapped[str] = mapped_column(String(63))
    name: Mapped[str] = mapped_column(String(253), index=True)
    resource_version: Mapped[str] = mapped_column(String(64))
    digest: Mapped[str] = mapped_column(String(64))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)  # Kubernetes' time
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        return f"<ConfigSnapshot {self.namespace}/{self.name} v{self.resource_version}>"


class Investigation(Base):
    """One agent run on an incident: the transcript, the report, what it cost."""

    __tablename__ = "investigations"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"), index=True)
    status: Mapped[RunStatus] = mapped_column(_text_enum(RunStatus, "run_status"), default=RunStatus.RUNNING,
                                              server_default=RunStatus.RUNNING.value)
    model: Mapped[str] = mapped_column(String(100))
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    usage: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")  # tokens by kind
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    stop_reason: Mapped[str | None] = mapped_column(String(100))  # why it ended: end_turn, budget:tool_calls...
    error: Mapped[str | None] = mapped_column(Text)
    review_status: Mapped[ReviewStatus] = mapped_column(
        _text_enum(ReviewStatus, "review_status"), default=ReviewStatus.DRAFT, server_default=ReviewStatus.DRAFT.value
    )
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    def __repr__(self) -> str:
        return f"<Investigation {self.id} {self.status}>"


class HypothesisReview(Base):
    """A reviewer's current verdict on one hypothesis of a report. Every change is also a ReviewEvent."""

    __tablename__ = "hypothesis_reviews"
    __table_args__ = (UniqueConstraint("investigation_id", "hypothesis", name="uq_hypothesis_reviews_hypothesis"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    investigation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("investigations.id", ondelete="CASCADE"),
                                                        index=True)
    hypothesis: Mapped[str] = mapped_column(String(40))  # root_cause, ruled_out[1], ...
    text: Mapped[str] = mapped_column(Text)  # what was judged, kept with the verdict for evals
    verdict: Mapped[Verdict] = mapped_column(_text_enum(Verdict, "verdict"))
    note: Mapped[str] = mapped_column(Text)
    reviewer: Mapped[str] = mapped_column(String(100))
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReviewEvent(Base):
    """Append-only history of a report's review: verdicts and status changes, who and when."""

    __tablename__ = "review_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # also the order
    investigation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("investigations.id", ondelete="CASCADE"),
                                                        index=True)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(20))  # verdict | status
    hypothesis: Mapped[str | None] = mapped_column(String(40))
    from_value: Mapped[str | None] = mapped_column(String(20))
    to_value: Mapped[str] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Evidence(Base):
    """One tool call of an investigation, as the model saw it: E1, E2, ... in call order."""

    __tablename__ = "evidence"
    __table_args__ = (UniqueConstraint("investigation_id", "seq", name="uq_evidence_investigation_id_seq"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    investigation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("investigations.id", ondelete="CASCADE"),
                                                        index=True)
    seq: Mapped[int] = mapped_column(Integer)  # the 12 of "E12"
    tool: Mapped[str] = mapped_column(String(64))
    args: Mapped[dict[str, Any]] = mapped_column(JSONB)
    output: Mapped[str] = mapped_column(Text)  # redacted and trimmed: exactly what the model got
    output_chars: Mapped[int] = mapped_column(Integer)  # before trimming
    truncated: Mapped[bool] = mapped_column(Boolean, default=False)
    is_error: Mapped[bool] = mapped_column(Boolean, default=False)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def evidence_id(self) -> str:
        return f"E{self.seq}"

    def __repr__(self) -> str:
        return f"<Evidence E{self.seq} {self.tool}>"


class IncidentAlert(Base):
    """One Alertmanager alert (a fingerprint firing from one startsAt) attached to the incident it
    opened or was merged into. Repeat notifications of it only bump `notifications`."""

    __tablename__ = "incident_alerts"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"), index=True)
    alert_key: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 of fingerprint + startsAt
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    alertname: Mapped[str] = mapped_column(String(200))
    service: Mapped[str] = mapped_column(String(100))
    labels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    annotations: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(20))  # firing | resolved
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    generator_url: Mapped[str | None] = mapped_column(String(1000))
    notifications: Mapped[int] = mapped_column(Integer, default=1)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self) -> str:
        return f"<IncidentAlert {self.alertname} {self.service} {self.status}>"


class Publication(Base):
    """Where an incident's report was published: one GitHub issue (updated on re-publish), Slack."""

    __tablename__ = "publications"
    __table_args__ = (UniqueConstraint("incident_id", "target", name="uq_publications_incident_id_target"),)

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=func.gen_random_uuid()
    )
    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incidents.id", ondelete="CASCADE"), index=True)
    target: Mapped[str] = mapped_column(String(20))  # github | slack
    investigation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("investigations.id", ondelete="SET NULL"))
    external_id: Mapped[str | None] = mapped_column(String(100))  # the issue number
    url: Mapped[str | None] = mapped_column(String(500))
    publish_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
