"""ORM models (database tables). The Pydantic API models live in rca.core.models."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Identity,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from rca.code.kinds import EdgeKind, NodeKind
from rca.core.models import IncidentStatus, InvestigationStatus, RepoSyncStatus
from rca.db.base import Base

__all__ = [
    "Edge", "EdgeKind", "Incident", "IncidentStatus", "InvestigationStatus", "Node", "NodeKind", "Repo",
    "RepoSyncStatus",
]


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

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:
        return f"<Incident {self.id} {self.service} {self.status}>"


class Node(Base):
    """One thing in a repo's code at one commit: a module, class or function.

    (repo, sha, kind, qualname) identifies a node, so re-indexing the same commit upserts
    instead of duplicating. Indexing another commit creates a separate set of nodes.
    """

    __tablename__ = "nodes"
    __table_args__ = (
        UniqueConstraint("repo", "sha", "kind", "qualname", name="uq_nodes_repo_sha_kind_qualname"),
        CheckConstraint("start_line >= 1 AND end_line >= start_line", name="line_range"),
    )

    # BIGINT identity: compact, fast to join on, and edges reference it a lot.
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    repo: Mapped[str] = mapped_column(String(200))
    sha: Mapped[str] = mapped_column(String(64))  # git commit (40 hex, 64 for SHA-256 repos)
    kind: Mapped[NodeKind] = mapped_column(_text_enum(NodeKind, "kind"))
    qualname: Mapped[str] = mapped_column(Text)  # e.g. "app.Cart.add"
    path: Mapped[str] = mapped_column(Text)  # relative to the repo root, "/" separators
    # start_line/end_line rather than start/end: END is an SQL keyword and would need quoting.
    start_line: Mapped[int] = mapped_column(Integer)
    end_line: Mapped[int] = mapped_column(Integer)
    attrs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")

    def __repr__(self) -> str:
        return f"<Node {self.kind} {self.qualname} {self.path}:{self.start_line}-{self.end_line}>"


class Edge(Base):
    """A directed relation between two nodes, e.g. module CONTAINS function, f CALLS g.

    confidence is 1.0 when the target is certain and lower when it was guessed (for example
    a call whose target could not be resolved statically).
    """

    __tablename__ = "edges"
    __table_args__ = (CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),)

    # Deleting a node deletes its edges, so re-indexing can drop stale nodes in one statement.
    src: Mapped[int] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True)
    dst: Mapped[int] = mapped_column(ForeignKey("nodes.id", ondelete="CASCADE"), primary_key=True, index=True)
    kind: Mapped[EdgeKind] = mapped_column(_text_enum(EdgeKind, "kind"), primary_key=True)
    confidence: Mapped[float] = mapped_column(Float, default=1.0, server_default="1.0")

    def __repr__(self) -> str:
        return f"<Edge {self.src} -{self.kind}-> {self.dst} ({self.confidence})>"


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
