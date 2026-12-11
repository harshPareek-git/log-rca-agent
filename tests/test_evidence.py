"""The evidence store: every tool call saved as E1, E2, ... (redacted, trimmed) and listable via the API."""

from datetime import UTC, datetime

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca.agent.evidence import EvidenceStore, ToolError, render, trim
from rca.api.deps import get_db_session
from rca.api.factory import create_app
from rca.config import Settings
from rca.connectors.http import UpstreamError
from rca.core.models import IncidentCreate
from rca.db import incidents as incident_queries
from rca.db import investigations as runs

pytestmark = pytest.mark.anyio


class Hit(BaseModel):
    line: str


@pytest.fixture
async def run(db_session):
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title="checkout 500s", service="shop", started_at=datetime(2026, 12, 11, 17, 24, tzinfo=UTC)))
    investigation = await runs.create_investigation(db_session, incident.id, model="test-model")
    await db_session.commit()
    factory = async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                                 expire_on_commit=False)
    return incident, investigation, factory


async def test_tool_calls_become_numbered_redacted_evidence(run):
    _incident, investigation, factory = run
    seen = []

    async def listener(item):
        seen.append(item.id)

    store = await EvidenceStore.open(factory, investigation.id, max_chars=200, listeners=[listener])

    async def search():
        return [Hit(line="ERROR checkout failed for ann@example.com card=4242 4242 4242 4242")]

    first = await store.call("search_logs", {"query": '{service="shop"}', "user": "bob@example.com"}, search)
    assert first.startswith("[E1] search_logs\n")
    assert "[REDACTED:email]" in first and "[REDACTED:card]" in first and "ann@" not in first

    async def big():
        return "x" * 1000

    second = await store.call("get_diff", {"sha": "f590dc1"}, big)
    assert second.startswith("[E2] get_diff\n") and "[truncated: 800 more characters" in second

    async def bad():
        raise ToolError("unknown metric 'nope'")

    async def down():
        raise UpstreamError("loki query_range: 503")

    assert (await store.call("query_metric", {"name": "nope"}, bad)).startswith(
        "[E3] query_metric (error)\nToolError: unknown metric 'nope'")
    assert "UpstreamError" in await store.call("search_logs", {}, down)
    assert seen == ["E1", "E2", "E3", "E4"]

    reopened = await EvidenceStore.open(factory, investigation.id)  # e.g. a resumed run: numbering goes on
    assert (await reopened.record("note", {}, "ok")).id == "E5"


async def test_unexpected_errors_are_not_swallowed(run):
    _incident, investigation, factory = run
    store = await EvidenceStore.open(factory, investigation.id)

    async def boom():
        raise RuntimeError("bug in a tool")

    with pytest.raises(RuntimeError):
        await store.call("x", {}, boom)


def test_trim_and_render():
    assert trim("abc", 5) == ("abc", False)
    assert trim("abcdef", 3)[0].startswith("abc\n... [truncated: 3 more")


async def test_evidence_is_listable_via_the_api(run, db_session):
    incident, investigation, factory = run
    store = await EvidenceStore.open(factory, investigation.id)
    await store.record("search_logs", {"query": "q"}, {"lines": ["a", "b"]})
    await store.record("get_diff", {"sha": "f590dc1"}, "diff --git ...")
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))

    async def session():
        yield db_session

    app.dependency_overrides[get_db_session] = session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        listed = (await api.get(f"/incidents/{incident.id}/investigations")).json()
        assert [r["id"] for r in listed] == [str(investigation.id)] and listed[0]["status"] == "running"
        items = (await api.get(f"/investigations/{investigation.id}/evidence")).json()
        assert [(i["id"], i["tool"]) for i in items] == [("E1", "search_logs"), ("E2", "get_diff")]
        assert items[0]["output"] == '{"lines":["a","b"]}' and items[0]["args"] == {"query": "q"}
        one = await api.get(f"/investigations/{investigation.id}/evidence/E2")
        assert one.json()["output"] == "diff --git ..."
        assert (await api.get(f"/investigations/{investigation.id}/evidence/E9")).status_code == 404
        assert (await api.get(f"/investigations/{investigation.id}/evidence/x1")).status_code == 404
        full = (await api.get(f"/investigations/{investigation.id}")).json()
        assert full["transcript"] == [] and full["model"] == "test-model"
    assert render(type("I", (), {"id": "E7", "tool": "t", "is_error": False, "output": "o"})()) == "[E7] t\no"
