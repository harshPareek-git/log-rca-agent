"""The investigation agent end to end, with the model played by a fake Messages API (fake_claude):
the SDK's tool runner, our tools, the evidence store and the transcript all run for real, over
the synced shop (conftest.indexed_shop) and the v2 errors served by a fake Loki."""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fake_claude import FakeClaude, last_tool_results, text, tool_use
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_stacktrace import V2_ERROR
from test_suspects import fake_loki, ns

from rca.agent.evidence import list_evidence
from rca.agent.runner import FALLBACK_BETA, investigate
from rca.core.models import IncidentCreate, RunStatus
from rca.correlate.suspects import build_context_pack
from rca.db import incidents as incident_queries
from rca.db import runtime as db
from rca.db.models import Investigation

pytestmark = pytest.mark.anyio
STARTED = datetime(2026, 12, 11, 17, 24, 37, tzinfo=UTC)
CHARGE = "samples/shop/app.py::charge_card"
NONE = {"k8s": None, "loki": None, "prom": None, "code": None}
ERRORS = [(ns(STARTED + timedelta(seconds=5 * i)), V2_ERROR) for i in range(6)]


@pytest.fixture
async def v2(indexed_shop, db_session, neo4j_driver):
    """A service on the synced shop, v2 deployed 3 minutes before the incident; its context pack built."""
    name = f"shop-{uuid.uuid4().hex[:8]}"
    service, _ = await db.create_service(db_session, name, "shop")
    await db.create_deployment(db_session, service, env="prod", ref="shop-v2", sha=indexed_shop.shas["shop-v2"],
                               deployed_at=STARTED - timedelta(minutes=3))
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title="checkout returns 500", service=name, started_at=STARTED))
    async with fake_loki(ERRORS) as loki:
        pack = await build_context_pack(incident, session=db_session, driver=neo4j_driver, k8s=None, loki=loki,
                                        now=STARTED + timedelta(minutes=5))
    incident.context_pack = pack.model_dump(mode="json")
    await db_session.commit()
    factory = async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                                 expire_on_commit=False)
    yield incident, factory
    await neo4j_driver.execute_query("MATCH (s:Service {name: $name}) DETACH DELETE s", name=name)


def body_of(result: str) -> dict:
    return json.loads(result.split("\n", 1)[1])


def v2_report(sha: str, root_evidence: list[str]) -> str:
    return json.dumps({
        "summary": {"text": "Checkout fails since shop-v2: charge_card reads a renamed config key.",
                    "evidence": ["E1", "E2"]},
        "impact": {"text": "Every checkout returns 500.", "evidence": ["E1"]},
        "timeline": [{"time": "2026-12-11T17:21:37Z", "event": "shop-v2 deployed", "evidence": ["E4"]},
                     {"time": "2026-12-11T17:24:42Z", "event": "first KeyError", "evidence": ["E1"]}],
        "root_cause": {"summary": "commit renamed timeout_seconds in code but not in config", "commit": sha[:10],
                       "function": "samples/shop/app.py::charge_card", "path": "samples/shop/app.py", "line": 79,
                       "evidence": root_evidence},
        "contributing_factors": [],
        "ruled_out": [{"hypothesis": "infrastructure", "reason": "only charge_card fails", "evidence": ["E2"]}],
        "confidence": "high", "confidence_reason": "traceback, diff and blame agree",
        "remediation": [{"action": "roll back to shop-v1", "when": "now"}]})


