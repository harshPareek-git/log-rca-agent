"""The deploy timeline: rollouts (image tag -> commit) and ConfigMap changes in order, per service.
Pure parts on fixed data; storage and tag resolution on the real synced shop (conftest.indexed_shop);
the whole thing against the local kind cluster when deploy/k8s/up.sh has been run."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from rca.api.deps import get_db_session, get_graph_driver, get_optional_graph_driver
from rca.api.factory import create_app
from rca.config import PROJECT_ROOT, Settings
from rca.connectors.http import ConnectorError
from rca.connectors.k8s import ConfigMapState, Event, K8sClient, Revision, template_configmaps
from rca.connectors.loki import LokiClient
from rca.correlate.deploy_timeline import (
    ConfigVersion,
    TimelineEvent,
    config_diff,
    config_events,
    config_versions,
    describe,
    merge,
    record_configmaps,
    rollout_events,
    rollout_times,
    service_timeline,
)
from rca.db import runtime as db
from rca.graph import runtime

pytestmark = pytest.mark.anyio
T0 = datetime(2026, 12, 11, 16, 0, tzinfo=UTC)
CONFIG_V1 = "[payment]\ngateway = \"fakepay\"\ntimeout_s = 2.0\ndecline_rate = 0.1\n"
CONFIG_V2 = CONFIG_V1.replace("decline_rate = 0.1", "decline_rate = 0.12")


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def revision(n, rs, tag, created, configmaps=("shop-config",), cause=None):
    return Revision(revision=n, replicaset=rs, images={"shop": f"rca-shop:{tag}"}, tags=[tag], created_at=created,
                    replicas=0, ready_replicas=0, change_cause=cause, current=False, configmaps=list(configmaps))


def scaled_up(rs, when):
    return Event(time=when, type="Normal", reason="ScalingReplicaSet", object="Deployment/shop",
                 message=f"Scaled up replica set {rs} from 0 to 2", count=1)


def test_a_rollout_is_dated_by_its_replicaset():
    revs = [revision(1, "shop-a", "v1", at(0)), revision(2, "shop-b", "v2", at(10))]
    assert rollout_times(revs, []) == {1: (at(0), False), 2: (at(10), False)}


def test_a_rollback_reuses_an_old_replicaset_so_its_latest_scale_up_from_zero_dates_it():
    # rev 3 is rev 1's ReplicaSet again (created at 0): it rolled out when it was scaled up from 0 at 30
    revs = [revision(2, "shop-b", "v2", at(10)), revision(3, "shop-a", "v1", at(0))]
    events = [scaled_up("shop-a", at(0)), scaled_up("shop-a", at(30)), scaled_up("shop-b", at(10)),
              Event(time=at(31), type="Normal", reason="ScalingReplicaSet", object="Deployment/shop",
                    message="Scaled up replica set shop-a from 1 to 2", count=1)]  # not a rollout
    assert rollout_times(revs, events) == {2: (at(10), False), 3: (at(30), False)}
    # the events have expired: keep the creation time, flagged (a lower revision is newer)
    assert rollout_times(revs, []) == {2: (at(10), False), 3: (at(0), True)}


def test_after_a_rollback_the_old_revision_numbers_are_gone_but_events_still_date_them():
    # what the kind cluster shows after v1 -> v2 -> undo -> v2: only revs 3 (v1) and 4 (v2) are left
    revs = [revision(3, "shop-a", "v1", at(0)), revision(4, "shop-b", "v2", at(4))]
    events = [scaled_up("shop-a", at(0)), scaled_up("shop-b", at(13)), scaled_up("shop-a", at(10)),
              Event(time=at(4), type="Normal", reason="ScalingReplicaSet", object="Deployment/shop",
                    message="Scaled up replica set shop-b to 1", count=1)]  # the older message form
    assert rollout_times(revs, events) == {3: (at(10), False), 4: (at(13), False)}


def test_rollout_events_name_tags_and_commits():
    revs = [revision(1, "shop-a", "v1", at(0)), revision(2, "shop-b", "v2", at(10), cause="shop v2"),
            revision(3, "shop-c", "v2", at(20), configmaps=("shop-config", "flags"))]
    events = rollout_events(revs, [], {"v1": "2f630da" + "0" * 33, "v2": "f590dc1" + "0" * 33})
    assert [e.summary for e in events] == [
        "rollout rev 1: v1 (2f630da)",
        "rollout rev 2: v1 -> v2 (2f630da -> f590dc1) [shop v2]",
        "rollout rev 3: v2 again (pod template changed, same image) (f590dc1 -> f590dc1); "
        "configmaps ['shop-config'] -> ['shop-config', 'flags']",
    ]
    assert (events[1].from_ref, events[1].to_ref, events[1].to_sha[:7]) == ("v1", "v2", "f590dc1")


def test_unresolved_tags_still_make_a_rollout():
    events = rollout_events([revision(1, "a", "v1", at(0)), revision(2, "b", "v9", at(5))], [], {"v1": None})
    assert events[1].summary == "rollout rev 2: v1 -> v9" and events[1].to_sha is None


def test_config_diff_shows_changed_lines_per_key():
    assert config_diff({"config.toml": CONFIG_V1}, {"config.toml": CONFIG_V2}) == [
        "config.toml: -decline_rate = 0.1", "config.toml: +decline_rate = 0.12"]
    assert config_diff({"a": "1"}, {"b": "2"}) == ["a: removed", "b: added"]
    many = config_diff({"k": "\n".join(map(str, range(30)))}, {"k": ""}, max_lines=5)
    assert len(many) == 6 and many[-1] == "... 25 more changed lines"


def test_config_events_first_version_then_only_real_changes():
    def version(rv, data, minutes):
        return ConfigVersion(name="shop-config", resource_version=str(rv), digest=ConfigMapState.digest_of(data),
                             data=data, time=at(minutes))
    events = config_events([version(12, {"config.toml": CONFIG_V2}, 5), version(10, {"config.toml": CONFIG_V1}, 0),
                            version(11, {"config.toml": CONFIG_V1}, 3)])  # 11: rewritten, same contents
    assert [(e.time, e.summary) for e in events] == [
        (at(0), "configmap shop-config: first recorded version"),
        (at(5), "configmap shop-config changed: config.toml: -decline_rate = 0.1; config.toml: +decline_rate = 0.12"),
    ]


def test_merge_orders_the_window_and_remembers_what_was_running():
    def event(kind, minutes):
        return TimelineEvent(time=at(minutes), kind=kind, source="k8s", summary=f"{kind}@{minutes}")
    running, events = merge([event("errors", 12), event("rollout", 10), event("rollout", -30),
                             event("config", 10), event("rollout", 99)], at(0), at(60))
    assert running.summary == "rollout@-30"
    assert [e.summary for e in events] == ["rollout@10", "config@10", "errors@12"]


def test_describe_counts_minutes_from_the_last_rollout_to_the_first_error():
    rows = describe(type("T", (), {"running_at_start": None, "events": [
        TimelineEvent(time=at(0), kind="rollout", source="k8s", summary="v1 -> v2"),
        TimelineEvent(time=at(2), kind="errors", source="loki", summary="first error")]})())
    assert rows[1]["minutes_after_last_rollout"] == 2.0


def test_template_configmaps_finds_every_kind_of_reference():
    template = {"spec": {
        "volumes": [{"name": "c", "configMap": {"name": "mounted"}},
                    {"name": "p", "projected": {"sources": [{"configMap": {"name": "projected"}}]}},
                    {"name": "s", "secret": {"secretName": "not-a-configmap"}}],
        "containers": [{"name": "app", "envFrom": [{"configMapRef": {"name": "env-from"}}],
                        "env": [{"name": "X", "valueFrom": {"configMapKeyRef": {"name": "one-key", "key": "x"}}}]}],
        "initContainers": [{"name": "init", "envFrom": [{"secretRef": {"name": "nope"}}]}]}}
    assert template_configmaps(template) == ["env-from", "mounted", "one-key", "projected"]


CONFIGMAPS = {"items": [
    {"metadata": {"name": "shop-config", "resourceVersion": "42", "creationTimestamp": "2026-12-11T16:00:00Z",
                  "managedFields": [
                      {"manager": "kubectl", "operation": "Update", "time": "2026-12-11T16:05:00Z"},
                      {"manager": "kubectl", "operation": "Update", "time": "2026-12-11T16:02:00Z"},
                      {"manager": "x", "subresource": "status", "time": "2026-12-11T17:00:00Z"}]},
     "data": {"config.toml": CONFIG_V2}, "binaryData": {"logo.png": "aGVsbG8="}},
    {"metadata": {"name": "unrelated", "resourceVersion": "7"}, "data": {"a": "b"}},
]}


def fake_k8s(deployment, replicasets, events=(), configmaps=CONFIGMAPS):
    def handler(request):
        path = request.url.path
        if path == f"/apis/apps/v1/namespaces/shop/deployments/{deployment['metadata']['name']}":
            return httpx.Response(200, json=deployment)
        if path == "/apis/apps/v1/namespaces/shop/replicasets":
            return httpx.Response(200, json={"items": replicasets})
        if path == "/api/v1/namespaces/shop/events":
            return httpx.Response(200, json={"items": list(events)})
        if path == "/api/v1/namespaces/shop/configmaps":
            return httpx.Response(200, json=configmaps)
        return httpx.Response(404, json={"message": "not found"})
    return K8sClient("https://k8s.test", "the-token", namespace="shop", transport=httpx.MockTransport(handler))


async def test_configmaps_are_read_with_their_last_write_time():
    async with fake_k8s({"metadata": {"name": "shop"}}, []) as k8s:
        [cm] = await k8s.configmaps(["shop-config"])
    assert (cm.name, cm.resource_version, cm.created_at) == ("shop-config", "42", at(0))
    assert cm.updated_at == at(5)  # the latest write, not the status subresource's
    assert cm.data["config.toml"] == CONFIG_V2 and cm.data["logo.png"].startswith("<binary sha256:")
    assert cm.digest == ConfigMapState.digest_of(cm.data)


def replicaset(name, revision, tag, created, owner="dep-1"):
    return {"metadata": {"name": name, "annotations": {"deployment.kubernetes.io/revision": str(revision)},
                         "creationTimestamp": created, "ownerReferences": [{"uid": owner}]},
            "spec": {"template": {"spec": {
                "containers": [{"name": "shop", "image": f"rca-shop:{tag}"}],
                "volumes": [{"name": "config", "configMap": {"name": "shop-config"}}]}}},
            "status": {"replicas": 2, "readyReplicas": 2}}


@pytest.fixture
async def shop_service(indexed_shop, db_session, neo4j_driver):
    name = f"shop-{uuid.uuid4().hex[:8]}"
    await db.create_service(db_session, name, "shop")
    await db_session.commit()
    yield name
    await neo4j_driver.execute_query("MATCH (s:Service {name: $name}) DETACH DELETE s", name=name)


async def test_image_tags_resolve_to_the_release_they_were_built_from(indexed_shop, neo4j_driver):
    repo_id, shas = str(indexed_shop.repo.id), indexed_shop.shas
    async def resolve(tag):
        return await runtime.resolve_image_tag(neo4j_driver, repo_id, tag, service="shop", default_branch="main",
                                               synced_sha=shas["main"])
    assert await resolve("v2") == shas["shop-v2"]  # image rca-shop:v2 <- git tag shop-v2
    assert await resolve("shop-v1") == shas["shop-v1"]
    assert await resolve(shas["shop-v2"][:12]) == shas["shop-v2"]
    assert await resolve("latest") is None and await resolve("v7") is None


async def test_configmap_versions_are_stored_once(db_session):
    namespace = f"ns-{uuid.uuid4().hex[:8]}"
    def state(rv, text, minutes):
        data = {"config.toml": text}
        return ConfigMapState(name="shop-config", resource_version=rv, created_at=at(0), updated_at=at(minutes),
                              data=data, digest=ConfigMapState.digest_of(data))
    assert await record_configmaps(db_session, namespace, [state("1", CONFIG_V1, 0)]) == 1
    assert await record_configmaps(db_session, namespace, [state("1", CONFIG_V1, 0)]) == 0  # seen already
    assert await record_configmaps(db_session, namespace, [state("2", CONFIG_V2, 5)]) == 1
    versions = await config_versions(db_session, namespace, ["shop-config"])
    assert sorted((v.resource_version, v.time) for v in versions) == [("1", at(0)), ("2", at(5))]


async def test_service_timeline_merges_rollouts_config_and_deployments(shop_service, indexed_shop, db_session,
                                                                       neo4j_driver):
    # the stored version before the change, as the worker's snapshot cron would have saved it
    old = {"config.toml": CONFIG_V1}
    await record_configmaps(db_session, "shop", [ConfigMapState(
        name="shop-config", resource_version="40", created_at=at(0), updated_at=at(0), data=old,
        digest=ConfigMapState.digest_of(old))])
    service, _ = await db.get_service(db_session, shop_service)
    await db.create_deployment(db_session, service, env="prod", ref="shop-v1", sha=indexed_shop.shas["shop-v1"],
                               deployed_at=at(-60))
    await db_session.commit()
    deployment = {"metadata": {"name": shop_service, "uid": "dep-1",
                               "annotations": {"deployment.kubernetes.io/revision": "2"}},
                  "spec": {"selector": {"matchLabels": {"app": "shop"}}}}
    replicasets = [replicaset("shop-a", 1, "v1", "2026-12-11T15:58:00Z"),
                   replicaset("shop-b", 2, "v2", "2026-12-11T16:10:00Z")]
    async with fake_k8s(deployment, replicasets) as k8s:
        timeline = await service_timeline(service=shop_service, start=at(-5), end=at(30), session=db_session,
                                          driver=neo4j_driver, k8s=k8s, loki=None)
    assert timeline.warnings == []
    assert [(e.time, e.kind) for e in timeline.events] == [(at(-2), "rollout"), (at(0), "config"),
                                                           (at(5), "config"), (at(10), "rollout")]
    v2 = timeline.events[-1]
    assert (v2.from_ref, v2.to_ref) == ("v1", "v2")
    assert (v2.from_sha, v2.to_sha) == (indexed_shop.shas["shop-v1"], indexed_shop.shas["shop-v2"])
    assert timeline.events[2].changes == ["config.toml: -decline_rate = 0.1", "config.toml: +decline_rate = 0.12",
                                          "logo.png: added"]
    assert timeline.running_at_start.kind == "deployment" and timeline.running_at_start.to_ref == "shop-v1"


async def test_service_timeline_without_kubernetes_warns(shop_service, db_session, neo4j_driver):
    timeline = await service_timeline(service=shop_service, start=at(0), end=at(10), session=db_session,
                                      driver=neo4j_driver, k8s=None, loki=None)
    assert timeline.events == [] and "kubernetes is not configured" in timeline.warnings[0]
    with pytest.raises(db.UnknownService):
        await service_timeline(service="no-such-service", start=at(0), end=at(10), session=db_session,
                               driver=neo4j_driver, k8s=None, loki=None)


async def test_the_timeline_endpoints(shop_service, indexed_shop, db_session, neo4j_driver):
    app = create_app(indexed_shop.settings)

    async def session():
        yield db_session

    app.dependency_overrides[get_db_session] = session
    app.dependency_overrides[get_graph_driver] = lambda: neo4j_driver
    app.dependency_overrides[get_optional_graph_driver] = lambda: neo4j_driver
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        await api.post("/deployments", json={"service": shop_service, "env": "prod", "ref": "shop-v2",
                                             "deployed_at": "2026-12-11T16:10:00Z"})
        created = await api.post("/incidents", json={"title": "checkout failing", "service": shop_service,
                                                      "started_at": "2026-12-11T16:12:00Z"})
        incident_id = created.json()["id"]
        response = await api.get(f"/incidents/{incident_id}/timeline", params={"before_minutes": 30})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["service"] == shop_service and body["start"].startswith("2026-12-11T15:42")
        assert [e["summary"] for e in body["events"]] == [
            f"deployment recorded (prod): shop-v2 ({indexed_shop.shas['shop-v2'][:7]})"]
        bad = await api.get(f"/services/{shop_service}/timeline",
                            params={"start": "2026-12-11T16:00:00Z", "end": "2026-12-01T00:00:00Z"})
        assert bad.status_code == 422
        assert (await api.get("/services/no-such-service/timeline")).status_code == 404
        assert (await api.get(f"/incidents/{uuid.uuid4()}/timeline")).status_code == 404
    await neo4j_driver.execute_query("MATCH (i:Incident {id: $id}) DETACH DELETE i", id=incident_id)


KIND = PROJECT_ROOT / ".cache" / "k8s"


async def test_the_kind_cluster_timeline(db_session, neo4j_driver, indexed_shop):
    """The real cluster: shop rolled from v1 to v2 (deploy/k8s/shop.yaml), each tag resolved."""
    if not (KIND / "token").exists():
        pytest.skip("no local cluster: run deploy/k8s/up.sh")
    settings = Settings(_env_file=None, openrouter_api_key="test-key", k8s_api_url=(KIND / "api_url").read_text(),
                        k8s_token_file=KIND / "token", k8s_ca_file=KIND / "ca.crt", k8s_namespace="shop")
    name = "shop"
    try:
        await db.get_service(db_session, name)
    except db.UnknownService:
        await db.create_service(db_session, name, "shop")
        await db_session.commit()
    end = datetime.now(UTC)
    try:
        async with K8sClient.from_settings(settings, retries=0, timeout_s=3) as k8s, \
                LokiClient.from_settings(settings) as loki:
            timeline = await service_timeline(service=name, start=end - timedelta(days=3), end=end,
                                              session=db_session, driver=neo4j_driver, k8s=k8s, loki=loki)
    except ConnectorError as e:
        pytest.skip(f"local cluster not reachable: {e}")
    # The cluster has also run the eval bug releases (v3..v11, evals/cases); this test's repo has v1 and v2.
    rollouts = [e for e in timeline.events if e.kind == "rollout" and e.to_ref in {"v1", "v2"}]
    assert rollouts
    for e in rollouts:  # rca-shop:v1 / v2 -> the synced shop's shop-v1 / shop-v2
        assert e.to_sha == indexed_shop.shas[f"shop-{e.to_ref}"]
    assert any(e.kind == "config" and e.configmap == "shop-config" for e in timeline.events)


async def test_errors_from_before_a_rollout_do_not_hide_when_they_started_after_it(shop_service, db_session,
                                                                                   neo4j_driver):
    errors = [at(-1), at(12), at(13)]  # an earlier problem, then the new release's errors

    def handler(request):
        start, end = (datetime.fromtimestamp(int(request.url.params[k]) / 1e9, tz=UTC) for k in ("start", "end"))
        values = [[str(int(t.timestamp() * 1e9)), f"{t:%Y-%m-%d %H:%M:%S} ERROR [checkout] boom"]
                  for t in errors if start <= t <= end]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": [
            {"stream": {"service": "shop"}, "values": values[:1]}]}})

    deployment = {"metadata": {"name": shop_service, "uid": "dep-1",
                               "annotations": {"deployment.kubernetes.io/revision": "2"}},
                  "spec": {"selector": {"matchLabels": {"app": "shop"}}}}
    replicasets = [replicaset("shop-a", 1, "v1", "2026-12-11T15:00:00Z"),
                   replicaset("shop-b", 2, "v2", "2026-12-11T16:10:00Z")]
    async with fake_k8s(deployment, replicasets) as k8s, \
            LokiClient("http://loki.test", transport=httpx.MockTransport(handler)) as loki:
        timeline = await service_timeline(service=shop_service, start=at(-5), end=at(30), session=db_session,
                                          driver=neo4j_driver, k8s=k8s, loki=loki)
    rows = describe(timeline)
    assert [(r["kind"], r["summary"].split(":")[0]) for r in rows if r["kind"] != "config"] == [
        ("errors", "first error"), ("rollout", "rollout rev 2"), ("errors", "first error after rollout rev 2")]
    assert rows[-1]["minutes_after_last_rollout"] == 2.0
