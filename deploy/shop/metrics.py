"""The shop of one release, plus Prometheus metrics. Imports that release's app.py unchanged and
wraps it, so every image measures the same way:

    http_requests_total{method, route, status}          counter
    http_request_duration_seconds{method, route}        histogram
    shop_build_info{version}                            1

`route` is the route template ("/checkout"), never the raw path, so it stays low-cardinality.
"""

import os
import time
from collections.abc import Awaitable, Callable

from app import app
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.requests import Request
from starlette.responses import Response

REQUESTS = Counter("http_requests_total", "HTTP requests handled", ["method", "route", "status"])
LATENCY = Histogram("http_request_duration_seconds", "Time to handle an HTTP request", ["method", "route"],
                    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0))
BUILD = Gauge("shop_build_info", "The release this process runs", ["version"])
BUILD.labels(os.environ.get("SHOP_VERSION", "dev")).set(1)


@app.middleware("http")
async def measure(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    if request.url.path == "/metrics":
        return await call_next(request)
    started = time.perf_counter()
    status = 500  # an exception that escapes is a 500 to the client
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = getattr(request.scope.get("route"), "path", "unmatched")
        REQUESTS.labels(request.method, route, str(status)).inc()
        LATENCY.labels(request.method, route).observe(time.perf_counter() - started)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
