"""The runtime layer of the graph: services, deployments and incidents, mirrored from Postgres.

    (:Service {name})-[:BUILT_FROM]->(:Repo)
    (:Deployment {id, env, ref, sha, time})-[:DEPLOYMENT_OF]->(:Service)
    (:Deployment)-[:RUNS]->(:Release)
    (:Incident {id, title, service, status, started_at})-[:AFFECTS]->(:Service)
    (:Incident)-[:SUSPECT]->(:Symbol)

Postgres is the source of truth. Each API write upserts what it wrote (upsert); after a repo
sync, its pending deployments are resolved to the new releases (refresh_repo); every few minutes
the worker makes the graph match Postgres exactly, deletes included (mirror).

With the code layer this connects an incident to the code that
changed in the release it ran: see incident_changes().
"""

import uuid
from datetime import datetime
from typing import Any, LiteralString

import structlog
from neo4j import AsyncDriver, AsyncManagedTransaction
from neo4j.exceptions import DriverError, Neo4jError
from sqlalchemy.ext.asyncio import AsyncSession

from rca.db import runtime as db
from rca.db.models import Deployment, Incident, Repo, Service
from rca.graph import store
from rca.graph.driver import DATABASE

logger = structlog.get_logger(__name__)
MAX_INCIDENTS = 10_000  # mirrored, newest first
SCHEMA: list[LiteralString] = [
    "CREATE CONSTRAINT service_name IF NOT EXISTS FOR (s:Service) REQUIRE s.name IS UNIQUE",
    "CREATE CONSTRAINT deployment_id IF NOT EXISTS FOR (d:Deployment) REQUIRE d.id IS UNIQUE",
    "CREATE CONSTRAINT incident_id IF NOT EXISTS FOR (i:Incident) REQUIRE i.id IS UNIQUE",
]


async def ensure_schema(driver: AsyncDriver) -> None:
    for statement in SCHEMA:
        await driver.execute_query(statement, database_=DATABASE)


RESOLVE: LiteralString = """
MATCH (r:Release {repo_id: $repo_id})
WHERE r.sha = $ref OR $ref IN r.refs OR (size($ref) >= 7 AND r.sha STARTS WITH $ref)
RETURN r.sha AS sha, r.sha = $ref AS exact, $ref IN r.refs AS named
"""


async def resolve_release(driver: AsyncDriver, repo_id: str, ref: str, *, default_branch: str,
                          synced_sha: str | None) -> str | None:
    """A deployed ref -> the release (sha) in the graph, or None. A branch is ambiguous over time
    (every release it once named keeps it in refs), so the repo's default branch means the commit
    it was last synced to; tags and shas are exact."""
    if ref == default_branch:
        return synced_sha if synced_sha and await store.has_release(driver, repo_id, synced_sha) else None
    records, _, _ = await driver.execute_query(RESOLVE, repo_id=repo_id, ref=ref, database_=DATABASE)
    for key in ("exact", "named"):
        hits: set[str] = {r["sha"] for r in records if r[key]}
        if len(hits) == 1:
            return hits.pop()
    prefixed: set[str] = {r["sha"] for r in records}
    return prefixed.pop() if len(prefixed) == 1 else None


RELEASE_REFS: LiteralString = """
MATCH (r:Release {repo_id: $repo_id})
UNWIND r.refs AS ref
WITH r, ref WHERE ref ENDS WITH '-' + $tag OR ref ENDS WITH '/' + $tag
RETURN DISTINCT r.sha AS sha
"""


async def resolve_image_tag(driver: AsyncDriver, repo_id: str, tag: str, *, service: str, default_branch: str,
                            synced_sha: str | None) -> str | None:
    """An image tag -> the release it was built from, or None. Tried in order: the tag as a ref
    ("v2", a sha), "<service>-<tag>" and "<service>/<tag>" (the shop's images are "v2", its git
    tags "shop-v2"), then the one release with a ref ending in "-<tag>" or "/<tag>"."""
    if tag in ("", "latest") or tag.startswith("sha256:"):
        return None  # a moving tag or a registry digest names no commit
    for ref in (tag, f"{service}-{tag}", f"{service}/{tag}"):
        sha = await resolve_release(driver, repo_id, ref, default_branch=default_branch, synced_sha=synced_sha)
        if sha is not None:
            return sha
    records, _, _ = await driver.execute_query(RELEASE_REFS, repo_id=repo_id, tag=tag, database_=DATABASE)
    shas: set[str] = {r["sha"] for r in records}
    return shas.pop() if len(shas) == 1 else None


