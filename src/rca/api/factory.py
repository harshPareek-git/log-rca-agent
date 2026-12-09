"""App factory. Importing this module has no side effects; tests build apps from here."""

from fastapi import FastAPI

from rca.api.middleware import request_context
from rca.api.routes import router
from rca.config import Settings, get_settings
from rca.logging_setup import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a new app. Without settings, reads env / .env now, so a missing setting
    stops startup with a ConfigError instead of failing on the first request."""
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(title="Log RCA Agent")
    app.state.settings = settings
    app.middleware("http")(request_context)
    app.include_router(router)
    return app
