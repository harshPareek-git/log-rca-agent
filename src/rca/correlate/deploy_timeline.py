"""What changed in a service, and when: rollouts and config changes merged into one ordered timeline.

    timeline = await service_timeline(service="shop", start=t0, end=t1, session=session, driver=driver,
                                      k8s=k8s, loki=loki)
    for event in timeline.events:
        print(event.time, event.kind, event.summary)
    # 16:41:02  rollout  rollout rev 2: v1 -> v2 (2f630da -> f590dc1)
    # 16:43:05  errors   first error: ... ERROR [checkout] order_id=7 Checkout failed

Sources, each optional (a missing one becomes a warning, not an error):
- Kubernetes rollouts: the deployment's ReplicaSet revisions; each image tag is resolved to the
  commit it was built from (graph.runtime.resolve_image_tag). A revision that reuses an old
  ReplicaSet (a rollback) keeps that ReplicaSet's creation time, so it is dated by its
  latest "Scaled up replica set ... from 0" event instead, while Kubernetes still has it (about
  an hour).
- ConfigMaps the deployment's pods use: Kubernetes keeps no history, so the worker saves a
  snapshot of each version (config_snapshots) and consecutive snapshots give the changed lines.
- Deployments recorded through the API (POST /deployments).
- Loki: the first ERROR line in the window (in its last 6 hours at most: Loki's cap), so
  "deployed 2 minutes before errors" is visible.
"""

import difflib
import re
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import structlog
from neo4j import AsyncDriver
from neo4j.exceptions import DriverError, Neo4jError
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from rca.config import Settings
from rca.connectors.http import ConnectorError
from rca.connectors.k8s import ConfigMapState, Event, K8sClient, Revision
from rca.connectors.loki import LokiClient
from rca.db import runtime as db
from rca.db.models import ConfigSnapshot, Deployment
from rca.graph import runtime

logger = structlog.get_logger(__name__)
SCALED_UP = re.compile(r"Scaled up replica set (?P<rs>[a-z0-9][-a-z0-9.]*?)(?: from (?P<from>\d+))? to \d+")
MAX_DIFF_LINES = 20
ERROR_LINE_CHARS = 300

Kind = Literal["rollout", "config", "deployment", "errors"]
KIND_ORDER: dict[str, int] = {"deployment": 0, "rollout": 1, "config": 2, "errors": 3}  # same-time ties


class TimelineEvent(BaseModel):
    time: datetime
    kind: Kind
    source: Literal["k8s", "api", "loki"]
    summary: str
    revision: int | None = None  # rollouts: the ReplicaSet revision
    from_ref: str | None = None  # rollouts: image tag(s) before -> after; deployments: the ref
    to_ref: str | None = None
    from_sha: str | None = None
    to_sha: str | None = None
    configmap: str | None = None
    changes: list[str] = []  # config: changed lines, "config.toml: +timeout_s = 5.0"
    approximate: bool = False  # the time is a best guess (see the module docstring)


class Timeline(BaseModel):
    service: str
    start: datetime
    end: datetime
    running_at_start: TimelineEvent | None  # the last rollout or deployment before `start`
    events: list[TimelineEvent]  # in [start, end], oldest first
    warnings: list[str]


@dataclass(frozen=True)
class ConfigVersion:
    name: str
    resource_version: str
    digest: str
    data: dict[str, str]
    time: datetime | None  # when Kubernetes last wrote it, else when it was first seen
    approximate: bool = False


def _short(sha: str | None) -> str | None:
    return sha[:7] if sha else None


def _tags(revision: Revision) -> str:
    return ",".join(revision.tags) or "?"


