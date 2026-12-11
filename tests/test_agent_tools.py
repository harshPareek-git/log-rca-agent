"""Each investigator tool against a mocked connector: Prometheus and Kubernetes over httpx mock
transports, the code graph as a fake MCP client, git on a throwaway repo. No database: the
evidence store is a stub that runs the tool and renders its output."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from gitutil import commit, git, make_repo
from test_k8s import api  # noqa: F401  (fixture: a K8sClient on a fake API server)

from rca.agent.codegraph import CodeGraph
from rca.agent.evidence import ToolError
from rca.agent.tools import (
    ToolContext,
    blame_impl,
    build_tools,
    changes_between_impl,
    code_search_impl,
    get_diff_impl,
    get_symbol_impl,
    graph_neighbors_impl,
    k8s_events_impl,
    query_metric_impl,
    rollout_history_impl,
    service_health_impl,
)
from rca.connectors.prometheus import PrometheusClient

pytestmark = pytest.mark.anyio
START = datetime(2026, 12, 11, 9, 20, tzinfo=UTC)


class StubStore:
    """Runs the tool like EvidenceStore.call, without a database."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool, args, fn):
        self.calls.append((tool, args))
        try:
            return f"[E{len(self.calls)}] {tool}\n{json.dumps(await fn(), default=str)}"
        except ToolError as e:
            return f"[E{len(self.calls)}] {tool}\nToolError: {e}"


def context(**kwargs: Any) -> ToolContext:
    return ToolContext(store=StubStore(), service="shop", started_at=START, **kwargs)  # type: ignore[arg-type]


def prometheus(seen: list[httpx.Request]) -> PrometheusClient:
    def handler(request):
        seen.append(request)
        start, step = float(request.url.params["start"]), float(request.url.params["step"])
        values = [[start + i * step, str(i % 7 if "5.." not in request.url.params["query"] else 0)]
                  for i in range(100)]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": {"route": "/checkout"}, "values": values}]}})

    return PrometheusClient("http://prom.test", transport=httpx.MockTransport(handler), timeout_s=1, retries=0)


async def test_query_metric_summarises_and_downsamples():
    seen: list[httpx.Request] = []
    async with prometheus(seen) as prom:
        out = await query_metric_impl(context(prom=prom), "sum(rate(http_requests_total[1m]))", 10, 5)
    [series] = out["series"]
    assert series["labels"] == {"route": "/checkout"} and (series["min"], series["max"]) == (0, 6)
    assert len(series["points"]) == 30 and series["points"][-1][1] == 99 % 7  # the last sample is kept
    assert float(seen[0].url.params["start"]) == (START - timedelta(minutes=10)).timestamp()
    assert float(seen[0].url.params["end"]) == (START + timedelta(minutes=5)).timestamp()


async def test_service_health_defaults_to_the_incident_service():
    seen: list[httpx.Request] = []
    async with prometheus(seen) as prom:
        out = await service_health_impl(context(prom=prom), None, 30, 30)
    assert out["service"] == "shop" and set(out) >= {"request_rate_per_s", "error_pct_5xx", "p99_seconds"}
    assert all('service="shop"' in r.url.params["query"] for r in seen) and len(seen) == 3
    assert len(out["error_pct_5xx"]["points"]) <= 30


async def test_metric_tools_say_when_prometheus_is_missing():
    with pytest.raises(ToolError, match="Prometheus is not configured"):
        await query_metric_impl(context(), "up", 5, 5)
    with pytest.raises(ToolError, match=">= 0"):
        await service_health_impl(context(prom=object()), None, -1, 5)


async def test_k8s_events_in_the_window(api):  # noqa: F811
    async with api:
        out = await k8s_events_impl(context(k8s=api), 30, 10, None, False)
        await k8s_events_impl(context(k8s=api), 30, 10, "shop-a-1", True)
        selector = api.requests[-1].url.params["fieldSelector"]
        earlier = await k8s_events_impl(context(k8s=api), 30, 0, None, False)
    # 09:00 is 20 minutes before the start (in), 09:25 within 10 minutes after (in), Dec 1 (out)
    assert [(e["reason"], e["object"]) for e in out["events"]] == [
        ("BackOff", "Pod/shop-a-1"), ("ScalingReplicaSet", "Deployment/shop")]
    assert selector == "involvedObject.name=shop-a-1,type=Warning"
    assert [e["reason"] for e in earlier["events"]] == ["ScalingReplicaSet"]  # 09:25 is after the window