UPSERT_SERVICES: LiteralString = """
UNWIND $rows AS row
MERGE (s:Service {name: row.name})
SET s.origin = coalesce($origin, s.origin)
MERGE (r:Repo {id: row.repo_id})
WITH s, r
OPTIONAL MATCH (s)-[old:BUILT_FROM]->(other:Repo) WHERE other <> r
DELETE old
WITH DISTINCT s, r
MERGE (s)-[:BUILT_FROM]->(r)
"""

UPSERT_DEPLOYMENTS: LiteralString = """
UNWIND $rows AS row
MERGE (d:Deployment {id: row.id})
SET d.env = row.env, d.ref = row.ref, d.sha = row.sha, d.time = datetime(row.time),
    d.origin = coalesce($origin, d.origin)
MERGE (s:Service {name: row.service})
MERGE (d)-[:DEPLOYMENT_OF]->(s)
WITH d, row
OPTIONAL MATCH (d)-[old:RUNS]->(r:Release) WHERE r.uid <> coalesce(row.release, '')
DELETE old
WITH DISTINCT d, row
OPTIONAL MATCH (r:Release {uid: row.release})
FOREACH (_ IN CASE WHEN r IS NULL THEN [] ELSE [1] END | MERGE (d)-[:RUNS]->(r))
"""

UPSERT_INCIDENTS: LiteralString = """
UNWIND $rows AS row
MERGE (i:Incident {id: row.id})
SET i.title = row.title, i.service = row.service, i.status = row.status, i.started_at = datetime(row.started_at),
    i.origin = coalesce($origin, i.origin)
WITH i, row
OPTIONAL MATCH (i)-[old:AFFECTS|SUSPECT]->()
DELETE old
WITH DISTINCT i, row
MERGE (s:Service {name: row.service})
MERGE (i)-[:AFFECTS]->(s)
WITH i, row
UNWIND row.suspects AS uid
MATCH (sym:Symbol {uid: uid})
MERGE (i)-[:SUSPECT]->(sym)
"""


def service_row(service: Service, repo: Repo) -> dict[str, Any]:
    return {"name": service.name, "repo_id": str(repo.id)}


def deployment_row(deployment: Deployment, service: Service, repo: Repo) -> dict[str, Any]:
    return {"id": str(deployment.id), "service": service.name, "env": deployment.env, "ref": deployment.ref,
            "sha": deployment.sha, "time": deployment.deployed_at.isoformat(),
            "release": store.release_uid(str(repo.id), deployment.sha) if deployment.sha else None}


def incident_row(incident: Incident, repo_ids: dict[str, uuid.UUID]) -> dict[str, Any]:
    return {"id": str(incident.id), "title": incident.title, "service": incident.service,
            "status": incident.status.value, "started_at": incident.started_at.isoformat(),
            "suspects": [store.symbol_uid(str(repo_ids[s["repo"]]), s["symbol"])
                         for s in incident.suspects if s.get("repo") in repo_ids]}


def origin_of(session: AsyncSession) -> str | None:
    """The Postgres database a session writes to. Graph nodes record it (`origin`), so mirror()
    only deletes what came from its own database: a test database and the dev database can share
    one Neo4j without wiping each other's nodes."""
    database = session.get_bind().engine.url.database
    return str(database) if database else None


async def upsert(driver: AsyncDriver, *, origin: str | None = None, services: list[dict[str, Any]] | None = None,
                 deployments: list[dict[str, Any]] | None = None, incidents: list[dict[str, Any]] | None = None
                 ) -> None:
    """Write these rows (from *_row) to the graph; touches nothing else."""
    await ensure_schema(driver)

    async def work(tx: AsyncManagedTransaction) -> None:
        if services:
            await tx.run(UPSERT_SERVICES, rows=services, origin=origin)
        if deployments:
            await tx.run(UPSERT_DEPLOYMENTS, rows=deployments, origin=origin)
        if incidents:
            await tx.run(UPSERT_INCIDENTS, rows=incidents, origin=origin)

    async with driver.session(database=DATABASE) as neo:
        await neo.execute_write(work)


