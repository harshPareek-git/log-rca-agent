"""The web UI: the incident list, an incident's page after a (scripted) investigation, its htmx
partials, and escaping of whatever logs and models put in the page."""

import uuid

import httpx
import pytest
from fake_claude import FakeClaude
from test_agent import ERRORS, investigator, v2, v2_report  # noqa: F401  (v2 is a fixture)
from test_alerts import FakeQueue
from test_suspects import fake_loki

from rca.agent.runner import investigate
from rca.api.deps import get_db_session, get_optional_job_queue
from rca.api.factory import create_app
from rca.config import Settings
from rca.core.models import IncidentCreate
from rca.db import incidents as incident_queries

pytestmark = pytest.mark.anyio


@pytest.fixture
async def ui(db_session):
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))
    queue = FakeQueue()

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    app.dependency_overrides[get_optional_job_queue] = lambda: queue
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.queue = queue
        yield client


async def test_the_list_links_each_incident_and_refreshes_itself(ui, db_session):
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title="checkout 500s", service=f"svc-{uuid.uuid4().hex[:6]}", started_at="2026-12-12T09:00:00Z"))
    await db_session.commit()
    assert (await ui.get("/ui", follow_redirects=False)).headers["location"] == "/ui/incidents"
    page = await ui.get("/ui/incidents")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert f'href="/ui/incidents/{incident.id}"' in page.text and 'hx-trigger="every 5s"' in page.text
    assert '<script src="/ui/static/htmx.min.js"' in page.text
    rows = await ui.get("/ui/incidents/rows?status=open")
    assert "checkout 500s" in rows.text and "<html" not in rows.text  # a partial
    assert "checkout 500s" not in (await ui.get("/ui/incidents/rows?status=resolved")).text
    assert (await ui.get("/ui/static/htmx.min.js")).status_code == 200


async def test_the_incident_page_after_an_investigation(ui, v2, indexed_shop, neo4j_driver):  # noqa: F811
    incident, factory = v2
    sha = indexed_shop.shas["shop-v2"]
    fake = FakeClaude(investigator(incident.service, [v2_report(sha, ["E3", "E4", "E5"])]))
    async with fake_loki(ERRORS) as loki:
        result = await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                                   settings=indexed_shop.settings, client=fake.client(),
                                   connectors={"k8s": None, "loki": loki, "prom": None})

    page = await ui.get(f"/ui/incidents/{incident.id}")
    assert page.status_code == 200
    html = page.text
    assert 'id="trace"' in html and f'data-incident="{incident.id}"' in html and "/ui/static/trace.js" in html
    assert "samples/shop/app.py::charge_card" in html  # the context pack's top suspect
    assert f"<code>{sha[:10]}</code>" in html and "high confidence" in html  # the report's root cause
    run = f"/ui/investigations/{result.investigation_id}"
    assert f'hx-get="{run}/evidence/E4"' in html  # citations open the evidence
    assert 'hx-trigger="refresh"' in html  # the run panel reloads as events arrive

    panel = await ui.get(f"/ui/incidents/{incident.id}/run")
    assert "Evidence (5)" in panel.text and "<html" not in panel.text
    item = await ui.get(f"{run}/evidence/E3")
    assert item.status_code == 200 and "get_symbol" in item.text and "charge_card" in item.text
    assert (await ui.get(f"{run}/evidence/E99")).status_code == 404
    assert (await ui.get(f"/ui/incidents/{uuid.uuid4()}")).status_code == 404


async def test_the_investigate_button(ui, db_session):
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title="t", service="svc", started_at="2026-12-12T09:00:00Z"))
    await db_session.commit()
    first = await ui.post(f"/ui/incidents/{incident.id}/investigate")
    assert "queued" in first.text and len(ui.queue.jobs) == 1
    again = await ui.post(f"/ui/incidents/{incident.id}/investigate")
    assert "already queued, running or done" in again.text and len(ui.queue.jobs) == 1


async def test_everything_from_logs_and_models_is_escaped(ui, db_session):
    evil = '<script>alert("x")</script>'
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title=evil, service="svc", started_at="2026-12-12T09:00:00Z",
        context_pack={"timeline": [{"time": "t", "kind": "errors", "summary": evil}]}))
    await db_session.commit()
    for url in ("/ui/incidents", f"/ui/incidents/{incident.id}"):
        html = (await ui.get(url)).text
        assert evil not in html and "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in html
