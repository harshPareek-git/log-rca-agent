"""Read-only queries on the code graph, pinned to releases.

Every query answers "as of" one commit per repo: the release asked for in the repo asked
about, and each other repo's last synced commit when a path crosses into it (through a route or
topic). `pins` maps repo id -> that commit; an edge counts only if its `releases` contain the pin
of the repo on its code side. Depth and row limits are enforced here (callers pass validated ints).
"""

from dataclasses import dataclass, field
from typing import Any, LiteralString

from neo4j import AsyncDriver

from rca.code.parsers.records import LinkKind, RelKind
from rca.core.models import Change, Flow, GraphSymbol, Neighbor
from rca.graph.driver import DATABASE
from rca.graph.store import release_uid

CALL_TYPES = [RelKind.CALLS.value]
CROSS_SERVICE_TYPES = [LinkKind.CALLS_HTTP.value, LinkKind.HANDLED_BY.value, LinkKind.PRODUCES.value,
                       LinkKind.CONSUMED_BY.value]
FLOW_TYPES = CALL_TYPES + CROSS_SERVICE_TYPES
# An edge is in the graph "as of" the pins if it exists in the pinned release of its code side.
IN_PINNED_RELEASE: LiteralString = "$pins[coalesce(startNode(r).repo_id, endNode(r).repo_id)] IN r.releases"


class AmbiguousSymbol(Exception):
    def __init__(self, candidates: list[str]) -> None:
        super().__init__(f"{len(candidates)} symbols match")
        self.candidates = candidates


@dataclass
class _Node:
    uid: str
    symbol: GraphSymbol
    parent: str | None = None
    depth: int = 0


