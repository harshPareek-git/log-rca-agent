"""Every tool call an investigation makes is evidence: saved with an id (E1, E2, ...) that the
model sees next to the output and must cite in its report.

    store = await EvidenceStore.open(session_factory, investigation_id, redactor=Redactor())
    text = await store.call("search_logs", {"query": "..."}, lambda: loki.query_range(...))
    # text == '[E1] search_logs\\n{"lines": [...]}'  -- redacted, trimmed, saved

The output is redacted (rca.agent.redaction) before anything else, then serialised (JSON for
non-strings) and trimmed to `max_chars`: what is stored is exactly what the model got.
Tool failures (ToolError, connector errors) are evidence too, with is_error set, so the model
can read why and try something else.
"""

import json
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca import telemetry
from rca.agent.redaction import Redactor
from rca.connectors.http import ConnectorError
from rca.db.models import Evidence

logger = structlog.get_logger(__name__)
MAX_OUTPUT_CHARS = 8000


class ToolError(Exception):
    """A tool can't answer (bad arguments, nothing configured): the message goes to the model."""


class EvidenceItem(BaseModel):
    id: str  # "E12"
    seq: int
    tool: str
    args: dict[str, Any]
    output: str
    output_chars: int
    truncated: bool
    is_error: bool
    duration_ms: int
    created_at: datetime | None = None

    @classmethod
    def from_row(cls, row: Evidence) -> "EvidenceItem":
        return cls(id=row.evidence_id, seq=row.seq, tool=row.tool, args=row.args, output=row.output,
                   output_chars=row.output_chars, truncated=row.truncated, is_error=row.is_error,
                   duration_ms=row.duration_ms, created_at=row.created_at)


def to_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    elif isinstance(value, list) and value and isinstance(value[0], BaseModel):
        value = [v.model_dump(mode="json") for v in value]
    return json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))


def trim(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + f"\n... [truncated: {len(text) - max_chars} more characters; narrow the query]", True


def render(item: EvidenceItem) -> str:
    """What the model gets back from a tool call."""
    return f"[{item.id}] {item.tool}{' (error)' if item.is_error else ''}\n{item.output}"


Listener = Callable[[EvidenceItem], Awaitable[None]]
# Evals (rca.evals): answers a tool call from a recording instead of the live systems: (output, is_error).
Replay = Callable[[str, dict[str, Any]], tuple[str, bool]]


@dataclass
class EvidenceStore:
    session_factory: async_sessionmaker[AsyncSession]
    investigation_id: uuid.UUID
    redactor: Redactor = field(default_factory=Redactor)
    max_chars: int = MAX_OUTPUT_CHARS
    next_seq: int = 1
    listeners: list[Listener] = field(default_factory=list)  # told about each new item (live progress)
    replay: Replay | None = None  # set: tools are answered from a recording, never run

    @classmethod
    async def open(cls, session_factory: async_sessionmaker[AsyncSession], investigation_id: uuid.UUID,
                   **kwargs: Any) -> "EvidenceStore":
        """A store for the investigation, numbering on from evidence it already has."""
        async with session_factory() as session:
            last = await session.scalar(select(func.max(Evidence.seq))
                                        .where(Evidence.investigation_id == investigation_id))
        return cls(session_factory, investigation_id, next_seq=(last or 0) + 1, **kwargs)

    async def record(self, tool: str, args: dict[str, Any], output: Any, *, is_error: bool = False,
                     duration_ms: int = 0) -> EvidenceItem:
        text = to_text(self.redactor.redact_value(output if isinstance(output, str) else _jsonable(output)))
        shown, truncated = trim(text, self.max_chars)
        row = Evidence(investigation_id=self.investigation_id, seq=self.next_seq, tool=tool,
                       args=self.redactor.redact_value(_jsonable(args)), output=shown, output_chars=len(text),
                       truncated=truncated, is_error=is_error, duration_ms=duration_ms)
        self.next_seq += 1
        async with self.session_factory() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
        item = EvidenceItem.from_row(row)
        logger.info("evidence", evidence_id=item.id, tool=tool, chars=item.output_chars, error=is_error)
        for listener in self.listeners:
            await listener(item)
        return item

    async def call(self, tool: str, args: dict[str, Any], fn: Callable[[], Awaitable[Any]]) -> str:
        """Run a tool, save what it returned (or why it failed) and return it, with its id, for the model."""
        started = time.monotonic()
        attributes = {"gen_ai.tool.name": tool, "rca.replay": self.replay is not None}
        with telemetry.span(f"tool {tool}", **attributes) as span:
            try:
                if self.replay is not None:
                    output, is_error = self.replay(tool, _jsonable(args))
                else:
                    output, is_error = await fn(), False
            except (ToolError, ConnectorError) as e:
                output, is_error = f"{e.__class__.__name__}: {e}", True
            duration_ms = int((time.monotonic() - started) * 1000)
            item = await self.record(tool, args, output, is_error=is_error, duration_ms=duration_ms)
            span.set_attributes({"rca.evidence_id": item.id, "rca.output_chars": item.output_chars,
                                 "rca.truncated": item.truncated, "rca.is_error": is_error})
            if is_error:
                telemetry.mark_error(span, "tool error")
        telemetry.TOOL_CALLS.labels(tool=tool, outcome="error" if is_error else "ok").inc()
        telemetry.TOOL_SECONDS.labels(tool=tool).observe(duration_ms / 1000)
        return render(item)


def _jsonable(value: Any) -> Any:
    """Pydantic models and other objects -> plain JSON types (so redaction can see every string)."""
    return json.loads(to_text(value))


async def list_evidence(session: AsyncSession, investigation_id: uuid.UUID) -> list[EvidenceItem]:
    rows = await session.scalars(select(Evidence).where(Evidence.investigation_id == investigation_id)
                                 .order_by(Evidence.seq))
    return [EvidenceItem.from_row(r) for r in rows]


async def get_evidence(session: AsyncSession, investigation_id: uuid.UUID, evidence_id: str) -> EvidenceItem | None:
    if not (evidence_id[:1] in ("E", "e") and evidence_id[1:].isdigit()):
        return None
    row = await session.scalar(select(Evidence).where(Evidence.investigation_id == investigation_id,
                                                     Evidence.seq == int(evidence_id[1:])))
    return EvidenceItem.from_row(row) if row else None
