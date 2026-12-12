"""Live progress: events recorded and published in Redis, streamed as Server-Sent Events, and an
investigation's steps arriving through GET /incidents/{id}/events. Uses Redis database 15."""

import asyncio
import json
import uuid

import httpx
import pytest
from fake_claude import FakeClaude
from redis.asyncio import Redis
from test_agent import ERRORS, investigator, v2, v2_report  # noqa: F401  (v2 is a fixture)
from test_suspects import fake_loki

from rca import events
from rca.agent.runner import investigate
from rca.api.deps import get_db_session, get_job_queue
from rca.api.factory import create_app
from rca.config import Settings

pytestmark = pytest.mark.anyio


@pytest.fixture
async def redis(require_service):
    url = Settings(_env_file=None, openrouter_api_key="test-key").redis_url.get_secret_value().rsplit("/", 1)[0] + "/15"
    client = Redis.from_url(url)
    try:
        await client.ping()
    except OSError as e:
        await client.aclose()
        require_service(f"Redis not reachable: {e}")
    yield client
    await client.aclose()


def parse(frames: list[str]) -> list[dict]:
    """The events in SSE frames (keep-alives and the retry hint dropped)."""
    out = []
    for f in frames:
        lines = [line for line in f.strip().split("\n") if not line.startswith(":") and ": " in line]
        fields = dict(line.split(": ", 1) for line in lines)
        if "data" in fields:
            event = json.loads(fields["data"])
            assert fields["id"] == str(event["seq"]) and fields["event"] == event["type"]
            out.append(event)
    return out


async def collect(agen, limit: float = 10.0) -> list[str]:
    frames = []

    async def run():
        async for f in agen:
            frames.append(f)

    await asyncio.wait_for(run(), limit)
    return frames


async def test_replay_then_live_then_stop_at_finished(redis):
    incident = uuid.uuid4()
    assert await events.publish(redis, incident, {"type": "started"}) == 1
    await events.publish(redis, incident, {"type": "tool_call", "tool": "search_logs"})

    async def later():
        await asyncio.sleep(0.3)
        await events.publish(redis, incident, {"type": "evidence", "evidence_id": "E1"})
        await events.publish(redis, incident, {"type": "finished", "status": "done"})

    task = asyncio.create_task(later())
    got = parse(await collect(events.stream(redis, incident, heartbeat=0.1)))
    await task
    assert [(e["seq"], e["type"]) for e in got] == [(1, "started"), (2, "tool_call"), (3, "evidence"),
                                                      (4, "finished")]
    # reconnecting after 2 replays the rest; a stream that has finished ends at once
    assert [e["seq"] for e in parse(await collect(events.stream(redis, incident, after=2)))] == [3, 4]


async def test_keep_alives_while_waiting_and_follow(redis):
    incident = uuid.uuid4()
    await events.publish(redis, incident, {"type": "finished"})
    frames = []
    async for f in events.stream(redis, incident, follow=True, heartbeat=0.05):
        frames.append(f)
        if f == ": keep-alive\n\n":
            break
    assert frames[0] == "retry: 3000\n\n" and [e["type"] for e in parse(frames)] == ["finished"]


async def test_a_failing_publisher_never_breaks_the_run():
    class Broken:
        async def incr(self, key):
            raise ConnectionError("redis down")

    await events.publisher(Broken(), uuid.uuid4())({"type": "started"})  # logged, not raised


async def test_the_investigation_streams_its_steps(v2, indexed_shop, neo4j_driver, db_session, redis):  # noqa: F811
    incident, factory = v2
    sha = indexed_shop.shas["shop-v2"]
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))

    async def test_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = test_session
    app.dependency_overrides[get_job_queue] = lambda: redis
    fake = FakeClaude(investigator(incident.service, [v2_report(sha, ["E3", "E4", "E5"])]))

    async def agent():
        await asyncio.sleep(0.3)  # the client is already listening
        async with fake_loki(ERRORS) as loki:
            await investigate(incident.id, session_factory=factory, driver=neo4j_driver,
                              settings=indexed_shop.settings, client=fake.client(),
                              on_event=events.publisher(redis, incident.id),
                              connectors={"k8s": None, "loki": loki, "prom": None})

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(f"/incidents/{uuid.uuid4()}/events")).status_code == 404
        run = asyncio.create_task(agent())
        async with client.stream("GET", f"/incidents/{incident.id}/events") as response:
            assert response.headers["content-type"].startswith("text/event-stream")
            frames = [f + "\n\n" async for f in _frames(response)]
        await run
        got = parse(frames)
        types = [e["type"] for e in got]
        assert types[0] == "started" and types[-1] == "finished" and "report" in types
        assert [e["evidence_id"] for e in got if e["type"] == "evidence"] == ["E1", "E2", "E3", "E4", "E5"]
        assert [e["tool"] for e in got if e["type"] == "tool_call"][:2] == ["search_logs", "find_log_source"]
        assert any(e["type"] == "text" and "Root cause" in e["text"] for e in got)  # the hypothesis
        assert got[-1]["status"] == "done" and got[-1]["cost_usd"] > 0

        # reconnect with Last-Event-ID: only what came after
        last = got[-3]["seq"]
        response = await client.get(f"/incidents/{incident.id}/events", headers={"Last-Event-ID": str(last)})
        assert [e["seq"] for e in parse(response.text.split("\n\n"))] == [got[-2]["seq"], got[-1]["seq"]]
    await redis.delete(*events._keys(incident.id))


async def _frames(response):
    buffer = ""
    async for chunk in response.aiter_text():
        buffer += chunk
        while "\n\n" in buffer:
            f, buffer = buffer.split("\n\n", 1)
            yield f
