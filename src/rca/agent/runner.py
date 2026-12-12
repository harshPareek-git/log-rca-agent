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
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anthropic
import structlog
from anthropic import AsyncAnthropic
from neo4j import AsyncDriver
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca import telemetry
from rca.agent.budget import Budget, cost_of, usage_dict
from rca.agent.codegraph import connect_code_graph
from rca.agent.evidence import EvidenceStore, Replay, list_evidence, render
from rca.agent.prompt import SYSTEM_PROMPT, first_message
from rca.agent.redaction import Redactor
from rca.agent.report import (
    MAX_REVISIONS,
    REPORT_REQUEST,
    RCAReport,
    as_dict,
    check_citations,
    parse_report,
    report_format,
    revision_request,
    text_of,
)
from rca.agent.tools import ToolContext, build_tools
from rca.config import Settings
from rca.connectors.prometheus import PrometheusClient
from rca.core.models import RunStatus
from rca.correlate.deploy_timeline import open_sources
from rca.correlate.suspects import save_context_pack
from rca.db import investigations as runs
from rca.db import runtime as db
from rca.db.models import Incident, Investigation
from rca.evals.heuristic import MODEL as HEURISTIC
from rca.evals.heuristic import Heuristic
from rca.repos.sync import checkout_dir

logger = structlog.get_logger(__name__)
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TURNS = 40
REPORT_SECONDS = 300.0  # HTTP timeout of a report request; it runs even after the wall clock ran out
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
class RepoInfo:
    id: str
    name: str
    subdir: str | None


@dataclass
class RunResult:
    investigation_id: uuid.UUID
    status: RunStatus
    final_text: str = ""
    stop_reason: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    turns: int = 0
    report: RCAReport | None = None
    report_problems: list[str] = field(default_factory=list)
    revisions: int = 0
    partial: bool = False  # the report was written before the investigation concluded
    cost_usd: float = 0.0
    budget: dict[str, Any] = field(default_factory=dict)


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
                  incident_id: uuid.UUID) -> tuple[Incident, dict[str, Any], RepoInfo | None, uuid.UUID]:
    """(incident, its context pack -- built now if missing, the service's repo, a new run's id)."""
    async with session_factory() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            raise LookupError(f"incident {incident_id} not found")
        try:
            _svc, repo = await db.get_service(session, incident.service)
            info: RepoInfo | None = RepoInfo(id=str(repo.id), name=repo.name, subdir=repo.subdir)
        except db.UnknownService:
            info = None
        if not incident.context_pack and info is not None:
            await save_context_pack(session, driver, settings, incident)
        run = await runs.create_investigation(session, incident.id, model=settings.agent_model)
        await session.commit()
        return incident, dict(incident.context_pack or {}), info, run.id


@asynccontextmanager
async def open_connectors(settings: Settings, session_factory: async_sessionmaker[AsyncSession], driver: AsyncDriver,
                          given: dict[str, Any] | None = None) -> AsyncIterator[dict[str, Any]]:
    """k8s, loki, prom and code (the code graph), opened from settings unless `given` has them."""
    found = dict(given or {})
    async with AsyncExitStack() as stack:
        if "loki" not in found or "k8s" not in found:
            k8s, loki = await stack.enter_async_context(open_sources(settings))
            found.setdefault("k8s", k8s)
            found.setdefault("loki", loki)
        if "prom" not in found:
            prom = PrometheusClient.from_settings(settings)
            stack.push_async_callback(prom.aclose)
            found["prom"] = prom
        if "code" not in found:
            try:
                found["code"] = await stack.enter_async_context(connect_code_graph(settings, session_factory, driver))
            except Exception as e:  # the code tools say "not available"; the others still work
                logger.warning("code_graph_unavailable", error=repr(e)[:300])
                found["code"] = None
        yield found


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
        "cache_control": {"type": "ephemeral"},  # automatic caching: each turn reads the conversation so far
    }
    if settings.agent_fallbacks:
        params["betas"] = [FALLBACK_BETA]
        params["fallbacks"] = "default"
    return params


