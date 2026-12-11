"""Tracebacks in logs -> frames -> functions at the deployed release."""

import uuid
from datetime import UTC, datetime

import pytest

from rca.correlate.stacktrace import Frame, Resolver, culprit, load_resolver, parse_tracebacks, resolver_from_rows
from rca.graph import runtime

pytestmark = pytest.mark.anyio
APP = "samples/shop/app.py"

# As the v2 shop container prints it (Python 3.12, with the caret lines).
V2_ERROR = """2026-12-11 16:31:11 ERROR [checkout] order_id=1048 Checkout failed
Traceback (most recent call last):
  File "/app/app.py", line 97, in place_order
    receipt = charge_card(order_id, total, card)
              ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
  File "/app/app.py", line 79, in charge_card
    timeout = settings["timeout_seconds"]
              ~~~~~~~~^^^^^^^^^^^^^^^^^^^
KeyError: 'timeout_seconds'"""

CHAINED = """Traceback (most recent call last):
  File "/srv/venv/lib/python3.12/site-packages/httpx/_client.py", line 1010, in send
    response = self._send_handling_auth(
  File "/srv/app/payments/gateway.py", line 41, in charge
    return client.post(url)
httpx.ConnectTimeout: timed out

The above exception was the direct cause of the following exception:

Traceback (most recent call last):
  File "/srv/app/payments/views.py", line 12, in pay
    gateway.charge(order)
  File "/srv/app/payments/gateway.py", line 44, in charge
    raise GatewayDown("payment gateway unreachable") from e
payments.gateway.GatewayDown: payment gateway unreachable
2026-12-11 09:00:01 INFO  [x] next entry"""


def test_parse_the_v2_traceback():
    [tb] = parse_tracebacks(V2_ERROR)
    assert (tb.exception, tb.message) == ("KeyError", "'timeout_seconds'")
    assert tb.frames == [
        Frame("/app/app.py", 97, "place_order", "receipt = charge_card(order_id, total, card)"),
        Frame("/app/app.py", 79, "charge_card", 'timeout = settings["timeout_seconds"]'),
    ]
    assert tb.caused_by is None


def test_parse_chained_tracebacks():
    cause, top = parse_tracebacks(CHAINED)
    assert (cause.exception, cause.message) == ("httpx.ConnectTimeout", "timed out")
    assert (top.exception, top.message) == ("payments.gateway.GatewayDown", "payment gateway unreachable")
    assert top.caused_by is cause
    assert [f.function for f in top.frames] == ["pay", "charge"]
    assert parse_tracebacks("no traceback here") == []


def rows(*specs):
    out = []
    for path, functions in specs:
        out.append({"qualname": path, "kind": "file", "name": path.rsplit("/", 1)[-1], "path": path,
                    "start": 1, "end": 200})
        for name, start, end in functions:
            out.append({"qualname": f"{path}::{name}", "kind": "function", "name": name.rsplit(".", 1)[-1],
                        "path": path, "start": start, "end": end})
    return out


def test_paths_are_matched_by_suffix_and_libraries_are_external():
    resolver = resolver_from_rows(rows(
        ("svc/payments/gateway.py", [("Gateway", 30, 60), ("Gateway.charge", 38, 50)]),
        ("svc/payments/views.py", [("pay", 10, 15)]),
        ("svc/orders/views.py", [("pay", 10, 15)]),
    ))
    cause, top = parse_tracebacks(CHAINED)
    lib, own = resolver.resolve(cause)
    assert lib.external and lib.symbol is None
    assert (own.path, own.symbol, own.name_matches) == (
        "svc/payments/gateway.py", "svc/payments/gateway.py::Gateway.charge", True)
    views, charge = resolver.resolve(top)
    assert views.symbol == "svc/payments/views.py::pay"  # payments/views.py beats orders/views.py
    assert culprit(resolver.resolve(top)) == charge

    assert Resolver(files=["a/views.py", "b/views.py"]).repo_path("/srv/views.py") is None  # a tie: unknown


def test_module_level_frames_and_renamed_functions():
    resolver = resolver_from_rows(rows(("app.py", [("handler", 10, 20)])))
    top = resolver.resolve_frame(Frame("/app/app.py", 3, "<module>"))
    assert (top.symbol, top.name_matches) == ("app.py", True)
    moved = resolver.resolve_frame(Frame("/app/app.py", 12, "old_name"))
    assert (moved.symbol, moved.name_matches) == ("app.py::handler", False)  # the deployed code differs


async def test_v2_keyerror_resolves_to_charge_card_line_79_at_the_deployed_release(indexed_shop, neo4j_driver):
    service = f"shop-{uuid.uuid4().hex[:8]}"
    repo = indexed_shop.repo
    deployments = [
        {"id": str(uuid.uuid4()), "service": service, "env": "prod", "ref": tag, "sha": indexed_shop.shas[tag],
         "time": at, "release": f"{repo.id}@{indexed_shop.shas[tag]}"}
        for tag, at in (("shop-v1", "2026-12-10T09:00:00+00:00"), ("shop-v2", "2026-12-11T09:00:00+00:00"))]
    await runtime.upsert(neo4j_driver, services=[{"name": service, "repo_id": str(repo.id)}], deployments=deployments)
    try:
        deployed = await runtime.deployed_release(neo4j_driver, service, datetime(2026, 12, 11, 16, 31, tzinfo=UTC))
        assert deployed is not None and (deployed["ref"], deployed["sha"]) == ("shop-v2", indexed_shop.shas["shop-v2"])
        earlier = await runtime.deployed_release(neo4j_driver, service, datetime(2026, 12, 10, 12, tzinfo=UTC))
        assert earlier is not None and earlier["ref"] == "shop-v1"
        assert await runtime.deployed_release(neo4j_driver, service, datetime(2026, 1, 1, tzinfo=UTC)) is None

        resolver = await load_resolver(neo4j_driver, deployed["repo_id"], deployed["sha"])
        [tb] = parse_tracebacks(V2_ERROR)
        frames = resolver.resolve(tb)
        assert [(f.symbol, f.line, f.name_matches) for f in frames] == [
            (f"{APP}::place_order", 97, True), (f"{APP}::charge_card", 79, True)]
        top = culprit(frames)
        assert top is not None and (top.symbol, top.line, top.start_line, top.end_line) == (
            f"{APP}::charge_card", 79, 77, 86)
        assert top.frame.code == 'timeout = settings["timeout_seconds"]'
    finally:
        await neo4j_driver.execute_query(
            "MATCH (s:Service {name: $n}) OPTIONAL MATCH (s)<-[:DEPLOYMENT_OF]-(d) DETACH DELETE s, d", n=service)
