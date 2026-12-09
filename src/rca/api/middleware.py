"""Per-request context: a request_id on every log line and on the response."""

import re
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response

REQUEST_ID_HEADER = "X-Request-ID"
# Reuse a caller's id (e.g. from a gateway) only if it is short and plain, so it can't inject
# odd characters or huge values into logs and headers. Otherwise make a new one.
_SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")

logger = structlog.get_logger(__name__)


async def request_context(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    incoming = request.headers.get(REQUEST_ID_HEADER, "")
    request_id = incoming if _SAFE_ID.fullmatch(incoming) else uuid.uuid4().hex

    # contextvars are per request (each runs in its own context), and sync endpoints in the
    # thread pool get a copy, so every log line for this request picks up request_id.
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(request_id=request_id)

    started = time.perf_counter()
    # Path only, not the query string: it can carry user data.
    logger.info("request started", method=request.method, path=request.url.path)
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("request failed", duration_ms=_ms_since(started))
        raise

    response.headers[REQUEST_ID_HEADER] = request_id
    logger.info("request finished", status=response.status_code, duration_ms=_ms_since(started))
    return response


def _ms_since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)
