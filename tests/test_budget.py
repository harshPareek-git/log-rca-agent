"""Budgets: costs from list prices, caps that end the run `incomplete` with a partial report, and
refusals. The agent runs against the fake Messages API (fake_claude) on the v2 incident."""

import json
import time

import pytest
from fake_claude import FakeClaude, text, tool_use
from test_agent import ERRORS, v2  # noqa: F401  (fixture)
from test_suspects import fake_loki

from rca.agent.budget import Budget, cost_of, price_of
from rca.agent.runner import investigate
from rca.core.models import RunStatus
from rca.db.models import Investigation

pytestmark = pytest.mark.anyio
PER_TURN = (1000 * 4 + 200 * 20) / 1e6  # the fake's usage at Opus 5.5 prices: $0.008

PARTIAL = json.dumps({
    "summary": {"text": "Checkout raises KeyError since v2; the cause is not yet confirmed.", "evidence": ["E1"]},
    "impact": {"text": "Checkouts fail.", "evidence": ["E1"]},
    "timeline": [{"time": "2026-12-11T17:24:42Z", "event": "first KeyError", "evidence": ["E1"]}],
    "root_cause": {"summary": "unknown: stopped before the code was read", "commit": None, "function": None,
                   "path": None, "line": None, "evidence": ["E1"]},
    "contributing_factors": [], "ruled_out": [], "confidence": "low",
    "confidence_reason": "the investigation was stopped early", "remediation": []})


def test_costs_use_each_models_list_price():
    usage = {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_creation_input_tokens": 200_000,
             "cache_read_input_tokens": 2_000_000}
    assert cost_of("claude-opus-5-5", usage) == pytest.approx(4 + 2 + 1 + 0.4)
    assert cost_of("claude-sonnet-5-5-20261001", usage) == pytest.approx(2 + 1 + 0.5 + 0.2)  # dated id
    assert price_of("claude-something-new") == (price_of("claude-fable-5-2")[0], False)  # never free


def test_the_first_cap_reached_is_reported():
    budget = Budget(max_seconds=60, max_tool_calls=3, max_tokens=10_000, max_cost_usd=1.0)
    assert budget.exceeded() is None
    for _ in range(3):
        budget.tool_called()
    assert budget.exceeded() == "tool_calls"
    budget.add_usage("claude-opus-5-5", {"input_tokens": 9_000, "output_tokens": 1_000})
    assert budget.exceeded() == "tokens" and budget.cost_usd == pytest.approx(0.056)
    budget.add_usage("unknown-model", {"output_tokens": 30_000})
    assert budget.exceeded() == "cost" and budget.summary()["unpriced_models"] == ["unknown-model"]
    assert Budget(max_seconds=0.01, max_tool_calls=9, max_tokens=10**9, max_cost_usd=9,
                  started=time.monotonic() - 1).exceeded() == "wall_clock"


def searcher(service: str, sleep_on_turn: int | None = None):
    """Keeps searching the logs (never concludes) until asked for the report."""
    def script(body, turn):
        if "format" in body.get("output_config", {}):
            return [text(PARTIAL)], "end_turn"
        if turn == sleep_on_turn:
            time.sleep(0.6)
        return [text(f"Searching ({turn})."),
                tool_use("search_logs", {"logql": f'{{service="{service}"}}', "limit": 2}, turn)], "tool_use"
    return script


async def run(v2_run, indexed_shop, neo4j_driver, script, **limits):
    incident, factory = v2_run
    settings = indexed_shop.settings.model_copy(update=limits)
    fake = FakeClaude(script)
    async with fake_loki(ERRORS) as loki:
        result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver, settings=settings,
                                   client=fake.client(), connectors={"k8s": None, "loki": loki, "prom": None})
    return result, fake


async def test_the_tool_call_cap_ends_with_a_partial_report(v2, indexed_shop, neo4j_driver, db_session):  # noqa: F811
    result, fake = await run(v2, indexed_shop, neo4j_driver, searcher(v2[0].service), agent_max_tool_calls=2)
    assert (result.status, result.stop_reason) == (RunStatus.INCOMPLETE, "budget:tool_calls")
    assert result.partial and result.report is not None and result.report.confidence == "low"
    assert result.budget["tool_calls"] == 2 and len(fake.requests) == 3  # 2 turns, then the report, no revisions
    request = fake.requests[-1]["messages"][-1]["content"]
    assert request[-1]["type"] == "text" and "stopped (budget:tool_calls)" in request[-1]["text"]

    run_row = await db_session.get(Investigation, result.investigation_id)
    await db_session.refresh(run_row)
    assert run_row.status is RunStatus.INCOMPLETE and run_row.stop_reason == "budget:tool_calls"
    assert run_row.cost_usd == pytest.approx(3 * PER_TURN)  # cost recorded, the report request included
    assert run_row.report["partial"] and run_row.report["valid"]
    assert run_row.report["budget"]["limits"]["tool_calls"] == 2


async def test_the_cost_cap_stops_before_running_the_pending_tools(v2, indexed_shop, neo4j_driver):  # noqa: F811
    result, fake = await run(v2, indexed_shop, neo4j_driver, searcher(v2[0].service), agent_max_cost_usd=0.015)
    assert result.stop_reason == "budget:cost" and result.budget["tool_calls"] == 1  # turn 2's call never ran
    first, *_rest, note = fake.requests[-1]["messages"][-1]["content"]
    assert first == {"type": "tool_result", "tool_use_id": "toolu_002", "is_error": True,
                     "content": "Not run: the investigation was stopped."}
    assert result.report is not None and result.cost_usd == pytest.approx(3 * PER_TURN)


async def test_the_wall_clock_cap(v2, indexed_shop, neo4j_driver):  # noqa: F811
    result, _fake = await run(v2, indexed_shop, neo4j_driver, searcher(v2[0].service, sleep_on_turn=2),
                              agent_max_seconds=0.5)
    assert (result.status, result.stop_reason) == (RunStatus.INCOMPLETE, "budget:wall_clock")
    assert result.partial and result.report is not None  # the report gets its own time


async def test_a_refusal_ends_incomplete_without_a_report(v2, indexed_shop, neo4j_driver):  # noqa: F811
    def script(body, turn):
        if turn == 1:
            return [tool_use("search_logs", {"logql": '{service="x"}'}, 1)], "tool_use"
        return [], "refusal"

    result, fake = await run(v2, indexed_shop, neo4j_driver, script)
    assert (result.status, result.stop_reason, result.partial) == (RunStatus.INCOMPLETE, "refusal", True)
    assert result.report is None and len(fake.requests) == 2


async def test_requests_cache_the_system_prompt_and_the_conversation(v2, indexed_shop, neo4j_driver):  # noqa: F811
    _result, fake = await run(v2, indexed_shop, neo4j_driver, searcher(v2[0].service), agent_max_tool_calls=1)
    first = fake.requests[0]
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}  # tools + system prompt
    assert first["cache_control"] == {"type": "ephemeral"}  # automatic: the growing conversation
