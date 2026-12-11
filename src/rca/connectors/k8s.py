"""Kubernetes (read-only): pod restarts and OOM kills, events, and a deployment's rollout history.

    async with K8sClient.from_settings(settings) as k8s:
        pods = await k8s.pods("app=shop")            # restarts, last termination (OOMKilled?), images
        events = await k8s.events(since=start)       # newest first
        history = await k8s.rollout_history("shop")  # ReplicaSet revision -> image tags, configmaps
        configs = await k8s.configmaps(["shop-config"])  # data, resourceVersion, last update time

It talks to the API server over HTTPS with a ServiceAccount token (deploy/k8s/rbac.yaml grants
only get/list/watch on pods, events, configmaps, deployments and replicasets), so it can't change anything.
Lists are capped at `max_items`; every request has a timeout and transient failures are retried.
"""

import hashlib
import json
import re
import ssl
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import httpx
from pydantic import BaseModel

from rca.config import Settings
from rca.connectors.http import ConnectorError, QueryRejected, request_json

IN_CLUSTER = Path("/var/run/secrets/kubernetes.io/serviceaccount")
REVISION = "deployment.kubernetes.io/revision"
CHANGE_CAUSE = "kubernetes.io/change-cause"
NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")  # a DNS-1123 name
SELECTOR = re.compile(r"^[A-Za-z0-9_./=!,() -]{1,500}$")  # label selector characters


class ContainerState(BaseModel):
    name: str
    image: str
    ready: bool
    restarts: int
    state: str  # running, waiting or terminated
    reason: str | None  # e.g. CrashLoopBackOff (waiting), Completed (terminated)
    last_reason: str | None  # why the previous instance ended, e.g. OOMKilled, Error
    last_exit_code: int | None
    last_finished_at: datetime | None


class PodStatus(BaseModel):
    name: str
    phase: str
    node: str | None
    started_at: datetime | None
    labels: dict[str, str]
    containers: list[ContainerState]

    @property
    def restarts(self) -> int:
        return sum(c.restarts for c in self.containers)

    @property
    def oom_killed(self) -> bool:
        return any(c.last_reason == "OOMKilled" or c.reason == "OOMKilled" for c in self.containers)


class Event(BaseModel):
    time: datetime | None
    type: str  # Normal or Warning
    reason: str  # e.g. Killing, BackOff, ScalingReplicaSet, OOMKilling
    object: str  # "Pod/shop-6d4f...", "Deployment/shop"
    message: str
    count: int


class Revision(BaseModel):
    revision: int
    replicaset: str
    images: dict[str, str]  # container -> image
    tags: list[str]  # image tags, e.g. ["v2"]
    created_at: datetime | None
    replicas: int
    ready_replicas: int
    change_cause: str | None
    current: bool  # the revision the deployment runs now
    configmaps: list[str] = []  # ConfigMaps its pods use (volumes, envFrom, env valueFrom)


MAX_CONFIG_VALUE = 64_000  # characters kept per ConfigMap key


class ConfigMapState(BaseModel):
    name: str
    resource_version: str  # changes on every update
    created_at: datetime | None
    updated_at: datetime | None  # the last write to it (from managedFields), else created_at
    data: dict[str, str]  # binaryData keys appear as "<binary sha256:...>"
    digest: str  # sha256 of data: equal digests, equal contents

    @staticmethod
    def digest_of(data: dict[str, str]) -> str:
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def template_configmaps(template: dict[str, Any]) -> list[str]:
    """The ConfigMaps a pod template refers to: mounted, projected, envFrom or a single env value."""
    spec = template.get("spec", {})
    names = set()
    for volume in spec.get("volumes", []):
        if "configMap" in volume:
            names.add(volume["configMap"].get("name"))
        for source in volume.get("projected", {}).get("sources", []):
            if "configMap" in source:
                names.add(source["configMap"].get("name"))
    for container in spec.get("containers", []) + spec.get("initContainers", []):
        for env_from in container.get("envFrom", []):
            if "configMapRef" in env_from:
                names.add(env_from["configMapRef"].get("name"))
        for env in container.get("env", []):
            ref = env.get("valueFrom", {}).get("configMapKeyRef")
            if ref:
                names.add(ref.get("name"))
    return sorted(n for n in names if n)