def rollout_times(revisions: Sequence[Revision], events: Iterable[Event]) -> dict[int, tuple[datetime | None, bool]]:
    """revision -> (when it rolled out, approximate?). A ReplicaSet keeps its creation time when a
    rollback reuses it (and the revision numbers before it disappear), so a revision is dated by
    its ReplicaSet's latest scale-up from 0, while Kubernetes keeps that event (about an hour);
    otherwise by the ReplicaSet's creation time, flagged approximate when a lower revision is
    newer (then it was certainly reused)."""
    activations: dict[str, list[datetime]] = {}
    for event in events:
        match = SCALED_UP.search(event.message)
        if event.time is not None and match and match["from"] in (None, "0"):
            activations.setdefault(match["rs"], []).append(event.time)
    times: dict[int, tuple[datetime | None, bool]] = {}
    newest_below: datetime | None = None
    for rev in sorted(revisions, key=lambda r: r.revision):
        seen = [t for t in activations.get(rev.replicaset, []) if rev.created_at is None or t >= rev.created_at]
        when: datetime | None
        if seen:
            when, approximate = max(seen), False
        else:
            when = rev.created_at
            approximate = when is not None and newest_below is not None and when < newest_below
        times[rev.revision] = (when, approximate)
        if when is not None and (newest_below is None or when > newest_below):
            newest_below = when
    return times


def rollout_events(revisions: Sequence[Revision], k8s_events: Iterable[Event],
                   shas: dict[str, str | None]) -> list[TimelineEvent]:
    """One event per revision: which image tags (and commits) it replaced with which."""
    times = rollout_times(revisions, k8s_events)
    out = []
    before: Revision | None = None
    for rev in sorted(revisions, key=lambda r: r.revision):
        when, approximate = times[rev.revision]
        to_sha = shas.get(rev.tags[0]) if len(rev.tags) == 1 else None
        from_sha = shas.get(before.tags[0]) if before is not None and len(before.tags) == 1 else None
        if before is None:
            summary = f"rollout rev {rev.revision}: {_tags(rev)}"
        elif before.tags == rev.tags:
            summary = f"rollout rev {rev.revision}: {_tags(rev)} again (pod template changed, same image)"
        else:
            summary = f"rollout rev {rev.revision}: {_tags(before)} -> {_tags(rev)}"
        if from_sha or to_sha:
            summary += f" ({_short(from_sha) or '?'} -> {_short(to_sha) or '?'})" if before else f" ({_short(to_sha)})"
        if before is not None and before.configmaps != rev.configmaps:
            summary += f"; configmaps {before.configmaps} -> {rev.configmaps}"
        if rev.change_cause:
            summary += f" [{rev.change_cause}]"
        if when is not None:
            out.append(TimelineEvent(time=when, kind="rollout", source="k8s", summary=summary, revision=rev.revision,
                                     from_ref=_tags(before) if before else None, to_ref=_tags(rev),
                                     from_sha=from_sha, to_sha=to_sha, approximate=approximate))
        before = rev
    return out


def config_diff(old: dict[str, str], new: dict[str, str], max_lines: int = MAX_DIFF_LINES) -> list[str]:
    """The lines that changed, per key: "config.toml: -timeout_s = 2.0", "config.toml: +timeout_s = 5.0"."""
    out = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old:
            out.append(f"{key}: added")
        elif key not in new:
            out.append(f"{key}: removed")
        elif old[key] != new[key]:
            for line in difflib.unified_diff(old[key].splitlines(), new[key].splitlines(), lineterm="", n=0):
                if not line.startswith(("---", "+++", "@@")):
                    out.append(f"{key}: {line}")
    if len(out) > max_lines:
        out = out[:max_lines] + [f"... {len(out) - max_lines} more changed lines"]
    return out


def config_events(versions: Iterable[ConfigVersion]) -> list[TimelineEvent]:
    """A ConfigMap's first known version, then one event per change of its contents."""
    by_name: dict[str, list[ConfigVersion]] = {}
    for v in versions:
        if v.time is not None:
            by_name.setdefault(v.name, []).append(v)
    out = []
    for name, history in by_name.items():
        history.sort(key=lambda v: (v.time, int(v.resource_version) if v.resource_version.isdigit() else 0))
        previous: ConfigVersion | None = None
        for v in history:
            assert v.time is not None
            if previous is None:
                out.append(TimelineEvent(time=v.time, kind="config", source="k8s", configmap=name,
                                         summary=f"configmap {name}: first recorded version",
                                         approximate=v.approximate))
            elif v.digest != previous.digest:
                changes = config_diff(previous.data, v.data)
                shown = "; ".join(c for c in changes[:3])
                out.append(TimelineEvent(time=v.time, kind="config", source="k8s", configmap=name, changes=changes,
                                         summary=f"configmap {name} changed: {shown}", approximate=v.approximate))
            previous = v
    return out


