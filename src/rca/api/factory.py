"""App factory. Importing this module has no side effects; tests build apps from here."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from neo4j.exceptions import DriverError, Neo4jError
from starlette.middleware.sessions import SessionMiddleware

from rca.api.auth import LoginRequired, api_gate, ui_gate
from rca.api.graph import router as graph_router
from rca.api.health import router as health_router
from rca.api.incidents import router as incidents_router
from rca.api.investigations import router as investigations_router
from rca.api.middleware import request_context
from rca.api.oidc import login_redirect
from rca.api.oidc import router as oidc_router
from rca.api.repos import router as repos_router
from rca.api.reviews import router as reviews_router
from rca.api.routes import router
from rca.api.runtime import router as runtime_router
from rca.api.webhooks import router as webhooks_router
from rca.auth import Role
from rca.config import Settings, get_settings
from rca.db.session import make_engine, make_session_factory
from rca.graph.driver import make_driver
from rca.graph.embeddings import make_embedder
from rca.logging_setup import configure_logging
from rca.telemetry import setup_tracing
from rca.ui.routes import STATIC_DIR
from rca.ui.routes import router as ui_router

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Runs once around the app's whole life: before the first request and after the last."""
    engine = make_engine(app.state.settings)  # lazy: no connection is opened until first use
    app.state.db_engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.job_queue = None  # arq Redis pool, opened on first use (see deps.get_job_queue)
    app.state.job_queue_lock = asyncio.Lock()
    app.state.neo4j = make_driver(app.state.settings)  # lazy, like the engine
    app.state.embedder = make_embedder(app.state.settings)  # the model loads on first search
    logger.info("app started", env=app.state.settings.env)
    try:
        yield
    finally:
        await engine.dispose()  # close pooled connections cleanly
        await app.state.neo4j.close()
        if app.state.job_queue is not None:
            await app.state.job_queue.aclose()
        logger.info("app stopped")


def _metrics() -> Response:
    """Prometheus metrics (rca.telemetry): requests, and whatever else this process counted."""
    from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a new app. Without settings, reads env / .env now, so a missing setting
    stops startup with a ConfigError instead of failing on the first request."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    setup_tracing("rca-api", settings.otel_exporter_otlp_endpoint)
    app = FastAPI(title="Log RCA Agent", lifespan=lifespan)
    app.state.settings = settings
    app.middleware("http")(request_context)
    if settings.session_secret:  # the signed-in user's cookie (rca.api.oidc)
        app.add_middleware(SessionMiddleware, secret_key=settings.session_secret.get_secret_value(),
                           session_cookie="rca_session", max_age=settings.session_max_age_s, same_site="lax",
                           https_only=settings.public_base_url.startswith("https://"))
    # With AUTH_REQUIRED: reading needs a viewer; changing needs a reviewer, or an admin for repos and the
    # runtime records (services, deployments). Webhooks check their own secrets; /health and /metrics stay open.
    reviewer_writes, admin_writes = [api_gate(Role.REVIEWER)], [api_gate(Role.ADMIN)]
    app.include_router(router, dependencies=reviewer_writes)
    app.include_router(runtime_router, dependencies=admin_writes)  # before incidents: /incidents/similar wins
    app.include_router(incidents_router, dependencies=reviewer_writes)
    app.include_router(investigations_router, dependencies=reviewer_writes)
    app.include_router(reviews_router, dependencies=reviewer_writes)
    app.include_router(repos_router, dependencies=admin_writes)
    app.include_router(graph_router, dependencies=admin_writes)
    app.include_router(health_router)  # probes: never behind the sign-in
    app.include_router(webhooks_router)
    app.include_router(oidc_router)
    app.include_router(ui_router, dependencies=[Depends(ui_gate)])
    app.add_exception_handler(LoginRequired, login_redirect)
    app.mount("/ui/static", StaticFiles(directory=STATIC_DIR), name="ui-static")
    app.add_api_route("/metrics", _metrics, include_in_schema=False)
    app.add_exception_handler(DriverError, _graph_unavailable)
    app.add_exception_handler(Neo4jError, _graph_unavailable)
    return app


async def _graph_unavailable(request: Request, exc: Exception) -> JSONResponse:
    """Neo4j down or failing: 503 instead of a 500 with a stack trace."""
    logger.error("code graph unavailable", error=exc.__class__.__name__)
    return JSONResponse({"detail": "code graph unavailable"}, status_code=503)
