"""Write and read the versioned code graph.

Model (one Symbol per thing in the code, shared by every release that contains it):

    (:Repo {id, name})-[:HAS_RELEASE]->(:Release {uid, repo_id, sha, refs, parser, loaded_at})
    (:Release)-[:HAS {path, start_line, end_line, content_hash, attrs}]->(:Symbol {uid, repo_id, qualname, kind, name})
    (:Symbol)-[:CALLS|CONTAINS|... {releases: [sha, ...], confidence, provenance}]->(:Symbol)

Symbol.uid is "<repo id>|<qualname>", so a function keeps its node across releases; where it is
and what its code looks like in one release live on that release's HAS relationship. A code edge
lists the releases it exists in. "The graph as of release X" is therefore: the symbols X HAS,
and the edges whose `releases` contain X's sha (see release_graph).
"""

import json
import time
from dataclasses import dataclass
from typing import Any, LiteralString

from neo4j import AsyncDriver, AsyncManagedTransaction

from rca.code.parsers.records import NodeRecord, ParseResult, RelKind, SymbolKind
from rca.graph.driver import DATABASE

BATCH = 2000
# Cypher can't take a relationship type as a parameter, so types are formatted into the query
# text, only ever from this fixed set.
REL_TYPES: frozenset[str] = frozenset(k.value for k in RelKind)

SCHEMA: list[LiteralString] = [
    "CREATE CONSTRAINT repo_id IF NOT EXISTS FOR (r:Repo) REQUIRE r.id IS UNIQUE",
    "CREATE CONSTRAINT release_uid IF NOT EXISTS FOR (r:Release) REQUIRE r.uid IS UNIQUE",
    "CREATE CONSTRAINT symbol_uid IF NOT EXISTS FOR (s:Symbol) REQUIRE s.uid IS UNIQUE",
    "CREATE INDEX symbol_repo IF NOT EXISTS FOR (s:Symbol) ON (s.repo_id)",
    "CREATE INDEX symbol_name IF NOT EXISTS FOR (s:Symbol) ON (s.name)",
    "CREATE INDEX release_repo_sha IF NOT EXISTS FOR (r:Release) ON (r.repo_id, r.sha)",
]


def symbol_uid(repo_id: str, qualname: str) -> str:
    return f"{repo_id}|{qualname}"


def release_uid(repo_id: str, sha: str) -> str:
    return f"{repo_id}@{sha}"


def short_name(kind: SymbolKind, qualname: str) -> str:
    """What people search by: "a/app.py::Cart.add" -> "add", "a/app.py" -> "app.py",
    config "a/x.properties::spring.datasource.url" -> "spring.datasource.url"."""
    if kind is SymbolKind.FILE:
        return qualname.rsplit("/", 1)[-1]
    tail = qualname.rsplit("::", 1)[-1]
    if kind in (SymbolKind.CONFIG, SymbolKind.ENDPOINT):
        return tail
    return tail.rsplit(".", 1)[-1]


@dataclass
class LoadStats:
    nodes: int
    edges: int
    seconds: float


async def ensure_schema(driver: AsyncDriver) -> None:
    for statement in SCHEMA:
        await driver.execute_query(statement, database_=DATABASE)


async def has_release(driver: AsyncDriver, repo_id: str, sha: str) -> bool:
    records, _, _ = await driver.execute_query(
        "MATCH (r:Release {uid: $uid}) RETURN count(r) AS n", uid=release_uid(repo_id, sha), database_=DATABASE)
    return bool(records[0]["n"])


async def load_release(driver: AsyncDriver, *, repo_id: str, repo_name: str, sha: str, refs: list[str],
                       result: ParseResult) -> LoadStats:
    """Store one release of a repo, in one transaction. Loading the same release again changes
    nothing; loading another release reuses every Symbol whose qualname already exists."""
    started = time.perf_counter()
    async with driver.session(database=DATABASE) as session:
        await session.execute_write(_load, repo_id, repo_name, sha, refs, result)
    return LoadStats(len(result.nodes), len(result.edges), round(time.perf_counter() - started, 2))


def _node_row(repo_id: str, node: NodeRecord) -> dict[str, Any]:
    return {
        "uid": symbol_uid(repo_id, node.qualname), "qualname": node.qualname, "kind": node.kind.value,
        "name": short_name(node.kind, node.qualname), "language": node.language, "path": node.path,
        "start_line": node.start_line, "end_line": node.end_line, "content_hash": node.content_hash,
        "attrs": json.dumps(node.attrs, sort_keys=True),  # Neo4j properties can't hold maps
    }


