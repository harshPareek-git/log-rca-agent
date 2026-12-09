"""HTTP routes. Thin: validate input, call rca.core, turn core errors into status codes."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from rca.api.deps import AppSettings, LogFile
from rca.core import analysis, log_reader
from rca.core.models import RCARequest, RCAResponse

router = APIRouter()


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
