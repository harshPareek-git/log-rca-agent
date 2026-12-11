"""The MCP server: tools over a real indexed repo through an in-memory MCP client, the audit log,
bearer auth, and embeddings that are computed once per unique body."""
import json

import httpx
import pytest
from mcp import Client

from rca.mcp_server import Audit, BearerAuth, build_server

pytestmark = pytest.mark.anyio
APP = "samples/shop/app.py"
TOOLS = {"list_repos", "find_symbol", "callers", "callees", "path", "flows", "impact", "changes", "read_source",
         "search_code"}


@pytest.fixture
def server(indexed_shop, neo4j_driver, tmp_path):
    audit = Audit(tmp_path / "audit.jsonl")
    srv = build_server(indexed_shop.session_factory, neo4j_driver, indexed_shop.settings, indexed_shop.embedder,
                       audit)
    srv.audit_path = audit.path
    return srv


def structured(result):
    assert not result.is_error, result.content
    return result.structured_content.get("result", result.structured_content)


async def test_tools_answer_what_calls_charge_card(server):
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
        assert {t.name for t in tools} == TOOLS
        assert all(t.annotations.read_only_hint for t in tools)

        repos = structured(await client.call_tool("list_repos", {}))
        assert "shop" in [r["name"] for r in repos]
        callers = structured(await client.call_tool("callers", {"repo": "shop", "symbol": "charge_card",
                                                                "depth": 2, "release": "shop-v1"}))
        assert [(i["depth"], i["symbol"]["qualname"]) for i in callers["items"]] == \
            [(1, f"{APP}::place_order"), (2, f"{APP}::checkout")]
        changed = structured(await client.call_tool("changes", {"repo": "shop", "from_release": "shop-v1",
                                                                "to_release": "shop-v2", "kind": "function"}))
        assert [c["symbol"]["qualname"] for c in changed["items"]] == [f"{APP}::charge_card"]
        source = structured(await client.call_tool("read_source", {"repo": "shop", "symbol": "charge_card",
                                                                   "release": "shop-v1"}))
        assert 'settings["timeout_s"]' in source["lines"][2]

        missing = await client.call_tool("callers", {"repo": "shop", "symbol": "nope"})
        assert missing.is_error and "no symbol 'nope'" in missing.content[0].text
        too_deep = await client.call_tool("callers", {"repo": "shop", "symbol": "charge_card", "depth": 9})
        assert too_deep.is_error

    audit = [json.loads(line) for line in server.audit_path.read_text().splitlines()]
    assert [a["tool"] for a in audit] == ["list_repos", "callers", "changes", "read_source", "callers", "callers"]
    assert audit[1]["args"] == {"repo": "shop", "symbol": "charge_card", "depth": 2, "release": "shop-v1",
                                "cross_service": True, "limit": 100}
    assert [a["ok"] for a in audit[-2:]] == [False, False]


async def test_search_code_finds_by_meaning(server):
    async with Client(server) as client:
        hits = structured(await client.call_tool("search_code", {"repo": "shop", "query": "charge the card payment",
                                                                 "release": "shop-v2"}))
    assert hits["model"].startswith("hash-")
    assert f"{APP}::charge_card" in [h["symbol"]["qualname"] for h in hits["items"][:3]]


async def test_each_unique_body_is_embedded_once(indexed_shop):
    v1, v2, main = indexed_shop.index_logs  # releases in the order they were indexed
    assert v1["refs"] == ["shop-v1"] and v1["embedded"] > 1
    assert v2["embedded"] == 1  # only charge_card changed
    assert main["embedded"] == 2  # traffic.py::main and util.py::place_order are new
    assert main["embeddings_reused"] == v1["embedded"]  # v1 bodies minus old charge_card, plus v2 charge_card


async def test_bearer_token_is_required():
    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    app = BearerAuth(inner, "s3cret-token-0123456789")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/mcp")).status_code == 401
        assert (await client.post("/mcp", headers={"Authorization": "Bearer wrong"})).status_code == 401
        ok = await client.post("/mcp", headers={"Authorization": "Bearer s3cret-token-0123456789"})
        assert ok.status_code == 200