def deployment_events(deployments: Iterable[Deployment]) -> list[TimelineEvent]:
    return [TimelineEvent(time=d.deployed_at, kind="deployment", source="api", to_ref=d.ref, to_sha=d.sha,
                          summary=f"deployment recorded ({d.env}): {d.ref}" + (f" ({d.sha[:7]})" if d.sha else ""))
            for d in deployments]


def merge(events: Iterable[TimelineEvent], start: datetime, end: datetime
          ) -> tuple[TimelineEvent | None, list[TimelineEvent]]:
    """(the last rollout/deployment before start, the events in [start, end] oldest first)."""
    ordered = sorted(events, key=lambda e: (e.time, KIND_ORDER[e.kind]))
    before = [e for e in ordered if e.time < start and e.kind in ("rollout", "deployment")]
    return (before[-1] if before else None), [e for e in ordered if start <= e.time <= end]


async def record_configmaps(session: AsyncSession, namespace: str, states: Iterable[ConfigMapState]) -> int:
    """Save each ConfigMap version not seen before; returns how many were new. Commits."""
    rows = [{"namespace": namespace, "name": s.name, "resource_version": s.resource_version, "digest": s.digest,
             "data": s.data, "changed_at": s.updated_at} for s in states]
    if not rows:
        return 0
    result = await session.execute(insert(ConfigSnapshot).values(rows).on_conflict_do_nothing()
                                   .returning(ConfigSnapshot.id))
    new = len(result.all())
    await session.commit()
    return new


async def config_versions(session: AsyncSession, namespace: str, names: Iterable[str]) -> list[ConfigVersion]:
    rows = await session.scalars(select(ConfigSnapshot).where(ConfigSnapshot.namespace == namespace,
                                                             ConfigSnapshot.name.in_(list(names))))
    return [ConfigVersion(name=r.name, resource_version=r.resource_version, digest=r.digest, data=dict(r.data),
                          time=r.changed_at or r.observed_at, approximate=r.changed_at is None) for r in rows]


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


async def first_error(loki: LokiClient, service: str, start: datetime, end: datetime, label: str = "first error"
                      ) -> TimelineEvent | None:
    start = max(start, end - loki.max_window)  # Loki rejects longer windows: look at the latest part
    result = await loki.query_range(f'{{service="{_label(service)}", level="ERROR"}}', start, end, limit=1,
                                    direction="forward")
    if not result.lines:
        return None
    line = result.lines[0]
    return TimelineEvent(time=line.timestamp, kind="errors", source="loki",
                         summary=f"{label}: {line.line.splitlines()[0][:ERROR_LINE_CHARS]}")


async def _resolve_tags(driver: AsyncDriver, tags: Iterable[str], *, repo_id: str, service: str,
                        default_branch: str, synced_sha: str | None) -> dict[str, str | None]:
    return {tag: await runtime.resolve_image_tag(driver, repo_id, tag, service=service, default_branch=default_branch,
                                                 synced_sha=synced_sha) for tag in tags}


async def snapshot_service_configs(session: AsyncSession, k8s: K8sClient, service: str,
                                   deployment: str | None = None) -> int:
    """Save the current version of every ConfigMap the service's deployment uses (any revision)."""
    revisions = await k8s.rollout_history(deployment or service)
    names = sorted({n for r in revisions for n in r.configmaps})
    return await record_configmaps(session, k8s.namespace, await k8s.configmaps(names)) if names else 0


