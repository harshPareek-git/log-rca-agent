from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query

LOG_FILE = Path(__file__).resolve().parent / "logs" / "app.log"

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
        raise HTTPException(404, "Log file not found. Run: uv run python scripts/gen_logs.py")

    needle = q.lower()
    matches = []
    with LOG_FILE.open() as f:
        for line_no, line in enumerate(f, start=1):
            if needle in line.lower():
                matches.append({"line_no": line_no, "text": line.rstrip("\n")})
                if len(matches) == limit:
                    break

    return {"query": q, "count": len(matches), "matches": matches}