def api_failure(e: BaseException) -> BaseException | None:
    """The Anthropic API error (or missing-credentials error) behind `e`, if that is what it is. Looks
    inside exception groups: the MCP client's task group wraps whatever its body raised."""
    if isinstance(e, BaseExceptionGroup):
        leaves = [leaf for sub in e.exceptions if (leaf := api_failure(sub)) is not None]
        return leaves[0] if len(leaves) == len(e.exceptions) else None
    if isinstance(e, anthropic.APIError | anthropic.CredentialsError):
        return e
    if isinstance(e, TypeError) and "authentication method" in str(e):
        return e
    return None


def assistant_entry(message: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": _jsonable(list(message.content)), "stop_reason": message.stop_reason,
            "model": message.model, "usage": _jsonable(message.usage)}


def api_messages(transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The transcript as Messages API input (only role and content)."""
    return [{"role": m["role"], "content": m["content"]} for m in transcript]


def close_turn(transcript: list[dict[str, Any]], text: str) -> None:
    """Add a user message `text`, answering any tool calls the last turn left pending (they were not run)
    and merging into a trailing user message, so the conversation stays valid."""
    blocks: list[dict[str, Any]] = []
    last = transcript[-1]
    if last["role"] == "assistant":
        blocks = [{"type": "tool_result", "tool_use_id": b["id"], "is_error": True,
                   "content": "Not run: the investigation was stopped."}
                  for b in last["content"] if isinstance(b, dict) and b.get("type") == "tool_use"]
        transcript.append({"role": "user", "content": [*blocks, {"type": "text", "text": text}]})
    elif isinstance(last["content"], list):
        last["content"] = [*last["content"], {"type": "text", "text": text}]
    else:
        last["content"] = [{"type": "text", "text": last["content"]}, {"type": "text", "text": text}]


async def write_report(client: AsyncAnthropic, settings: Settings, tools: list[Any], transcript: list[dict[str, Any]],
                       evidence: dict[str, str], result: "RunResult", budget: Budget | None = None,
                       note: str | None = None, max_revisions: int = MAX_REVISIONS) -> None:
    """Ask for the RCAReport (structured output) and check its citations; send problems back to be
    fixed, up to MAX_REVISIONS times. Appends every exchange to `transcript`; sets result.report
    (None if no valid one came back), result.report_problems and result.revisions."""
    params = request_params(settings, tools, "")
    params.pop("max_iterations")
    params["tools"] = [t.to_dict() for t in tools]
    params["tool_choice"] = {"type": "none"}
    params["output_config"] = {**params["output_config"], "format": report_format()}
    close_turn(transcript, REPORT_REQUEST if note is None else f"{note}\n\n{REPORT_REQUEST}")
    for attempt in range(max_revisions + 1):
        params["messages"] = api_messages(transcript)
        sent = telemetry.now_ns()
        message = await client.beta.messages.create(**params)
        turn_usage = usage_dict(message.usage)
        telemetry.llm_turn(message.model, turn_usage, cost_of(message.model, turn_usage), message.stop_reason, sent,
                           turn=-1 - attempt)  # negative: the report request and its revisions
        add_usage(result.usage, message.usage)
        if budget is not None:
            budget.add_usage(message.model, message.usage)
        transcript.append(assistant_entry(message))
        result.revisions = attempt
        if message.stop_reason in ("refusal", "max_tokens"):
            result.report, result.report_problems = None, [f"the report request stopped: {message.stop_reason}"]
            return
        report, problems = parse_report(text_of(message))
        if report is not None:
            problems = check_citations(report, evidence)
        result.report, result.report_problems = report, problems
        if not problems:
            return
        if attempt < max_revisions:
            transcript.append({"role": "user", "content": revision_request(problems)})


async def investigate(incident_id: uuid.UUID, *, session_factory: async_sessionmaker[AsyncSession],
                      driver: AsyncDriver, settings: Settings, client: AsyncAnthropic | None = None,
                      on_event: EventSink | None = None, connectors: dict[str, Any] | None = None,
                      replay: Replay | None = None) -> RunResult:
    """Run the agent on an incident (see _investigate), inside an `investigation` trace span, and
    count it in the metrics (rca.telemetry)."""
    started = time.monotonic()
    with telemetry.span("investigation", **{"rca.incident_id": str(incident_id), "gen_ai.request.model":
                                            settings.agent_model, "rca.replay": replay is not None}) as span:
        try:
            result = await _investigate(incident_id, session_factory=session_factory, driver=driver,
                                        settings=settings, client=client, on_event=on_event, connectors=connectors,
                                        replay=replay)
        except BaseException:
            telemetry.INVESTIGATIONS.labels(status="crashed").inc()
            raise
        span.set_attributes({"rca.investigation_id": str(result.investigation_id), "rca.status": result.status.value,
                             "rca.stop_reason": result.stop_reason or "", "rca.turns": result.turns,
                             "rca.cost_usd": round(result.cost_usd, 6), "rca.report_valid": not result.report_problems})
        if result.status is RunStatus.FAILED:
            telemetry.mark_error(span, result.stop_reason or "failed")
    telemetry.INVESTIGATIONS.labels(status=result.status.value).inc()
    telemetry.INVESTIGATION_SECONDS.observe(time.monotonic() - started)
    telemetry.INVESTIGATION_COST.observe(result.cost_usd)
    return result


async def _investigate(incident_id: uuid.UUID, *, session_factory: async_sessionmaker[AsyncSession],
                       driver: AsyncDriver, settings: Settings, client: AsyncAnthropic | None = None,
                       on_event: EventSink | None = None, connectors: dict[str, Any] | None = None,
                       replay: Replay | None = None) -> RunResult:
    """Run the agent on an incident until it concludes (or fails); every turn is saved as it happens.
    `connectors`: k8s / loki / prom / code / checkout to use instead of the configured ones (tests).
    `replay`: answer every tool call from a recording (rca.evals), touching no live system."""
    incident, pack, repo, run_id = await prepare(session_factory, driver, settings, incident_id)
    log = logger.bind(investigation_id=str(run_id), incident_id=str(incident_id))
    result = RunResult(investigation_id=run_id, status=RunStatus.RUNNING)

    async def emit(event: Event) -> None:
        if on_event is not None:
            await on_event({"investigation_id": str(run_id), **event})

    budget = Budget.from_settings(settings)

    async def on_evidence(item: Any) -> None:
        budget.tool_called()
        await emit({"type": "evidence", "evidence_id": item.id, "tool": item.tool, "args": item.args,
                    "is_error": item.is_error, "chars": item.output_chars})

    store = await EvidenceStore.open(session_factory, run_id, redactor=Redactor.from_settings(settings),
                                     listeners=[on_evidence], replay=replay)
    incident_info = {"id": str(incident.id), "title": incident.title, "service": incident.service,
                     "started_at": incident.started_at.isoformat()}
    first = first_message(incident_info, pack)
    transcript: list[dict[str, Any]] = [{"role": "user", "content": first}]
    await emit({"type": "started", "model": settings.agent_model})
    try:
        if client is None and settings.agent_model == HEURISTIC:  # free, scripted, no credentials (demos, kind)
            client = Heuristic(incident.service, pack).client()
        client = (client or make_client(settings)).with_options(timeout=max(30.0, budget.max_seconds))
        async with open_connectors(settings, session_factory, driver, connectors) as conn:
            checkout = conn.get("checkout")
            if checkout is None and repo is not None and (checkout_dir(settings, repo.name) / ".git").exists():
                checkout = checkout_dir(settings, repo.name)
            ctx = ToolContext(store=store, service=incident.service, started_at=incident.started_at, driver=driver,
                              repo_id=repo.id if repo else None, release_sha=(pack.get("release") or {}).get("sha"),
                              loki=conn["loki"], prom=conn["prom"], k8s=conn["k8s"], code=conn["code"],
                              repo_name=repo.name if repo else None, checkout=Path(checkout) if checkout else None,
                              subdir=repo.subdir if repo else None, extra={"settings": settings})
            tools = build_tools(ctx)
            runner = client.beta.messages.tool_runner(**request_params(settings, tools, first))
            last = None
            over: str | None = None
            sent = telemetry.now_ns()  # when the next model request went out (for its span)
            # The wall clock is checked between steps (never cancelling a step: that could cut an evidence
            # write in half); a single request can't run past it by more than its own HTTP timeout.
            async for message in runner:
                last = message
                result.turns += 1
                turn_usage = usage_dict(message.usage)
                telemetry.llm_turn(message.model, turn_usage, cost_of(message.model, turn_usage), message.stop_reason,
                                   sent, result.turns)
                add_usage(result.usage, message.usage)
                budget.add_usage(message.model, message.usage)
                transcript.append(assistant_entry(message))
                for block in message.content:
                    if block.type == "text" and block.text.strip():
                        await emit({"type": "text", "text": block.text[:2000]})
                    elif block.type == "tool_use":
                        await emit({"type": "tool_call", "tool": block.name, "input": _jsonable(block.input)})
                over = budget.exceeded()
                if message.stop_reason == "tool_use" and over is None:
                    response = await runner.generate_tool_call_response()  # cached: the runner reuses it
                    if response is not None:
                        transcript.append(_jsonable(response))
                    over = budget.exceeded()
                await _save(session_factory, run_id, transcript=transcript, usage=dict(result.usage),
                            cost_usd=budget.cost_usd)
                if over is not None:
                    break
                sent = telemetry.now_ns()
            result.stop_reason = last.stop_reason if last is not None else None
            result.final_text = final_text(last) if last is not None else ""
            if over is not None:
                result.stop_reason = f"budget:{over}"
                log.warning("investigation_budget_exceeded", budget=over, **budget.summary())
                await emit({"type": "budget_exceeded", "budget": over})
            result.status = RunStatus.DONE if result.stop_reason == "end_turn" else RunStatus.INCOMPLETE
            if result.stop_reason == "refusal":
                result.partial = True  # declined even after fallbacks: asking again for a report won't help
            elif last is not None:
                result.partial = result.status is not RunStatus.DONE
                note = None if not result.partial else (
                    f"The investigation was stopped ({result.stop_reason}) before it concluded. Write the report "
                    "from the evidence you have; say what is still unknown and set confidence accordingly.")
                await emit({"type": "report", "status": "writing"})
                async with session_factory() as session:
                    evidence = {e.id: render(e) for e in await list_evidence(session, run_id)}
                try:
                    await write_report(client.with_options(timeout=REPORT_SECONDS), settings, tools, transcript,
                                       evidence, result, budget, note,
                                       max_revisions=0 if result.partial else MAX_REVISIONS)
                except anthropic.APIError as e:
                    if not result.partial:
                        raise
                    result.report_problems = [f"no partial report: {e.__class__.__name__}"]
                if result.report_problems and not result.partial:
                    result.status, result.stop_reason = RunStatus.INCOMPLETE, "invalid_report"
    except BaseException as raised:
        failure = api_failure(raised)
        if failure is None:
            await _finish(session_factory, run_id, RunStatus.FAILED, stop_reason="crashed", error=repr(raised)[:2000])
            await emit({"type": "finished", "status": "failed", "error": repr(raised)[:500]})
            raise
        message = str(failure)
        if isinstance(failure, TypeError | anthropic.CredentialsError):  # the SDK found no credentials at all
            result.status, result.stop_reason = RunStatus.FAILED, "not_configured"
            message = str(AgentNotConfigured("no Anthropic credentials: set ANTHROPIC_API_KEY or run `ant auth login`"))
        else:
            result.status, result.stop_reason = RunStatus.FAILED, f"api_error:{failure.__class__.__name__}"
        log.error("investigation_api_error", error=message[:500])
        await _save(session_factory, run_id, transcript=transcript, usage=dict(result.usage), cost_usd=budget.cost_usd)
        await _finish(session_factory, run_id, result.status, stop_reason=result.stop_reason, error=message[:2000])
        await emit({"type": "finished", "status": result.status.value, "error": message[:500]})
        return result
    result.cost_usd, result.budget = budget.cost_usd, budget.summary()
    report = {"text": result.final_text, "report": as_dict(result.report), "valid": not result.report_problems,
              "problems": result.report_problems, "revisions": result.revisions, "partial": result.partial,
              "budget": result.budget}
    await _save(session_factory, run_id, transcript=transcript, usage=dict(result.usage), report=report,
                cost_usd=budget.cost_usd)
    await _finish(session_factory, run_id, result.status, stop_reason=result.stop_reason)
    log.info("investigation_finished", status=result.status.value, turns=result.turns, usage=result.usage,
             cost_usd=round(budget.cost_usd, 4))
    await emit({"type": "finished", "status": result.status.value, "stop_reason": result.stop_reason,
                "cost_usd": round(budget.cost_usd, 6)})
    return result
