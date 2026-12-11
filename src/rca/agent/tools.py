"""The investigator's tools. Each one is an async function the Anthropic SDK's tool runner calls;
each call goes through the evidence store, so the model gets `[E7] <tool>\\n<output>` back and
every call is saved, redacted, as evidence.

    tools = build_tools(ToolContext(store=store, incident=incident, loki=loki, ...))
    runner = client.beta.messages.tool_runner(..., tools=tools)

Times the model passes are minutes relative to the incident's start, so it never has to do date
arithmetic; outputs carry absolute UTC times.
"""

import asyncio
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from anthropic import beta_async_tool
from anthropic.lib.tools import BetaAsyncFunctionTool
from neo4j import AsyncDriver

from rca.agent.codegraph import CodeGraph
from rca.agent.evidence import EvidenceStore, ToolError
from rca.connectors.k8s import K8sClient
from rca.connectors.loki import LokiClient
from rca.connectors.prometheus import PrometheusClient, Sample, Signal
from rca.correlate.log_matcher import LogMatcher, load_matcher
from rca.correlate.stacktrace import Resolver, culprit, load_resolver, parse_tracebacks
from rca.repos import git as repo_git

MAX_LINE_CHARS = 2000
MAX_LOG_LINES = 200
MAX_POINTS = 30  # samples kept per metric series (evenly spaced)
MAX_SERIES = 20
MAX_EVENTS = 50
MAX_DIFF_CHARS = 7000
MAX_BLAME_LINES = 80
MAX_COMMITS = 50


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
    prom: PrometheusClient | None = None
    k8s: K8sClient | None = None
    code: CodeGraph | None = None
    repo_name: str | None = None
    checkout: Path | None = None  # the repo's local git checkout
    subdir: str | None = None  # the service's folder in the repo
    extra: dict[str, Any] = field(default_factory=dict)  # more connectors, for the tools added later
    _matcher: LogMatcher | None = None
    _resolver: Resolver | None = None

    def window(self, minutes_before: int, minutes_after: int) -> tuple[datetime, datetime]:
        if minutes_before < 0 or minutes_after < 0:
            raise ToolError("minutes_before and minutes_after must be >= 0")
        return self.started_at - timedelta(minutes=minutes_before), self.started_at + timedelta(minutes=minutes_after)

    def need(self, what: str) -> Any:
        value = getattr(self, what)
        if value is None:
            raise ToolError({"prom": "metrics are not available: Prometheus is not configured",
                             "k8s": "Kubernetes is not available: K8S_API_URL is not configured",
                             "code": "the code graph is not available",
                             "repo_name": "the service has no repo in the graph",
                             "checkout": "the repo has no local git checkout (sync it first)"}.get(what, what))
        return value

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


def _points(samples: list[Sample]) -> list[list[Any]]:
    """At most MAX_POINTS [time, value] pairs, evenly spaced, the last one always kept."""
    if len(samples) > MAX_POINTS:
        stride = len(samples) / MAX_POINTS
        samples = [samples[min(int(i * stride), len(samples) - 1)] for i in range(MAX_POINTS - 1)] + [samples[-1]]
    return [[s.timestamp.strftime("%H:%M:%S"), None if math.isnan(s.value) else round(s.value, 4)] for s in samples]


def _stats(values: list[float]) -> dict[str, float | None]:
    real = [v for v in values if not math.isnan(v)]
    if not real:
        return {"min": None, "max": None, "mean": None, "last": None}
    return {"min": round(min(real), 4), "max": round(max(real), 4), "mean": round(sum(real) / len(real), 4),
            "last": round(real[-1], 4)}


