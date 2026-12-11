"""The Prometheus connector: caps, step planning, parsing and service_health (against a fake
Prometheus), plus a real round trip with the Prometheus of deploy/docker-compose.yml or CI."""

import math
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from rca.config import Settings
from rca.connectors.http import QueryRejected, UpstreamError
from rca.connectors.prometheus import PrometheusClient

pytestmark = pytest.mark.anyio
NOW = datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
MIN = timedelta(minutes=1)


def matrix(*series):
    return {"status": "success", "data": {"resultType": "matrix", "result": [
        {"metric": labels, "values": [[t.timestamp(), v] for t, v in values]} for labels, values in series]}}


def fake(handler, **kwargs):
    return PrometheusClient("http://prom.test", transport=httpx.MockTransport(handler), timeout_s=1,
                            max_window=timedelta(hours=6), max_points=100, **kwargs)


async def test_query_range_plans_a_step_and_parses_series():
    seen = {}

    def handler(request):
        seen.update(request.url.params)
        return httpx.Response(200, json=matrix(({"service": "shop"}, [(NOW - MIN, "1.5"), (NOW, "NaN")])))

    async with fake(handler) as prom:
        result = await prom.query_range(" up ", NOW - timedelta(hours=1), NOW)
    assert seen["query"] == "up"
    assert float(seen["step"]) == 37  # 3600 s / 99 intervals, rounded up: at most 100 points
    assert float(seen["start"]) == (NOW - timedelta(hours=1)).timestamp()
    assert result.series[0].labels == {"service": "shop"}
    assert result.series[0].samples[0].value == 1.5 and math.isnan(result.series[0].samples[1].value)
    assert not result.truncated

    async with fake(handler) as prom:  # short windows: never finer than the 5 s scrape interval
        assert (await prom.query_range("up", NOW - MIN, NOW)).step_seconds == 5


async def test_caps_are_enforced_before_anything_is_sent():
    def handler(request):
        raise AssertionError("must not be called")

    async with fake(handler) as prom:
        with pytest.raises(QueryRejected, match="longer than the 6:00:00 cap"):
            await prom.query_range("up", NOW - timedelta(hours=7), NOW)
        with pytest.raises(QueryRejected, match="more than 100 points"):
            await prom.query_range("up", NOW - timedelta(hours=1), NOW, step=timedelta(seconds=10))
        with pytest.raises(QueryRejected, match="after start"):
            await prom.query_range("up", NOW, NOW - MIN)
        with pytest.raises(QueryRejected, match="empty"):
            await prom.query_range("  ", NOW - MIN, NOW)
        with pytest.raises(QueryRejected, match="service must be"):
            await prom.service_health('shop"} or vector(1) #', NOW - MIN, NOW)
        with pytest.raises(QueryRejected, match="rate_window"):
            await prom.service_health("shop", NOW - MIN, NOW, rate_window="1m]) or up[")


async def test_too_many_series_are_cut_and_flagged():
    def handler(request):
        return httpx.Response(200, json=matrix(*(({"pod": str(i)}, [(NOW, "1")]) for i in range(5))))

    async with fake(handler, max_series=3) as prom:
        result = await prom.query_range("up", NOW - MIN, NOW)
    assert len(result.series) == 3 and result.truncated


async def test_errors_are_typed():
    def bad(request):
        return httpx.Response(400, json={"status": "error", "error": "parse error"})

    async with fake(bad) as prom:
        with pytest.raises(UpstreamError, match="HTTP 400") as e:
            await prom.query_range("up{", NOW - MIN, NOW)
    assert e.value.status == 400

    def vector(request):
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": []}})

    async with fake(vector) as prom:
        with pytest.raises(UpstreamError, match="expected a matrix"):
            await prom.query_range("up", NOW - MIN, NOW)


async def test_service_health_reads_rate_errors_and_p99():
    """A v2-style rollout: no errors, then most requests fail."""
    times = [NOW - timedelta(seconds=15 * i) for i in range(8, -1, -1)]
    queries = []

    def handler(request):
        q = request.url.params["query"]
        queries.append(q)
        if q.startswith("100 *"):
            values = ["0", "0", "0", "0", "15.8", "54.5", "85.8", "88.9", "88.9"]
        elif q.startswith("histogram_quantile"):
            values = ["0.01"] * 9
        else:
            values = ["0.8"] * 9
        return httpx.Response(200, json=matrix(({}, list(zip(times, values, strict=True)))))

    async with fake(handler) as prom:
        health = await prom.service_health("shop", times[0], times[-1], step=timedelta(seconds=15))
    assert queries == [
        'sum(rate(http_requests_total{service="shop"}[1m]))',
        '100 * (sum(rate(http_requests_total{service="shop",status=~"5.."}[1m])) or vector(0)) / '
        'sum(rate(http_requests_total{service="shop"}[1m]))',
        'histogram_quantile(0.99, sum by (le) (rate(http_request_duration_seconds_bucket{service="shop"}[1m])))',
    ]
    assert (health.error_pct.series[0].value, health.error_pct.max, health.error_pct.latest) == (0.0, 88.9, 88.9)
    assert health.request_rate.mean == pytest.approx(0.8)
    assert health.p99_seconds.latest == 0.01
    assert health.step_seconds == 15


async def test_a_real_prometheus_answers(require_service):
    settings = Settings(_env_file=None, openrouter_api_key="test-key")
    try:
        async with httpx.AsyncClient(timeout=2) as client:
            ready = (await client.get(f"{settings.prometheus_url}/-/ready")).status_code == 200
    except httpx.HTTPError:
        ready = False
    if not ready:
        require_service(f"Prometheus not reachable at {settings.prometheus_url}; run: "
                        "docker compose -f deploy/docker-compose.yml --profile observability up -d prometheus")
    async with PrometheusClient.from_settings(settings) as prom:
        end = datetime.now(UTC)
        result = await prom.query_range("vector(1)", end - timedelta(minutes=10), end)  # needs no scraped data
        assert len(result.series) == 1 and {s.value for s in result.series[0].samples} == {1.0}
        assert len(result.series[0].samples) == 121  # 10 min at the 5 s floor, both ends included
        assert await prom.query("vector(2)") == [({}, 2.0)]
        with pytest.raises(UpstreamError, match="HTTP 400"):
            await prom.query_range("sum(", end - timedelta(minutes=10), end)
        with pytest.raises(QueryRejected):
            await prom.query_range("vector(1)", end - timedelta(days=3), end)
