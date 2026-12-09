"""App factory. Run with: uv run fastapi dev src/rca/api/app.py"""

from pathlib import Path

from fastapi import FastAPI

from rca.api.routes import router
from rca.config import LOG_FILE


def create_app(log_file: Path = LOG_FILE) -> FastAPI:
    """Build a new app. Tests can pass their own log_file instead of the committed fixture."""
    app = FastAPI(title="Log RCA Agent")
    app.state.log_file = log_file
    app.include_router(router)
    return app


app = create_app()  # the instance `fastapi dev` / uvicorn serve