async def try_upsert(driver: AsyncDriver, origin: str | None = None, **rows: list[dict[str, Any]]) -> bool:
    """upsert(), but a graph outage only logs: Postgres already has the write, and the worker's
    periodic mirror() catches up."""
    try:
        await upsert(driver, origin=origin, **rows)
    except (Neo4jError, DriverError, OSError) as e:
        logger.warning("runtime graph write failed", error=e.__class__.__name__)
        return False
    return True


async def resolve_pending(session: AsyncSession, driver: AsyncDriver,
                          deployments: list[tuple[Deployment, Service, Repo]]) -> int:
    """Give deployments whose ref wasn't a release yet their sha, if it is one now. Commits."""
    resolved = 0
    for deployment, _service, repo in deployments:
        if deployment.sha is None:
            deployment.sha = await resolve_release(driver, str(repo.id), deployment.ref,
                                                   default_branch=repo.default_branch, synced_sha=repo.synced_sha)
            resolved += deployment.sha is not None
    await session.commit()
    return resolved


async def refresh_repo(session: AsyncSession, driver: AsyncDriver, repo_id: uuid.UUID) -> int:
    """After a repo sync: deployments of its services that now run a known release get RUNS."""
    deployments = [t for t in await db.all_deployments(session) if t[2].id == repo_id]
    resolved = await resolve_pending(session, driver, deployments)
    if deployments:
        await upsert(driver, origin=origin_of(session), deployments=[deployment_row(*t) for t in deployments])
    return resolved


async def mirror(session: AsyncSession, driver: AsyncDriver) -> dict[str, int]:
    """Make the graph's services, deployments and incidents match Postgres exactly (the worker
    runs this periodically; it deletes what Postgres no longer has). Commits the session."""
    services = await db.list_services(session)
    deployments = await db.all_deployments(session)
    await resolve_pending(session, driver, deployments)
    incidents = await db.recent_incidents(session, MAX_INCIDENTS)
    repo_ids = await db.repo_ids_by_name(session)
    service_rows = [service_row(s, r) for s, r in services]
    deployment_rows = [deployment_row(*t) for t in deployments]
    incident_rows = [incident_row(i, repo_ids) for i in incidents]
    origin = origin_of(session)
    await upsert(driver, origin=origin, services=service_rows, deployments=deployment_rows, incidents=incident_rows)
    # Only nodes from this database: another database's nodes (tests) aren't ours to delete.
    await driver.execute_query("MATCH (d:Deployment {origin: $origin}) WHERE NOT d.id IN $ids DETACH DELETE d",
                               origin=origin, ids=[row["id"] for row in deployment_rows], database_=DATABASE)
    await driver.execute_query("MATCH (i:Incident {origin: $origin}) WHERE NOT i.id IN $ids DETACH DELETE i",
                               origin=origin, ids=[row["id"] for row in incident_rows], database_=DATABASE)
    # Services nothing names any more (unregistered, and no incident mentions them).
    await driver.execute_query(
        "MATCH (s:Service {origin: $origin}) WHERE NOT s.name IN $names AND NOT (s)<-[:AFFECTS]-() DETACH DELETE s",
        origin=origin, names=[row["name"] for row in service_rows], database_=DATABASE)
    counts = {"services": len(service_rows), "deployments": len(deployment_rows), "incidents": len(incident_rows)}
    logger.info("runtime mirrored", **counts)
    return counts


async def mirror_job(ctx: dict[str, Any]) -> dict[str, int]:
    """The worker's periodic job (arq cron)."""
    async with ctx["session_factory"]() as session:
        return await mirror(session, ctx["neo4j"])


SIMILAR: LiteralString = """
MATCH (i:Incident)
WHERE $exclude IS NULL OR i.id <> $exclude
OPTIONAL MATCH (i)-[:SUSPECT]->(s:Symbol) WHERE s.uid IN $symbols
WITH i, [x IN collect(s.qualname) WHERE x IS NOT NULL] AS shared
WITH i, shared, coalesce(i.service = $service, false) AS same
WHERE size(shared) > 0 OR same
RETURN i.id AS id, i.title AS title, i.service AS service, i.started_at AS started_at, i.status AS status,
       2.0 * size(shared) + CASE WHEN same THEN 1.0 ELSE 0.0 END AS score, shared AS shared_suspects,
       same AS same_service
ORDER BY score DESC, started_at DESC
LIMIT $limit
"""


