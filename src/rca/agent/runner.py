"""Run one investigation: Claude (Anthropic SDK tool runner) with the investigator's tools, the
context pack as the first message, every turn saved as the run's transcript.

    result = await investigate(incident_id, session_factory=..., driver=..., settings=settings)
    result.status, result.final_text      # done, "The root cause is commit f590dc1 ... [E3][E5]"

Model: settings.agent_model (claude-opus-5-5), adaptive thinking at settings.agent_effort. The
system prompt and tools are a fixed prefix with a cache breakpoint, so later turns read them
from the prompt cache. With settings.agent_fallbacks, a request a safety classifier declines is
re-run server-side on a fallback model (beta `server-side-fallback-2026-07-01`, mode "default").
"""

import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anthropic
import structlog
from anthropic import AsyncAnthropic
from neo4j import AsyncDriver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca.agent.evidence import EvidenceStore
from rca.agent.prompt import SYSTEM_PROMPT, first_message
from rca.agent.redaction import Redactor
from rca.agent.tools import ToolContext, build_tools
from rca.config import Settings
from rca.core.models import RunStatus
from rca.correlate.deploy_timeline import open_sources
from rca.correlate.suspects import save_context_pack
from rca.db import investigations as runs
from rca.db import runtime as db
from rca.db.models import Incident, Investigation

logger = structlog.get_logger(__name__)
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TURNS = 40
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")

Event = dict[str, Any]
EventSink = Callable[[Event], Awaitable[None]]


class AgentNotConfigured(Exception):
    pass


def make_client(settings: Settings) -> AsyncAnthropic:
    """The Anthropic client. Without ANTHROPIC_API_KEY in settings the SDK resolves credentials
    itself (ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN env, `ant auth login` profile)."""
    kwargs: dict[str, Any] = {}
    if settings.anthropic_api_key is not None:
        kwargs["api_key"] = settings.anthropic_api_key.get_secret_value()
    if settings.anthropic_base_url:
        kwargs["base_url"] = settings.anthropic_base_url
    return AsyncAnthropic(**kwargs)


@dataclass
class RunResult:
    investigation_id: uuid.UUID
    status: RunStatus
    final_text: str = ""
    stop_reason: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    turns: int = 0


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    return json.loads(json.dumps(value, default=lambda v: v.model_dump(mode="json", exclude_none=True)
                                 if hasattr(v, "model_dump") else str(v)))


def add_usage(total: dict[str, int], usage: Any) -> None:
    for key in USAGE_KEYS:
        total[key] = total.get(key, 0) + int(getattr(usage, key, 0) or 0)


def final_text(message: Any) -> str:
    return "\n".join(b.text for b in message.content if getattr(b, "type", None) == "text").strip()


async def _save(session_factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, **fields: Any) -> None:
    async with session_factory() as session:
        run = await session.get(Investigation, run_id)
        if run is None:
            return
        for key, value in fields.items():
            setattr(run, key, value)
        await session.commit()


async def _finish(session_factory: async_sessionmaker[AsyncSession], run_id: uuid.UUID, status: RunStatus,
                  **kwargs: Any) -> None:
    async with session_factory() as session:
        run = await session.get(Investigation, run_id)
        if run is not None:
            runs.finish(run, status, stop_reason=kwargs.get("stop_reason"), error=kwargs.get("error"))
            await session.commit()


async def prepare(session_factory: async_sessionmaker[AsyncSession], driver: AsyncDriver, settings: Settings,
                  incident_id: uuid.UUID) -> tuple[Incident, dict[str, Any], str | None, uuid.UUID]:
    """(incident, its context pack -- built now if missing, the service's repo id, a new run's id)."""
    async with session_factory() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            raise LookupError(f"incident {incident_id} not found")
        try:
            _svc, repo = await db.get_service(session, incident.service)
            repo_id: str | None = str(repo.id)
        except db.UnknownService:
            repo_id = None
        if not incident.context_pack and repo_id is not None:
            await save_context_pack(session, driver, settings, incident)
        run = await runs.create_investigation(session, incident.id, model=settings.agent_model)
        await session.commit()
        return incident, dict(incident.context_pack or {}), repo_id, run.id


@asynccontextmanager
async def _sources(settings: Settings, given: tuple[Any, Any] | None) -> AsyncIterator[tuple[Any, Any]]:
    if given is not None:
        yield given
    else:
        async with open_sources(settings) as opened:
            yield opened


def request_params(settings: Settings, tools: list[Any], first: str) -> dict[str, Any]:
    params: dict[str, Any] = {
        "model": settings.agent_model,
        "max_tokens": settings.agent_max_tokens,
        "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": settings.agent_effort},
        "tools": tools,
        "messages": [{"role": "user", "content": first}],
        "max_iterations": MAX_TURNS,
    }
    if settings.agent_fallbacks:
        params["betas"] = [FALLBACK_BETA]
        params["fallbacks"] = "default"
    return params