def image_tag(image: str) -> str:
    """"rca-shop:v2" -> "v2"; "registry:5000/shop@sha256:ab.." -> "sha256:ab.."; no tag -> "latest"."""
    if "@" in image:
        return image.split("@", 1)[1]
    name = image.rsplit("/", 1)[-1]
    return name.split(":", 1)[1] if ":" in name else "latest"


def _time(value: Any) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) and value else None


class K8sClient:
    def __init__(self, api_url: str, token: str, *, namespace: str = "default", ca_file: Path | None = None,
                 timeout_s: float = 10.0, retries: int = 2, max_items: int = 500,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not NAME.match(namespace):
            raise QueryRejected(f"invalid namespace {namespace!r}")
        self.namespace = namespace
        self.retries = retries
        self.max_items = max_items
        verify: ssl.SSLContext | bool = ssl.create_default_context(cafile=str(ca_file)) if ca_file else True
        self._client = httpx.AsyncClient(base_url=api_url.rstrip("/"), timeout=timeout_s, transport=transport,
                                         verify=verify, headers={"Authorization": f"Bearer {token}"})

    @classmethod
    def from_settings(cls, settings: Settings, **kwargs: Any) -> Self:
        """The configured API server and ServiceAccount files, else the pod's own (in a cluster)."""
        api_url, token_file, ca_file = settings.k8s_api_url, settings.k8s_token_file, settings.k8s_ca_file
        if api_url is None and (IN_CLUSTER / "token").exists():
            api_url = "https://kubernetes.default.svc"
            token_file, ca_file = IN_CLUSTER / "token", IN_CLUSTER / "ca.crt"
        if api_url is None or token_file is None:
            raise ConnectorError("Kubernetes is not configured: set K8S_API_URL and K8S_TOKEN_FILE")
        token = token_file.read_text().strip()
        options: dict[str, Any] = {"namespace": settings.k8s_namespace, "ca_file": ca_file,
                                   "timeout_s": settings.k8s_timeout_s, **kwargs}  # the caller's win
        return cls(api_url, token, **options)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _list(self, path: str, what: str, **params: Any) -> list[dict[str, Any]]:
        body = await request_json(self._client, "GET", path, what=what, retries=self.retries,
                                  params={"limit": self.max_items, **params})
        items = body.get("items", []) if isinstance(body, dict) else []
        return list(items)[:self.max_items]

    def _selector(self, selector: str | None) -> dict[str, str]:
        if selector is None:
            return {}
        if not SELECTOR.match(selector):
            raise QueryRejected(f"invalid label selector {selector!r}")
        return {"labelSelector": selector}

    async def pods(self, selector: str | None = None) -> list[PodStatus]:
        """Pods (optionally matching a label selector) with each container's restarts and why
        its previous instance ended: `last_reason == "OOMKilled"` is an out-of-memory kill."""
        items = await self._list(f"/api/v1/namespaces/{self.namespace}/pods", "k8s pods", **self._selector(selector))
        pods = []
        for pod in items:
            spec_images = {c["name"]: c.get("image", "") for c in pod.get("spec", {}).get("containers", [])}
            containers = []
            for cs in pod.get("status", {}).get("containerStatuses", []):
                state_name: str = next(iter(cs.get("state", {})), "unknown")
                state: dict[str, Any] = cs.get("state", {}).get(state_name, {})
                last: dict[str, Any] = next(iter(cs.get("lastState", {}).values()), {})
                containers.append(ContainerState(
                    name=cs["name"], image=spec_images.get(cs["name"], cs.get("image", "")),
                    ready=bool(cs.get("ready")), restarts=int(cs.get("restartCount", 0)), state=state_name,
                    reason=state.get("reason"), last_reason=last.get("reason"), last_exit_code=last.get("exitCode"),
                    last_finished_at=_time(last.get("finishedAt"))))
            pods.append(PodStatus(name=pod["metadata"]["name"], phase=pod.get("status", {}).get("phase", "Unknown"),
                                  node=pod.get("spec", {}).get("nodeName"),
                                  started_at=_time(pod.get("status", {}).get("startTime")),
                                  labels=pod["metadata"].get("labels", {}), containers=containers))
        return sorted(pods, key=lambda p: p.name)

    async def events(self, since: datetime | None = None, involved: str | None = None,
                     warnings_only: bool = False) -> list[Event]:
        """Events in the namespace, newest first; `involved` limits them to one object's name."""
        params: dict[str, str] = {}
        fields = []
        if involved is not None:
            if not NAME.match(involved):
                raise QueryRejected(f"invalid object name {involved!r}")
            fields.append(f"involvedObject.name={involved}")
        if warnings_only:
            fields.append("type=Warning")
        if fields:
            params["fieldSelector"] = ",".join(fields)
        items = await self._list(f"/api/v1/namespaces/{self.namespace}/events", "k8s events", **params)
        events = []
        for e in items:
            when = _time(e.get("eventTime")) or _time(e.get("lastTimestamp")) or _time(e.get("firstTimestamp")) \
                or _time(e.get("metadata", {}).get("creationTimestamp"))
            if since is not None and (when is None or when < since):
                continue
            obj = e.get("involvedObject", {})
            events.append(Event(time=when, type=e.get("type", ""), reason=e.get("reason", ""),
                                object=f"{obj.get('kind', '')}/{obj.get('name', '')}", message=e.get("message", ""),
                                count=int(e.get("count") or 1)))
        return sorted(events, key=lambda ev: ev.time.timestamp() if ev.time else 0.0, reverse=True)

    async def rollout_history(self, deployment: str) -> list[Revision]:
        """Each revision of a deployment (its ReplicaSets), oldest first, with the image tags it ran."""
        if not NAME.match(deployment):
            raise QueryRejected(f"invalid deployment name {deployment!r}")
        dep = await request_json(self._client, "GET",
                                 f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{deployment}",
                                 what="k8s deployment", retries=self.retries)
        labels = dep.get("spec", {}).get("selector", {}).get("matchLabels", {})
        selector = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        current = dep.get("metadata", {}).get("annotations", {}).get(REVISION)
        uid = dep.get("metadata", {}).get("uid")
        items = await self._list(f"/apis/apps/v1/namespaces/{self.namespace}/replicasets", "k8s replicasets",
                                 **self._selector(selector or None))
        revisions = []
        for rs in items:
            meta = rs.get("metadata", {})
            if uid and not any(o.get("uid") == uid for o in meta.get("ownerReferences", [])):
                continue  # matched the selector but belongs to something else
            annotations = meta.get("annotations", {})
            if REVISION not in annotations:
                continue
            images = {c["name"]: c.get("image", "")
                      for c in rs.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])}
            revisions.append(Revision(
                revision=int(annotations[REVISION]), replicaset=meta.get("name", ""), images=images,
                tags=sorted({image_tag(i) for i in images.values()}), created_at=_time(meta.get("creationTimestamp")),
                replicas=int(rs.get("status", {}).get("replicas", 0)),
                ready_replicas=int(rs.get("status", {}).get("readyReplicas", 0)),
                change_cause=annotations.get(CHANGE_CAUSE), current=annotations[REVISION] == current,
                configmaps=template_configmaps(rs.get("spec", {}).get("template", {}))))
        return sorted(revisions, key=lambda r: r.revision)

    async def configmaps(self, names: Iterable[str] | None = None) -> list[ConfigMapState]:
        """ConfigMaps in the namespace (only `names`, if given), by name. Kubernetes keeps no history
        of them: compare snapshots over time (see rca.correlate.deploy_timeline) to see changes."""
        wanted = None if names is None else set(names)
        for name in wanted or ():
            if not NAME.match(name):
                raise QueryRejected(f"invalid configmap name {name!r}")
        items = await self._list(f"/api/v1/namespaces/{self.namespace}/configmaps", "k8s configmaps")
        states = []
        for cm in items:
            meta = cm.get("metadata", {})
            if wanted is not None and meta.get("name") not in wanted:
                continue
            data = {k: str(v)[:MAX_CONFIG_VALUE] for k, v in (cm.get("data") or {}).items()}
            for key, value in (cm.get("binaryData") or {}).items():
                data[key] = f"<binary sha256:{hashlib.sha256(str(value).encode()).hexdigest()[:16]}>"
            writes = [t for f in meta.get("managedFields", []) if not f.get("subresource")
                      if (t := _time(f.get("time"))) is not None]
            created = _time(meta.get("creationTimestamp"))
            states.append(ConfigMapState(name=meta.get("name", ""), resource_version=meta.get("resourceVersion", ""),
                                         created_at=created, updated_at=max(writes, default=created), data=data,
                                         digest=ConfigMapState.digest_of(data)))
        return sorted(states, key=lambda c: c.name)
