"""The code graph as an MCP server, for Claude Code and other agents.

    MCP_TOKEN=<secret> uv run python -m rca.mcp_server      # http://127.0.0.1:8090/mcp

Streamable HTTP, every request needs `Authorization: Bearer <MCP_TOKEN>`, and every tool call is
written to the audit log (logs/mcp-audit.jsonl and the JSON log on stdout). Tools are read-only
and take a repo *name*; `release` is a sha, tag or branch (default: the last synced commit).
"""

import contextvars
import functools
import hashlib
import hmac
import json
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import structlog
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from neo4j import AsyncDriver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca.config import PROJECT_ROOT, ConfigError, Settings, get_settings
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
from rca.db.models import Repo
from rca.graph import queries, service
from rca.graph.embeddings import Embedder

AUDIT_FILE = PROJECT_ROOT / "logs" / "mcp-audit.jsonl"
MAX_DEPTH = 6
logger = structlog.get_logger(__name__)
client_id: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_client", default="in-process")

INSTRUCTIONS = """\
Read-only access to a code knowledge graph built from git repos: functions, classes, call edges,
HTTP routes/topics/databases between services, versioned per release. Start with list_repos, then
find_symbol or search_code to locate code; callers/callees/path/impact to follow calls (across
services too); changes to compare releases; read_source to see code exactly as it was in a release.
"""

P = ParamSpec("P")
R = TypeVar("R")


def _short(value: Any) -> Any:
    return value[:200] if isinstance(value, str) else value


class Audit:
    def __init__(self, path: Path | None) -> None:
        self.path = path

    def write(self, entry: dict[str, Any]) -> None:
        logger.info("mcp tool call", **entry)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps({"time": datetime.now(UTC).isoformat(), **entry}) + "\n")


