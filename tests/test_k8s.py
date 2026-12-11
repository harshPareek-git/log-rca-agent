"""The Kubernetes connector against a fake API server, and against the local kind cluster when
deploy/k8s/up.sh has been run (skipped otherwise, CI included: CI has no cluster)."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from rca.config import PROJECT_ROOT, Settings
from rca.connectors.http import ConnectorError, QueryRejected
from rca.connectors.k8s import K8sClient, image_tag

pytestmark = pytest.mark.anyio
DEP_UID = "dep-uid-1"

PODS = {"items": [
    {"metadata": {"name": "shop-b-1", "labels": {"app": "shop"}},
     "spec": {"nodeName": "node-1", "containers": [{"name": "shop", "image": "rca-shop:v2"}]},
     "status": {"phase": "Running", "startTime": "2026-12-11T09:00:00Z", "containerStatuses": [
         {"name": "shop", "ready": True, "restartCount": 3, "image": "docker.io/library/rca-shop:v2",
          "state": {"running": {"startedAt": "2026-12-11T09:20:00Z"}},
          "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137,
                                       "finishedAt": "2026-12-11T09:19:58Z"}}}]}},
    {"metadata": {"name": "shop-a-1", "labels": {"app": "shop"}},
     "spec": {"containers": [{"name": "shop", "image": "rca-shop:v2"}]},
     "status": {"phase": "Running", "containerStatuses": [
         {"name": "shop", "ready": False, "restartCount": 5,
          "state": {"waiting": {"reason": "CrashLoopBackOff"}},
          "lastState": {"terminated": {"reason": "Error", "exitCode": 1}}}]}},
]}

EVENTS = {"items": [
    {"type": "Normal", "reason": "ScalingReplicaSet", "message": "Scaled up replica set shop-b to 2",
     "involvedObject": {"kind": "Deployment", "name": "shop"}, "lastTimestamp": "2026-12-11T09:00:00Z", "count": 1},
    {"type": "Warning", "reason": "BackOff", "message": "Back-off restarting failed container",
     "involvedObject": {"kind": "Pod", "name": "shop-a-1"}, "lastTimestamp": "2026-12-11T09:25:00Z", "count": 7},
    {"type": "Normal", "reason": "Old", "message": "long ago", "involvedObject": {"kind": "Pod", "name": "x"},
     "eventTime": "2026-12-01T00:00:00.000000Z"},
]}

DEPLOYMENT = {"metadata": {"name": "shop", "uid": DEP_UID, "annotations": {"deployment.kubernetes.io/revision": "2"}},
              "spec": {"selector": {"matchLabels": {"app": "shop"}}}}


def rs(name, revision, image, replicas, owner=DEP_UID, cause=None):
    annotations = {"deployment.kubernetes.io/revision": str(revision)}
    if cause:
        annotations["kubernetes.io/change-cause"] = cause
    return {"metadata": {"name": name, "annotations": annotations, "creationTimestamp": "2026-12-11T09:00:00Z",
                         "ownerReferences": [{"kind": "Deployment", "uid": owner}]},
            "spec": {"template": {"spec": {"containers": [{"name": "shop", "image": image}]}}},
            "status": {"replicas": replicas, "readyReplicas": replicas}}


REPLICASETS = {"items": [rs("shop-b", 2, "rca-shop:v2", 2, cause="shop v2"), rs("shop-a", 1, "rca-shop:v1", 0),
                         rs("other", 7, "rca-shop:v9", 1, owner="someone-else")]}


@pytest.fixture
def api():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/api/v1/namespaces/shop/pods":
            return httpx.Response(200, json=PODS)
        if path == "/api/v1/namespaces/shop/events":
            return httpx.Response(200, json=EVENTS)
        if path == "/apis/apps/v1/namespaces/shop/deployments/shop":
            return httpx.Response(200, json=DEPLOYMENT)
        if path == "/apis/apps/v1/namespaces/shop/replicasets":
            return httpx.Response(200, json=REPLICASETS)
        return httpx.Response(404, json={"message": "not found"})

    client = K8sClient("https://k8s.test", "the-token", namespace="shop", transport=httpx.MockTransport(handler))
    client.requests = requests
    return client


async def test_pods_show_restarts_and_oom_kills(api):
    async with api:
        pods = await api.pods("app=shop")
    assert [p.name for p in pods] == ["shop-a-1", "shop-b-1"]
    crashing, oom = pods
    assert (oom.restarts, oom.oom_killed, oom.containers[0].last_exit_code) == (3, True, 137)
    assert oom.containers[0].last_finished_at == datetime(2026, 12, 11, 9, 19, 58, tzinfo=UTC)
    assert oom.containers[0].image == "rca-shop:v2"  # as the spec says, not the resolved name
    assert (crashing.containers[0].state, crashing.containers[0].reason, crashing.oom_killed) == (
        "waiting", "CrashLoopBackOff", False)
    request = api.requests[0]
    assert request.headers["authorization"] == "Bearer the-token"
    assert request.url.params["labelSelector"] == "app=shop" and request.url.params["limit"] == "500"


async def test_events_newest_first_since_and_filtered(api):
    async with api:
        events = await api.events(since=datetime(2026, 12, 10, tzinfo=UTC))
        await api.events(involved="shop-a-1", warnings_only=True)
    assert [(e.reason, e.object, e.count) for e in events] == [
        ("BackOff", "Pod/shop-a-1", 7), ("ScalingReplicaSet", "Deployment/shop", 1)]
    assert api.requests[-1].url.params["fieldSelector"] == "involvedObject.name=shop-a-1,type=Warning"


async def test_rollout_history_maps_revisions_to_image_tags(api):
    async with api:
        history = await api.rollout_history("shop")
    assert [(r.revision, r.replicaset, r.tags, r.replicas, r.current, r.change_cause) for r in history] == [
        (1, "shop-a", ["v1"], 0, False, None), (2, "shop-b", ["v2"], 2, True, "shop v2")]  # not "other"
    assert api.requests[-1].url.params["labelSelector"] == "app=shop"


async def test_bad_names_are_rejected_before_sending(api):
    async with api:
        for call in (api.rollout_history("../secrets"), api.events(involved="a b"), api.pods("app=shop;rm")):
            with pytest.raises(QueryRejected):
                await call
    assert api.requests == []
    with pytest.raises(QueryRejected):
        K8sClient("https://k8s.test", "t", namespace="Bad_Namespace")


def test_image_tags():
    assert image_tag("rca-shop:v2") == "v2"
    assert image_tag("registry.local:5000/team/shop:1.4.0") == "1.4.0"
    assert image_tag("shop") == "latest"
    assert image_tag("shop@sha256:abc") == "sha256:abc"


def test_not_configured_is_a_clear_error():
    with pytest.raises(ConnectorError, match="K8S_API_URL"):
        K8sClient.from_settings(Settings(_env_file=None, openrouter_api_key="test-key"))


KIND = PROJECT_ROOT / ".cache" / "k8s"


async def test_the_kind_cluster_rollout_history():
    if not (KIND / "token").exists():
        pytest.skip("no local cluster: run deploy/k8s/up.sh")
    settings = Settings(_env_file=None, openrouter_api_key="test-key", k8s_api_url=(KIND / "api_url").read_text(),
                        k8s_token_file=KIND / "token", k8s_ca_file=KIND / "ca.crt", k8s_namespace="shop")
    try:
        async with K8sClient.from_settings(settings, retries=0, timeout_s=3) as k8s:
            history = await k8s.rollout_history("shop")
            pods = await k8s.pods("app=shop")
            forbidden = await k8s._client.get("/api/v1/namespaces/shop/secrets")
    except ConnectorError as e:
        pytest.skip(f"local cluster not reachable: {e}")
    current = [r for r in history if r.current]
    assert len(current) == 1 and current[0].tags[0] in {"v1", "v2"}
    assert all(r.images["shop"].startswith("rca-shop:") for r in history)
    assert any(p.containers and p.containers[0].image == current[0].images["shop"] for p in pods)
    assert forbidden.status_code == 403  # the ServiceAccount can't read secrets


def test_up_script_keeps_the_token_out_of_git():
    assert ".cache/" in (PROJECT_ROOT / ".gitignore").read_text().splitlines()
    assert Path(PROJECT_ROOT / "deploy/k8s/up.sh").read_text().count("umask 077") == 1
