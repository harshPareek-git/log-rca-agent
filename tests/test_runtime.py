"""The runtime layer: services, deployments and incidents in the graph, joined to the code layer.
Over the real synced shop repo (conftest.indexed_shop)."""

import uuid

import httpx
import pytest

from rca.api.deps import get_db_session, get_graph_driver, get_optional_graph_driver
from rca.api.factory import create_app
from rca.graph import runtime, store

pytestmark = pytest.mark.anyio
APP = "samples/shop/app.py"
BUG = "shop: use clearer name for payment timeout setting"

# The walk, in one query: incident -> service -> the deployment live when it started -> release ->
# the functions changed by that release's commits -> those commits.
WALK = """
MATCH (i:Incident {id: $id})-[:AFFECTS]->(svc:Service)<-[:DEPLOYMENT_OF]-(d:Deployment)-[:RUNS]->(r:Release)
WHERE d.time <= i.started_at
WITH i, svc, d, r ORDER BY d.time DESC LIMIT 1
MATCH (r)-[:INCLUDES]->(c:Commit)<-[m:MODIFIED_BY {release: r.sha}]-(fn:Symbol)
RETURN svc.name AS service, d.ref AS deployed, r.refs AS release, fn.qualname AS function, c.message AS commit
"""


@pytest.fixture
async def api(indexed_shop, db_session, neo4j_driver):
    app = create_app(indexed_shop.settings)

    async def session():
        yield db_session

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[get_graph_driver] = lambda: neo4j_driver
    app.dependency_overrides[get_optional_graph_driver] = lambda: neo4j_driver
    service = f"shop-{uuid.uuid4().hex[:8]}"  # graph Service names are global: don't touch real ones
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.service = service
        client.shop = indexed_shop
        client.incidents = []
        yield client
    await neo4j_driver.execute_query(
        """MATCH (s:Service {name: $name}) OPTIONAL MATCH (s)<-[:DEPLOYMENT_OF]-(d:Deployment)
           DETACH DELETE s, d""", name=service)
    await neo4j_driver.execute_query("MATCH (i:Incident) WHERE i.id IN $ids DETACH DELETE i", ids=client.incidents)


async def incident(api, title, started_at, service=None, suspects=()):
    body = {"title": title, "service": service or api.service, "started_at": started_at,
            "suspects": [{"repo": "shop", "symbol": s} for s in suspects]}
    response = await api.post("/incidents", json=body)
    assert response.status_code == 201, response.text
    api.incidents.append(response.json()["id"])
    return response.json()["id"]


async def deploy(api, ref, at, env="prod"):
    response = await api.post("/deployments", json={"service": api.service, "env": env, "ref": ref,
                                                    "deployed_at": at})
    assert response.status_code == 201, response.text
    return response.json()


async def test_one_query_walks_incident_to_the_commit_that_changed_the_function(api, neo4j_driver):
    response = await api.post("/services", json={"name": api.service, "repo": "shop"})
    assert response.status_code == 201
    assert response.json()["repo"] == "shop"
    v1 = await deploy(api, "shop-v1", "2026-12-10T09:00:00Z")
    v2 = await deploy(api, api.shop.shas["shop-v2"][:10], "2026-12-11T09:00:00Z")  # a sha prefix works too
    assert (v1["sha"], v2["sha"]) == (api.shop.shas["shop-v1"], api.shop.shas["shop-v2"])
    staging = await deploy(api, "shop-v2", "2026-12-10T12:00:00Z", env="staging")
    assert staging["sha"] == api.shop.shas["shop-v2"]

    v2_incident = await incident(api, "payments timing out", "2026-12-11T09:30:00Z", suspects=[f"{APP}::charge_card"])

    records, _, _ = await neo4j_driver.execute_query(WALK, id=v2_incident)
    assert [dict(r) for r in records] == [{"service": api.service, "deployed": api.shop.shas["shop-v2"][:10],
                                           "release": ["shop-v2"], "function": f"{APP}::charge_card",
                                           "commit": BUG}]

    # The same, over HTTP, for prod only, with the suspect flagged.
    body = (await api.get(f"/incidents/{v2_incident}/changes", params={"env": "prod"})).json()
    assert (body["service"], body["env"], body["release"], body["refs"]) == (
        api.service, "prod", api.shop.shas["shop-v2"], ["shop-v2"])
    assert body["previous_release"] == api.shop.shas["shop-v1"]
    assert [(c["symbol"], c["message"], c["lines"], c["suspected"]) for c in body["changes"]] == [
        (f"{APP}::charge_card", BUG, [79], True)]

    # An incident while v1 was live is about v1 (its first release: all of its history).
    early = await incident(api, "early", "2026-12-10T10:00:00Z")
    body = (await api.get(f"/incidents/{early}/changes", params={"env": "prod"})).json()
    assert body["release"] == api.shop.shas["shop-v1"]
    # Before any deployment: nothing to say.
    before = await incident(api, "too early", "2026-12-01T00:00:00Z")
    assert (await api.get(f"/incidents/{before}/changes")).status_code == 404

    listed = (await api.get("/deployments", params={"service": api.service})).json()
    assert [d["ref"] for d in listed] == [api.shop.shas["shop-v2"][:10], "shop-v2", "shop-v1"]  # newest first


