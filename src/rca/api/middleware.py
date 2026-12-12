"""Per-request context: a request_id on every log line, on the response and on the request's
trace span, and the request metrics."""

import re
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import Request, Response
from opentelemetry import trace

from rca.telemetry import HTTP_REQUESTS, HTTP_SECONDS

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
    # FastAPI's own telemetry opens the request's server span (continuing a caller's `traceparent`);
    # it is the current span here. Add the request id, so a trace and its log lines can be matched.
    trace.get_current_span().set_attribute("rca.request_id", request_id)
    try:
        response = await call_next(request)
    except Exception:
        logger.exception("request failed", duration_ms=_ms_since(started))
        _observe(request, 500, started)
        raise

    response.headers[REQUEST_ID_HEADER] = request_id
    _observe(request, response.status_code, started)
    logger.info("request finished", status=response.status_code, duration_ms=_ms_since(started))
    return response


def _route(request: Request) -> str:
    """The matched route's template; unmatched paths share one label, so a scan can't blow up the metrics."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else "unmatched"


def _observe(request: Request, status: int, started: float) -> None:
    route = _route(request)
    HTTP_REQUESTS.labels(method=request.method, route=route, status=str(status)).inc()
    HTTP_SECONDS.labels(method=request.method, route=route).observe(time.perf_counter() - started)


def _ms_since(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)
