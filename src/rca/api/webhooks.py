"""Inbound webhooks: Alertmanager opens incidents (and starts their investigation); GitHub pushes
queue repo syncs."""

import contextlib
import fnmatch
import hashlib
import hmac
import json
import re
from datetime import timedelta
from typing import Annotated

import structlog
from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import select

from rca.api.deps import AppSettings, DbSession, JobQueue, OptionalJobQueue
from rca.core.models import AlertmanagerPayload, AlertmanagerResult, AlertOutcome
from rca.db import incidents as incident_queries
from rca.db.alerts import ingest_alert
from rca.db.models import Repo
from rca.jobs import INVESTIGATE, investigation_job_id
from rca.repos.sync import SYNC_REPO, sync_job_id

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


class QueuedSync(BaseModel):
    repo: str
    ref: str
    enqueued: bool  # False: a sync of this repo was already queued or running


class GitHubPushResult(BaseModel):
    delivery: str
    event: str
    action: str  # sync | duplicate | ignored | pong
    ref: str | None = None
    reason: str | None = None
    syncs: list[QueuedSync] = []


logger = structlog.get_logger(__name__)


def check_bearer(expected: str | None, authorization: str | None) -> None:
    if expected is None:
        return
    if not hmac.compare_digest((authorization or "").encode(), f"Bearer {expected}".encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad or missing bearer token",
                            headers={"WWW-Authenticate": "Bearer"})


@router.post("/alertmanager", response_model=AlertmanagerResult)
async def alertmanager(payload: AlertmanagerPayload, session: DbSession, settings: AppSettings,
                       queue: OptionalJobQueue,
                       authorization: Annotated[str | None, Header()] = None) -> AlertmanagerResult:
    """Alertmanager webhook receiver (payload version 4). Each firing alert (it needs a `service`
    label) opens an incident or joins an open one of the same service; repeats of an alert are
    merged, never duplicated. A new incident's investigation is queued at once."""
    token = settings.alertmanager_token
    check_bearer(token.get_secret_value() if token else None, authorization)
    window = timedelta(minutes=settings.alert_merge_minutes)
    outcomes = []
    # One service at a time, always in the same order: the per-service locks can't deadlock.
    for alert in sorted(payload.alerts, key=lambda a: (a.labels.get("service", ""), a.startsAt)):
        action, incident, reason = await ingest_alert(session, alert, merge_window=window)
        outcomes.append(AlertOutcome(alertname=alert.labels.get("alertname", ""), fingerprint=alert.fingerprint,
                                     action=action, incident_id=incident.id if incident else None, reason=reason))
    await session.commit()

    created = {o.incident_id for o in outcomes if o.action == "created" and o.incident_id is not None}
    for incident_id in created:
        if queue is None:  # Redis unreachable: leave it startable (POST /incidents/{id}/investigate later)
            logger.warning("investigation not queued", incident_id=str(incident_id), error="job queue unavailable")
            continue
        _incident, previous, started = await incident_queries.request_investigation(session, incident_id)
        await session.commit()
        if not started:
            continue
        try:
            await queue.enqueue_job(INVESTIGATE, str(incident_id), _job_id=investigation_job_id(incident_id))
        except (OSError, RedisError) as e:
            await incident_queries.set_investigation_status(session, incident_id, previous)
            await session.commit()
            logger.warning("investigation not queued", incident_id=str(incident_id), error=e.__class__.__name__)
            continue
        for o in outcomes:
            if o.incident_id == incident_id and o.action == "created":
                o.investigation_enqueued = True
    logger.info("alertmanager", received=len(payload.alerts), status=payload.status,
                actions=[o.action for o in outcomes])
    return AlertmanagerResult(received=len(payload.alerts), outcomes=outcomes)


DELIVERY_TTL = 7 * 24 * 3600  # GitHub redelivers a delivery (same id) for at most a few days


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """GitHub's X-Hub-Signature-256: "sha256=" + HMAC-SHA256(secret, raw body), compared in constant time."""
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return signature is not None and hmac.compare_digest(expected.encode(), signature.encode())


