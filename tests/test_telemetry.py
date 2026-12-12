"""Traces and metrics: a span per request (continuing the caller's trace), and one investigation
as one trace (investigation -> LLM turns and tool calls), plus the Prometheus counters."""

import uuid

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY
from test_evals import evaldb, v2_case  # noqa: F401  (evaldb is a fixture)

from rca.api.deps import get_db_session
from rca.api.factory import create_app
from rca.config import Settings
from rca.evals.runner import run_case
from rca.telemetry import setup_tracing

pytestmark = pytest.mark.anyio
EXPORTER = InMemorySpanExporter()


@pytest.fixture
def spans():
    setup_tracing("rca-test", None, exporter=EXPORTER)  # once per process; later calls keep it
    EXPORTER.clear()

    def finished():
        trace.get_tracer_provider().force_flush()
        return EXPORTER.get_finished_spans()

    return finished


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def test_a_request_is_a_span_and_counted(spans, db_session):
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    route = {"method": "GET", "route": "/incidents/{incident_id}", "status": "404"}
    before = metric("rca_http_requests_total", **route)
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get(f"/incidents/{uuid.uuid4()}",
                             headers={"traceparent": f"00-{trace_id}-00f067aa0ba902b7-01"})
        assert r.status_code == 404
        exposed = (await client.get("/metrics")).text
    servers = [s for s in spans() if s.kind is SpanKind.SERVER]  # FastAPI's own, one per request
    assert [s.name for s in servers] == ["GET /incidents/{incident_id}", "GET /metrics"]  # templates, not ids
    request = servers[0]
    assert format(request.context.trace_id, "032x") == trace_id  # continues the caller's trace
    assert request.attributes["rca.request_id"] == r.headers["X-Request-ID"]
    assert metric("rca_http_requests_total", **route) == before + 1
    assert 'rca_http_requests_total{method="GET",route="/incidents/{incident_id}",status="404"}' in exposed


async def test_an_investigation_is_one_trace(spans, evaldb):  # noqa: F811
    settings, factory, driver = evaldb
    blame_before = metric("rca_tool_calls_total", tool="blame", outcome="ok")
    done_before = metric("rca_investigations_total", status="done")
    score = await run_case(v2_case(), "heuristic", settings, factory, driver)
    finished = spans()
    [root] = [s for s in finished if s.name == "investigation"]
    assert root.attributes["rca.status"] == "done" and root.attributes["rca.replay"] is True
    in_trace = [s for s in finished if s.context.trace_id == root.context.trace_id]
    children = [s for s in in_trace if s.parent is not None and s.parent.span_id == root.context.span_id]
    tools = [s for s in in_trace if s.name.startswith("tool ")]  # under the SDK tool runner's own spans
    assert len(tools) == score.tool_calls == 8
    blame = next(s for s in tools if s.name == "tool blame")
    assert blame.attributes["gen_ai.tool.name"] == "blame" and blame.attributes["rca.evidence_id"].startswith("E")
    turns = [s for s in children if s.name == "llm.turn"]
    assert [t.attributes["rca.turn"] for t in turns] == [1, 2, 3, 4, -1]  # four turns, then the report
    assert all("gen_ai.usage.input_tokens" in t.attributes and "rca.cost_usd" in t.attributes for t in turns)
    assert metric("rca_tool_calls_total", tool="blame", outcome="ok") == blame_before + 1
    assert metric("rca_investigations_total", status="done") == done_before + 1
