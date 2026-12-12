"""POST /webhooks/alertmanager: alerts open incidents, duplicates merge, investigations start."""

import copy
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from rca.api.deps import get_db_session, get_optional_job_queue
from rca.api.factory import create_app
from rca.config import Settings
from rca.db.models import Incident, IncidentAlert
from rca.jobs import INVESTIGATE

pytestmark = pytest.mark.anyio


def alert(service: str, name: str = "ServiceErrorRateHigh", starts: str = "2026-12-12T09:00:00Z",
          fingerprint: str | None = None, status: str = "firing") -> dict:
    return {"status": status, "labels": {"alertname": name, "service": service, "severity": "page"},
            "annotations": {"summary": f"{service}: 40% of requests fail (5xx)"}, "startsAt": starts,
            "endsAt": "2026-12-12T09:30:00Z" if status == "resolved" else "0001-01-01T00:00:00Z",
            "generatorURL": "http://prometheus:9090/graph?g0.expr=...",
            "fingerprint": fingerprint or f"{name}-{service}"[:16]}


def payload(*alerts: dict) -> dict:
    return {"version": "4", "groupKey": "{}:{alertname=\"x\"}", "status": alerts[0]["status"],
            "receiver": "rca", "commonLabels": {}, "externalURL": "http://alertmanager:9093",
            "alerts": list(alerts)}


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[tuple] = []

    async def enqueue_job(self, name, *args, **kwargs):
        self.jobs.append((name, args, kwargs.get("_job_id")))


@pytest.fixture
def make_api(db_session):
    async def make(**settings):
        app = create_app(Settings(_env_file=None, openrouter_api_key="test-key", **settings))
        queue = FakeQueue()

        async def test_session():
            yield db_session

        app.dependency_overrides[get_db_session] = test_session
        app.dependency_overrides[get_optional_job_queue] = lambda: queue
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        return client, queue
    return make


async def incidents_for(db_session, service: str) -> list[Incident]:
    return list(await db_session.scalars(select(Incident).where(Incident.service == service)))


async def test_an_alert_opens_one_incident_and_queues_its_investigation(make_api, db_session):
    api, queue = await make_api()
    service = f"svc-{uuid.uuid4().hex[:6]}"
    async with api:
        r = await api.post("/webhooks/alertmanager", json=payload(alert(service)))
        assert r.status_code == 200
        [outcome] = r.json()["outcomes"]
        assert outcome["action"] == "created" and outcome["investigation_enqueued"] is True
        for _ in range(3):  # Alertmanager re-sends it (group_interval, repeat_interval, retries)
            again = await api.post("/webhooks/alertmanager", json=payload(alert(service)))
            assert again.json()["outcomes"][0] | {"incident_id": None} == {
                "alertname": "ServiceErrorRateHigh", "fingerprint": outcome["fingerprint"], "action": "repeat",
                "incident_id": None, "investigation_enqueued": False, "reason": None}
    [incident] = await incidents_for(db_session, service)
    assert str(incident.id) == outcome["incident_id"] and incident.title == f"{service}: 40% of requests fail (5xx)"
    assert incident.started_at.isoformat() == "2026-12-12T09:00:00+00:00"
    assert incident.investigation_status.value == "queued"
    assert queue.jobs == [(INVESTIGATE, (str(incident.id),), f"investigate:{incident.id}")]
    row = await db_session.scalar(select(IncidentAlert).where(IncidentAlert.incident_id == incident.id))
    assert row.notifications == 4 and row.status == "firing"


