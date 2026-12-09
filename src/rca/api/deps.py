"""FastAPI dependencies shared by the routers. A route asks for one by type, e.g.
`session: DbSession`, and FastAPI calls the function and passes in the result."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from rca.config import Settings

MISSING_LOG = "Log file not found. Run: uv run python scripts/gen_logs.py"


def get_app_settings(request: Request) -> Settings:
    """The settings this app was created with (see create_app)."""
    return request.app.state.settings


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
