"""Suspect ranking without an LLM: the functions erroring now ∩ the functions recent deploys changed.

    pack = await build_context_pack(incident, session=session, driver=driver, k8s=k8s, loki=loki)
    pack.suspects[0].symbol    # samples/shop/app.py::charge_card
    pack.suspects[0].commits   # [{sha: f590dc1..., message: "shop: use clearer name for ..."}]

1. Error functions, from the service's ERROR lines in Loki around the incident's start:
   the function that logs each line (log templates, correlate.log_matcher) and every function in
   its traceback (correlate.stacktrace), the innermost one in the repo's own code (the culprit)
   weighted most.
2. Changed functions: what the commits of each release rolled out in the lookback window
   modified (Kubernetes rollouts and recorded deployments, via correlate.deploy_timeline).
3. A changed function scores for the error evidence on itself, and half of that on its 1-hop
   call neighbours (callers and callees in that release): a changed callee of the function that
   logs "Checkout failed" is a suspect even without a traceback. A release rolled out before
   the one running at the incident's start counts half again.

The result, with the timeline and an error summary, is the incident's context pack: the first
thing an investigator (human or agent) reads.
"""

import math
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import structlog
from neo4j import AsyncDriver
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from rca.code.parsers.records import RelKind
from rca.config import Settings
from rca.connectors.http import ConnectorError
from rca.connectors.k8s import K8sClient
from rca.connectors.loki import LogLine, LokiClient
from rca.correlate.deploy_timeline import (
    KIND_ORDER,
    Timeline,
    TimelineEvent,
    describe,
    open_sources,
    service_timeline,
)
from rca.correlate.log_matcher import LogMatcher, load_matcher
from rca.correlate.stacktrace import Resolver, culprit, load_resolver, parse_tracebacks
from rca.db import runtime as db
from rca.db.models import Incident
from rca.graph import runtime, store

logger = structlog.get_logger(__name__)

Evidence = Literal["culprit", "frame", "logs"]
WEIGHTS: dict[str, float] = {"culprit": 5.0, "logs": 3.0, "frame": 1.0}
NEIGHBOR_FACTOR = 0.5
OLDER_RELEASE_FACTOR = 0.5
ERROR_WINDOW_BEFORE = timedelta(minutes=10)
ERROR_WINDOW_AFTER = timedelta(minutes=30)
DEPLOY_LOOKBACK = timedelta(hours=24)
MAX_ERROR_LINES = 500
MAX_SUSPECTS = 10
SAMPLE_CHARS = 2000


class Suspect(BaseModel):
    rank: int
    symbol: str  # qualname, "samples/shop/app.py::charge_card"
    path: str | None
    start_line: int | None
    end_line: int | None
    score: float
    reasons: list[str]  # why it ranks: "culprit of 12 tracebacks (KeyError)", "calls place_order, which logs ..."
    release: str  # the release whose commits changed it
    commits: list[dict[str, Any]]  # {sha, message, author, time, lines}


class ErrorTemplate(BaseModel):
    symbol: str
    template: str
    path: str
    line: int
    count: int


class TracebackSummary(BaseModel):
    exception: str
    message: str
    culprit: str | None  # qualname
    culprit_line: int | None
    count: int
    sample: str


class ErrorSummary(BaseModel):
    lines: int  # ERROR lines read
    truncated: bool
    first: datetime | None
    last: datetime | None
    templates: list[ErrorTemplate]  # most frequent first
    tracebacks: list[TracebackSummary]
    unmatched: int  # lines no log statement explains


class ContextPack(BaseModel):
    incident: dict[str, Any]
    built_at: datetime
    window: dict[str, datetime]  # where errors were read
    release: dict[str, Any] | None  # running at the incident's start: {sha, ref, time}
    timeline: list[dict[str, Any]]  # deploy_timeline.describe() rows
    errors: ErrorSummary
    suspects: list[Suspect]
    changed_without_errors: list[str]  # changed in recent deploys, no error evidence near them
    warnings: list[str]


@dataclass
class Evidences:
    """symbol -> evidence kind -> count, plus a reason line per (symbol, kind)."""
    counts: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    detail: dict[tuple[str, str], str] = field(default_factory=dict)

    def add(self, symbol: str, kind: Evidence, detail: str) -> None:
        self.counts[symbol][kind] += 1
        self.detail.setdefault((symbol, kind), detail)

    def score(self, symbol: str) -> float:
        return sum(WEIGHTS[k] * (1 + math.log10(n)) for k, n in self.counts.get(symbol, Counter()).items())

    def reasons(self, symbol: str, prefix: str = "") -> list[str]:
        out = []
        for kind, n in sorted(self.counts.get(symbol, Counter()).items(), key=lambda kv: -WEIGHTS[kv[0]]):
            what = {"culprit": "raised in", "frame": "on the stack of", "logs": "logs"}[kind]
            out.append(f"{prefix}{what} {n} error line(s): {self.detail[(symbol, kind)]}")
        return out


