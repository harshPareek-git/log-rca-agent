"""FastAPI dependencies shared by the routers. A route asks for one by type, e.g.
`session: DbSession`, and FastAPI calls the function and passes in the result."""

from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Annotated

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from fastapi import Depends, HTTPException, Request
from neo4j import AsyncDriver
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from rca.config import Settings
from rca.graph.embeddings import Embedder
from rca.jobs import QUEUE_NAME

MISSING_LOG = "Log file not found. Run: uv run python scripts/gen_logs.py"


def get_app_settings(request: Request) -> Settings:
    """The settings this app was created with (see create_app)."""
    settings: Settings = request.app.state.settings  # app.state is untyped; name the type here
    return settings


AppSettings = Annotated[Settings, Depends(get_app_settings)]


def get_log_file(settings: AppSettings) -> Path:
    """settings.log_file; 404 if it doesn't exist."""
    if not settings.log_file.exists():
        raise HTTPException(404, MISSING_LOG)
    return settings.log_file


LogFile = Annotated[Path, Depends(get_log_file)]


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """One session per request, closed afterwards. Routes commit explicitly when they write;
    anything not committed is rolled back when the session closes."""
    async with request.app.state.session_factory() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db_session)]


async def get_job_queue(request: Request) -> ArqRedis:
    """The app's arq connection to Redis, opened on first use (so the app starts even if Redis
    is down; only endpoints that enqueue jobs fail). 503 if Redis can't be reached."""
    state = request.app.state
    async with state.job_queue_lock:  # two first requests at once must not open two pools
        if state.job_queue is None:
            redis_settings = replace(
                RedisSettings.from_dsn(state.settings.redis_url.get_secret_value()),
                conn_retries=1,  # fail in ~1s instead of arq's default ~5s of retries
            )
            try:
                state.job_queue = await create_pool(redis_settings, default_queue_name=QUEUE_NAME)
            except (OSError, RedisError) as e:
                raise HTTPException(503, f"job queue unavailable: {e.__class__.__name__}") from e
    queue: ArqRedis = state.job_queue
    return queue


JobQueue = Annotated[ArqRedis, Depends(get_job_queue)]


async def get_optional_job_queue(request: Request) -> ArqRedis | None:
    """For routes whose enqueue is a side effect: None when Redis can't be reached, or the app has
    no queue set up (its lifespan didn't run, as in tests that skip it)."""
    if getattr(request.app.state, "job_queue_lock", None) is None:
        return None
    try:
        return await get_job_queue(request)
    except HTTPException:
        return None


OptionalJobQueue = Annotated[ArqRedis | None, Depends(get_optional_job_queue)]


def get_graph_driver(request: Request) -> AsyncDriver:
    """The app's Neo4j driver (lazy: connects on the first query)."""
    driver: AsyncDriver = request.app.state.neo4j
    return driver


GraphDriver = Annotated[AsyncDriver, Depends(get_graph_driver)]


def get_optional_graph_driver(request: Request) -> AsyncDriver | None:
    """For routes whose graph write is a side effect: None when the app has no graph driver."""
    driver: AsyncDriver | None = getattr(request.app.state, "neo4j", None)
    return driver


OptionalGraphDriver = Annotated[AsyncDriver | None, Depends(get_optional_graph_driver)]


def get_embedder(request: Request) -> Embedder | None:
    embedder: Embedder | None = request.app.state.embedder
    return embedder


CodeEmbedder = Annotated[Embedder | None, Depends(get_embedder)]