def investigator(service: str, reports: list[str] | None = None):
    """Plays the model: search the errors, ask where the first one comes from, read that function
    and what changed since v1 (code graph over MCP, git), conclude."""
    evidence = {}

    def script(body, turn):
        for result in last_tool_results(body) if turn > 1 else []:
            evidence[result.split(" ", 1)[0].strip("[]")] = result
        if turn == 1:
            assert "<context_pack>" in body["messages"][0]["content"]
            return [text("Checking the errors."),
                    tool_use("search_logs", {"logql": f'{{service="{service}", level="ERROR"}}',
                                             "minutes_before": 5, "minutes_after": 10, "limit": 3}, 1)], "tool_use"
        if turn == 2:
            [result] = last_tool_results(body)
            assert result.startswith("[E1] search_logs")
            line = body_of(result)["lines"][0]["line"]
            return [tool_use("find_log_source", {"log_line": line}, 2)], "tool_use"
        if turn == 3:
            [result] = last_tool_results(body)
            assert result.startswith("[E2] find_log_source")
            return [tool_use("get_symbol", {"symbol": "charge_card"}, 3),
                    tool_use("changes_between", {"from_release": "shop-v1"}, 4)], "tool_use"
        if turn == 4:
            source, changes = last_tool_results(body)
            assert source.startswith("[E3] get_symbol") and changes.startswith("[E4] changes_between")
            assert any("timeout_seconds" in line for line in body_of(source)["lines"])
            [commit] = body_of(changes)["commits"]
            assert commit["subject"].startswith("shop: use clearer name") and commit["files"] == ["samples/shop/app.py"]
            assert "charge_card" in json.dumps(body_of(changes)["symbols"])
            return [tool_use("blame", {"path": "samples/shop/app.py", "start_line": 79, "end_line": 79}, 5)], "tool_use"
        if turn >= 6:  # the report: structured output, no tools
            assert body["output_config"]["format"]["type"] == "json_schema" and body["tool_choice"] == {"type": "none"}
            assert body["messages"][-1]["role"] == "user"
            return [text(reports[turn - 6])], "end_turn"
        [blame] = last_tool_results(body)
        assert blame.startswith("[E5] blame")
        [line] = body_of(blame)["lines"]
        assert body_of(blame)["commits"][line["sha"]]["summary"].startswith("shop: use clearer name")
        found = body_of(evidence["E2"])
        top = found["tracebacks"][0]["culprit"]
        return [text(f"Root cause: {top['function']} line {top['line']} raises KeyError 'timeout_seconds' [E1][E2]; "
                     f"{found['log_statement']['function']} logs it as Checkout failed [E2].")], "end_turn"
    return script


async def test_the_agent_finds_the_v2_error_and_the_function_that_logs_it(v2, indexed_shop, db_session,
                                                                         neo4j_driver):
    incident, factory = v2
    sha = indexed_shop.shas["shop-v2"]
    fake = FakeClaude(investigator(incident.service, [v2_report(sha, ["E3", "E4", "E5"])]))
    events = []

    async def on_event(event):
        events.append(event["type"])

    async with fake_loki(ERRORS) as loki:
        result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                                   settings=indexed_shop.settings, client=fake.client(), on_event=on_event,
                                   connectors={"k8s": None, "loki": loki, "prom": None})  # code: in-process MCP
    assert result.status is RunStatus.DONE and result.turns == 5 and result.revisions == 0
    assert result.report is not None and result.report.root_cause.commit == sha[:10]  # names the bug commit
    assert f"{CHARGE} line 79" in result.final_text and "samples/shop/app.py::place_order logs" in result.final_text

    # what was sent: model, adaptive thinking, effort, cached system prompt, tools, refusal fallbacks
    first = fake.requests[0]
    assert first["model"] == "claude-opus-5-5" and first["thinking"] == {"type": "adaptive"}
    assert first["output_config"] == {"effort": "high"}
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert [t["name"] for t in first["tools"]] == [
        "search_logs", "find_log_source", "query_metric", "service_health", "k8s_events", "rollout_history",
        "code_search", "get_symbol", "graph_neighbors", "changes_between", "get_diff", "blame"]
    assert first["fallbacks"] == "default"

    run = await db_session.get(Investigation, result.investigation_id)
    await db_session.refresh(run)
    assert run.status is RunStatus.DONE and run.finished_at is not None and run.stop_reason == "end_turn"
    roles = [m["role"] for m in run.transcript]
    assert roles == ["user", "assistant"] * 6  # the full transcript, the report exchange included
    assert run.transcript[2]["content"][0]["type"] == "tool_result"
    assert run.usage["input_tokens"] == 6000 and run.report["text"] == result.final_text
    assert run.report["valid"] and run.report["report"]["root_cause"]["commit"] == sha[:10]
    evidence = await list_evidence(db_session, result.investigation_id)
    assert [(e.id, e.tool) for e in evidence] == [("E1", "search_logs"), ("E2", "find_log_source"),
                                                  ("E3", "get_symbol"), ("E4", "changes_between"), ("E5", "blame")]
    assert events[0] == "started" and events[-1] == "finished" and events.count("evidence") == 5


async def test_a_report_citing_a_fake_id_is_sent_back_and_revised(v2, indexed_shop, neo4j_driver, db_session):
    incident, factory = v2
    sha = indexed_shop.shas["shop-v2"]
    fake = FakeClaude(investigator(incident.service, [v2_report(sha, ["E3", "E4", "E9"]),
                                                      v2_report(sha, ["E3", "E4"])]))
    async with fake_loki(ERRORS) as loki:
        result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                                   settings=indexed_shop.settings, client=fake.client(),
                                   connectors={"k8s": None, "loki": loki, "prom": None})
    assert result.status is RunStatus.DONE and result.revisions == 1 and result.report_problems == []
    rejection = fake.requests[-1]["messages"][-1]["content"]
    assert "root_cause cites E9, which does not exist (the evidence is E1, E2, E3, E4, E5)" in rejection


