"""The investigator's tools. Each one is an async function the Anthropic SDK's tool runner calls;
each call goes through the evidence store, so the model gets `[E7] <tool>\\n<output>` back and
every call is saved, redacted, as evidence.

    tools = build_tools(ToolContext(store=store, incident=incident, loki=loki, ...))
    runner = client.beta.messages.tool_runner(..., tools=tools)

Times the model passes are minutes relative to the incident's start, so it never has to do date
arithmetic; outputs carry absolute UTC times.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool
from neo4j import AsyncDriver

from rca.agent.evidence import EvidenceStore, ToolError
from rca.connectors.loki import LokiClient
from rca.correlate.log_matcher import LogMatcher, load_matcher
from rca.correlate.stacktrace import Resolver, culprit, load_resolver, parse_tracebacks

MAX_LINE_CHARS = 2000
MAX_LOG_LINES = 200


@dataclass
class ToolContext:
    """What the tools need: the run's evidence store and the incident, plus each connector (None
    when it isn't configured: its tools then say so instead of failing)."""

    store: EvidenceStore
    service: str
    started_at: datetime
    driver: AsyncDriver | None = None
    repo_id: str | None = None
    release_sha: str | None = None  # running when the incident started
    loki: LokiClient | None = None
    extra: dict[str, Any] = field(default_factory=dict)  # more connectors, for the tools added later
    _matcher: LogMatcher | None = None
    _resolver: Resolver | None = None

    def window(self, minutes_before: int, minutes_after: int) -> tuple[datetime, datetime]:
        if minutes_before < 0 or minutes_after < 0:
            raise ToolError("minutes_before and minutes_after must be >= 0")
        return self.started_at - timedelta(minutes=minutes_before), self.started_at + timedelta(minutes=minutes_after)

    async def matcher(self) -> tuple[LogMatcher, Resolver]:
        if self.driver is None or self.repo_id is None or self.release_sha is None:
            raise ToolError("no known release was running when the incident started: can't map log lines to code")
        if self._matcher is None or self._resolver is None:
            self._matcher = await load_matcher(self.driver, self.repo_id, self.release_sha)
            self._resolver = await load_resolver(self.driver, self.repo_id, self.release_sha)
        return self._matcher, self._resolver


async def search_logs_impl(ctx: ToolContext, logql: str, minutes_before: int, minutes_after: int, limit: int
                           ) -> dict[str, Any]:
    if ctx.loki is None:
        raise ToolError("logs are not available: Loki is not configured")
    start, end = ctx.window(minutes_before, minutes_after)
    result = await ctx.loki.query_range(logql, start, end, limit=max(1, min(limit, MAX_LOG_LINES)),
                                        direction="forward")
    return {"query": result.query, "start": start.isoformat(), "end": end.isoformat(), "truncated": result.truncated,
            "lines": [{"time": ln.timestamp.isoformat(), "labels": ln.labels, "line": ln.line[:MAX_LINE_CHARS]}
                      for ln in result.lines]}


async def find_log_source_impl(ctx: ToolContext, log_line: str) -> dict[str, Any]:
    matcher, resolver = await ctx.matcher()
    match = matcher.match(log_line)
    out: dict[str, Any] = {"release": ctx.release_sha}
    if match is None:
        out["log_statement"] = None
        out["note"] = "no log statement in this release produces this line"
    else:
        out["log_statement"] = {"function": match.symbol, "path": match.path, "line": match.line,
                                "template": match.template.template, "level": match.template.level,
                                "ambiguous": match.ambiguous}
    tracebacks = []
    for tb in parse_tracebacks(log_line):
        frames = resolver.resolve(tb)
        top = culprit(frames)
        tracebacks.append({
            "exception": tb.exception, "message": tb.message,
            "culprit": None if top is None else {"function": top.symbol, "path": top.path, "line": top.line},
            "frames": [{"function": f.symbol, "path": f.path, "line": f.line, "external": f.external} for f in frames]})
    out["tracebacks"] = tracebacks
    return out


def build_tools(ctx: ToolContext) -> list[BetaAsyncFunctionTool[Any]]:
    """The tools for one investigation, bound to its context."""

    @beta_async_tool
    async def search_logs(logql: str, minutes_before: int = 30, minutes_after: int = 30, limit: int = 50) -> str:
        """Search the logs (Loki) around the incident's start, oldest first.

        Args:
            logql: A LogQL stream query, e.g. {service="shop", level="ERROR"} or {service="shop"} |= "order_id=1048".
                Labels: service, level (INFO, WARNING, ERROR), logger, version, cluster, pod.
            minutes_before: How many minutes before the incident's start to search from.
            minutes_after: How many minutes after the incident's start to search to.
            limit: The most lines to return (at most 200).
        """
        args = {"logql": logql, "minutes_before": minutes_before, "minutes_after": minutes_after, "limit": limit}
        return await ctx.store.call("search_logs", args,
                                    lambda: search_logs_impl(ctx, logql, minutes_before, minutes_after, limit))

    @beta_async_tool
    async def find_log_source(log_line: str) -> str:
        """Find the code that wrote a log line, at the release running when the incident started: the
        function and line of its log statement and, for a traceback, every frame resolved to a function,
        with the culprit (the innermost frame in the service's own code).

        Args:
            log_line: One log entry exactly as search_logs returned it, traceback included.
        """
        return await ctx.store.call("find_log_source", {"log_line": log_line[:300]},
                                    lambda: find_log_source_impl(ctx, log_line))

    return [search_logs, find_log_source]