async def test_rollout_history_of_the_service(api):  # noqa: F811
    async with api:
        out = await rollout_history_impl(context(k8s=api), None)
    assert out["deployment"] == "shop"
    assert [(r["revision"], r["tags"], r["current"]) for r in out["revisions"]] == [(1, ["v1"], False),
                                                                                   (2, ["v2"], True)]
    with pytest.raises(ToolError, match="Kubernetes"):
        await rollout_history_impl(context(), None)


class FakeMCP:
    """Plays the MCP client: records calls, answers like the server (structured content or an error)."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers, self.calls = answers, []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        answer = self.answers.get(name)
        if isinstance(answer, Exception):
            return SimpleNamespace(is_error=True, structured_content=None,
                                   content=[SimpleNamespace(text=f"Error executing tool {name}: {answer}")])
        wrapped = answer if isinstance(answer, dict) else {"result": answer}
        return SimpleNamespace(is_error=False, structured_content=wrapped,
                               content=[SimpleNamespace(text=json.dumps(answer))])


def code_ctx(answers: dict[str, Any]) -> tuple[ToolContext, FakeMCP]:
    mcp = FakeMCP(answers)
    return context(code=CodeGraph(mcp), repo_name="shop", release_sha="abc123"), mcp


async def test_code_search_semantic_and_by_name():
    ctx, mcp = code_ctx({"search_code": {"release": "abc123", "model": "m", "items": [{"score": 0.9}]},
                         "find_symbol": [{"qualname": "app.charge_card", "kind": "function"}]})
    assert (await code_search_impl(ctx, "charge the card", "semantic", None, 99))["items"] == [{"score": 0.9}]
    assert await code_search_impl(ctx, "charge_card", "name", "shop-v1", 5) == [
        {"qualname": "app.charge_card", "kind": "function"}]  # a wrapped list comes back unwrapped
    assert mcp.calls == [("search_code", {"repo": "shop", "query": "charge the card", "release": "abc123",
                                          "limit": 20}),
                         ("find_symbol", {"repo": "shop", "query": "charge_card", "release": "shop-v1", "limit": 5})]
    with pytest.raises(ToolError, match="mode"):
        await code_search_impl(ctx, "x", "regex", None, 5)


async def test_get_symbol_by_name_or_lines_and_errors_pass_through():
    source = {"release": "abc123", "path": "app.py", "start_line": 77, "end_line": 86, "lines": ["def charge_card"]}
    ctx, mcp = code_ctx({"read_source": source})
    assert await get_symbol_impl(ctx, "charge_card", None, 1, None, None) == source
    await get_symbol_impl(ctx, None, "app.py", 10, None, "shop-v1")
    assert mcp.calls[0][1] == {"repo": "shop", "symbol": "charge_card", "start": 1, "release": "abc123"}
    assert mcp.calls[1][1] == {"repo": "shop", "path": "app.py", "start": 10, "end": 90, "release": "shop-v1"}
    with pytest.raises(ToolError, match="give a symbol"):
        await get_symbol_impl(ctx, None, None, 1, None, None)
    ctx, _ = code_ctx({"read_source": Exception("symbol nope not found")})
    with pytest.raises(ToolError, match="^symbol nope not found$"):
        await get_symbol_impl(ctx, "nope", None, 1, None, None)


async def test_graph_neighbors_caps_depth():
    ctx, mcp = code_ctx({"callers": {"items": []}, "callees": {"items": []}})
    await graph_neighbors_impl(ctx, "charge_card", "callers", 9, None)
    await graph_neighbors_impl(ctx, "charge_card", "callees", 1, "shop-v1")
    assert mcp.calls == [("callers", {"repo": "shop", "symbol": "charge_card", "depth": 4, "release": "abc123",
                                      "limit": 50}),
                         ("callees", {"repo": "shop", "symbol": "charge_card", "depth": 1, "release": "shop-v1",
                                      "limit": 50})]
    with pytest.raises(ToolError, match="direction"):
        await graph_neighbors_impl(ctx, "x", "sideways", 1, None)
    with pytest.raises(ToolError, match="code graph is not available"):
        await graph_neighbors_impl(context(), "x", "callers", 1, None)


@pytest.fixture
def repo(tmp_path):
    path = make_repo(tmp_path / "shop", {"svc/app.py": "def charge(card):\n    timeout = 5\n    return card\n",
                                         "README.md": "hi\n"})
    git(path, "tag", "v1")
    commit(path, {"svc/app.py": "def charge(card):\n    timeout = CONFIG['timeout_seconds']\n    return card\n"},
           "svc: read the timeout from config")
    commit(path, {"README.md": "docs\n"}, "docs only")
    git(path, "tag", "v2")
    return path


async def test_changes_between_lists_commits_and_symbols(repo):
    mcp = FakeMCP({"changes": {"from_release": "a", "to_release": "b", "items": [{"symbol": "charge"}]}})
    ctx = context(checkout=repo, subdir="svc", code=CodeGraph(mcp), repo_name="shop")
    out = await changes_between_impl(ctx, "v1", "v2")
    [only] = out["commits"]  # limited to svc/: the docs commit is left out
    assert only["subject"] == "svc: read the timeout from config" and only["files"] == ["svc/app.py"]
    assert out["symbols"]["items"] == [{"symbol": "charge"}]
    with pytest.raises(ToolError, match="to_release is required"):
        await changes_between_impl(context(checkout=repo), "v1", None)
    with pytest.raises(ToolError, match="not found"):
        await changes_between_impl(context(checkout=repo), "v0", "v2")


async def test_get_diff_and_bad_inputs(repo):
    ctx = context(checkout=repo, subdir="svc", release_sha=git(repo, "rev-parse", "v2"))
    out = await get_diff_impl(ctx, "v1", None, None)
    assert "+    timeout = CONFIG['timeout_seconds']" in out["diff"] and "README" not in out["diff"]
    assert out["truncated"] is False and "svc/app.py" in out["stat"]
    with pytest.raises(ToolError, match="invalid path"):
        await get_diff_impl(ctx, "v1", None, "../etc/passwd")
    with pytest.raises(ToolError, match="invalid ref"):
        await get_diff_impl(ctx, "--output=/tmp/x", None, None)
    with pytest.raises(ToolError, match="no local git checkout"):
        await get_diff_impl(context(), "v1", "v2", None)


async def test_blame_names_the_commit_of_each_line(repo):
    out = await blame_impl(context(checkout=repo), "svc/app.py", 1, 2, "v2")
    first, second = out["lines"]
    assert (first["line"], second["line"]) == (1, 2) and "CONFIG" in second["code"]
    assert out["commits"][second["sha"]]["summary"] == "svc: read the timeout from config"
    assert out["commits"][first["sha"]]["summary"] == "initial" and "time" in out["commits"][first["sha"]]
    with pytest.raises(ToolError, match="start_line"):
        await blame_impl(context(checkout=repo), "svc/app.py", 3, 1, "v2")


async def test_the_tools_record_evidence_and_report_errors_to_the_model():
    ctx = context()
    tools = {t.name: t for t in build_tools(ctx)}
    assert len(tools) == 12
    out = await tools["rollout_history"].call({})
    assert str(out).startswith("[E1] rollout_history\nToolError: Kubernetes is not available")
    assert ctx.store.calls == [("rollout_history", {"deployment": None})]  # type: ignore[attr-defined]
    schema = tools["graph_neighbors"].to_dict()["input_schema"]
    assert schema["properties"]["direction"]["enum"] == ["callers", "callees"] and schema["required"] == ["symbol"]
