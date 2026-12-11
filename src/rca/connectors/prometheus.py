"""Prometheus: metric series for a PromQL query, and a service's health at a glance.

    async with PrometheusClient.from_settings(settings) as prom:
        health = await prom.service_health("shop", start, end)
        health.error_pct.max, health.p99_seconds.latest, health.request_rate.series

Bounded like the other connectors: a window longer than `max_window`, or a step so small the
query would return more than `max_points` points per series, is rejected before anything is sent;
results with more than `max_series` series are cut (and say so).

service_health() reads the RED metrics the shop exposes (deploy/shop/metrics.py), with the
`service` label the scrape adds:
    http_requests_total{service, method, route, status}
    http_request_duration_seconds_bucket{service, method, route, le}
"""

import math
import re
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Self

import httpx
from pydantic import BaseModel

from rca.config import Settings
from rca.connectors.http import QueryRejected, UpstreamError, request_json

MAX_QUERY_CHARS = 4000
MIN_STEP = timedelta(seconds=5)  # the scrape interval: a finer step only repeats samples
LABEL_VALUE = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")  # what may go inside a PromQL label matcher


class Sample(BaseModel):
    timestamp: datetime
    value: float  # NaN when Prometheus has no value (e.g. 0/0)


class Series(BaseModel):
    labels: dict[str, str]
    samples: list[Sample]


class RangeResult(BaseModel):
    query: str
    start: datetime
    end: datetime
    step_seconds: float
    series: list[Series]
    truncated: bool  # more than max_series series came back; only the first max_series are here


class Signal(BaseModel):
    """One health signal over the window: the series, and what to read off it."""

    query: str
    series: list[Sample]
    latest: float | None  # the last real value in the window
    max: float | None
    mean: float | None


class ServiceHealth(BaseModel):
    service: str
    start: datetime
    end: datetime
    step_seconds: float
    request_rate: Signal  # requests per second
    error_pct: Signal  # share of requests answered 5xx, in percent
    p99_seconds: Signal  # 99th percentile request duration


def _float(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        return math.nan


def _signal(query: str, result: RangeResult) -> Signal:
    samples = result.series[0].samples if result.series else []
    real = [s.value for s in samples if not math.isnan(s.value)]
    return Signal(query=query, series=samples, latest=real[-1] if real else None, max=max(real) if real else None,
                  mean=sum(real) / len(real) if real else None)


class PrometheusClient:
    def __init__(self, base_url: str, *, timeout_s: float = 10.0, retries: int = 2,
                 max_window: timedelta = timedelta(days=1), max_points: int = 1100, max_series: int = 200,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.retries = retries
        self.max_window = max_window
        self.max_points = max_points
        self.max_series = max_series
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=timeout_s, transport=transport)

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> Self:
        options: dict[str, Any] = {"timeout_s": settings.prometheus_timeout_s,
                                   "max_window": timedelta(minutes=settings.prometheus_max_window_minutes),
                                   **kwargs}  # the caller's win
        return cls(settings.prometheus_url, **options)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def plan(self, promql: str, start: datetime, end: datetime, step: timedelta | None) -> tuple[str, timedelta]:
        """The query (stripped) and step to use, or QueryRejected. No step: the finest step that
        keeps the series within max_points (never below the scrape interval)."""
        promql = promql.strip()
        if not promql:
            raise QueryRejected("empty query")
        if len(promql) > MAX_QUERY_CHARS:
            raise QueryRejected(f"query is longer than {MAX_QUERY_CHARS} characters")
        if start.tzinfo is None or end.tzinfo is None:
            raise QueryRejected("start and end need a timezone")
        if end <= start:
            raise QueryRejected("end must be after start")
        window = end - start
        if window > self.max_window:
            raise QueryRejected(f"window {window} is longer than the {self.max_window} cap; narrow it")
        if step is None:
            step = max(MIN_STEP, timedelta(seconds=math.ceil(window.total_seconds() / (self.max_points - 1))))
        if step <= timedelta(0):
            raise QueryRejected("step must be positive")
        if window / step + 1 > self.max_points:
            raise QueryRejected(f"step {step} gives more than {self.max_points} points; use a larger step")
        return promql, step

    async def query_range(self, promql: str, start: datetime, end: datetime,
                          step: timedelta | None = None) -> RangeResult:
        promql, step = self.plan(promql, start, end, step)
        body = await request_json(
            self._client, "GET", "/api/v1/query_range", what="prometheus query_range", retries=self.retries,
            params={"query": promql, "start": start.timestamp(), "end": end.timestamp(),
                    "step": step.total_seconds()})
        data = body.get("data", {}) if isinstance(body, dict) else {}
        if data.get("resultType") != "matrix":
            raise UpstreamError(f"prometheus query_range: expected a matrix, got {data.get('resultType')!r}")
        raw = data.get("result", [])
        series = [Series(labels=item.get("metric", {}),
                         samples=[Sample(timestamp=datetime.fromtimestamp(float(t), tz=UTC), value=_float(v))
                                  for t, v in item.get("values", [])])
                  for item in raw[:self.max_series]]
        return RangeResult(query=promql, start=start, end=end, step_seconds=step.total_seconds(), series=series,
                           truncated=len(raw) > self.max_series)

    async def query(self, promql: str, at: datetime | None = None) -> list[tuple[dict[str, str], float]]:
        """An instant query: (labels, value) per series."""
        promql = promql.strip()
        if not promql or len(promql) > MAX_QUERY_CHARS:
            raise QueryRejected(f"query must be 1..{MAX_QUERY_CHARS} characters")
        params: dict[str, Any] = {"query": promql}
        if at is not None:
            params["time"] = at.timestamp()
        body = await request_json(self._client, "GET", "/api/v1/query", what="prometheus query",
                                  retries=self.retries, params=params)
        data = body.get("data", {}) if isinstance(body, dict) else {}
        if data.get("resultType") != "vector":
            raise UpstreamError(f"prometheus query: expected a vector, got {data.get('resultType')!r}")
        return [(item.get("metric", {}), _float(item["value"][1])) for item in data.get("result", [])][:self.max_series]

    async def service_health(self, service: str, start: datetime, end: datetime, step: timedelta | None = None,
                             rate_window: str = "1m") -> ServiceHealth:
        """Request rate, error percentage (5xx) and p99 latency of one service over the window."""
        if not LABEL_VALUE.match(service):
            raise QueryRejected("service must be 1-100 letters, digits or _.:-")
        if not re.fullmatch(r"\d{1,4}[smh]", rate_window):
            raise QueryRejected("rate_window must look like 30s, 1m or 5m")
        sel = f'service="{service}"'
        total = f"sum(rate(http_requests_total{{{sel}}}[{rate_window}]))"
        queries = {
            "request_rate": total,
            # `or vector(0)`: no 5xx series at all means 0 errors, not "no data"
            "error_pct": f'100 * (sum(rate(http_requests_total{{{sel},status=~"5.."}}[{rate_window}])) '
                         f"or vector(0)) / {total}",
            "p99_seconds": f"histogram_quantile(0.99, sum by (le) "
                           f"(rate(http_request_duration_seconds_bucket{{{sel}}}[{rate_window}])))",
        }
        _, step = self.plan(total, start, end, step)
        signals = {name: _signal(q, await self.query_range(q, start, end, step)) for name, q in queries.items()}
        return ServiceHealth(service=service, start=start, end=end, step_seconds=step.total_seconds(), **signals)
