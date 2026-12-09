"""ORM models (database tables). The Pydantic API models live in rca.core.models."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, Enum, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from rca.db.base import Base


class IncidentStatus(StrEnum):
    OPEN = "open"
    INVESTIGATING = "investigating"
    RESOLVED = "resolved"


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
        # Stored as text + a CHECK constraint, not a native Postgres ENUM type: native enums need
        # extra migration steps to add a value and are left behind when the table is dropped.
        Enum(
            IncidentStatus,
            native_enum=False,
            create_constraint=True,
            name="status",
            length=20,
            values_callable=lambda e: [m.value for m in e],  # store "open", not "OPEN"
        ),
        default=IncidentStatus.OPEN,
        server_default=IncidentStatus.OPEN.value,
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
