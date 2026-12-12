"""Kubernetes probes. Both are outside the sign-in (rca.api.auth.OPEN_PATHS).

GET /healthz -> 200 while the process can serve requests (liveness: restart me if this fails)
GET /readyz  -> 200 when Postgres, Redis and Neo4j answer; 503 and which one failed otherwise
               (readiness: send me no traffic until this passes; never restarts the pod)
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from rca.api.deps import get_job_queue

logger = structlog.get_logger(__name__)
router = APIRouter(include_in_schema=False)

CHECK_TIMEOUT_S = 2.0  # each check; the probe's own timeout should be a little longer than all of them


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    state = request.app.state

    async def postgres() -> None:
        async with state.session_factory() as session:
            await session.execute(text("SELECT 1"))

    async def redis() -> None:
        queue = await get_job_queue(request)
        await queue.ping()

    async def neo4j() -> None:
        await state.neo4j.verify_connectivity()

    checks: dict[str, Callable[[], Awaitable[None]]] = {"postgres": postgres, "redis": redis, "neo4j": neo4j}
    results = await asyncio.gather(*(_check(name, fn) for name, fn in checks.items()))
    body: dict[str, Any] = dict(zip(checks, results, strict=True))
    ready = all(r == "ok" for r in results)
    status = "ready" if ready else "not ready"
    return JSONResponse({"status": status, "checks": body}, status_code=200 if ready else 503)


async def _check(name: str, fn: Callable[[], Awaitable[None]]) -> str:
    try:
        await asyncio.wait_for(fn(), CHECK_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 - any failure means "not ready", never a 500
        logger.warning("readiness check failed", check=name, error=e.__class__.__name__)
        return f"failed: {e.__class__.__name__}"
    return "ok"