async def query_metric_impl(ctx: ToolContext, promql: str, minutes_before: int, minutes_after: int
                            ) -> dict[str, Any]:
    prom: PrometheusClient = ctx.need("prom")
    start, end = ctx.window(minutes_before, minutes_after)
    result = await prom.query_range(promql, start, end)
    series = [{"labels": s.labels, **_stats([p.value for p in s.samples]), "points": _points(s.samples)}
              for s in result.series[:MAX_SERIES]]
    return {"query": result.query, "start": start.isoformat(), "end": end.isoformat(),
            "step_seconds": result.step_seconds, "series": series,
            "truncated": result.truncated or len(result.series) > MAX_SERIES,
            "note": None if series else "no series matched"}


def _signal(signal: Signal) -> dict[str, Any]:
    return {"latest": signal.latest, "max": signal.max, "mean": signal.mean, "points": _points(signal.series)}


async def service_health_impl(ctx: ToolContext, service: str | None, minutes_before: int, minutes_after: int
                              ) -> dict[str, Any]:
    prom: PrometheusClient = ctx.need("prom")
    start, end = ctx.window(minutes_before, minutes_after)
    health = await prom.service_health(service or ctx.service, start, end)
    return {"service": health.service, "start": start.isoformat(), "end": end.isoformat(),
            "step_seconds": health.step_seconds, "request_rate_per_s": _signal(health.request_rate),
            "error_pct_5xx": _signal(health.error_pct), "p99_seconds": _signal(health.p99_seconds)}


async def k8s_events_impl(ctx: ToolContext, minutes_before: int, minutes_after: int, involved: str | None,
                          warnings_only: bool) -> dict[str, Any]:
    k8s: K8sClient = ctx.need("k8s")
    start, end = ctx.window(minutes_before, minutes_after)
    events = [e for e in await k8s.events(since=start, involved=involved, warnings_only=warnings_only)
              if e.time is not None and e.time <= end]
    return {"start": start.isoformat(), "end": end.isoformat(), "count": len(events),
            "events": [{"time": e.time.isoformat() if e.time else None, "type": e.type, "reason": e.reason,
                        "object": e.object, "message": e.message[:500], "count": e.count}
                       for e in events[:MAX_EVENTS]],
            "truncated": len(events) > MAX_EVENTS}


async def rollout_history_impl(ctx: ToolContext, deployment: str | None) -> dict[str, Any]:
    k8s: K8sClient = ctx.need("k8s")
    revisions = await k8s.rollout_history(deployment or ctx.service)
    return {"deployment": deployment or ctx.service,
            "revisions": [{"revision": r.revision, "tags": r.tags, "images": r.images,
                           "created_at": r.created_at.isoformat() if r.created_at else None,
                           "replicas": r.replicas, "ready_replicas": r.ready_replicas,
                           "change_cause": r.change_cause, "current": r.current, "configmaps": r.configmaps}
                          for r in revisions]}


async def code_search_impl(ctx: ToolContext, query: str, mode: str, release: str | None, limit: int) -> Any:
    code: CodeGraph = ctx.need("code")
    repo = ctx.need("repo_name")
    release = release or ctx.release_sha
    if mode == "name":
        return await code.call("find_symbol", {"repo": repo, "query": query, "release": release,
                                               "limit": max(1, min(limit, 30))})
    if mode != "semantic":
        raise ToolError("mode must be 'semantic' or 'name'")
    return await code.call("search_code", {"repo": repo, "query": query, "release": release,
                                           "limit": max(1, min(limit, 20))})


async def get_symbol_impl(ctx: ToolContext, symbol: str | None, path: str | None, start_line: int,
                          end_line: int | None, release: str | None) -> Any:
    code: CodeGraph = ctx.need("code")
    if not symbol and not path:
        raise ToolError("give a symbol, or a path (with start_line/end_line)")
    if path and end_line is None:
        end_line = start_line + 80
    return await code.call("read_source", {"repo": ctx.need("repo_name"), "symbol": symbol, "path": path,
                                           "start": start_line, "end": end_line,
                                           "release": release or ctx.release_sha})


