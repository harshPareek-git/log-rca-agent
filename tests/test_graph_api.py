"""The code graph API over a real synced repo (git + code-review-graph + Neo4j + Postgres):
release pinning, limits, cross-service paths, changes between releases, and the source jail."""
import shutil

import httpx
import pytest
from gitutil import commit, git, make_repo
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca.api.deps import get_db_session, get_graph_driver
from rca.api.factory import create_app
from rca.config import PROJECT_ROOT, Settings
from rca.core.models import RepoCreate
from rca.db.repos import create_repo
from rca.graph import store
from rca.graph.indexer import GraphIndexer
from rca.repos.sync import sync_repo

pytestmark = pytest.mark.anyio
SHOP = PROJECT_ROOT / "samples" / "shop"
APP = "samples/shop/app.py"
V2 = (SHOP / "app.py").read_text()
V1 = V2.replace('settings["timeout_seconds"]', 'settings["timeout_s"]')


@pytest.fixture
async def api(db_session, neo4j_driver, tmp_path, require_service):
    """shop-v1, shop-v2, then main (adds traffic.py, which POSTs /checkout, and a second
    place_order in util.py), synced and indexed; an API client on top."""
    if shutil.which("code-review-graph") is None:
        require_service("code-review-graph not installed; run: uv tool install code-review-graph==2.4.0")
    origin = make_repo(tmp_path / "origin", {APP: V1})
    git(origin, "tag", "shop-v1")
    commit(origin, {APP: V2})
    git(origin, "tag", "shop-v2")
    commit(origin, {"samples/shop/traffic.py": (SHOP / "traffic.py").read_text(),
                    "samples/shop/util.py": "def place_order():\n    pass\n"})

    repo = await create_repo(db_session, RepoCreate(name="shop", url=str(origin), subdir="samples/shop",
                                                    release_pattern="shop-v*"))
    idle = await create_repo(db_session, RepoCreate(name="never-synced", url=str(origin)))
    await db_session.commit()
    settings = Settings(_env_file=None, openrouter_api_key="test-key", repo_cache_dir=tmp_path / "repos",
                        graph_cache_dir=tmp_path / "graphs")
    ctx = {"session_factory": async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                                                 expire_on_commit=False),
           "settings": settings, "indexer": GraphIndexer(neo4j_driver, settings), "job_id": "test"}
    assert await sync_repo(ctx, str(repo.id)) == "synced"

    app = create_app(settings)

    async def session():
        yield db_session

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[get_graph_driver] = lambda: neo4j_driver
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.base = f"/repos/{repo.id}/graph"
        client.idle = f"/repos/{idle.id}/graph"
        client.shas = {r: git(origin, "rev-parse", r) for r in ("shop-v1", "shop-v2", "main")}
        yield client
    await store.delete_repo(neo4j_driver, str(repo.id))


def names(items):
    return [(i["depth"], i["symbol"]["qualname"]) for i in items]


async def test_callers_of_callers_in_one_request_pinned_to_a_release(api):
    response = await api.get(f"{api.base}/callers", params={"symbol": "charge_card", "depth": 2, "release": "shop-v1"})

    assert response.status_code == 200
    body = response.json()
    assert body["release"] == api.shas["shop-v1"]
    assert names(body["items"]) == [(1, f"{APP}::place_order"), (2, f"{APP}::checkout")]
    assert body["items"][1]["via"] == [f"{APP}::checkout", f"{APP}::place_order", f"{APP}::charge_card"]
    assert body["items"][0]["symbol"]["start_line"] == 91  # located in that release

    # At main (the default), traffic.py's main reaches it too, through the POST /checkout route.
    body = (await api.get(f"{api.base}/callers", params={"symbol": f"{APP}::charge_card", "depth": 4})).json()
    assert body["release"] == api.shas["main"]
    assert names(body["items"])[-1] == (4, "samples/shop/traffic.py::main")
    assert body["items"][-1]["via"][1] == "POST /checkout"
    cut = (await api.get(f"{api.base}/callers", params={"symbol": f"{APP}::charge_card", "depth": 4,
                                                         "limit": 1})).json()
    assert len(cut["items"]) == 1 and cut["truncated"] is True