def collect_errors(lines: Iterable[LogLine], matcher: LogMatcher | None, resolver: Resolver | None
                   ) -> tuple[Evidences, ErrorSummary]:
    evidences = Evidences()
    templates: Counter[tuple[str, str, str, int]] = Counter()
    tracebacks: dict[tuple[str, str | None, int | None], list[Any]] = {}
    unmatched, seen, first, last = 0, 0, None, None
    for entry in lines:
        seen += 1
        first = entry.timestamp if first is None or entry.timestamp < first else first
        last = entry.timestamp if last is None or entry.timestamp > last else last
        match = matcher.match(entry.line) if matcher else None
        if match is not None:
            templates[(match.symbol, match.template.template, match.path, match.line)] += 1
            evidences.add(match.symbol, "logs", f'"{match.template.template}"')
        found = parse_tracebacks(entry.line)
        if match is None and not found:
            unmatched += 1
        for tb in found:
            frames = resolver.resolve(tb) if resolver else []
            top = culprit(frames)
            key = (tb.exception, top.symbol if top else None, top.line if top else None)
            tracebacks.setdefault(key, [tb, 0, entry.line])[1] += 1
            for frame in frames:
                if frame.external or frame.symbol is None:
                    continue
                kind: Evidence = "culprit" if frame is top else "frame"
                evidences.add(frame.symbol, kind, f"{tb.exception}: {tb.message} (line {frame.line})"[:200])
    summary = ErrorSummary(
        lines=seen, truncated=False, first=first, last=last, unmatched=unmatched,
        templates=[ErrorTemplate(symbol=s, template=t, path=p, line=ln, count=n)
                   for (s, t, p, ln), n in templates.most_common(20)],
        tracebacks=[TracebackSummary(exception=tb.exception, message=tb.message[:300], culprit=key[1],
                                     culprit_line=key[2], count=n, sample=sample[:SAMPLE_CHARS])
                    for key, (tb, n, sample) in sorted(tracebacks.items(), key=lambda kv: -kv[1][1])[:10]])
    return evidences, summary


def call_neighbors(graph_rows: Iterable[dict[str, Any]]) -> dict[str, set[str]]:
    """qualname -> functions it calls or is called by, from store.release_graph() rows."""
    neighbors: dict[str, set[str]] = defaultdict(set)
    for row in graph_rows:
        for kind, target in row.get("edges", []):
            if kind == RelKind.CALLS.value:
                neighbors[row["qualname"]].add(target)
                neighbors[target].add(row["qualname"])
    return neighbors


def _name(qualname: str) -> str:
    return qualname.rsplit("::", 1)[-1]


def rank(evidences: Evidences, changes: list[tuple[str, list[dict[str, Any]], float]],
         neighbors: dict[str, set[str]], spans: dict[str, dict[str, Any]]) -> tuple[list[Suspect], list[str]]:
    """changes: (release sha, its commits [{sha, message, modified: [{symbol, lines}]}], weight).
    Returns (suspects best first, changed functions with no evidence near them)."""
    best: dict[str, tuple[float, list[str], str, list[dict[str, Any]]]] = {}
    quiet: set[str] = set()
    for release, commits, weight in changes:
        by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in commits:
            for m in c.get("modified", []):
                by_symbol[m["symbol"]].append({"sha": c["sha"], "message": c.get("message"),
                                               "author": c.get("author"), "time": c.get("time"),
                                               "lines": m.get("lines")})
        for symbol, its_commits in by_symbol.items():
            direct = evidences.score(symbol)
            reasons = evidences.reasons(symbol)
            near = 0.0
            for other in sorted(neighbors.get(symbol, ())):
                s = evidences.score(other)
                if s:
                    near += NEIGHBOR_FACTOR * s
                    reasons += evidences.reasons(other, prefix=f"neighbour {_name(other)} ")
            score = round(weight * (direct + near), 3)
            if score <= 0:
                quiet.add(symbol)
                continue
            if weight < 1:
                reasons.append("changed in an earlier release in the lookback window")
            if symbol not in best or score > best[symbol][0]:
                best[symbol] = (score, reasons, release, its_commits)
    ordered = sorted(best.items(), key=lambda kv: (-kv[1][0], kv[0]))[:MAX_SUSPECTS]
    suspects = [Suspect(rank=i, symbol=symbol, path=spans.get(symbol, {}).get("path"),
                        start_line=spans.get(symbol, {}).get("start_line"),
                        end_line=spans.get(symbol, {}).get("end_line"),
                        score=score, reasons=reasons, release=release, commits=commits)
                for i, (symbol, (score, reasons, release, commits)) in enumerate(ordered, start=1)]
    return suspects, sorted(quiet - best.keys())


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _releases(timeline: Timeline, started_at: datetime) -> list[tuple[str, datetime, str | None]]:
    """(sha, time, from_sha) of every rollout/deployment up to the incident's start, newest first."""
    events: list[TimelineEvent] = list(timeline.events)
    if timeline.running_at_start is not None:
        events.append(timeline.running_at_start)
    found = [(e.to_sha, e.time, e.from_sha) for e in events
             if e.kind in ("rollout", "deployment") and e.to_sha and e.time <= started_at]
    found.sort(key=lambda r: r[1], reverse=True)
    seen: set[str] = set()
    out = []
    for sha, time, from_sha in found:
        if sha not in seen:
            seen.add(sha)
            out.append((sha, time, from_sha))
    return out


