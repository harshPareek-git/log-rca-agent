"""Traces (OpenTelemetry) and metrics (Prometheus).

Traces: one span per HTTP request, per investigation, per LLM turn (tokens and cost as
attributes) and per tool call (evidence id, error). They are exported over OTLP/HTTP when
OTEL_EXPORTER_OTLP_ENDPOINT is set, e.g. to Jaeger in deploy/docker-compose.yml; otherwise
tracing costs nothing. Span attributes hold ids, names, counts and costs, never log lines or tool
output.

Metrics: the API serves /metrics. Investigations run in the worker, which serves its own on
WORKER_METRICS_PORT. Both use the same metric names; Prometheus labels them by `job`.
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.trace import Span, Status, StatusCode
from prometheus_client import Counter, Histogram

tracer = trace.get_tracer("rca")
_configured = False

# --- metrics -----------------------------------------------------------------------------------

HTTP_REQUESTS = Counter("rca_http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_SECONDS = Histogram("rca_http_request_seconds", "HTTP request duration", ["method", "route"])
INVESTIGATIONS = Counter("rca_investigations_total", "Finished investigations", ["status"])
INVESTIGATION_SECONDS = Histogram("rca_investigation_seconds", "Investigation wall time",
                                  buckets=(5, 15, 30, 60, 120, 300, 600, 900, 1800, 3600))
INVESTIGATION_COST = Histogram("rca_investigation_cost_usd", "Cost of one investigation",
                               buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10))
COST_TOTAL = Counter("rca_llm_cost_usd_total", "Money spent on the model")
LLM_TOKENS = Counter("rca_llm_tokens_total", "Model tokens", ["kind"])
TOOL_CALLS = Counter("rca_tool_calls_total", "Agent tool calls", ["tool", "outcome"])
TOOL_SECONDS = Histogram("rca_tool_call_seconds", "Agent tool call duration", ["tool"])


# --- tracing -----------------------------------------------------------------------------------


def setup_tracing(service_name: str, endpoint: str | None, exporter: SpanExporter | None = None) -> bool:
    """Install the global tracer provider once per process. With neither an endpoint nor an
    exporter, the API's no-op tracer stays. Returns whether spans are exported."""
    global _configured
    if _configured or (endpoint is None and exporter is None):
        return _configured
    if exporter is None and endpoint is not None:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")
    assert exporter is not None
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _configured = True
    return True


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """A span around a block; an exception marks it as an error (and is re-raised)."""
    with tracer.start_as_current_span(name, attributes=_clean(attributes), record_exception=True) as s:
        yield s


def _clean(attributes: dict[str, Any]) -> dict[str, Any]:
    return {k: v if isinstance(v, bool | int | float | str) else str(v) for k, v in attributes.items()
            if v is not None}


def llm_turn(model: str, usage: dict[str, int], cost_usd: float, stop_reason: str | None, started_ns: int,
             turn: int) -> None:
    """A finished model turn: the span (backdated to when the request went out) and the token metrics."""
    s = tracer.start_span("llm.turn", start_time=started_ns, attributes=_clean({
        "gen_ai.request.model": model, "gen_ai.usage.input_tokens": usage.get("input_tokens", 0),
        "gen_ai.usage.output_tokens": usage.get("output_tokens", 0),
        "gen_ai.usage.cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
        "gen_ai.usage.cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
        "gen_ai.response.finish_reason": stop_reason, "rca.turn": turn, "rca.cost_usd": round(cost_usd, 6)}))
    s.end()
    for kind, n in usage.items():
        if n:
            LLM_TOKENS.labels(kind=kind).inc(n)
    COST_TOTAL.inc(max(cost_usd, 0.0))


def mark_error(s: Span, message: str) -> None:
    s.set_status(Status(StatusCode.ERROR, message[:200]))


def now_ns() -> int:
    return time.time_ns()
