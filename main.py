from typing import Annotated

from fastapi import FastAPI, HTTPException, Query

import rca
from log_reader import LOG_FILE, WindowTooLarge
from models import RCARequest, RCAResponse

MISSING_LOG = "Log file not found. Run: uv run python scripts/gen_logs.py"

app = FastAPI()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/logs/search")
def search_logs(
    q: Annotated[str, Query(min_length=1, description="Text to find, case-insensitive")],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
):
    if not LOG_FILE.exists():
        raise HTTPException(404, MISSING_LOG)

    needle = q.lower()
    matches = []
    with LOG_FILE.open() as f:
        for line_no, line in enumerate(f, start=1):
            if needle in line.lower():
                matches.append({"line_no": line_no, "text": line.rstrip("\n")})
                if len(matches) == limit:
                    break

    return {"query": q, "count": len(matches), "matches": matches}


@app.post("/rca", response_model=RCAResponse)
def root_cause_analysis(request: RCARequest):
    """Ask the LLM for the root cause of what happened between start and end."""
    if not LOG_FILE.exists():
        raise HTTPException(404, MISSING_LOG)
    try:
        return rca.analyze(request.start, request.end)
    except rca.NoLogsInWindow as e:
        raise HTTPException(404, str(e))
    except WindowTooLarge as e:
        raise HTTPException(422, str(e))
    except rca.RCAFailed as e:
        raise HTTPException(502, str(e))