async def build_context_pack(incident: Incident, *, session: AsyncSession, driver: AsyncDriver,
                             k8s: K8sClient | None, loki: LokiClient | None, now: datetime | None = None
                             ) -> ContextPack:
    now = now or datetime.now(UTC)
    started = incident.started_at
    start, end = started - ERROR_WINDOW_BEFORE, min(started + ERROR_WINDOW_AFTER, max(now, started))
    warnings: list[str] = []
    _svc, repo = await db.get_service(session, incident.service)
    repo_id = str(repo.id)

    timeline = await service_timeline(service=incident.service, start=started - DEPLOY_LOOKBACK, end=end,
                                      session=session, driver=driver, k8s=k8s, loki=None)  # errors: below
    warnings += [w for w in timeline.warnings if not w.startswith("loki")]
    releases = _releases(timeline, started)
    if not releases:
        deployed = await runtime.deployed_release(driver, incident.service, started)
        if deployed is not None:
            releases = [(deployed["sha"], deployed["deployed_at"], None)]
    if not releases:
        warnings.append("no known release was running when the incident started: no changed functions")
    running = releases[0][0] if releases else None

    lines: list[LogLine] = []
    truncated = False
    if loki is None:
        warnings.append("loki is not configured: no error evidence")
    else:
        try:
            result = await loki.query_range(f'{{service="{_label(incident.service)}", level="ERROR"}}', start, end,
                                            limit=MAX_ERROR_LINES, direction="forward")
            lines, truncated = result.lines, result.truncated
        except ConnectorError as e:
            warnings.append(f"loki: {e}")
    matcher = await load_matcher(driver, repo_id, running) if running else None
    resolver = await load_resolver(driver, repo_id, running) if running else None
    evidences, errors = collect_errors(lines, matcher, resolver)
    errors.truncated = truncated
    if errors.first is not None:
        first_line = lines[0].line.splitlines()[0][:300] if lines else ""
        timeline.events.append(TimelineEvent(time=errors.first, kind="errors", source="loki",
                                             summary=f"first error: {first_line}"))
        timeline.events.sort(key=lambda e: (e.time, KIND_ORDER[e.kind]))

    changes = []
    for i, (sha, _time, _from) in enumerate(releases):
        weight = 1.0 if i == 0 else OLDER_RELEASE_FACTOR
        changes.append((sha, await store.release_commits(driver, repo_id, sha), weight))
    graph = await store.release_graph(driver, repo_id, running) if running else []
    spans = {r["qualname"]: r for r in graph}
    suspects, quiet = rank(evidences, changes, call_neighbors(graph), spans)

    release = None
    if releases:
        sha, time, _ = releases[0]
        refs = await store.release_refs(driver, repo_id, sha)
        release = {"sha": sha, "refs": refs, "time": time.isoformat()}
    pack = ContextPack(
        incident={"id": str(incident.id), "title": incident.title, "service": incident.service,
                  "started_at": started.isoformat()},
        built_at=now, window={"start": start, "end": end}, release=release, timeline=describe(timeline),
        errors=errors, suspects=suspects, changed_without_errors=quiet, warnings=warnings)
    logger.info("context_pack_built", incident_id=str(incident.id), suspects=[s.symbol for s in suspects[:3]],
                error_lines=errors.lines, releases=len(releases))
    return pack


async def save_context_pack(session: AsyncSession, driver: AsyncDriver, settings: Settings, incident: Incident
                            ) -> ContextPack:
    """Build the incident's context pack from the configured sources and store it on the incident."""
    async with open_sources(settings) as (k8s, loki):
        pack = await build_context_pack(incident, session=session, driver=driver, k8s=k8s, loki=loki)
    incident.context_pack = pack.model_dump(mode="json")
    await session.commit()
    return pack
