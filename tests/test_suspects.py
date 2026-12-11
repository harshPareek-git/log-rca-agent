"""Suspect ranking and the context pack: error functions ∩ recently changed functions, no LLM.
Over the real synced shop (conftest.indexed_shop) with the v2 errors served by a fake Loki."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_stacktrace import V2_ERROR

from rca.api.deps import get_db_session, get_graph_driver, get_optional_graph_driver
from rca.api.factory import create_app
from rca.connectors.loki import LogLine, LokiClient
from rca.core.models import IncidentCreate
from rca.correlate.log_matcher import LogMatcher, Template
from rca.correlate.stacktrace import resolver_from_rows
from rca.correlate.suspects import Evidences, build_context_pack, call_neighbors, collect_errors, rank
from rca.db import incidents as incident_queries
from rca.db import runtime as db

pytestmark = pytest.mark.anyio
APP = "samples/shop/app.py"
CHARGE, PLACE, RESERVE = f"{APP}::charge_card", f"{APP}::place_order", f"{APP}::reserve_stock"
BUG = "shop: use clearer name for payment timeout setting"
STARTED = datetime(2026, 12, 11, 16, 31, tzinfo=UTC)


def test_a_changed_culprit_outranks_a_changed_neighbour_and_quiet_changes_drop_out():
    evidences = Evidences()
    for _ in range(10):
        evidences.add(CHARGE, "culprit", "KeyError: 'timeout_seconds' (line 79)")
        evidences.add(PLACE, "frame", "KeyError: 'timeout_seconds' (line 97)")
        evidences.add(PLACE, "logs", '"order_id={} Checkout failed"')
    commits = [{"sha": "bug", "message": BUG, "modified": [{"symbol": CHARGE, "lines": [79]}]},
               {"sha": "other", "message": "tidy", "modified": [{"symbol": RESERVE, "lines": [60]},
                                                                {"symbol": f"{APP}::health", "lines": [120]}]}]
    neighbors = call_neighbors([{"qualname": PLACE, "edges": [["CALLS", CHARGE], ["CALLS", RESERVE]]}])
    suspects, quiet = rank(evidences, [("v2", commits, 1.0)], neighbors, {})
    assert [s.symbol for s in suspects] == [CHARGE, RESERVE]
    assert suspects[0].commits[0]["sha"] == "bug" and suspects[0].rank == 1
    assert suspects[0].reasons[0].startswith("raised in 10 error line(s): KeyError")
    assert any(r.startswith("neighbour place_order logs 10") for r in suspects[1].reasons)
    assert quiet == [f"{APP}::health"]


def test_an_older_release_counts_half():
    evidences = Evidences()
    evidences.add(CHARGE, "culprit", "boom")
    old = [{"sha": "a", "modified": [{"symbol": CHARGE, "lines": [1]}]}]
    [suspect], _ = rank(evidences, [("v1", old, 0.5)], {}, {})
    assert suspect.score == 2.5 and suspect.reasons[-1] == "changed in an earlier release in the lookback window"


def test_collect_errors_reads_log_templates_and_tracebacks():
    matcher = LogMatcher([Template(regex=r"order_id=(.+) Checkout failed", static=("order_id", "Checkout", "failed"),
                                   symbol=PLACE, path=APP, line=104, level="ERROR", logger="checkout",
                                   template="order_id={} Checkout failed")])
    resolver = resolver_from_rows([
        {"qualname": CHARGE, "name": "charge_card", "kind": "function", "path": APP, "start": 77, "end": 86},
        {"qualname": PLACE, "name": "place_order", "kind": "function", "path": APP, "start": 91, "end": 107}])
    at = datetime(2026, 12, 11, 16, 31, 11, tzinfo=UTC)
    lines = [LogLine(timestamp=at + timedelta(seconds=i), line=V2_ERROR, labels={}) for i in range(3)]
    lines.append(LogLine(timestamp=at, line="2026-12-11 16:31:11 ERROR [db] connection reset", labels={}))
    evidences, summary = collect_errors(lines, matcher, resolver)
    assert evidences.counts[CHARGE] == {"culprit": 3} and evidences.counts[PLACE] == {"logs": 3, "frame": 3}
    assert (summary.lines, summary.unmatched, summary.first) == (4, 1, at)
    assert [(t.symbol, t.count) for t in summary.templates] == [(PLACE, 3)]
    [tb] = summary.tracebacks
    assert (tb.exception, tb.culprit, tb.culprit_line, tb.count) == ("KeyError", CHARGE, 79, 3)


def fake_loki(lines):
    def handler(request):
        start, end = int(request.url.params["start"]), int(request.url.params["end"])
        values = [[str(ns), text] for ns, text in lines if start <= ns <= end]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": [
            {"stream": {"service": "shop", "level": "ERROR"}, "values": values}]}})
    return LokiClient("http://loki.test", transport=httpx.MockTransport(handler))


def ns(t: datetime) -> int:
    return int(t.timestamp() * 1_000_000_000)


@pytest.fixture
async def v2_incident(indexed_shop, db_session, neo4j_driver):
    """A service built from the synced shop, shop-v1 then shop-v2 deployed, an incident 2 minutes later."""
    name = f"shop-{uuid.uuid4().hex[:8]}"
    service, _ = await db.create_service(db_session, name, "shop")
    shas = indexed_shop.shas
    await db.create_deployment(db_session, service, env="prod", ref="shop-v1", sha=shas["shop-v1"],
                               deployed_at=STARTED - timedelta(hours=20))
    await db.create_deployment(db_session, service, env="prod", ref="shop-v2", sha=shas["shop-v2"],
                               deployed_at=STARTED - timedelta(minutes=2))
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title="checkout returns 500", service=name, started_at=STARTED))
    await db_session.commit()
    yield incident
    await neo4j_driver.execute_query("MATCH (s:Service {name: $name}) DETACH DELETE s", name=name)


async def test_the_v2_bug_ranks_first_without_an_llm(v2_incident, indexed_shop, db_session, neo4j_driver):
    errors = [(ns(STARTED + timedelta(seconds=10 * i)), V2_ERROR) for i in range(12)]
    async with fake_loki(errors) as loki:
        pack = await build_context_pack(v2_incident, session=db_session, driver=neo4j_driver, k8s=None, loki=loki,
                                        now=STARTED + timedelta(minutes=5))
    top = pack.suspects[0]
    assert (top.symbol, top.rank, top.release) == (CHARGE, 1, indexed_shop.shas["shop-v2"])
    assert (top.path, top.start_line, top.end_line) == (APP, 77, 86)
    assert top.commits[0]["message"] == BUG and 79 in top.commits[0]["lines"]
    assert pack.release["sha"] == indexed_shop.shas["shop-v2"] and pack.release["refs"] == ["shop-v2"]
    assert pack.errors.lines == 12 and pack.errors.tracebacks[0].culprit == CHARGE
    assert [t.symbol for t in pack.errors.templates] == [PLACE]
    kinds = [row["kind"] for row in pack.timeline]
    assert kinds == ["deployment", "deployment", "errors"]  # v1 (20 h before) is in the 24 h lookback
    assert pack.timeline[-1]["minutes_after_last_rollout"] == 2.0
    assert "kubernetes is not configured: no rollouts or config changes" in pack.warnings


async def test_no_errors_means_no_suspects(v2_incident, db_session, neo4j_driver):
    async with fake_loki([]) as loki:
        pack = await build_context_pack(v2_incident, session=db_session, driver=neo4j_driver, k8s=None, loki=loki,
                                        now=STARTED + timedelta(minutes=5))
    assert pack.suspects == [] and CHARGE in pack.changed_without_errors and pack.errors.lines == 0


async def test_the_context_pack_endpoints(v2_incident, indexed_shop, db_session, neo4j_driver):
    app = create_app(indexed_shop.settings)

    async def session():
        yield db_session

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[get_graph_driver] = lambda: neo4j_driver
    app.dependency_overrides[get_optional_graph_driver] = lambda: neo4j_driver
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        url = f"/incidents/{v2_incident.id}/context-pack"
        assert (await api.get(url)).status_code == 404  # not built yet
        built = await api.post(url)
        assert built.status_code == 200, built.text
        assert built.json()["release"]["refs"] == ["shop-v2"]
        stored = await api.get(url)
        assert stored.status_code == 200 and stored.json()["incident"]["id"] == str(v2_incident.id)
        assert (await api.post(f"/incidents/{uuid.uuid4()}/context-pack")).status_code == 404
