"""The Loki connector: caps, retries and parsing (against a fake Loki), and a real round trip
(lines pushed to the Loki of deploy/docker-compose.yml or CI, then queried back)."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import anyio
import httpx
import pytest

from rca.config import Settings
from rca.connectors.http import QueryRejected, UpstreamError
from rca.connectors.loki import LokiClient

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)


def streams(*entries):
    """Loki's query_range body for (labels, [(ns, line), ...]) entries."""
    return {"status": "success", "data": {"resultType": "streams", "result": [
        {"stream": labels, "values": [[str(ns), line] for ns, line in values]} for labels, values in entries]}}


def ns(t: datetime) -> int:
    return int(t.timestamp()) * 1_000_000_000


def fake(handler):
    return LokiClient("http://loki.test", transport=httpx.MockTransport(handler), max_window=6 * HOUR,
                      max_lines=100, timeout_s=1)


async def test_parses_streams_newest_first_and_sends_nanoseconds():
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        return httpx.Response(200, json=streams(
            ({"service": "shop", "level": "ERROR"}, [(ns(NOW - 60 * timedelta(seconds=1)), "first error")]),
            ({"service": "shop", "level": "INFO"}, [(ns(NOW - timedelta(seconds=10)), "later info")]),
        ))

    async with fake(handler) as loki:
        result = await loki.query_range(' {service="shop"} ', NOW - HOUR, NOW, limit=10)
    assert seen["query"] == '{service="shop"}'
    assert seen["start"] == str(ns(NOW - HOUR)) and seen["end"] == str(ns(NOW))
    assert (seen["limit"], seen["direction"]) == ("10", "backward")
    assert [(entry.line, entry.labels["level"]) for entry in result.lines] == [
        ("later info", "INFO"), ("first error", "ERROR")]
    assert result.lines[0].timestamp == NOW - timedelta(seconds=10)
    assert not result.truncated


async def test_caps_are_enforced_before_anything_is_sent():
    def handler(request):
        raise AssertionError("must not be called")

    async with fake(handler) as loki:
        with pytest.raises(QueryRejected, match="longer than the 6:00:00 cap"):
            await loki.query_range('{service="shop"}', NOW - 7 * HOUR, NOW)
        with pytest.raises(QueryRejected, match="limit"):
            await loki.query_range('{service="shop"}', NOW - HOUR, NOW, limit=101)
        with pytest.raises(QueryRejected, match="only log queries"):
            await loki.query_range('rate({service="shop"}[5m])', NOW - HOUR, NOW)
        with pytest.raises(QueryRejected, match="after start"):
            await loki.query_range('{service="shop"}', NOW, NOW - HOUR)
        with pytest.raises(QueryRejected, match="timezone"):
            await loki.query_range('{service="shop"}', datetime(2026, 1, 1), datetime(2026, 1, 1, 1))


async def test_retries_transient_failures_but_not_bad_queries():
    calls = []

    def flaky(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused")
        if len(calls) == 2:
            return httpx.Response(503, text="ingester not ready")
        return httpx.Response(200, json=streams(({"service": "shop"}, [(ns(NOW), "ok")])))

    async with fake(flaky) as loki:
        loki_result = await loki.query_range('{service="shop"}', NOW - HOUR, NOW)
    assert len(calls) == 3 and loki_result.lines[0].line == "ok"

    calls.clear()

    def bad_query(request):
        calls.append(1)
        return httpx.Response(400, text="parse error at line 1, col 10: syntax error")

    async with fake(bad_query) as loki:
        with pytest.raises(UpstreamError, match="HTTP 400: parse error") as e:
            await loki.query_range('{service="shop"', NOW - HOUR, NOW)
    assert e.value.status == 400 and len(calls) == 1

    def down(request):
        raise httpx.ConnectTimeout("slow")

    async with fake(down) as loki:
        with pytest.raises(UpstreamError, match="failed after 3 tries"):
            await loki.query_range('{service="shop"}', NOW - HOUR, NOW)


async def test_limit_reached_is_reported_as_truncated():
    def handler(request):
        return httpx.Response(200, json=streams(({"service": "shop"}, [(ns(NOW) - i, f"line {i}") for i in range(5)])))

    async with fake(handler) as loki:
        result = await loki.query_range('{service="shop"}', NOW - HOUR, NOW, limit=5)
    assert result.truncated and len(result.lines) == 5


# --- against a real Loki --------------------------------------------------------------------

SHOP_LINES = [
    "2026-12-11 09:20:01 INFO  [checkout] order_id=1001 Checkout started items={'mug': 1} total=12.00",
    "2026-12-11 09:20:01 ERROR [checkout] order_id=1001 Checkout failed\nTraceback (most recent call last):\n"
    "  File \"/app/app.py\", line 79, in charge_card\nKeyError: 'timeout_seconds'",
    "2026-12-11 09:20:02 INFO  [checkout] order_id=1002 Checkout started items={'mug': 2} total=24.00",
    "2026-12-11 09:20:02 ERROR [checkout] order_id=1002 Checkout failed\nKeyError: 'timeout_seconds'",
]


@pytest.fixture
async def real_loki(require_service):
    settings = Settings(_env_file=None, openrouter_api_key="test-key")
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            ready = await client.get(f"{settings.loki_url}/ready")
    except httpx.HTTPError:
        ready = None
    if ready is None or ready.status_code != 200:
        require_service(f"Loki not reachable at {settings.loki_url}; run: "
                        "docker compose -f deploy/docker-compose.yml --profile observability up -d loki")
    async with LokiClient.from_settings(settings) as loki:
        yield loki


async def test_returns_shop_error_lines_from_a_real_loki(real_loki):
    service = f"shop-test-{uuid.uuid4().hex[:8]}"  # a stream of our own: no other data matches
    base = time.time_ns() - 5_000_000_000
    payload = {"streams": [  # one stream per line: its own level label, as the shipper sends them
        {"stream": {"service": service, "level": line.split()[2]}, "values": [[str(base + i * 1_000_000), line]]}
        for i, line in enumerate(SHOP_LINES)]}
    async with httpx.AsyncClient(timeout=5) as client:
        pushed = await client.post(f"{real_loki.base_url}/loki/api/v1/push", content=json.dumps(payload),
                                   headers={"content-type": "application/json"})
    assert pushed.status_code == 204, pushed.text

    end = datetime.now(UTC) + timedelta(seconds=5)
    result = None
    for _ in range(40):  # ingestion is asynchronous: give it a few seconds
        result = await real_loki.query_range(f'{{service="{service}"}} |= "ERROR"', end - HOUR, end, limit=50)
        if len(result.lines) == 2:
            break
        await anyio.sleep(0.25)
    assert result is not None
    assert [entry.line.splitlines()[0] for entry in result.lines] == [
        "2026-12-11 09:20:02 ERROR [checkout] order_id=1002 Checkout failed",
        "2026-12-11 09:20:01 ERROR [checkout] order_id=1001 Checkout failed",
    ]
    assert all(entry.labels["service"] == service and entry.labels["level"] == "ERROR" for entry in result.lines)
    assert "KeyError: 'timeout_seconds'" in result.lines[1].line  # a traceback stays with its entry

    assert service in await real_loki.label_values("service", end - HOUR, end)
    with pytest.raises(QueryRejected):  # an over-wide window is refused, real Loki or not
        await real_loki.query_range(f'{{service="{service}"}}', end - timedelta(days=2), end)