@dataclass
class GraphReader:
    driver: AsyncDriver
    repo_id: str
    sha: str
    pins: dict[str, str]  # repo id -> pinned commit, for every repo (this one: sha)
    repo_names: dict[str, str] = field(default_factory=dict)
    last_walk: list["_Node"] = field(default_factory=list)  # every node the last walk() reached

    async def _run(self, query: LiteralString, **params: Any) -> list[dict[str, Any]]:
        records, _, _ = await self.driver.execute_query(query, params, database_=DATABASE)
        return [dict(r) for r in records]

    def _symbol(self, row: dict[str, Any]) -> GraphSymbol:
        if row.get("repo_id") is None:  # an interface node
            return GraphSymbol(qualname=row["name"], kind=row["kind"])
        return GraphSymbol(qualname=row["qualname"], kind=row["kind"], repo=self.repo_names.get(row["repo_id"]),
                           path=row.get("path"), start_line=row.get("start_line"), end_line=row.get("end_line"))

    async def find_symbol(self, query: str, *, limit: int = 20, kind: str | None = None) -> list[GraphSymbol]:
        rows = await self._run(
            """
            MATCH (:Release {uid: $uid})-[h:HAS]->(s:Symbol)
            WHERE (s.qualname = $q OR s.name = $q OR s.qualname ENDS WITH '::' + $q OR s.name STARTS WITH $q)
              AND ($kind IS NULL OR s.kind = $kind)
            RETURN s.uid AS uid, s.qualname AS qualname, s.kind AS kind, s.repo_id AS repo_id, h.path AS path,
                   h.start_line AS start_line, h.end_line AS end_line,
                   CASE WHEN s.qualname = $q THEN 0 WHEN s.name = $q THEN 1 ELSE 2 END AS rank
            ORDER BY rank, qualname LIMIT $limit
            """, uid=release_uid(self.repo_id, self.sha), q=query, kind=kind, limit=limit)
        return [self._symbol(r) for r in rows]

    async def resolve(self, query: str) -> tuple[str, GraphSymbol] | None:
        """(uid, symbol) for a qualname or an unambiguous short name in this release."""
        rows = await self._run(
            """
            MATCH (:Release {uid: $uid})-[h:HAS]->(s:Symbol)
            WHERE s.qualname = $q OR s.name = $q OR s.qualname ENDS WITH '::' + $q
            RETURN s.uid AS uid, s.qualname AS qualname, s.kind AS kind, s.repo_id AS repo_id, h.path AS path,
                   h.start_line AS start_line, h.end_line AS end_line
            ORDER BY qualname LIMIT 21
            """, uid=release_uid(self.repo_id, self.sha), q=query)
        exact = [r for r in rows if r["qualname"] == query]
        if exact:
            rows = exact
        if not rows:
            return None
        if len(rows) > 1:
            raise AmbiguousSymbol([r["qualname"] for r in rows])
        return rows[0]["uid"], self._symbol(rows[0])

    async def _neighbors(self, frontier: list[str], *, upstream: bool, types: list[str]) -> list[dict[str, Any]]:
        """One BFS step: the nodes one edge away from `frontier`, edges in the pinned releases."""
        query: LiteralString = """
            UNWIND $frontier AS from_uid
            CALL (from_uid) {
              MATCH (x:Symbol {uid: from_uid}) RETURN x
              UNION
              MATCH (x:Interface {uid: from_uid}) RETURN x
            }
            MATCH (x)-[r]-(y)
            WHERE type(r) IN $types AND (CASE WHEN $upstream THEN endNode(r) ELSE startNode(r) END) = x
              AND """ + IN_PINNED_RELEASE + """
            RETURN DISTINCT from_uid, y.uid AS uid, y.qualname AS qualname, coalesce(y.kind, '') AS kind,
                   y.name AS name, y.repo_id AS repo_id
            ORDER BY from_uid, uid
            """
        return await self._run(query, frontier=frontier, types=types, upstream=upstream, pins=self.pins)

    async def _locate(self, nodes: list[_Node]) -> None:
        """Fill path/lines from each symbol's pinned release."""
        wanted = []
        for n in nodes:
            repo_id = n.uid.split("|", 1)[0]
            if "|" in n.uid and repo_id in self.pins:  # interfaces have no "|" and no location
                wanted.append({"uid": n.uid, "release": release_uid(repo_id, self.pins[repo_id])})
        rows = await self._run(
            """
            UNWIND $wanted AS w
            MATCH (:Release {uid: w.release})-[h:HAS]->(s:Symbol {uid: w.uid})
            RETURN s.uid AS uid, h.path AS path, h.start_line AS start_line, h.end_line AS end_line
            """, wanted=wanted)
        where = {r["uid"]: r for r in rows}
        for n in nodes:
            if n.uid in where:
                r = where[n.uid]
                n.symbol = n.symbol.model_copy(update={"path": r["path"], "start_line": r["start_line"],
                                                       "end_line": r["end_line"]})

    async def walk(self, start_uid: str, start: GraphSymbol, *, upstream: bool, depth: int, limit: int,
                   types: list[str]) -> tuple[list[Neighbor], bool]:
        """Breadth-first from start: callers (upstream) or callees, up to `depth` hops and `limit`
        symbols. Interfaces (routes, topics) are stepped through and shown in `via`."""
        seen: dict[str, _Node] = {start_uid: _Node(start_uid, start)}
        frontier: list[str] = [start_uid]
        found: list[_Node] = []
        truncated = False
        for level in range(1, depth + 1):
            if not frontier:
                break
            rows = await self._neighbors(frontier, upstream=upstream, types=types)
            frontier = []
            for row in rows:
                if row["uid"] in seen:
                    continue
                node = _Node(row["uid"], self._symbol(row), parent=row["from_uid"], depth=level)
                seen[row["uid"]] = node
                frontier.append(row["uid"])
                if row.get("repo_id") is not None:  # report symbols; interfaces only appear in `via`
                    if len(found) >= limit:
                        truncated = True
                        break
                    found.append(node)
            if truncated:
                break
        await self._locate(found)
        self.last_walk = [n for uid, n in seen.items() if uid != start_uid]

        def chain(node: _Node) -> list[str]:
            names = []
            current: _Node | None = node
            while current is not None and current.uid != start_uid:
                names.append(current.symbol.qualname)
                current = seen.get(current.parent) if current.parent else None
            names.append(seen[start_uid].symbol.qualname)
            return names if upstream else list(reversed(names))

        return [Neighbor(symbol=n.symbol, depth=n.depth, via=chain(n)) for n in found], truncated

    async def path(self, from_uid: str, to_uid: str, *, max_depth: int) -> list[GraphSymbol]:
        # A path length can't be a Cypher parameter: format in the int (callers validate 1..max).
        query = f"""
            MATCH (a:Symbol {{uid: $a}}), (b:Symbol {{uid: $b}})
            MATCH p = shortestPath((a)-[r:CALLS|CALLS_HTTP|HANDLED_BY|PRODUCES|CONSUMED_BY*1..{int(max_depth)}]->(b))
            WHERE all(r IN relationships(p) WHERE {IN_PINNED_RELEASE})
            RETURN [n IN nodes(p) | {{qualname: n.qualname, name: n.name, kind: coalesce(n.kind, ''),
                                     repo_id: n.repo_id, uid: n.uid}}] AS nodes
            """
        rows = await self._run(query, a=from_uid, b=to_uid, pins=self.pins)
        if not rows:
            return []
        nodes = [_Node(n["uid"], self._symbol(n)) for n in rows[0]["nodes"]]
        await self._locate(nodes)
        return [n.symbol for n in nodes]

    async def entry_points(self, *, limit: int) -> list[tuple[str, GraphSymbol, list[str]]]:
        """Handlers of routes, topic consumers, and `main` functions in this release."""
        rows = await self._run(
            """
            MATCH (:Release {uid: $uid})-[h:HAS]->(s:Symbol)
            OPTIONAL MATCH (i:Interface)-[r:HANDLED_BY|CONSUMED_BY]->(s) WHERE $sha IN r.releases
            WITH s, h, [x IN collect(CASE WHEN i IS NULL THEN NULL
                                          WHEN i:Topic THEN 'topic ' + i.name ELSE i.name END) WHERE x IS NOT NULL]
                       AS triggers
            WHERE size(triggers) > 0 OR (s.kind = 'function' AND s.name = 'main')
            RETURN s.uid AS uid, s.qualname AS qualname, s.kind AS kind, s.repo_id AS repo_id, h.path AS path,
                   h.start_line AS start_line, h.end_line AS end_line,
                   CASE WHEN size(triggers) = 0 THEN ['main'] ELSE triggers END AS triggers
            ORDER BY path, start_line LIMIT $limit
            """, uid=release_uid(self.repo_id, self.sha), sha=self.sha, limit=limit)
        return [(r["uid"], self._symbol(r), sorted(r["triggers"])) for r in rows]

    async def flows(self, *, depth: int, limit: int, steps: int, cross_service: bool) -> tuple[list[Flow], bool]:
        entries = await self.entry_points(limit=limit + 1)
        flows = []
        for uid, symbol, triggers in entries[:limit]:
            found, truncated = await self.walk(uid, symbol, upstream=False, depth=depth, limit=steps,
                                               types=FLOW_TYPES if cross_service else CALL_TYPES)
            flows.append(Flow(entry=symbol, triggers=triggers, steps=found, truncated=truncated))
        return flows, len(entries) > limit

    async def entry_points_of(self, uids: list[str]) -> list[str]:
        rows = await self._run(
            """
            UNWIND $uids AS uid
            MATCH (i:Interface)-[r:HANDLED_BY|CONSUMED_BY]->(s:Symbol {uid: uid})
            WHERE """ + IN_PINNED_RELEASE + """
            RETURN DISTINCT CASE WHEN i:Topic THEN 'topic ' + i.name ELSE i.name END AS name ORDER BY name
            """, uids=uids, pins=self.pins)
        return [r["name"] for r in rows]

    async def tests_of(self, uids: list[str], *, limit: int) -> list[GraphSymbol]:
        rows = await self._run(
            """
            UNWIND $uids AS uid
            MATCH (:Symbol {uid: uid})-[r:TESTED_BY]->(t:Symbol)
            WHERE """ + IN_PINNED_RELEASE + """
            WITH DISTINCT t
            RETURN t.uid AS uid, t.qualname AS qualname, t.kind AS kind, t.repo_id AS repo_id
            ORDER BY qualname LIMIT $limit
            """, uids=uids, pins=self.pins, limit=limit)
        nodes = [_Node(r["uid"], self._symbol(r)) for r in rows]
        await self._locate(nodes)
        return [n.symbol for n in nodes]

    async def changes(self, from_sha: str, *, kind: str | None, limit: int) -> tuple[list[Change], bool]:
        """Symbols added, removed or whose code changed from release `from_sha` to this one."""
        rows = await self._run(
            """
            MATCH (a:Release {uid: $a}), (b:Release {uid: $b})
            CALL (a, b) {
              MATCH (b)-[h:HAS]->(s:Symbol) WHERE NOT (a)-[:HAS]->(s) RETURN s, h, 'added' AS change
              UNION
              MATCH (a)-[h:HAS]->(s:Symbol) WHERE NOT (b)-[:HAS]->(s) RETURN s, h, 'removed' AS change
              UNION
              MATCH (a)-[ha:HAS]->(s:Symbol)<-[h:HAS]-(b) WHERE ha.content_hash <> h.content_hash
              RETURN s, h, 'modified' AS change
            }
            WITH s, h, change WHERE $kind IS NULL OR s.kind = $kind
            RETURN change, s.qualname AS qualname, s.kind AS kind, s.repo_id AS repo_id, h.path AS path,
                   h.start_line AS start_line, h.end_line AS end_line
            ORDER BY path, start_line, qualname LIMIT $limit
            """, a=release_uid(self.repo_id, from_sha), b=release_uid(self.repo_id, self.sha), kind=kind,
            limit=limit + 1)
        items = [Change(change=r["change"], symbol=self._symbol(r)) for r in rows[:limit]]
        return items, len(rows) > limit

    async def has_path(self, path: str) -> bool:
        rows = await self._run(
            "MATCH (:Release {uid: $uid})-[h:HAS]->(:Symbol) WHERE h.path = $path RETURN h LIMIT 1",
            uid=release_uid(self.repo_id, self.sha), path=path)
        return bool(rows)


async def resolve_release(driver: AsyncDriver, repo_id: str, ref: str) -> str | None:
    """A full sha, a sha prefix (7+ hex), a tag or a branch name -> the commit of a loaded release.
    A branch name matches every release it ever pointed to; the newest loaded wins."""
    records, _, _ = await driver.execute_query(
        """
        MATCH (r:Release {repo_id: $repo_id})
        WHERE r.sha = $ref OR (size($ref) >= 7 AND r.sha STARTS WITH $ref) OR $ref IN r.refs
        RETURN r.sha AS sha ORDER BY r.loaded_at DESC LIMIT 1
        """, repo_id=repo_id, ref=ref, database_=DATABASE)
    return records[0]["sha"] if records else None