async def _load(tx: AsyncManagedTransaction, repo_id: str, repo_name: str, sha: str, refs: list[str],
                result: ParseResult) -> None:
    rel_uid = release_uid(repo_id, sha)
    await tx.run(
        """
        MERGE (repo:Repo {id: $repo_id}) SET repo.name = $repo_name
        MERGE (r:Release {uid: $uid})
          ON CREATE SET r.repo_id = $repo_id, r.sha = $sha, r.loaded_at = datetime(), r.refs = []
        SET r.parser = $parser,
            r.refs = reduce(acc = r.refs, x IN $refs | CASE WHEN x IN acc THEN acc ELSE acc + x END)
        MERGE (repo)-[:HAS_RELEASE]->(r)
        """,
        repo_id=repo_id, repo_name=repo_name, uid=rel_uid, sha=sha, refs=refs, parser=result.parser,
    )

    rows = [_node_row(repo_id, n) for n in result.nodes]
    for i in range(0, len(rows), BATCH):
        await tx.run(
            """
            MATCH (r:Release {uid: $release_uid})
            UNWIND $rows AS row
            MERGE (s:Symbol {uid: row.uid})
              ON CREATE SET s.repo_id = $repo_id, s.qualname = row.qualname
            SET s.kind = row.kind, s.name = row.name, s.language = row.language
            MERGE (r)-[h:HAS]->(s)
            SET h.path = row.path, h.start_line = row.start_line, h.end_line = row.end_line,
                h.content_hash = row.content_hash, h.attrs = row.attrs
            """,
            release_uid=rel_uid, repo_id=repo_id, rows=rows[i:i + BATCH],
        )
    # A reload of this release with fewer symbols (e.g. after a parser fix): drop the extra HAS.
    await tx.run(
        "MATCH (:Release {uid: $release_uid})-[h:HAS]->(s:Symbol) WHERE NOT s.uid IN $uids DELETE h",
        release_uid=rel_uid, uids=[row["uid"] for row in rows],
    )

    by_type: dict[str, list[dict[str, Any]]] = {}
    for e in result.edges:
        by_type.setdefault(e.kind.value, []).append({
            "src": symbol_uid(repo_id, e.src), "dst": symbol_uid(repo_id, e.dst),
            "confidence": e.confidence, "provenance": e.provenance.value,
        })
    for rel_type, edge_rows in by_type.items():
        if rel_type not in REL_TYPES:
            raise ValueError(f"unknown relationship type {rel_type!r}")
        query = f"""
            UNWIND $rows AS row
            MATCH (a:Symbol {{uid: row.src}}), (b:Symbol {{uid: row.dst}})
            MERGE (a)-[e:{rel_type}]->(b)
            SET e.releases = CASE WHEN $sha IN coalesce(e.releases, []) THEN e.releases
                                  ELSE coalesce(e.releases, []) + $sha END,
                e.confidence = row.confidence, e.provenance = row.provenance
            """
        for i in range(0, len(edge_rows), BATCH):
            await tx.run(query, rows=edge_rows[i:i + BATCH], sha=sha)
    keys = [f"{e.kind.value}|{symbol_uid(repo_id, e.src)}|{symbol_uid(repo_id, e.dst)}" for e in result.edges]
    await tx.run(
        """
        MATCH (a:Symbol {repo_id: $repo_id})-[e]->(b:Symbol)
        WHERE type(e) IN $types AND $sha IN e.releases AND NOT (type(e) + '|' + a.uid + '|' + b.uid) IN $keys
        SET e.releases = [x IN e.releases WHERE x <> $sha]
        WITH e WHERE size(e.releases) = 0
        DELETE e
        """,
        repo_id=repo_id, sha=sha, keys=keys, types=sorted(REL_TYPES),
    )
    # Symbols no release has any more.
    await tx.run("MATCH (s:Symbol {repo_id: $repo_id}) WHERE NOT ()-[:HAS]->(s) DETACH DELETE s", repo_id=repo_id)


RELEASE_GRAPH: LiteralString = """
MATCH (r:Release {uid: $uid})-[h:HAS]->(s:Symbol)
OPTIONAL MATCH (s)-[e]->(t:Symbol)<-[:HAS]-(r)
WHERE r.sha IN e.releases
RETURN s.qualname AS qualname, s.kind AS kind, h.path AS path, h.start_line AS start_line,
       h.end_line AS end_line, h.content_hash AS content_hash,
       [x IN collect(CASE WHEN e IS NULL THEN NULL ELSE [type(e), t.qualname] END) WHERE x IS NOT NULL] AS edges
ORDER BY qualname
"""


async def release_graph(driver: AsyncDriver, repo_id: str, sha: str) -> list[dict[str, Any]]:
    """The whole graph as of one release, in one query: every symbol with where it is in that
    release and its outgoing edges that exist in that release."""
    records, _, _ = await driver.execute_query(RELEASE_GRAPH, uid=release_uid(repo_id, sha), database_=DATABASE)
    return [dict(r) for r in records]


async def delete_repo(driver: AsyncDriver, repo_id: str) -> None:
    """Remove a repo's whole graph (used by tests; later by repo deletion)."""
    await driver.execute_query(
        """
        MATCH (n) WHERE (n:Symbol OR n:Release) AND n.repo_id = $repo_id DETACH DELETE n
        WITH count(*) AS _
        MATCH (repo:Repo {id: $repo_id}) DETACH DELETE repo
        """,
        repo_id=repo_id, database_=DATABASE,
    )