def build_server(session_factory: async_sessionmaker[AsyncSession], driver: AsyncDriver, settings: Settings,
                 embedder: Embedder | None, audit: Audit) -> MCPServer:
    server: MCPServer = MCPServer(name="rca-code-graph", instructions=INSTRUCTIONS)

    def tool(fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        """Register fn as a read-only tool; audit every call; turn graph errors into tool errors."""
        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            started, error = time.perf_counter(), None
            try:
                return await fn(*args, **kwargs)
            except (service.GraphNotFound, service.GraphConflict, service.GraphBadRequest) as e:
                error = str(e)
                candidates = getattr(e, "candidates", None)
                raise ToolError(f"{e}. Candidates: {', '.join(candidates)}" if candidates else str(e)) from None
            except ToolError as e:
                error = str(e)
                raise
            except Exception as e:
                error = e.__class__.__name__
                logger.exception("mcp tool failed", tool=fn.__name__)
                raise ToolError(f"internal error ({e.__class__.__name__})") from None
            finally:
                audit.write({"tool": fn.__name__, "client": client_id.get(), "ok": error is None, "error": error,
                             "args": {k: _short(v) for k, v in kwargs.items()},
                             "ms": round((time.perf_counter() - started) * 1000, 1)})

        server.tool(name=fn.__name__, annotations=ToolAnnotations(read_only_hint=True))(wrapper)
        return wrapper

    def depth_ok(depth: int, top: int = MAX_DEPTH) -> int:
        if not 1 <= depth <= top:
            raise ToolError(f"depth must be 1..{top}")
        return depth

    @tool
    async def list_repos() -> list[dict[str, Any]]:
        """The repos in the graph: name, sync status, and the commit they were last synced at."""
        async with session_factory() as session:
            repos = await session.scalars(select(Repo).order_by(Repo.name))
            return [{"name": r.name, "status": r.sync_status.value, "synced_sha": r.synced_sha,
                     "default_branch": r.default_branch, "release_pattern": r.release_pattern} for r in repos]

    @tool
    async def find_symbol(repo: str, query: str, release: str | None = None, limit: int = 20) -> list[GraphSymbol]:
        """Functions/classes/routes whose qualified name or short name matches `query`."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
        return await graph.find_symbol(query, limit=min(max(limit, 1), 100))

    async def _walk(repo: str, symbol: str, depth: int, release: str | None, cross_service: bool,
                    limit: int, upstream: bool) -> NeighborList:
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
        uid, start = await service.resolve(graph, symbol)
        items, truncated = await graph.walk(uid, start, upstream=upstream, depth=depth_ok(depth),
                                            limit=min(max(limit, 1), 500),
                                            types=queries.FLOW_TYPES if cross_service else queries.CALL_TYPES)
        return NeighborList(release=graph.sha, symbol=start, direction="callers" if upstream else "callees",
                            depth=depth, items=items, truncated=truncated)

    @tool
    async def callers(repo: str, symbol: str, depth: int = 2, release: str | None = None,
                      cross_service: bool = True, limit: int = 100) -> NeighborList:
        """Who calls `symbol`, and who calls them, up to `depth` (1-6) hops; with cross_service, also
        code in other repos reaching it through an HTTP route or topic. `via` shows each chain."""
        return await _walk(repo, symbol, depth, release, cross_service, limit, upstream=True)

    @tool
    async def callees(repo: str, symbol: str, depth: int = 2, release: str | None = None,
                      cross_service: bool = True, limit: int = 100) -> NeighborList:
        """What `symbol` calls, transitively, up to `depth` (1-6) hops."""
        return await _walk(repo, symbol, depth, release, cross_service, limit, upstream=False)

    @tool
    async def path(repo: str, from_symbol: str, to_symbol: str, to_repo: str | None = None,
                   release: str | None = None, max_depth: int = 8) -> GraphPath:
        """The shortest call path from one symbol to another (possibly in `to_repo`)."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
            target = graph
            if to_repo is not None and to_repo != repo:
                target = await service.reader(session, driver, to_repo, None)
                graph.pins[target.repo_id] = target.sha
        from_uid, _ = await service.resolve(graph, from_symbol)
        to_uid, _ = await service.resolve(target, to_symbol)
        nodes = await graph.path(from_uid, to_uid, max_depth=depth_ok(max_depth, 10))
        return GraphPath(release=graph.sha, found=bool(nodes), nodes=nodes)

    @tool
    async def flows(repo: str, release: str | None = None, depth: int = 3, limit: int = 20) -> FlowList:
        """Entry points (route handlers, topic consumers, main functions) and what each one calls."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
        items, truncated = await graph.flows(depth=depth_ok(depth), limit=min(max(limit, 1), 100), steps=50,
                                             cross_service=True)
        return FlowList(release=graph.sha, flows=items, truncated=truncated)

    @tool
    async def impact(repo: str, symbol: str, release: str | None = None, depth: int = 4) -> Impact:
        """What a change to `symbol` can affect: callers across services, the routes/topics through
        which requests reach it, and tests of it and its callers."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
        uid, start = await service.resolve(graph, symbol)
        found, truncated = await graph.walk(uid, start, upstream=True, depth=depth_ok(depth), limit=200,
                                            types=queries.FLOW_TYPES)
        uids = [uid] + [n.uid for n in graph.last_walk]
        return Impact(release=graph.sha, symbol=start, callers=found, entry_points=await graph.entry_points_of(uids),
                      tests=await graph.tests_of(uids, limit=200), truncated=truncated)

    @tool
    async def changes(repo: str, from_release: str, to_release: str | None = None, kind: str | None = None,
                      limit: int = 200) -> ChangeList:
        """Symbols added, removed or modified (code changed) between two releases."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, to_release)
            repo_row = await service.find_repo(session, repo)
        from_sha = await queries.resolve_release(driver, str(repo_row.id), from_release)
        if from_sha is None:
            raise ToolError(f"release {from_release!r} of {repo} is not in the graph")
        items, truncated = await graph.changes(from_sha, kind=kind, limit=min(max(limit, 1), 500))
        return ChangeList(from_release=from_sha, to_release=graph.sha, items=items, truncated=truncated)

    @tool
    async def read_source(repo: str, symbol: str | None = None, path: str | None = None, start: int = 1,
                          end: int | None = None, release: str | None = None) -> SourceLines:
        """Source of a symbol (or lines of a file the graph knows) exactly as it was in the release."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
            return await service.read_source(session, graph, settings, symbol=symbol, path=path,
                                             start=max(start, 1), end=end)

    @tool
    async def search_code(repo: str, query: str, release: str | None = None, limit: int = 10) -> SearchResults:
        """Semantic search: symbols whose code is closest in meaning to `query` (e.g. "charge the
        customer's card"), in that release."""
        async with session_factory() as session:
            graph = await service.reader(session, driver, repo, release)
        return await service.search_code(graph, embedder, query, min(max(limit, 1), 50))

    return server


class BearerAuth:
    """ASGI middleware: 401 unless `Authorization: Bearer <token>`. Records a short fingerprint of
    the token (never the token) as the audit log's client id."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()
        self.fingerprint = hashlib.sha256(token.encode()).hexdigest()[:8]

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            given = dict(scope.get("headers") or []).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b'{"error": "unauthorized"}'})
                return
            client_id.set(f"token:{self.fingerprint}")
        await self.app(scope, receive, send)


def main() -> int:
    import asyncio

    import uvicorn

    from rca.db.session import make_engine, make_session_factory
    from rca.graph.driver import make_driver
    from rca.graph.embeddings import make_embedder
    from rca.logging_setup import configure_logging

    try:
        settings = get_settings()
    except ConfigError as e:
        print(e, file=sys.stderr)
        return 1
    if settings.mcp_token is None or len(settings.mcp_token.get_secret_value()) < 16:
        print("Set MCP_TOKEN (at least 16 characters) to start the MCP server.", file=sys.stderr)
        return 1
    configure_logging(settings.log_level)
    engine = make_engine(settings)
    driver = make_driver(settings)
    server = build_server(make_session_factory(engine), driver, settings, make_embedder(settings), Audit(AUDIT_FILE))
    app = BearerAuth(server.streamable_http_app(host=settings.mcp_host), settings.mcp_token.get_secret_value())
    logger.info("mcp server starting", url=f"http://{settings.mcp_host}:{settings.mcp_port}/mcp")
    try:
        uvicorn.run(app, host=settings.mcp_host, port=settings.mcp_port, log_config=None)
    finally:
        async def close() -> None:
            await driver.close()
            await engine.dispose()

        asyncio.run(close())
    return 0


if __name__ == "__main__":
    sys.exit(main())
