"""App factory. Importing this module has no side effects; tests build apps from here."""

from fastapi import FastAPI

from rca.api.routes import router
from rca.config import Settings, get_settings


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build a new app. Without settings, reads env / .env now, so a missing setting
    stops startup with a ConfigError instead of failing on the first request."""
    settings = settings or get_settings()
    app = FastAPI(title="Log RCA Agent")
    app.state.settings = settings
    app.include_router(router)
    return app
