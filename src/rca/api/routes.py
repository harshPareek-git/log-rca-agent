"""HTTP routes. Thin: validate input, call rca.core, turn core errors into status codes."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from rca.config import Settings
from rca.core import analysis, log_reader
from rca.core.models import RCARequest, RCAResponse

MISSING_LOG = "Log file not found. Run: uv run python scripts/gen_logs.py"

router = APIRouter()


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
    """One session per request, closed afterwards. Routes commit explicitly when they write."""
    async with request.app.state.session_factory() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db_session)]


@router.get("/health")
async def health():
    return {"status": "ok"}


@router.get("/logs/search")
def search_logs(
    log_file: LogFile,
    q: Annotated[str, Query(min_length=1, description="Text to find, case-insensitive")],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
):
    matches = log_reader.search(q, path=log_file, limit=limit)
    return {"query": q, "count": len(matches), "matches": matches}


@router.post("/rca", response_model=RCAResponse)
def root_cause_analysis(request: RCARequest, settings: AppSettings, _log_file: LogFile):
    """Ask the LLM for the root cause of what happened between start and end."""
    try:
        return analysis.analyze(request.start, request.end, settings=settings)
    except analysis.NoLogsInWindow as e:
        raise HTTPException(404, str(e))
    except log_reader.WindowTooLarge as e:
        raise HTTPException(422, str(e))
    except analysis.RCAFailed as e:
        raise HTTPException(502, str(e))
