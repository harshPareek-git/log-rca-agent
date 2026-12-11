"""Code graph use cases shared by the HTTP API (rca.api.graph) and the MCP server (rca.mcp).
Errors are plain exceptions; each front end turns them into its own error format."""

import asyncio
import re
import uuid
from dataclasses import dataclass

from neo4j import AsyncDriver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rca.config import Settings
from rca.core.models import GraphSymbol, SearchHit, SearchResults, SourceLines
from rca.db.models import Repo
from rca.graph import embeddings, queries
from rca.graph.queries import AmbiguousSymbol, GraphReader
from rca.graph.store import has_release, release_uid
from rca.repos import git

MAX_SOURCE_LINES = 400
SAFE_PATH = re.compile(r"^(?!/)(?!.*(^|/)\.\.(/|$))[^\x00]{1,500}$")


class GraphNotFound(Exception):
    """404: an unknown repo, release, symbol or file."""


class GraphConflict(Exception):
    """409: the request can't be answered as asked (not indexed yet, ambiguous name)."""

    def __init__(self, message: str, candidates: list[str] | None = None) -> None:
        super().__init__(message)
        self.candidates = candidates or []


class GraphBadRequest(Exception):
    """422: arguments that don't make sense together."""


@dataclass
class RepoInfo:
    id: uuid.UUID
    name: str


async def find_repo(session: AsyncSession, repo: uuid.UUID | str) -> Repo:
    """By id, or by name."""
    if isinstance(repo, uuid.UUID):
        found = await session.get(Repo, repo, populate_existing=True)
    else:
        found = await session.scalar(select(Repo).where(Repo.name == repo).execution_options(populate_existing=True))
    if found is None:
        raise GraphNotFound(f"repo {repo} not found")
    return found


async def reader(session: AsyncSession, driver: AsyncDriver, repo_ref: uuid.UUID | str,
                 release: str | None) -> GraphReader:
    """A GraphReader pinned to `release` of the repo (default: its last synced commit), with
    every other repo pinned to its last synced commit."""
    repo = await find_repo(session, repo_ref)
    # populate_existing: read synced_sha fresh, even if this session saw the row before a sync.
    repos = list(await session.scalars(select(Repo).execution_options(populate_existing=True)))
    pins = {str(r.id): r.synced_sha for r in repos if r.synced_sha}
    if release is None:
        sha = repo.synced_sha
        if sha is None or not await has_release(driver, str(repo.id), sha):
            raise GraphConflict(f"repo {repo.name} is not indexed yet; sync it first")
    else:
        resolved = await queries.resolve_release(driver, str(repo.id), release)
        if resolved is None:
            raise GraphNotFound(f"release {release!r} of {repo.name} is not in the graph")
        sha = resolved
    pins[str(repo.id)] = sha
    return GraphReader(driver, str(repo.id), sha, pins, {str(r.id): r.name for r in repos})


async def resolve(graph: GraphReader, symbol: str) -> tuple[str, GraphSymbol]:
    try:
        found = await graph.resolve(symbol)
    except AmbiguousSymbol as e:
        raise GraphConflict(f"{symbol!r} is ambiguous; use a qualname", e.candidates) from None
    if found is None:
        raise GraphNotFound(f"no symbol {symbol!r} in release {graph.sha[:12]}")
    return found


async def read_source(session: AsyncSession, graph: GraphReader, settings: Settings, *, symbol: str | None,
                      path: str | None, start: int = 1, end: int | None = None) -> SourceLines:
    """Source lines of a symbol, or of a file the graph knows, exactly as they were at the
    release: from git objects (`git show <sha>:<path>`), never the working tree, and only for
    paths that are in that release's graph."""
    if symbol is not None:
        _, found = await resolve(graph, symbol)
        if found.path is None or found.start_line is None or found.end_line is None:
            raise GraphNotFound(f"{symbol!r} has no source location")
        path, start, end = found.path, found.start_line, found.end_line
    elif path is None:
        raise GraphBadRequest("give `symbol` or `path`")
    if not SAFE_PATH.match(path) or not await graph.has_path(path):
        raise GraphNotFound(f"{path!r} is not a file in release {graph.sha[:12]}")
    end = min(end or start + 199, start + MAX_SOURCE_LINES - 1)
    if end < start:
        raise GraphBadRequest("end must be >= start")
    repo = await find_repo(session, uuid.UUID(graph.repo_id))
    checkout = settings.repo_cache_dir / repo.name
    if not (checkout / ".git").is_dir():
        raise GraphConflict("repo checkout not found; sync the repo")
    try:
        text = await asyncio.to_thread(git.run_git, "show", f"{graph.sha}:{path}", cwd=checkout, timeout=30,
                                       strip=False)
    except git.GitError as e:
        raise GraphNotFound(f"can't read {path} at {graph.sha[:12]}") from e
    lines = text.splitlines()[start - 1:end]
    return SourceLines(release=graph.sha, path=path, start_line=start, end_line=start + len(lines) - 1, lines=lines)


async def search_code(graph: GraphReader, embedder: embeddings.Embedder | None, query: str,
                      limit: int) -> SearchResults:
    """Symbols of the pinned release whose code is closest in meaning to `query`."""
    if embedder is None:
        raise GraphConflict("semantic search is off (EMBEDDINGS=off)")
    rows = await embeddings.search(graph.driver, embedder, release_uid(graph.repo_id, graph.sha), query, limit)
    hits = [SearchHit(symbol=GraphSymbol(qualname=r["qualname"], kind=r["kind"],
                                         repo=graph.repo_names.get(r["repo_id"]), path=r["path"],
                                         start_line=r["start_line"], end_line=r["end_line"]),
                      score=round(float(r["score"]), 4)) for r in rows]
    return SearchResults(release=graph.sha, model=embedder.name, items=hits)