async def test_related_alerts_merge_and_resolution_is_recorded(make_api, db_session):
    api, queue = await make_api()
    service = f"svc-{uuid.uuid4().hex[:6]}"
    errors = alert(service)
    latency = alert(service, "ServiceLatencyHigh", starts="2026-12-12T09:04:00Z")
    async with api:
        r = await api.post("/webhooks/alertmanager", json=payload(latency, errors))  # one group, two alerts
        actions = {o["alertname"]: o["action"] for o in r.json()["outcomes"]}
        assert actions == {"ServiceErrorRateHigh": "created", "ServiceLatencyHigh": "merged"}  # by startsAt
        resolved = await api.post("/webhooks/alertmanager", json=payload(alert(service, status="resolved")))
        assert resolved.json()["outcomes"][0]["action"] == "resolved"
        # the same alert firing again an hour later is a new outage: a new incident
        later = await api.post("/webhooks/alertmanager", json=payload(alert(service, starts="2026-12-12T10:30:00Z")))
        assert later.json()["outcomes"][0]["action"] == "created"
    first, second = sorted(await incidents_for(db_session, service), key=lambda i: i.started_at)
    count = await db_session.scalar(select(func.count()).select_from(IncidentAlert)
                                    .where(IncidentAlert.incident_id == first.id))
    assert count == 2 and second.started_at.hour == 10 and len(queue.jobs) == 2


async def test_alerts_merge_into_an_incident_opened_by_hand(make_api, db_session):
    api, queue = await make_api()
    service = f"svc-{uuid.uuid4().hex[:6]}"
    async with api:
        manual = await api.post("/incidents", json={"title": "checkout broken", "service": service,
                                                    "started_at": "2026-12-12T08:50:00Z"})
        r = await api.post("/webhooks/alertmanager", json=payload(alert(service)))
    assert r.json()["outcomes"][0] == {**r.json()["outcomes"][0], "action": "merged",
                                       "incident_id": manual.json()["id"]}
    assert queue.jobs == [] or all(j[0] != INVESTIGATE for j in queue.jobs)  # merged: nothing new to start


async def test_alerts_without_a_service_or_unknown_resolutions_are_ignored(make_api):
    api, _queue = await make_api()
    no_service = alert("x")
    del no_service["labels"]["service"]
    async with api:
        r = await api.post("/webhooks/alertmanager",
                           json=payload(no_service, alert(f"svc-{uuid.uuid4().hex[:6]}", status="resolved")))
    assert [(o["action"], o["reason"]) for o in r.json()["outcomes"]] == [
        ("ignored", "the alert has no `service` label"), ("ignored", "resolved, and never seen firing")]


async def test_bearer_token_is_required_when_configured(make_api):
    api, _queue = await make_api(alertmanager_token="s3cret-token-value")
    body = payload(alert(f"svc-{uuid.uuid4().hex[:6]}"))
    async with api:
        assert (await api.post("/webhooks/alertmanager", json=body)).status_code == 401
        wrong = await api.post("/webhooks/alertmanager", json=body, headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401 and wrong.headers["www-authenticate"] == "Bearer"
        ok = await api.post("/webhooks/alertmanager", json=body,
                            headers={"Authorization": "Bearer s3cret-token-value"})
        assert ok.status_code == 200


async def test_malformed_payloads_are_422(make_api):
    api, _queue = await make_api()
    bad = copy.deepcopy(payload(alert("svc")))
    bad["alerts"][0]["startsAt"] = "2026-12-12T09:00:00"  # no timezone
    async with api:
        assert (await api.post("/webhooks/alertmanager", json=bad)).status_code == 422
        assert (await api.post("/webhooks/alertmanager", json={"alerts": "nope"})).status_code == 422


async def test_with_redis_down_the_incident_stays_startable(make_api, db_session):
    """No job queue: the incident is still opened, and nothing claims an investigation is queued,
    so POST /incidents/{id}/investigate can start it once Redis is back."""
    api, _queue = await make_api()
    api._transport.app.dependency_overrides[get_optional_job_queue] = lambda: None
    service = f"svc-{uuid.uuid4().hex[:8]}"
    r = await api.post("/webhooks/alertmanager", json=payload(alert(service)))
    [outcome] = r.json()["outcomes"]
    assert outcome["action"] == "created" and outcome["investigation_enqueued"] is False
    [incident] = await incidents_for(db_session, service)
    await db_session.refresh(incident)
    assert incident.investigation_status is None  # not "queued" with no job behind it