async def test_a_report_that_stays_invalid_ends_incomplete(v2, indexed_shop, neo4j_driver, db_session):
    incident, factory = v2
    sha = indexed_shop.shas["shop-v2"]
    fake = FakeClaude(investigator(incident.service, [v2_report(sha, ["E1"])] * 3))  # E1, the logs, has no sha
    async with fake_loki(ERRORS) as loki:
        result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                                   settings=indexed_shop.settings, client=fake.client(),
                                   connectors={"k8s": None, "loki": loki, "prom": None})
    assert (result.status, result.stop_reason, result.revisions) == (RunStatus.INCOMPLETE, "invalid_report", 2)
    assert len(fake.requests) == 5 + 3  # the investigation, then the report and two revisions
    run = await db_session.get(Investigation, result.investigation_id)
    await db_session.refresh(run)
    assert run.status is RunStatus.INCOMPLETE and run.report["valid"] is False
    assert f"root_cause.commit {sha[:10]} does not appear in the evidence root_cause cites" in run.report["problems"]


async def test_api_errors_fail_the_run_without_crashing(v2, indexed_shop, neo4j_driver, db_session):
    import httpx2
    from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

    def handler(request):
        return httpx2.Response(401, json={"type": "error", "error": {"type": "authentication_error",
                                                                      "message": "invalid x-api-key"}})

    client = AsyncAnthropic(api_key="bad", base_url="http://claude.test", max_retries=0,
                            http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)))
    incident, factory = v2
    result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                               settings=indexed_shop.settings, client=client, connectors=NONE)
    assert result.status is RunStatus.FAILED and result.stop_reason == "api_error:AuthenticationError"
    run = await db_session.get(Investigation, result.investigation_id)
    await db_session.refresh(run)
    assert run.status is RunStatus.FAILED and "invalid x-api-key" in run.error


def test_fallback_beta_name():
    assert re.fullmatch(r"server-side-fallback-\d{4}-\d{2}-\d{2}", FALLBACK_BETA)


async def test_the_job_runs_the_investigator_and_marks_the_incident(v2, db_session):
    from rca import jobs
    from rca.agent.runner import RunResult
    from rca.core.models import InvestigationStatus

    incident, factory = v2
    calls = []

    async def investigator(incident_id):
        calls.append(incident_id)
        return RunResult(investigation_id=uuid.uuid4(), status=RunStatus.FAILED if len(calls) == 2 else RunStatus.DONE)

    ctx = {"session_factory": factory, "investigator": investigator}
    assert await jobs.investigate_incident(ctx, str(incident.id)) == "done"
    await db_session.refresh(incident)
    assert incident.investigation_status is InvestigationStatus.DONE and calls == [incident.id]
    incident.investigation_status = InvestigationStatus.QUEUED
    await db_session.commit()
    assert await jobs.investigate_incident(ctx, str(incident.id)) == "failed"
    await db_session.refresh(incident)
    assert incident.investigation_status is InvestigationStatus.FAILED


@pytest.mark.parametrize(("config_dir", "code"), [("missing", None), ("empty", None), ("missing", "mcp")])
async def test_no_credentials_is_a_clear_failure(v2, indexed_shop, neo4j_driver, db_session, monkeypatch, tmp_path,
                                                 config_dir, code):
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    if config_dir == "missing":
        monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "nowhere"))
    else:  # a profile directory that has no credentials in it
        (tmp_path / "cfg" / "configs").mkdir(parents=True)
        (tmp_path / "cfg" / "configs" / "default.json").write_text("{}")
        monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "cfg"))
    incident, factory = v2
    result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                               settings=indexed_shop.settings,  # client from settings
                               # code="mcp": the in-process MCP client, whose task group wraps errors
                               connectors=NONE if code is None else {k: v for k, v in NONE.items() if k != "code"})
    assert (result.status, result.stop_reason) == (RunStatus.FAILED, "not_configured")
    run = await db_session.get(Investigation, result.investigation_id)
    await db_session.refresh(run)
    assert "ant auth login" in run.error


async def test_agent_model_heuristic_needs_no_credentials(v2, indexed_shop, neo4j_driver, db_session, monkeypatch,
                                                          tmp_path):
    """AGENT_MODEL=heuristic (demos, the kind install): the scripted model from rca.evals, no API key."""
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "nowhere"))
    incident, factory = v2
    settings = indexed_shop.settings.model_copy(update={"agent_model": "heuristic"})
    async with fake_loki(ERRORS) as loki:
        result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver, settings=settings,
                                   connectors={"k8s": None, "loki": loki, "prom": None})
    assert result.status is RunStatus.DONE and result.report is not None
    assert indexed_shop.shas["shop-v2"].startswith(result.report.root_cause.commit)  # names the bug commit
