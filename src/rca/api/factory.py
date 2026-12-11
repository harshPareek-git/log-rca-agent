"""App factory. Importing this module has no side effects; tests build apps from here."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from rca.api.incidents import router as incidents_router
from rca.api.middleware import request_context
from rca.api.repos import router as repos_router
from rca.api.routes import router
from rca.config import Settings, get_settings
from rca.db.session import make_engine, make_session_factory
from rca.logging_setup import configure_logging

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Runs once around the app's whole life: before the first request and after the last."""
    engine = make_engine(app.state.settings)  # lazy: no connection is opened until first use
    app.state.db_engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.job_queue = None  # arq Redis pool, opened on first use (see deps.get_job_queue)
    app.state.job_queue_lock = asyncio.Lock()
    logger.info("app started", env=app.state.settings.env)
    try:
        yield
    finally:
        await engine.dispose()  # close pooled connections cleanly
        if app.state.job_queue is not None:
            await app.state.job_queue.aclose()
        logger.info("app stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a new app. Without settings, reads env / .env now, so a missing setting
    stops startup with a ConfigError instead of failing on the first request."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(title="Log RCA Agent", lifespan=lifespan)
    app.state.settings = settings
    app.middleware("http")(request_context)
    app.include_router(router)
    app.include_router(incidents_router)
    app.include_router(repos_router)
    return app
