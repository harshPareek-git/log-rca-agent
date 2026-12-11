"""Read-only code graph endpoints, pinned to a release.

`release` may be a full sha, a sha prefix, a tag or a branch name; by default the repo's last
synced commit. Depths and row counts are capped (see the Query limits below).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, status

from rca.api.deps import AppSettings, CodeEmbedder, DbSession, GraphDriver
from rca.core.models import (
    ChangeList,
    FlowList,
    GraphPath,
    GraphSymbol,
    Impact,
    NeighborList,
    SearchResults,
    SourceLines,
)
from rca.graph import queries, service
from rca.graph.queries import GraphReader

router = APIRouter(prefix="/repos/{repo_id}/graph", tags=["code graph"])

MAX_DEPTH = 6
MAX_PATH_DEPTH = 10
MAX_ROWS = 500
REF = r"^[A-Za-z0-9._/-]{1,200}$"

Release = Annotated[str | None, Query(pattern=REF, description="sha, sha prefix, tag or branch; default: last synced")]
Symbol = Annotated[str, Query(min_length=1, max_length=500, description="qualname, or a short name if unambiguous")]
Depth = Annotated[int, Query(ge=1, le=MAX_DEPTH)]
Limit = Annotated[int, Query(ge=1, le=MAX_ROWS)]


def _http_errors(e: Exception) -> HTTPException:
    if isinstance(e, service.GraphNotFound):
        return HTTPException(status.HTTP_404_NOT_FOUND, str(e))
    if isinstance(e, service.GraphConflict):
        detail: object = {"message": str(e), "candidates": e.candidates} if e.candidates else str(e)
        return HTTPException(status.HTTP_409_CONFLICT, detail)
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e))


GRAPH_ERRORS = (service.GraphNotFound, service.GraphConflict, service.GraphBadRequest)


async def _reader(session: DbSession, driver: GraphDriver, repo_id: uuid.UUID, release: str | None) -> GraphReader:
    try:
        return await service.reader(session, driver, repo_id, release)
    except GRAPH_ERRORS as e:
        raise _http_errors(e) from None


async def _resolve(reader: GraphReader, symbol: str) -> tuple[str, GraphSymbol]:
    try:
        return await service.resolve(reader, symbol)
    except GRAPH_ERRORS as e:
        raise _http_errors(e) from None


@router.get("/symbols", response_model=list[GraphSymbol])
async def find_symbols(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver,
                       q: Annotated[str, Query(min_length=1, max_length=500)], release: Release = None,
                       kind: Annotated[str | None, Query(pattern=r"^[a-z]{1,20}$")] = None,
                       limit: Annotated[int, Query(ge=1, le=100)] = 20) -> list[GraphSymbol]:
    """Symbols whose qualname or name matches `q` (exact first, then name prefix)."""
    reader = await _reader(session, driver, repo_id, release)
    return await reader.find_symbol(q, kind=kind, limit=limit)


async def _neighbors(direction: str, repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, symbol: str,
                     release: str | None, depth: int, limit: int, cross_service: bool) -> NeighborList:
    reader = await _reader(session, driver, repo_id, release)
    uid, start = await _resolve(reader, symbol)
    items, truncated = await reader.walk(uid, start, upstream=direction == "callers", depth=depth, limit=limit,
                                         types=queries.FLOW_TYPES if cross_service else queries.CALL_TYPES)
    return NeighborList(release=reader.sha, symbol=start, direction=direction, depth=depth, items=items,
                        truncated=truncated)


@router.get("/callers", response_model=NeighborList)
async def callers(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, symbol: Symbol,
                  release: Release = None, depth: Depth = 2, limit: Limit = 100,
                  cross_service: bool = True) -> NeighborList:
    """Who calls `symbol`, and who calls them, up to `depth` hops. With cross_service, also code in
    other repos that reaches it through an HTTP route or topic."""
    return await _neighbors("callers", repo_id, session, driver, symbol, release, depth, limit, cross_service)


@router.get("/callees", response_model=NeighborList)
async def callees(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, symbol: Symbol,
                  release: Release = None, depth: Depth = 2, limit: Limit = 100,
                  cross_service: bool = True) -> NeighborList:
    """What `symbol` calls, transitively, up to `depth` hops (across services with cross_service)."""
    return await _neighbors("callees", repo_id, session, driver, symbol, release, depth, limit, cross_service)


@router.get("/path", response_model=GraphPath)
async def path_between(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver,
                       from_: Annotated[str, Query(alias="from", min_length=1, max_length=500)],
                       to: Annotated[str, Query(min_length=1, max_length=500)],
                       to_repo: Annotated[uuid.UUID | None, Query(description="repo of `to`, if another")] = None,
                       release: Release = None,
                       max_depth: Annotated[int, Query(ge=1, le=MAX_PATH_DEPTH)] = 8) -> GraphPath:
    """The shortest call path from one symbol to another, through routes/topics if needed."""
    reader = await _reader(session, driver, repo_id, release)
    from_uid, _ = await _resolve(reader, from_)
    target = reader
    if to_repo is not None and to_repo != repo_id:
        target = await _reader(session, driver, to_repo, None)
        reader.pins[str(to_repo)] = target.sha
    to_uid, _ = await _resolve(target, to)
    nodes = await reader.path(from_uid, to_uid, max_depth=max_depth)
    return GraphPath(release=reader.sha, found=bool(nodes), nodes=nodes)


@router.get("/flows", response_model=FlowList)
async def flows(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, release: Release = None,
                depth: Depth = 3, limit: Annotated[int, Query(ge=1, le=100)] = 20,
                steps: Annotated[int, Query(ge=1, le=200)] = 50, cross_service: bool = True) -> FlowList:
    """Entry points (route handlers, topic consumers, main functions) and what each one calls."""
    reader = await _reader(session, driver, repo_id, release)
    items, truncated = await reader.flows(depth=depth, limit=limit, steps=steps, cross_service=cross_service)
    return FlowList(release=reader.sha, flows=items, truncated=truncated)


@router.get("/impact", response_model=Impact)
async def impact(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, symbol: Symbol,
                 release: Release = None, depth: Depth = 4, limit: Limit = 200) -> Impact:
    """What a change to `symbol` can affect: its callers (across services), the routes/topics a
    request comes in through to reach it, and the tests that exercise it or its callers."""
    reader = await _reader(session, driver, repo_id, release)
    uid, start = await _resolve(reader, symbol)
    found, truncated = await reader.walk(uid, start, upstream=True, depth=depth, limit=limit,
                                         types=queries.FLOW_TYPES)
    uids = [uid] + [n.uid for n in reader.last_walk]
    return Impact(release=reader.sha, symbol=start, callers=found, entry_points=await reader.entry_points_of(uids),
                  tests=await reader.tests_of(uids, limit=limit), truncated=truncated)


@router.get("/changes", response_model=ChangeList)
async def changes(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver,
                  from_: Annotated[str, Query(alias="from", pattern=REF)], to: Release = None,
                  kind: Annotated[str | None, Query(pattern=r"^[a-z]{1,20}$")] = None,
                  limit: Limit = 200) -> ChangeList:
    """Symbols added, removed or modified (their code changed) between two releases."""
    reader = await _reader(session, driver, repo_id, to)
    from_sha = await queries.resolve_release(driver, str(repo_id), from_)
    if from_sha is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"release {from_!r} is not in the graph")
    items, truncated = await reader.changes(from_sha, kind=kind, limit=limit)
    return ChangeList(from_release=from_sha, to_release=reader.sha, items=items, truncated=truncated)


@router.get("/source", response_model=SourceLines)
async def read_source(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, settings: AppSettings,
                      symbol: Annotated[str | None, Query(min_length=1, max_length=500)] = None,
                      path: Annotated[str | None, Query(max_length=500)] = None,
                      start: Annotated[int, Query(ge=1)] = 1, end: Annotated[int | None, Query(ge=1)] = None,
                      release: Release = None) -> SourceLines:
    """Source lines of a symbol, or of a file the graph knows, exactly as they were at the release.
    Read from git objects (`git show <sha>:<path>`), never from the working tree, and only for
    paths that are in that release's graph."""
    reader = await _reader(session, driver, repo_id, release)
    try:
        return await service.read_source(session, reader, settings, symbol=symbol, path=path, start=start, end=end)
    except GRAPH_ERRORS as e:
        raise _http_errors(e) from None


@router.get("/search", response_model=SearchResults)
async def search_code(repo_id: uuid.UUID, session: DbSession, driver: GraphDriver, embedder: CodeEmbedder,
                      q: Annotated[str, Query(min_length=1, max_length=1000)], release: Release = None,
                      limit: Annotated[int, Query(ge=1, le=50)] = 10) -> SearchResults:
    """Semantic code search: symbols whose code is closest in meaning to `q`, in that release."""
    reader = await _reader(session, driver, repo_id, release)
    try:
        return await service.search_code(reader, embedder, q, limit)
    except GRAPH_ERRORS as e:
        raise _http_errors(e) from None
