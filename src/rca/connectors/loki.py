"""Loki: log lines for a LogQL query over a time window.

    async with LokiClient.from_settings(settings) as loki:
        result = await loki.query_range('{service="shop"} |= "ERROR"', start, end, limit=200)

Bounded: a window longer than `max_window` or a limit above `max_lines` is rejected before
anything is sent (QueryRejected); each request has a timeout and is retried on transient
failures (UpstreamError when it still fails). Only log queries (a `{...}` stream selector, with
optional filters) are allowed: metric queries belong to Prometheus.
"""

from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel

from rca.config import Settings
from rca.connectors.http import QueryRejected, UpstreamError, request_json

MAX_QUERY_CHARS = 4000
DEFAULT_LIMIT = 1000


class LogLine(BaseModel):
    timestamp: datetime  # UTC, from Loki's nanosecond timestamp
    line: str
    labels: dict[str, str]  # the stream's labels, e.g. {"service": "shop", "level": "ERROR"}


class LogQueryResult(BaseModel):
    query: str
    start: datetime
    end: datetime
    limit: int
    direction: Literal["backward", "forward"]
    lines: list[LogLine]  # newest first for backward, oldest first for forward
    truncated: bool  # the limit was reached: there may be more lines in the window


def _ns(t: datetime) -> str:
    return str(int(t.timestamp() * 1_000_000_000))


def _from_ns(ns: str) -> datetime:
    return datetime.fromtimestamp(int(ns) / 1_000_000_000, tz=UTC)


class LokiClient:
    def __init__(self, base_url: str, *, timeout_s: float = 10.0, retries: int = 2,
                 max_window: timedelta = timedelta(hours=6), max_lines: int = 5000,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.retries = retries
        self.max_window = max_window
        self.max_lines = max_lines
        self._client = httpx.AsyncClient(base_url=self.base_url, timeout=timeout_s, transport=transport)

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> Self:
        options: dict[str, Any] = {"timeout_s": settings.loki_timeout_s,
                                   "max_window": timedelta(minutes=settings.loki_max_window_minutes),
                                   "max_lines": settings.loki_max_lines, **kwargs}  # the caller's win
        return cls(settings.loki_url, **options)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def check(self, logql: str, start: datetime, end: datetime, limit: int) -> str:
        """The query, stripped, if it is within the caps; else QueryRejected."""
        logql = logql.strip()
        if not logql.startswith("{"):
            raise QueryRejected("only log queries are allowed: start with a stream selector, e.g. {service=\"shop\"}")
        if len(logql) > MAX_QUERY_CHARS:
            raise QueryRejected(f"query is longer than {MAX_QUERY_CHARS} characters")
        if start.tzinfo is None or end.tzinfo is None:
            raise QueryRejected("start and end need a timezone")
        if end <= start:
            raise QueryRejected("end must be after start")
        if end - start > self.max_window:
            raise QueryRejected(f"window {end - start} is longer than the {self.max_window} cap; narrow it")
        if not 1 <= limit <= self.max_lines:
            raise QueryRejected(f"limit must be 1..{self.max_lines}")
        return logql

    async def query_range(self, logql: str, start: datetime, end: datetime, limit: int | None = None,
                          direction: Literal["backward", "forward"] = "backward") -> LogQueryResult:
        """Lines matching `logql` in [start, end]; limit defaults to min(1000, max_lines)."""
        limit = min(DEFAULT_LIMIT, self.max_lines) if limit is None else limit
        logql = self.check(logql, start, end, limit)
        body = await request_json(
            self._client, "GET", "/loki/api/v1/query_range", what="loki query_range", retries=self.retries,
            params={"query": logql, "start": _ns(start), "end": _ns(end), "limit": limit, "direction": direction})
        data = body.get("data", {}) if isinstance(body, dict) else {}
        if data.get("resultType") != "streams":
            raise UpstreamError(f"loki query_range: expected streams, got {data.get('resultType')!r}")
        lines = [LogLine(timestamp=_from_ns(ts), line=text, labels=stream.get("stream", {}))
                 for stream in data.get("result", []) for ts, text in stream.get("values", [])]
        lines.sort(key=lambda entry: entry.timestamp, reverse=direction == "backward")
        lines = lines[:limit]
        return LogQueryResult(query=logql, start=start, end=end, limit=limit, direction=direction, lines=lines,
                              truncated=len(lines) >= limit)

    async def label_values(self, label: str, start: datetime, end: datetime) -> list[str]:
        """Values a label had in the window, e.g. every `service` that logged."""
        if end - start > self.max_window or end <= start:
            raise QueryRejected(f"window must be positive and at most {self.max_window}")
        body = await request_json(self._client, "GET", f"/loki/api/v1/label/{label}/values",
                                  what="loki label values", retries=self.retries,
                                  params={"start": _ns(start), "end": _ns(end)})
        values = body.get("data", []) if isinstance(body, dict) else []
        return sorted(str(v) for v in values)