async def test_a_deployment_of_an_unknown_ref_is_linked_after_the_next_sync(api, neo4j_driver, db_session):
    await api.post("/services", json={"name": api.service, "repo": "shop"})
    pending = await deploy(api, "shop-v9", "2026-12-11T10:00:00Z")
    assert pending["sha"] is None

    # What a sync of a new tag does to the graph: a release named shop-v9 (here: main's commit).
    repo_id = str(api.shop.repo.id)
    main_uid = store.release_uid(repo_id, api.shop.shas["main"])
    await neo4j_driver.execute_query("MATCH (r:Release {uid: $uid}) SET r.refs = r.refs + 'shop-v9'", uid=main_uid)
    try:
        assert await runtime.refresh_repo(db_session, neo4j_driver, api.shop.repo.id) == 1
        records, _, _ = await neo4j_driver.execute_query(
            "MATCH (d:Deployment {id: $id})-[:RUNS]->(r:Release) RETURN r.uid AS uid", id=pending["id"])
        assert [r["uid"] for r in records] == [main_uid]
        listed = (await api.get("/deployments", params={"service": api.service})).json()
        assert listed[0]["sha"] == api.shop.shas["main"]
    finally:
        await neo4j_driver.execute_query(
            "MATCH (r:Release {uid: $uid}) SET r.refs = [x IN r.refs WHERE x <> 'shop-v9']", uid=main_uid)


async def test_similar_incidents_by_suspect_code_and_service(api):
    await api.post("/services", json={"name": api.service, "repo": "shop"})
    other = f"other-{uuid.uuid4().hex[:6]}"
    target = await incident(api, "now", "2026-12-11T09:30:00Z", suspects=[f"{APP}::charge_card"])
    both = await incident(api, "same code, same service", "2026-11-01T00:00:00Z",
                          suspects=[f"{APP}::charge_card", f"{APP}::place_order"])
    code_only = await incident(api, "same code elsewhere", "2026-11-02T00:00:00Z", service=other,
                               suspects=["charge_card"])  # a short name is stored as given; matches no symbol
    code_only_q = await incident(api, "same code elsewhere (qualname)", "2026-11-03T00:00:00Z", service=other,
                                 suspects=[f"{APP}::charge_card"])
    service_only = await incident(api, "same service", "2026-11-04T00:00:00Z")
    await incident(api, "unrelated", "2026-11-05T00:00:00Z", service=other)

    body = (await api.get(f"/incidents/{target}/similar")).json()
    assert [(i["id"], i["score"], i["shared_suspects"], i["same_service"]) for i in body["items"]] == [
        (both, 3.0, [f"{APP}::charge_card"], True),
        (code_only_q, 2.0, [f"{APP}::charge_card"], False),
        (service_only, 1.0, [], True),
    ]
    assert code_only not in [i["id"] for i in body["items"]]

    by_symbol = (await api.get("/incidents/similar", params={"repo": "shop", "symbol": "charge_card"})).json()
    assert {i["id"] for i in by_symbol["items"]} >= {target, both, code_only_q}
    by_service = (await api.get("/incidents/similar", params={"service": other})).json()
    assert len(by_service["items"]) == 3


async def test_runtime_errors(api):
    assert (await api.post("/services", json={"name": api.service, "repo": "nope"})).status_code == 422
    assert (await api.post("/services", json={"name": api.service, "repo": "shop"})).status_code == 201
    assert (await api.post("/services", json={"name": api.service, "repo": "shop"})).status_code == 409
    assert (await api.post("/services", json={"name": "bad name!", "repo": "shop"})).status_code == 422
    assert (await api.post("/deployments", json={"service": "nope", "ref": "x"})).status_code == 422
    assert (await api.get("/incidents/similar")).status_code == 422
    assert (await api.get("/incidents/similar", params={"symbol": "x"})).status_code == 422
    assert (await api.get("/incidents/similar", params={"repo": "shop", "symbol": "nope"})).status_code == 404
    assert (await api.get(f"/incidents/{uuid.uuid4()}/changes")).status_code == 404
    assert (await api.get(f"/incidents/{uuid.uuid4()}/similar")).status_code == 404
    services = (await api.get("/services")).json()
    assert api.service in [s["name"] for s in services]