async def service_timeline(*, service: str, start: datetime, end: datetime, session: AsyncSession,
                           driver: AsyncDriver, k8s: K8sClient | None, loki: LokiClient | None,
                           deployment: str | None = None) -> Timeline:
    """The service's rollouts, config changes, recorded deployments and first error in [start, end].
    `deployment` is its Kubernetes deployment's name (default: the service's name).
    Raises db.UnknownService."""
    svc, repo = await db.get_service(session, service)
    events: list[TimelineEvent] = []
    warnings: list[str] = []
    events += deployment_events(d for d, _ in await db.list_deployments(session, service=service, limit=500))

    if k8s is None:
        warnings.append("kubernetes is not configured: no rollouts or config changes")
    else:
        try:
            revisions = await k8s.rollout_history(deployment or service)
            k8s_events = await k8s.events(involved=deployment or service)
            try:
                shas = await _resolve_tags(driver, {t for r in revisions for t in r.tags}, repo_id=str(repo.id),
                                           service=service, default_branch=repo.default_branch,
                                           synced_sha=repo.synced_sha)
            except (Neo4jError, DriverError, OSError) as e:
                warnings.append(f"code graph unavailable, image tags not resolved to commits: {e.__class__.__name__}")
                shas = {}
            events += rollout_events(revisions, k8s_events, shas)
            names = sorted({n for r in revisions for n in r.configmaps})
            if names:
                await record_configmaps(session, k8s.namespace, await k8s.configmaps(names))
                events += config_events(await config_versions(session, k8s.namespace, names))
        except ConnectorError as e:
            warnings.append(f"kubernetes: {e}")

    if loki is not None:
        try:
            error = await first_error(loki, service, start, end)
            if error is not None:
                events.append(error)
                # errors from before the last rollout in the window may be another problem: also
                # say when they (re)started after it
                last = max((e for e in events if e.kind in ("rollout", "deployment") and start <= e.time <= end
                            and e.time > error.time), key=lambda e: e.time, default=None)
                if last is not None:
                    after = await first_error(loki, service, last.time, end,
                                              label=f"first error after {last.summary.split(':')[0]}")
                    if after is not None:
                        events.append(after)
        except ConnectorError as e:
            warnings.append(f"loki: {e}")

    running, in_window = merge(events, start, end)
    logger.info("deploy_timeline", service=svc.name, events=len(in_window), warnings=len(warnings))
    return Timeline(service=svc.name, start=start, end=end, running_at_start=running, events=in_window,
                    warnings=warnings)


def describe(timeline: Timeline) -> list[dict[str, Any]]:
    """Compact rows for a prompt or a log: time, kind, summary (and the minutes since the last rollout)."""
    rows = []
    last_rollout: datetime | None = timeline.running_at_start.time if timeline.running_at_start else None
    for e in timeline.events:
        row: dict[str, Any] = {"time": e.time.isoformat(), "kind": e.kind, "summary": e.summary}
        if e.kind == "errors" and last_rollout is not None:
            row["minutes_after_last_rollout"] = round((e.time - last_rollout).total_seconds() / 60, 1)
        if e.kind in ("rollout", "deployment"):
            last_rollout = e.time
        rows.append(row)
    return rows


@asynccontextmanager
async def open_sources(settings: Settings) -> AsyncIterator[tuple[K8sClient | None, LokiClient]]:
    """(Kubernetes client, or None when it isn't configured; Loki client), closed on exit."""
    try:
        k8s: K8sClient | None = K8sClient.from_settings(settings)
    except (ConnectorError, OSError) as e:
        logger.info("k8s_unavailable", reason=str(e))
        k8s = None
    loki = LokiClient.from_settings(settings)
    try:
        yield k8s, loki
    finally:
        await loki.aclose()
        if k8s is not None:
            await k8s.aclose()


async def snapshot_configs_job(ctx: dict[str, Any]) -> dict[str, int]:
    """Worker cron: save new versions of the ConfigMaps every service's deployment uses."""
    settings: Settings = ctx["settings"]
    saved: dict[str, int] = {}
    async with open_sources(settings) as (k8s, _loki):
        if k8s is None:
            return saved
        async with ctx["session_factory"]() as session:
            for service, _repo in await db.list_services(session):
                try:
                    saved[service.name] = await snapshot_service_configs(session, k8s, service.name)
                except ConnectorError as e:  # e.g. the service has no deployment in this namespace
                    logger.info("config_snapshot_skipped", service=service.name, reason=str(e))
    if any(saved.values()):
        logger.info("config_snapshots", saved=saved)
    return saved