async def similar_incidents(driver: AsyncDriver, *, service: str | None = None, symbols: list[str] | None = None,
                            exclude: uuid.UUID | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Incidents that suspected the same code (symbol uids) or hit the same service, best first."""
    records, _, _ = await driver.execute_query(
        SIMILAR, service=service, symbols=symbols or [], exclude=str(exclude) if exclude else None, limit=limit,
        database_=DATABASE)
    return [{**dict(r), "started_at": r["started_at"].to_native()} for r in records]


async def incident_suspects(driver: AsyncDriver, incident_id: uuid.UUID) -> tuple[str | None, list[str]]:
    records, _, _ = await driver.execute_query(
        """MATCH (i:Incident {id: $id}) OPTIONAL MATCH (i)-[:SUSPECT]->(s:Symbol)
           RETURN i.service AS service, collect(s.uid) AS symbols""", id=str(incident_id), database_=DATABASE)
    if not records:
        return None, []
    return records[0]["service"], list(records[0]["symbols"])


DEPLOYED_RELEASE: LiteralString = """
MATCH (svc:Service {name: $service})<-[:DEPLOYMENT_OF]-(d:Deployment)-[:RUNS]->(r:Release)
WHERE d.time <= datetime($at) AND ($env IS NULL OR d.env = $env)
RETURN r.repo_id AS repo_id, r.sha AS sha, d.ref AS ref, d.time AS deployed_at, d.env AS env
ORDER BY d.time DESC LIMIT 1
"""


async def deployed_release(driver: AsyncDriver, service: str, at: datetime, env: str | None = None
                           ) -> dict[str, Any] | None:
    """The release a service was running at `at` (its latest deployment before then), or None."""
    records, _, _ = await driver.execute_query(DEPLOYED_RELEASE, service=service, at=at.isoformat(), env=env,
                                               database_=DATABASE)
    if not records:
        return None
    row = dict(records[0])
    row["deployed_at"] = row["deployed_at"].to_native()
    return row


# The walk: incident -> service -> the deployment running when it started -> its release ->
# the commits that release brought in -> the functions each one changed.
INCIDENT_CHANGES: LiteralString = """
MATCH (i:Incident {id: $id})-[:AFFECTS]->(svc:Service)<-[:DEPLOYMENT_OF]-(d:Deployment)-[:RUNS]->(r:Release)
WHERE d.time <= i.started_at AND ($env IS NULL OR d.env = $env)
WITH i, svc, d, r ORDER BY d.time DESC LIMIT 1
OPTIONAL MATCH (r)-[:INCLUDES]->(c:Commit)<-[m:MODIFIED_BY {release: r.sha}]-(fn:Symbol)
WITH i, svc, d, r, c, m, fn ORDER BY c.time DESC, fn.qualname
RETURN svc.name AS service, d.id AS deployment, d.env AS env, d.ref AS ref, d.time AS deployed_at,
       r.sha AS release, r.refs AS refs, r.previous_sha AS previous_release,
       [x IN collect(CASE WHEN fn IS NULL THEN NULL ELSE {
           symbol: fn.qualname, kind: fn.kind, lines: m.lines, commit: c.sha, message: c.message,
           author: c.author, time: toString(c.time), suspected: exists((i)-[:SUSPECT]->(fn))} END)
        WHERE x IS NOT NULL] AS changes
"""


async def incident_changes(driver: AsyncDriver, incident_id: uuid.UUID, env: str | None = None
                           ) -> dict[str, Any] | None:
    """What the deployment that was live when the incident started changed. None when no deployment
    of its service (running a known release) precedes it."""
    records, _, _ = await driver.execute_query(INCIDENT_CHANGES, id=str(incident_id), env=env, database_=DATABASE)
    if not records:
        return None
    row = dict(records[0])
    row["deployed_at"] = row["deployed_at"].to_native()
    return row
