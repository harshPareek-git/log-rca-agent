"""Evals: replaying a recorded case through the real agent loop, matching calls to the recording,
and scoring the report against the known root cause."""

import pytest
from fake_claude import FakeClaude, text, tool_use
from sqlalchemy import delete, select, true
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import rca.evals.runner as eval_runner
from rca.config import Settings
from rca.db.models import Incident
from rca.evals.__main__ import table
from rca.evals.case import Case, Expected, Replayer, Response, load_cases
from rca.evals.runner import Score, commit_matches, function_matches, run_case
from rca.graph.driver import make_driver

pytestmark = pytest.mark.anyio
V2 = "v2-timeout-key-rename"


def v2_case() -> Case:
    return load_cases(names=[V2])[0]


def test_calls_are_matched_exactly_then_loosely():
    case = Case(name="t", incident={}, context_pack={}, expected=Expected(commit="abcdef1"), responses=[
        Response(tool="search_logs", args={"logql": "{a}", "minutes_before": 5, "limit": 5}, output="five"),
        Response(tool="search_logs", args={"logql": "{a}", "minutes_before": 30, "limit": 50}, output="thirty"),
        Response(tool="blame", args={"path": "x.py"}, output="boom", is_error=True)])
    replay = Replayer(case)
    assert replay("search_logs", {"logql": "{a}", "minutes_before": 30, "limit": 50}) == ("thirty", False)
    assert replay("search_logs", {"logql": "{a}", "minutes_before": 45, "limit": 9}) == ("five", False)  # loose
    assert replay("blame", {"path": "x.py"}) == ("boom", True)  # recorded errors replay as errors
    output, is_error = replay("search_logs", {"logql": "{b}", "minutes_before": 5, "limit": 5})
    assert is_error and "no recorded response" in output and '"logql": "{a}"' in output  # what was recorded
    output, _ = replay("query_metric", {"promql": "up"})
    assert "query_metric was never called" in output
    assert replay.hits == 3 and [m["tool"] for m in replay.misses] == ["search_logs", "query_metric"]


def test_matching_the_answer():
    assert commit_matches("f590dc1c34b7", "f590dc1c34b7a64b") and commit_matches("f590dc1c34b7a64b", "f590dc1")
    assert not commit_matches("f590dc", "f590dc1c") and not commit_matches(None, "f590dc1") \
        and not commit_matches("2f630daefeb9", "f590dc1c34b7")
    assert function_matches("samples/shop/app.py::charge_card", "samples/shop/app.py::charge_card")
    assert function_matches("charge_card", "samples/shop/app.py::charge_card")
    assert not function_matches("samples/other.py::charge_card", "samples/shop/app.py::charge_card")
    assert not function_matches(None, "charge_card")


@pytest.fixture
async def evaldb(test_database_url):
    """run_case commits through its own sessions, so the incidents it makes are deleted afterwards."""
    engine = create_async_engine(test_database_url)
    settings = Settings(_env_file=None, openrouter_api_key="test-key", embeddings="off")
    driver = make_driver(settings)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        before = set(await session.scalars(select(Incident.id)))
    yield settings, factory, driver
    async with factory() as session:
        await session.execute(delete(Incident).where(Incident.id.not_in(before) if before else true()))
        await session.commit()
    await driver.close()
    await engine.dispose()


async def test_the_heuristic_baseline_solves_the_recorded_v2_incident(evaldb):
    settings, factory, driver = evaldb
    score = await run_case(v2_case(), "heuristic", settings, factory, driver)
    assert (score.status, score.root_cause, score.commit_hit, score.function_hit) == ("done", 1.0, True, True)
    assert score.citations_valid and score.replay_misses == 0 and score.tool_calls == 8 and score.cost_usd == 0


async def test_a_wrong_answer_scores_lower(evaldb):
    settings, factory, driver = evaldb
    case = v2_case().model_copy(update={"expected": Expected(commit="2f630daefeb9",
                                                             function="samples/shop/app.py::charge_card")})
    score = await run_case(case, "heuristic", settings, factory, driver)
    assert score.root_cause == 0.5 and score.commit_hit is False and score.function_hit is True