async def investigate(incident_id: uuid.UUID, *, session_factory: async_sessionmaker[AsyncSession],
                      driver: AsyncDriver, settings: Settings, client: AsyncAnthropic | None = None,
                      on_event: EventSink | None = None, sources: tuple[Any, Any] | None = None) -> RunResult:
    """Run the agent on an incident until it concludes (or fails); every turn is saved as it happens.
    `sources`: (k8s, loki) clients to use instead of opening the configured ones (tests)."""
    incident, pack, repo_id, run_id = await prepare(session_factory, driver, settings, incident_id)
    log = logger.bind(investigation_id=str(run_id), incident_id=str(incident_id))
    result = RunResult(investigation_id=run_id, status=RunStatus.RUNNING)

    async def emit(event: Event) -> None:
        if on_event is not None:
            await on_event({"investigation_id": str(run_id), **event})

    async def on_evidence(item: Any) -> None:
        await emit({"type": "evidence", "evidence_id": item.id, "tool": item.tool, "args": item.args,
                    "is_error": item.is_error, "chars": item.output_chars})

    store = await EvidenceStore.open(session_factory, run_id, redactor=Redactor.from_settings(settings),
                                     listeners=[on_evidence])
    incident_info = {"id": str(incident.id), "title": incident.title, "service": incident.service,
                     "started_at": incident.started_at.isoformat()}
    first = first_message(incident_info, pack)
    transcript: list[dict[str, Any]] = [{"role": "user", "content": first}]
    await emit({"type": "started", "model": settings.agent_model})
    try:
        client = client or make_client(settings)
        async with _sources(settings, sources) as (k8s, loki):
            ctx = ToolContext(store=store, service=incident.service, started_at=incident.started_at, driver=driver,
                              repo_id=repo_id, release_sha=(pack.get("release") or {}).get("sha"), loki=loki,
                              extra={"k8s": k8s, "settings": settings})
            runner = client.beta.messages.tool_runner(**request_params(settings, build_tools(ctx), first))
            last = None
            async for message in runner:
                last = message
                result.turns += 1
                add_usage(result.usage, message.usage)
                transcript.append({"role": "assistant", "content": _jsonable(list(message.content)),
                                   "stop_reason": message.stop_reason, "model": message.model,
                                   "usage": _jsonable(message.usage)})
                for block in message.content:
                    if block.type == "text" and block.text.strip():
                        await emit({"type": "text", "text": block.text[:2000]})
                    elif block.type == "tool_use":
                        await emit({"type": "tool_call", "tool": block.name, "input": _jsonable(block.input)})
                if message.stop_reason == "tool_use":
                    response = await runner.generate_tool_call_response()  # cached: the runner reuses it
                    if response is not None:
                        transcript.append(_jsonable(response))
                await _save(session_factory, run_id, transcript=transcript, usage=dict(result.usage))
            result.stop_reason = last.stop_reason if last is not None else None
            result.final_text = final_text(last) if last is not None else ""
            result.status = RunStatus.DONE if result.stop_reason == "end_turn" else RunStatus.INCOMPLETE
    except (anthropic.APIError, anthropic.CredentialsError, TypeError) as e:
        if isinstance(e, TypeError) and "authentication method" not in str(e):
            await _finish(session_factory, run_id, RunStatus.FAILED, stop_reason="crashed", error=repr(e)[:2000])
            raise
        message = str(e)
        if isinstance(e, TypeError | anthropic.CredentialsError):  # the SDK found no credentials at all
            result.status, result.stop_reason = RunStatus.FAILED, "not_configured"
            message = str(AgentNotConfigured("no Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`"))
        else:
            result.status, result.stop_reason = RunStatus.FAILED, f"api_error:{e.__class__.__name__}"
        log.error("investigation_api_error", error=message[:500])
        await _save(session_factory, run_id, transcript=transcript, usage=dict(result.usage))
        await _finish(session_factory, run_id, result.status, stop_reason=result.stop_reason, error=message[:2000])
        await emit({"type": "finished", "status": result.status.value, "error": message[:500]})
        return result
    except BaseException as e:
        await _finish(session_factory, run_id, RunStatus.FAILED, stop_reason="crashed", error=repr(e)[:2000])
        await emit({"type": "finished", "status": "failed", "error": repr(e)[:500]})
        raise
    await _save(session_factory, run_id, transcript=transcript, usage=dict(result.usage),
                report={"text": result.final_text} if result.final_text else None)
    await _finish(session_factory, run_id, result.status, stop_reason=result.stop_reason)
    log.info("investigation_finished", status=result.status.value, turns=result.turns, usage=result.usage)
    await emit({"type": "finished", "status": result.status.value, "stop_reason": result.stop_reason})
    return result
