"""Write and read the versioned code graph.

Model (one Symbol per thing in the code, shared by every release that contains it):

    (:Repo {id, name})-[:HAS_RELEASE]->(:Release {uid, repo_id, sha, refs, parser, loaded_at})
    (:Release)-[:HAS {path, start_line, end_line, content_hash, attrs}]->(:Symbol {uid, repo_id, qualname, kind, name})
    (:Symbol)-[:CALLS|CONTAINS|... {releases: [sha, ...], confidence, provenance}]->(:Symbol)

Cross-service links go through shared interface nodes (:Interface:HttpRoute|Topic|Database {uid}),
following the flow of a request: (caller)-[:CALLS_HTTP]->(route)-[:HANDLED_BY]->(handler),
(producer)-[:PRODUCES]->(topic)-[:CONSUMED_BY]->(consumer), (code)-[:READS|WRITES]->(database);
with {releases, confidence, provenance, evidence} like code edges.

Logger calls (rca.code.logs) are LogStatement nodes, one per (function, level, message), shared by
the releases that have them: (:Release)-[:HAS_LOG {path, line}]->(:LogStatement {uid, template,
regex, static, level, logger}) and (:Symbol)-[:LOGS {releases}]->(:LogStatement).

Git history (rca.repos.history): the commits since the previous release,
(:Release {previous_sha})-[:INCLUDES]->(:Commit {uid, sha, author, time, message}), and
(:Symbol)-[:MODIFIED_BY {release, lines}]->(:Commit) for each symbol a commit's hunks touched.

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

from rca.code.parsers.records import (
    EdgeRecord,
    InterfaceKind,
    LinkKind,
    NodeRecord,
    ParseResult,
    RelKind,
    SymbolKind,
)
from rca.graph.driver import DATABASE

BATCH = 2000
# Cypher can't take a relationship type as a parameter, so types are formatted into the query
# text, only ever from this fixed set.
REL_TYPES: frozenset[str] = frozenset(k.value for k in RelKind)
LINK_TYPES: frozenset[str] = frozenset(k.value for k in LinkKind)
INTERFACE_LABELS: frozenset[str] = frozenset(k.value for k in InterfaceKind)

SCHEMA: list[LiteralString] = [
    "CREATE CONSTRAINT repo_id IF NOT EXISTS FOR (r:Repo) REQUIRE r.id IS UNIQUE",
    "CREATE CONSTRAINT release_uid IF NOT EXISTS FOR (r:Release) REQUIRE r.uid IS UNIQUE",
    "CREATE CONSTRAINT symbol_uid IF NOT EXISTS FOR (s:Symbol) REQUIRE s.uid IS UNIQUE",
    "CREATE CONSTRAINT interface_uid IF NOT EXISTS FOR (i:Interface) REQUIRE i.uid IS UNIQUE",
    "CREATE CONSTRAINT log_uid IF NOT EXISTS FOR (l:LogStatement) REQUIRE l.uid IS UNIQUE",
    "CREATE CONSTRAINT commit_uid IF NOT EXISTS FOR (c:Commit) REQUIRE c.uid IS UNIQUE",
    "CREATE INDEX commit_sha IF NOT EXISTS FOR (c:Commit) ON (c.sha)",
    "CREATE INDEX log_repo IF NOT EXISTS FOR (l:LogStatement) ON (l.repo_id)",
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


async def load_release_incremental(driver: AsyncDriver, *, repo_id: str, repo_name: str, sha: str,
                                   refs: list[str], result: ParseResult, base_sha: str,
                                   changed_paths: list[str]) -> LoadStats:
    """Like load_release, but starts from release `base_sha` (already in the graph): symbols and
    edges in files not in `changed_paths` are copied from it in a few queries instead of being
    written one by one. `result` must still be the full parse of `sha`; the end state is exactly
    what load_release would produce."""
    started = time.perf_counter()
    async with driver.session(database=DATABASE) as session:
        await session.execute_write(_load_incremental, repo_id, repo_name, sha, refs, result, base_sha,
                                    changed_paths)
    return LoadStats(len(result.nodes), len(result.edges), round(time.perf_counter() - started, 2))


async def _merge_release(tx: AsyncManagedTransaction, repo_id: str, repo_name: str, sha: str, refs: list[str],
                         parser: str) -> None:
    await tx.run(
        """
        MERGE (repo:Repo {id: $repo_id}) SET repo.name = $repo_name
        MERGE (r:Release {uid: $uid})
          ON CREATE SET r.repo_id = $repo_id, r.sha = $sha, r.loaded_at = datetime(), r.refs = []
        SET r.parser = $parser,
            r.refs = reduce(acc = r.refs, x IN $refs | CASE WHEN x IN acc THEN acc ELSE acc + x END)
        MERGE (repo)-[:HAS_RELEASE]->(r)
        """,
        repo_id=repo_id, repo_name=repo_name, uid=release_uid(repo_id, sha), sha=sha, refs=refs, parser=parser,
    )


async def _load(tx: AsyncManagedTransaction, repo_id: str, repo_name: str, sha: str, refs: list[str],
                result: ParseResult) -> None:
    await _merge_release(tx, repo_id, repo_name, sha, refs, result.parser)
    await _write_nodes(tx, repo_id, sha, result.nodes)
    await _prune_nodes(tx, repo_id, sha, result)
    await _write_edges(tx, repo_id, sha, result.edges)
    await _prune_edges(tx, repo_id, sha, result)
    await _write_links(tx, repo_id, sha, result)
    await _write_logs(tx, repo_id, sha, result)


async def _load_incremental(tx: AsyncManagedTransaction, repo_id: str, repo_name: str, sha: str, refs: list[str],
                            result: ParseResult, base_sha: str, changed_paths: list[str]) -> None:
    await _merge_release(tx, repo_id, repo_name, sha, refs, result.parser)
    params = {"base_uid": release_uid(repo_id, base_sha), "uid": release_uid(repo_id, sha), "changed": changed_paths,
              "base_sha": base_sha, "sha": sha, "types": sorted(REL_TYPES)}
    # 1. Every symbol in an unchanged file: same HAS (path, lines, hash) as in the base release.
    await tx.run(
        """
        MATCH (r:Release {uid: $uid})
        MATCH (:Release {uid: $base_uid})-[h:HAS]->(s:Symbol) WHERE NOT h.path IN $changed
        MERGE (r)-[n:HAS]->(s)
        SET n = properties(h)
        """, params)
    # 2. Every edge between two symbols in unchanged files: also in this release.
    await tx.run(
        """
        MATCH (b:Release {uid: $base_uid})-[ha:HAS]->(a:Symbol)-[e]->(c:Symbol)<-[hc:HAS]-(b)
        WHERE type(e) IN $types AND $base_sha IN e.releases AND NOT $sha IN e.releases
          AND NOT ha.path IN $changed AND NOT hc.path IN $changed
        SET e.releases = e.releases + $sha
        """, params)
    # 3. Symbols and edges touching changed files: from the parse, as in a full load.
    changed = set(changed_paths)
    path_of = {n.qualname: n.path for n in result.nodes}
    await _write_nodes(tx, repo_id, sha, [n for n in result.nodes if n.path in changed])
    await _write_edges(tx, repo_id, sha, [e for e in result.edges
                                          if path_of.get(e.src) in changed or path_of.get(e.dst) in changed])
    # 4. Anything the base had that this release doesn't (deleted files, edges that went away).
    await _prune_nodes(tx, repo_id, sha, result)
    await _prune_edges(tx, repo_id, sha, result)
    # 5. Cross-service links and log statements are few: always written in full.
    await _write_links(tx, repo_id, sha, result)
    await _write_logs(tx, repo_id, sha, result)


async def _write_nodes(tx: AsyncManagedTransaction, repo_id: str, sha: str, nodes: list[NodeRecord]) -> None:
    rel_uid = release_uid(repo_id, sha)
    rows = [_node_row(repo_id, n) for n in nodes]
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


async def _prune_nodes(tx: AsyncManagedTransaction, repo_id: str, sha: str, result: ParseResult) -> None:
    """Drop HAS to symbols this release doesn't have (a reload after a parser fix, or files
    deleted since the base release)."""
    await tx.run(
        "MATCH (:Release {uid: $release_uid})-[h:HAS]->(s:Symbol) WHERE NOT s.uid IN $uids DELETE h",
        release_uid=release_uid(repo_id, sha), uids=[symbol_uid(repo_id, n.qualname) for n in result.nodes],
    )


async def _write_edges(tx: AsyncManagedTransaction, repo_id: str, sha: str, edges: list[EdgeRecord]) -> None:
    by_type: dict[str, list[dict[str, Any]]] = {}
    for e in edges:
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


async def _prune_edges(tx: AsyncManagedTransaction, repo_id: str, sha: str, result: ParseResult) -> None:
    """Take this release off every edge the parse didn't produce; delete edges left in no release.
    Then delete symbols no release has any more."""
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


async def _write_links(tx: AsyncManagedTransaction, repo_id: str, sha: str, result: ParseResult) -> None:
    by_label: dict[str, list[dict[str, str]]] = {}
    for i in result.interfaces:
        by_label.setdefault(i.kind.value, []).append({"uid": i.uid, "name": i.name})
    for label, rows in by_label.items():
        if label not in INTERFACE_LABELS:
            raise ValueError(f"unknown interface label {label!r}")
        await tx.run(f"""
            UNWIND $rows AS row
            MERGE (i:Interface {{uid: row.uid}})
            SET i:{label}, i.kind = '{label}', i.name = row.name
            """, rows=rows)

    by_kind: dict[LinkKind, list[dict[str, Any]]] = {}
    for link in result.links:
        by_kind.setdefault(link.kind, []).append({
            "symbol": symbol_uid(repo_id, link.symbol), "interface": link.interface,
            "confidence": link.confidence, "provenance": link.provenance.value, "evidence": link.evidence,
        })
    for kind, rows in by_kind.items():
        if kind.value not in LINK_TYPES:
            raise ValueError(f"unknown link type {kind!r}")
        pattern = f"(i)-[e:{kind.value}]->(s)" if kind.inbound else f"(s)-[e:{kind.value}]->(i)"
        await tx.run(f"""
            UNWIND $rows AS row
            MATCH (s:Symbol {{uid: row.symbol}}), (i:Interface {{uid: row.interface}})
            MERGE {pattern}
            SET e.releases = CASE WHEN $sha IN coalesce(e.releases, []) THEN e.releases
                                  ELSE coalesce(e.releases, []) + $sha END,
                e.confidence = row.confidence, e.provenance = row.provenance, e.evidence = row.evidence
            """, rows=rows, sha=sha)

    keys = [f"{link.kind.value}|{symbol_uid(repo_id, link.symbol)}|{link.interface}" for link in result.links]
    await tx.run(
        """
        MATCH (s:Symbol {repo_id: $repo_id})-[e]-(i:Interface)
        WHERE type(e) IN $types AND $sha IN e.releases AND NOT (type(e) + '|' + s.uid + '|' + i.uid) IN $keys
        SET e.releases = [x IN e.releases WHERE x <> $sha]
        WITH e WHERE size(e.releases) = 0
        DELETE e
        """,
        repo_id=repo_id, sha=sha, keys=keys, types=sorted(LINK_TYPES),
    )
    await tx.run("MATCH (i:Interface) WHERE NOT (i)--() DELETE i")


def log_uid(repo_id: str, key: str) -> str:
    return f"{repo_id}|log|{key}"


async def _write_logs(tx: AsyncManagedTransaction, repo_id: str, sha: str, result: ParseResult) -> None:
    rows = [{"uid": log_uid(repo_id, s.key), "symbol": symbol_uid(repo_id, s.symbol), "path": s.path,
             "line": s.line, "level": s.level, "template": s.template, "regex": s.regex, "static": list(s.static),
             "logger": s.logger, "language": s.language} for s in result.log_statements]
    params = {"release_uid": release_uid(repo_id, sha), "repo_id": repo_id, "sha": sha}
    for i in range(0, len(rows), BATCH):
        await tx.run(
            """
            MATCH (r:Release {uid: $release_uid})
            UNWIND $rows AS row
            MATCH (s:Symbol {uid: row.symbol})
            MERGE (l:LogStatement {uid: row.uid})
              ON CREATE SET l.repo_id = $repo_id
            SET l.level = row.level, l.template = row.template, l.regex = row.regex, l.static = row.static,
                l.logger = row.logger, l.language = row.language
            MERGE (r)-[h:HAS_LOG]->(l)
            SET h.path = row.path, h.line = row.line
            MERGE (s)-[e:LOGS]->(l)
            SET e.releases = CASE WHEN $sha IN coalesce(e.releases, []) THEN e.releases
                                  ELSE coalesce(e.releases, []) + $sha END
            """, params, rows=rows[i:i + BATCH])
    uids = [row["uid"] for row in rows]
    await tx.run("MATCH (:Release {uid: $release_uid})-[h:HAS_LOG]->(l) WHERE NOT l.uid IN $uids DELETE h",
                 params, uids=uids)
    await tx.run(
        """
        MATCH (:Symbol {repo_id: $repo_id})-[e:LOGS]->(l:LogStatement)
        WHERE $sha IN e.releases AND NOT l.uid IN $uids
        SET e.releases = [x IN e.releases WHERE x <> $sha]
        WITH e WHERE size(e.releases) = 0
        DELETE e
        """, params, uids=uids)
    await tx.run("MATCH (l:LogStatement {repo_id: $repo_id}) WHERE NOT ()-[:HAS_LOG]->(l) DETACH DELETE l", params)


def commit_uid(repo_id: str, sha: str) -> str:
    return f"{repo_id}#{sha}"


async def release_refs(driver: AsyncDriver, repo_id: str, sha: str) -> list[str]:
    """The tags and branches that named a release (empty if it isn't in the graph)."""
    records, _, _ = await driver.execute_query("MATCH (r:Release {uid: $uid}) RETURN r.refs AS refs",
                                               uid=release_uid(repo_id, sha), database_=DATABASE)
    return list(records[0]["refs"] or []) if records else []


async def release_shas(driver: AsyncDriver, repo_id: str) -> set[str]:
    records, _, _ = await driver.execute_query(
        "MATCH (r:Release {repo_id: $repo_id}) RETURN r.sha AS sha", repo_id=repo_id, database_=DATABASE)
    return {r["sha"] for r in records}


async def write_history(driver: AsyncDriver, *, repo_id: str, sha: str, previous_sha: str | None,
                        commits: list[dict[str, Any]]) -> None:
    """Replace what release `sha` says about history. Each commit dict: sha, parents, author, time,
    message, modified: [{symbol: qualname, lines: [int]}]."""
    params = {"release_uid": release_uid(repo_id, sha), "repo_id": repo_id, "sha": sha, "previous": previous_sha}
    rows = [{**c, "uid": commit_uid(repo_id, c["sha"]),
             "modified": [{"symbol": symbol_uid(repo_id, m["symbol"]), "lines": m["lines"]} for m in c["modified"]]}
            for c in commits]

    async def tx_work(tx: AsyncManagedTransaction) -> None:
        await tx.run(
            """
            MATCH (r:Release {uid: $release_uid}) SET r.previous_sha = $previous
            WITH r OPTIONAL MATCH (r)-[i:INCLUDES]->(:Commit) DELETE i
            """, params)
        await tx.run(
            "MATCH (:Symbol {repo_id: $repo_id})-[e:MODIFIED_BY {release: $sha}]->(:Commit) DELETE e", params)
        await tx.run(
            """
            MATCH (r:Release {uid: $release_uid})
            UNWIND $rows AS row
            MERGE (c:Commit {uid: row.uid})
              ON CREATE SET c.repo_id = $repo_id, c.sha = row.sha
            SET c.parents = row.parents, c.author = row.author, c.time = datetime(row.time),
                c.message = row.message
            MERGE (r)-[:INCLUDES]->(c)
            WITH c, row
            UNWIND row.modified AS m
            MATCH (s:Symbol {uid: m.symbol})
            MERGE (s)-[e:MODIFIED_BY {release: $sha}]->(c)
            SET e.lines = m.lines
            """, params, rows=rows)
        await tx.run("MATCH (c:Commit {repo_id: $repo_id}) WHERE NOT ()-[:INCLUDES]->(c) DETACH DELETE c", params)

    async with driver.session(database=DATABASE) as session:
        await session.execute_write(tx_work)


RELEASE_COMMITS: LiteralString = """
MATCH (r:Release {uid: $uid})-[:INCLUDES]->(c:Commit)
OPTIONAL MATCH (s:Symbol)-[e:MODIFIED_BY {release: r.sha}]->(c)
WITH c, s, e ORDER BY s.qualname
RETURN c.sha AS sha, c.author AS author, toString(c.time) AS time, c.message AS message,
       [x IN collect(CASE WHEN s IS NULL THEN NULL ELSE {symbol: s.qualname, lines: e.lines} END)
        WHERE x IS NOT NULL] AS modified
ORDER BY time DESC, sha
"""


async def release_commits(driver: AsyncDriver, repo_id: str, sha: str) -> list[dict[str, Any]]:
    """The commits that went into a release (since the previous one), each with what it modified."""
    records, _, _ = await driver.execute_query(RELEASE_COMMITS, uid=release_uid(repo_id, sha), database_=DATABASE)
    return [dict(r) for r in records]


RELEASE_LOGS: LiteralString = """
MATCH (r:Release {uid: $uid})-[h:HAS_LOG]->(l:LogStatement)<-[e:LOGS]-(s:Symbol)
WHERE r.sha IN e.releases
RETURN l.uid AS uid, l.level AS level, l.template AS template, l.regex AS regex, l.static AS static,
       l.logger AS logger, l.language AS language, h.path AS path, h.line AS line, s.qualname AS symbol
ORDER BY path, line
"""


async def release_logs(driver: AsyncDriver, repo_id: str, sha: str) -> list[dict[str, Any]]:
    """Every log statement in one release, with the function that logs it."""
    records, _, _ = await driver.execute_query(RELEASE_LOGS, uid=release_uid(repo_id, sha), database_=DATABASE)
    return [dict(r) for r in records]


RELEASE_GRAPH: LiteralString = """
MATCH (r:Release {uid: $uid})-[h:HAS]->(s:Symbol)
OPTIONAL MATCH (s)-[e]->(t:Symbol)<-[:HAS]-(r)
WHERE r.sha IN e.releases
WITH s, h, e, t ORDER BY s.qualname, type(e), t.qualname  // collect() keeps this order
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
        MATCH (n) WHERE (n:Symbol OR n:Release OR n:LogStatement OR n:Commit) AND n.repo_id = $repo_id DETACH DELETE n
        WITH count(*) AS _
        MATCH (repo:Repo {id: $repo_id}) DETACH DELETE repo
        """,
        repo_id=repo_id, database_=DATABASE,
    )
    await driver.execute_query("MATCH (i:Interface) WHERE NOT (i)--() DELETE i", database_=DATABASE)