async def test_a_model_off_the_recording_gets_errors_not_live_systems(evaldb, monkeypatch):
    settings, factory, driver = evaldb

    def script(body, turn):
        if "format" in body.get("output_config", {}):
            return [text('{"not": "a report"}')], "end_turn"
        if turn == 1:
            return [tool_use("query_metric", {"promql": "up"}, 1), tool_use("rollout_history", {}, 2)], "tool_use"
        return [text("I can't tell.")], "end_turn"

    fake = FakeClaude(script)
    monkeypatch.setattr(eval_runner, "make_client", lambda _settings: fake.client())
    score = await run_case(v2_case(), "claude-opus-5-5", settings, factory, driver)
    assert score.tool_calls == 2 and score.replay_misses == 1  # query_metric was never recorded
    second = fake.requests[1]["messages"][-1]["content"]
    assert "no recorded response" in str(second) and '"deployment":"shop"' in str(second)  # the recorded rollout
    assert score.root_cause == 0 and not score.citations_valid and score.model == "claude-opus-5-5"
    assert score.cost_usd > 0  # FakeClaude reports tokens; the real price list costs them


def test_the_score_table():
    scores = [Score(case=c, model="heuristic", status="done", stop_reason="end_turn", commit_hit=h, function_hit=None,
                    root_cause=float(h), citations_valid=h, tool_calls=7, replay_misses=0, turns=4, cost_usd=0.0,
                    seconds=0.1) for c, h in (("a", True), ("b", False))]
    out = table(scores)
    lines = out.splitlines()
    assert lines[0].split()[:4] == ["case", "model", "status", "root"] and len(lines) == 5
    assert " NO " in lines[3] and lines[4].startswith("MEAN") and "0.50" in lines[4] and "1/2" in lines[4]


def _score(case: str, root: float, valid: bool = True, status: str = "done") -> Score:
    return Score(case=case, model="heuristic", status=status, stop_reason="end_turn", commit_hit=root > 0,
                 function_hit=None, root_cause=root, citations_valid=valid, tool_calls=7, replay_misses=0, turns=4,
                 cost_usd=0.0, seconds=0.1)


def test_the_gate_flags_regressions_only(tmp_path):
    from rca.evals.gate import compare, load_baseline, markdown, write_baseline

    path = tmp_path / "baseline.json"
    write_baseline([_score("a", 1.0), _score("b", 0.5), _score("c", 0.0, valid=False), _score("gone", 1.0)],
                   "heuristic", path)
    baseline = load_baseline(path)
    assert all(s.seconds == 0 for s in baseline.scores)  # no timing noise in git
    now = [_score("a", 0.5), _score("b", 1.0), _score("c", 0.0, valid=False), _score("new", 0.0)]
    deltas = {d.case: d for d in compare(now, baseline)}
    assert deltas["a"].regressions == ["root cause 1.00 -> 0.50"]
    assert deltas["b"].regressions == [] and deltas["c"].regressions == []  # better; still bad, not worse
    assert deltas["gone"].regressions == ["missing from this run"] and deltas["new"].regressions == []
    assert compare(now, baseline, tolerance=0.5, only={"a"})[0].regressions == []  # within tolerance
    worse = compare([_score("a", 1.0, valid=False, status="incomplete")], baseline, only={"a"})[0]
    assert worse.regressions == ["citations no longer valid", "status incomplete"]
    report = markdown(list(deltas.values()), "claude-opus-5-5", baseline.model)
    assert "**FAIL**: 2 regression(s) in 5 case(s)" in report
    assert "| a | 1.00 | 0.50 | -0.50 | valid | root cause 1.00 -> 0.50 |" in report
    assert "| new | – | 0.00 | new |" in report and "| **mean** | 0.62 | 0.38 | -0.25 |" in report