async def graph_neighbors_impl(ctx: ToolContext, symbol: str, direction: str, depth: int, release: str | None
                               ) -> Any:
    code: CodeGraph = ctx.need("code")
    if direction not in ("callers", "callees"):
        raise ToolError("direction must be 'callers' or 'callees'")
    return await code.call(direction, {"repo": ctx.need("repo_name"), "symbol": symbol, "depth": max(1, min(depth, 4)),
                                       "release": release or ctx.release_sha, "limit": 50})


async def _git(ctx: ToolContext, *args: str) -> str:
    checkout: Path = ctx.need("checkout")
    try:
        return await asyncio.to_thread(repo_git.run_git, *args, cwd=checkout, timeout=60, strip=False)
    except repo_git.GitError as e:
        raise ToolError(str(e)) from None


async def _rev(ctx: ToolContext, ref: str) -> str:
    checkout: Path = ctx.need("checkout")
    if not re.fullmatch(r"[\w./@^~-]{1,200}", ref) or ref.startswith("-"):
        raise ToolError(f"invalid ref {ref!r}")
    try:
        return await asyncio.to_thread(repo_git.resolve, checkout, ref)
    except repo_git.GitError as e:
        raise ToolError(str(e)) from None


def _path(path: str) -> str:
    if path.startswith(("/", "-")) or ".." in path.split("/"):
        raise ToolError(f"invalid path {path!r}: use a path relative to the repo root")
    return path


async def changes_between_impl(ctx: ToolContext, from_release: str, to_release: str | None) -> dict[str, Any]:
    to_release = to_release or ctx.release_sha
    if to_release is None:
        raise ToolError("to_release is required: no known release was running when the incident started")
    out: dict[str, Any] = {"from_release": from_release, "to_release": to_release}
    if ctx.checkout is not None:
        base, head = await _rev(ctx, from_release), await _rev(ctx, to_release)
        log = await _git(ctx, "log", "--no-merges", f"--max-count={MAX_COMMITS + 1}",
                         "--format=%x1e%H%x1f%an%x1f%aI%x1f%s", "--name-only", f"{base}..{head}",
                         "--", ctx.subdir or ".")
        commits = []
        for chunk in log.split("\x1e")[1:]:
            header, _, files = chunk.partition("\n")
            sha, author, when, subject = header.split("\x1f", 3)
            commits.append({"sha": sha, "author": author, "time": when, "subject": subject,
                            "files": [f for f in files.split("\n") if f][:30]})
        out["commits"] = commits[:MAX_COMMITS]  # newest first
        out["commits_truncated"] = len(commits) > MAX_COMMITS
    if ctx.code is not None and ctx.repo_name is not None:
        try:
            out["symbols"] = await ctx.code.call("changes", {"repo": ctx.repo_name, "from_release": from_release,
                                                             "to_release": to_release, "limit": 100})
        except ToolError as e:
            out["symbols_error"] = str(e)
    if len(out) == 2:
        raise ToolError("neither the git checkout nor the code graph is available")
    return out


async def get_diff_impl(ctx: ToolContext, base: str, head: str | None, path: str | None) -> dict[str, Any]:
    head = head or ctx.release_sha
    if head is None:
        raise ToolError("head is required: no known release was running when the incident started")
    base_sha, head_sha = await _rev(ctx, base), await _rev(ctx, head)
    scope = _path(path) if path else (ctx.subdir or ".")
    diff = await _git(ctx, "diff", "-U3", "--no-color", base_sha, head_sha, "--", scope)
    stat = await _git(ctx, "diff", "--stat=120", base_sha, head_sha, "--", scope)
    return {"base": base_sha, "head": head_sha, "path": scope, "stat": stat.strip()[-2000:],
            "diff": diff[:MAX_DIFF_CHARS], "truncated": len(diff) > MAX_DIFF_CHARS,
            "note": "diff cut short: pass a narrower path" if len(diff) > MAX_DIFF_CHARS else None}