def normalize_repo_url(url: str) -> str:
    """github.com/owner/repo for https, ssh and git@ forms, any case, with or without .git."""
    url = url.strip().lower().removesuffix("/").removesuffix(".git")
    url = re.sub(r"^(https?://|ssh://|git://)", "", url)
    url = re.sub(r"^[^@/]+@", "", url)  # git@ / user@
    return url.replace(":", "/", 1) if ":" in url.split("/", 1)[0] else url


def wants_sync(repo: Repo, ref: str) -> str | None:
    """The ref to sync if this push matters: the default branch, or a tag matching the release pattern."""
    if ref == f"refs/heads/{repo.default_branch}":
        return repo.default_branch
    if ref.startswith("refs/tags/") and repo.release_pattern:
        tag = ref.removeprefix("refs/tags/")
        if fnmatch.fnmatchcase(tag, repo.release_pattern):
            return tag
    return None


@router.post("/github", response_model=GitHubPushResult)
async def github(request: Request, session: DbSession, settings: AppSettings, queue: JobQueue,
                 x_github_event: Annotated[str, Header()],
                 x_github_delivery: Annotated[str, Header(max_length=100)],
                 x_hub_signature_256: Annotated[str | None, Header()] = None) -> GitHubPushResult:
    """GitHub push webhook: a push to a registered repo's default branch, or of a tag matching its
    release pattern, queues the repo's sync (incremental reindex, RCA-23). The body must be signed
    with GITHUB_WEBHOOK_SECRET (else 401), and each delivery id is acted on once (redeliveries are
    acknowledged and skipped)."""
    if settings.github_webhook_secret is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "GitHub webhook not configured")
    body = await request.body()
    if not verify_signature(settings.github_webhook_secret.get_secret_value(), body, x_hub_signature_256):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad signature")
    if x_github_event == "ping":
        return GitHubPushResult(delivery=x_github_delivery, event="ping", action="pong")
    if x_github_event != "push":
        return GitHubPushResult(delivery=x_github_delivery, event=x_github_event, action="ignored")
    try:
        payload = json.loads(body)
        ref, repository = str(payload["ref"]), payload["repository"]
    except (ValueError, KeyError, TypeError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "not a push payload") from e
    if payload.get("deleted"):
        return GitHubPushResult(delivery=x_github_delivery, event="push", action="ignored", ref=ref,
                                reason="ref deleted")

    urls = {normalize_repo_url(str(repository.get(k) or "")) for k in ("clone_url", "html_url", "ssh_url")} - {""}
    repos = [r for r in await session.scalars(select(Repo)) if normalize_repo_url(r.url) in urls]
    targets = [(r, sync_ref) for r in repos if (sync_ref := wants_sync(r, ref)) is not None]
    if not targets:
        return GitHubPushResult(delivery=x_github_delivery, event="push", action="ignored", ref=ref,
                                reason="no registered repo tracks this ref" if repos else "repo not registered")
    try:
        first = await queue.set(f"rca:github:delivery:{x_github_delivery}", "1", nx=True, ex=DELIVERY_TTL)
        if not first:
            return GitHubPushResult(delivery=x_github_delivery, event="push", action="duplicate", ref=ref)
        queued = []
        for repo, sync_ref in targets:
            job = await queue.enqueue_job(SYNC_REPO, str(repo.id), sync_ref, _job_id=sync_job_id(repo.id))
            queued.append(QueuedSync(repo=repo.name, ref=sync_ref, enqueued=job is not None))
    except (OSError, RedisError) as e:
        with contextlib.suppress(OSError, RedisError):  # let GitHub's redelivery try again
            await queue.delete(f"rca:github:delivery:{x_github_delivery}")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from e
    logger.info("github push", delivery=x_github_delivery, ref=ref, syncs=[q.model_dump() for q in queued])
    return GitHubPushResult(delivery=x_github_delivery, event="push", action="sync", ref=ref, syncs=queued)