async def test_changed_between_releases(api):
    body = (await api.get(f"{api.base}/changes", params={"from": "shop-v1", "to": "shop-v2"})).json()
    assert [(c["change"], c["symbol"]["qualname"]) for c in body["items"]] == \
        [("modified", APP), ("modified", f"{APP}::charge_card")]
    assert (body["from_release"], body["to_release"]) == (api.shas["shop-v1"], api.shas["shop-v2"])

    body = (await api.get(f"{api.base}/changes", params={"from": "shop-v2", "kind": "function"})).json()
    assert {(c["change"], c["symbol"]["qualname"]) for c in body["items"]} == {
        ("added", "samples/shop/traffic.py::main"), ("added", "samples/shop/util.py::place_order")}


async def test_path_flows_impact_and_lookup(api):
    path = (await api.get(f"{api.base}/path", params={"from": "samples/shop/traffic.py::main",
                                                       "to": "charge_card"})).json()
    assert [n["qualname"].rsplit("::", 1)[-1] for n in path["nodes"]] == \
        ["main", "POST /checkout", "checkout", "place_order", "charge_card"]

    flows = {f["entry"]["qualname"]: f for f in (await api.get(f"{api.base}/flows")).json()["flows"]}
    checkout = flows[f"{APP}::checkout"]
    assert checkout["triggers"] == ["POST /checkout"]
    assert f"{APP}::charge_card" in [s["symbol"]["qualname"] for s in checkout["steps"]]
    assert flows["samples/shop/traffic.py::main"]["triggers"] == ["main"]

    impact = (await api.get(f"{api.base}/impact", params={"symbol": "charge_card"})).json()
    assert impact["entry_points"] == ["POST /checkout"]
    assert {c["symbol"]["qualname"] for c in impact["callers"]} >= {f"{APP}::place_order", f"{APP}::checkout"}

    found = (await api.get(f"{api.base}/symbols", params={"q": "place_order"})).json()
    assert [s["qualname"] for s in found] == [f"{APP}::place_order", "samples/shop/util.py::place_order"]
    ambiguous = await api.get(f"{api.base}/callers", params={"symbol": "place_order"})
    assert ambiguous.status_code == 409
    assert len(ambiguous.json()["detail"]["candidates"]) == 2


async def test_read_source_at_a_release_and_the_jail(api):
    v1 = (await api.get(f"{api.base}/source", params={"symbol": "charge_card", "release": "shop-v1"})).json()
    v2 = (await api.get(f"{api.base}/source", params={"symbol": "charge_card", "release": "shop-v2"})).json()
    assert v1["lines"][0].startswith("def charge_card(") and (v1["start_line"], v1["end_line"]) == (77, 86)
    assert 'settings["timeout_s"]' in v1["lines"][2] and 'settings["timeout_seconds"]' in v2["lines"][2]

    lines = (await api.get(f"{api.base}/source", params={"path": APP, "start": 1, "end": 3})).json()
    assert lines["lines"] == V2.splitlines()[:3]

    for path in ("../../etc/passwd", "/etc/passwd", ".env", "samples/shop/../../.git/config", "README.md"):
        response = await api.get(f"{api.base}/source", params={"path": path})
        assert response.status_code == 404, path  # only files in that release's graph
    assert (await api.get(f"{api.base}/source")).status_code == 422


async def test_errors_and_limits(api):
    assert (await api.get(f"{api.base}/callers", params={"symbol": "charge_card", "depth": 7})).status_code == 422
    assert (await api.get(f"{api.base}/callers", params={"symbol": "x", "release": "v9"})).status_code == 404
    assert (await api.get(f"{api.base}/callers", params={"symbol": "nope"})).status_code == 404
    assert (await api.get(f"{api.idle}/flows")).status_code == 409  # not indexed yet
    assert (await api.get("/repos/00000000-0000-0000-0000-000000000000/graph/flows")).status_code == 404