async def blame_impl(ctx: ToolContext, path: str, start_line: int, end_line: int, release: str | None
                     ) -> dict[str, Any]:
    rev = await _rev(ctx, release or ctx.release_sha or "HEAD")
    if start_line < 1 or end_line < start_line:
        raise ToolError("need 1 <= start_line <= end_line")
    end_line = min(end_line, start_line + MAX_BLAME_LINES - 1)
    out = await _git(ctx, "blame", "--line-porcelain", "-L", f"{start_line},{end_line}", rev, "--", _path(path))
    lines: list[dict[str, Any]] = []
    commits: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for raw in out.split("\n"):
        if re.match(r"^[0-9a-f]{40} ", raw):
            sha, _orig, final = raw.split(" ")[:3]
            current = {"sha": sha, "line": final}
        elif raw.startswith("\t"):
            lines.append({"line": int(current["line"]), "sha": current["sha"][:12], "code": raw[1:][:300]})
        elif " " in raw and current:
            key, _, value = raw.partition(" ")
            if key in ("author", "author-time", "summary"):
                commits.setdefault(current["sha"][:12], {})[key] = value
    for meta in commits.values():
        if "author-time" in meta:
            meta["time"] = datetime.fromtimestamp(int(meta.pop("author-time")), tz=UTC).isoformat()
    return {"release": rev, "path": path, "lines": lines, "commits": commits}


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

    @beta_async_tool
    async def query_metric(promql: str, minutes_before: int = 30, minutes_after: int = 30) -> str:
        """Run a PromQL range query around the incident's start. Each series comes back with min, max,
        mean, last and at most 30 evenly spaced [time, value] points.

        Args:
            promql: e.g. sum by (status) (rate(http_requests_total{service="shop"}[1m])). Metrics:
                http_requests_total (labels service, route, method, status), http_request_duration_seconds_bucket.
            minutes_before: Minutes before the incident's start to query from.
            minutes_after: Minutes after the incident's start to query to.
        """
        args = {"promql": promql, "minutes_before": minutes_before, "minutes_after": minutes_after}
        return await ctx.store.call("query_metric", args,
                                    lambda: query_metric_impl(ctx, promql, minutes_before, minutes_after))

    @beta_async_tool
    async def service_health(service: str | None = None, minutes_before: int = 60, minutes_after: int = 30) -> str:
        """A service's request rate, 5xx error percentage and p99 latency around the incident's start.
        Use it to see when errors began and whether latency or traffic changed with them.

        Args:
            service: The service name; default: the incident's service.
            minutes_before: Minutes before the incident's start.
            minutes_after: Minutes after the incident's start.
        """
        args = {"service": service, "minutes_before": minutes_before, "minutes_after": minutes_after}
        return await ctx.store.call("service_health", args,
                                    lambda: service_health_impl(ctx, service, minutes_before, minutes_after))

    @beta_async_tool
    async def k8s_events(minutes_before: int = 60, minutes_after: int = 30, involved: str | None = None,
                         warnings_only: bool = False) -> str:
        """Kubernetes events in the service's namespace around the incident, newest first: rollouts
        (ScalingReplicaSet), restarts (BackOff), OOM kills, failed probes.

        Args:
            minutes_before: Minutes before the incident's start.
            minutes_after: Minutes after the incident's start.
            involved: Only events about this object name (a pod, ReplicaSet or deployment).
            warnings_only: Only Warning events.
        """
        args = {"minutes_before": minutes_before, "minutes_after": minutes_after, "involved": involved,
                "warnings_only": warnings_only}
        return await ctx.store.call("k8s_events", args, lambda: k8s_events_impl(
            ctx, minutes_before, minutes_after, involved, warnings_only))

    @beta_async_tool
    async def rollout_history(deployment: str | None = None) -> str:
        """Every revision of a Kubernetes deployment, oldest first: image tags, when it was created,
        replicas, which one runs now, and the ConfigMaps its pods use.

        Args:
            deployment: The deployment name; default: the incident's service.
        """
        return await ctx.store.call("rollout_history", {"deployment": deployment},
                                    lambda: rollout_history_impl(ctx, deployment))

    @beta_async_tool
    async def code_search(query: str, mode: Literal["semantic", "name"] = "semantic", release: str | None = None,
                          limit: int = 10) -> str:
        """Find code in the service's repo. mode=semantic: functions closest in meaning to `query`
        (e.g. "charge the customer's card"); mode=name: symbols whose name matches `query`.

        Args:
            query: What to look for.
            mode: semantic or name.
            release: A tag or sha; default: the release running when the incident started.
            limit: The most results (at most 20 semantic, 30 by name).
        """
        args = {"query": query, "mode": mode, "release": release, "limit": limit}
        return await ctx.store.call("code_search", args, lambda: code_search_impl(ctx, query, mode, release, limit))

    @beta_async_tool
    async def get_symbol(symbol: str | None = None, path: str | None = None, start_line: int = 1,
                         end_line: int | None = None, release: str | None = None) -> str:
        """Source code exactly as it was in a release: a function or class by name, or lines of a file.

        Args:
            symbol: A function or class name, e.g. charge_card or app.charge_card.
            path: Instead of symbol: a file path relative to the repo root.
            start_line: First line, with path.
            end_line: Last line, with path (default: start_line + 80).
            release: A tag or sha; default: the release running when the incident started.
        """
        args = {"symbol": symbol, "path": path, "start_line": start_line, "end_line": end_line, "release": release}
        return await ctx.store.call("get_symbol", args, lambda: get_symbol_impl(
            ctx, symbol, path, start_line, end_line, release))

    @beta_async_tool
    async def graph_neighbors(symbol: str, direction: Literal["callers", "callees"] = "callers", depth: int = 2,
                              release: str | None = None) -> str:
        """Follow the call graph from a function: who calls it (callers) or what it calls (callees),
        up to `depth` hops, across services through HTTP routes and topics.

        Args:
            symbol: A function name.
            direction: callers or callees.
            depth: Hops, 1-4.
            release: A tag or sha; default: the release running when the incident started.
        """
        args = {"symbol": symbol, "direction": direction, "depth": depth, "release": release}
        return await ctx.store.call("graph_neighbors", args,
                                    lambda: graph_neighbors_impl(ctx, symbol, direction, depth, release))

    @beta_async_tool
    async def changes_between(from_release: str, to_release: str | None = None) -> str:
        """What changed between two releases: the commits (newest first, with files) and the functions
        and classes added, removed or modified.

        Args:
            from_release: The older release (tag or sha), e.g. the one running before the last rollout.
            to_release: The newer one; default: the release running when the incident started.
        """
        args = {"from_release": from_release, "to_release": to_release}
        return await ctx.store.call("changes_between", args,
                                    lambda: changes_between_impl(ctx, from_release, to_release))

    @beta_async_tool
    async def get_diff(base: str, head: str | None = None, path: str | None = None) -> str:
        """The unified diff between two commits or releases, for the service's folder or one file.

        Args:
            base: The older tag or sha (a commit's parent: "<sha>^").
            head: The newer tag or sha; default: the release running when the incident started.
            path: Limit to this file or folder (relative to the repo root).
        """
        args = {"base": base, "head": head, "path": path}
        return await ctx.store.call("get_diff", args, lambda: get_diff_impl(ctx, base, head, path))

    @beta_async_tool
    async def blame(path: str, start_line: int, end_line: int, release: str | None = None) -> str:
        """Which commit last changed each line of a file (at most 80 lines), with author, time and
        commit subject.

        Args:
            path: File path relative to the repo root.
            start_line: First line.
            end_line: Last line.
            release: A tag or sha; default: the release running when the incident started.
        """
        args = {"path": path, "start_line": start_line, "end_line": end_line, "release": release}
        return await ctx.store.call("blame", args, lambda: blame_impl(ctx, path, start_line, end_line, release))

    return [search_logs, find_log_source, query_metric, service_health, k8s_events, rollout_history, code_search,
            get_symbol, graph_neighbors, changes_between, get_diff, blame]
