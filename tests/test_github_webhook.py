"""POST /webhooks/github: HMAC-signed pushes queue a repo sync, once per delivery."""

import hashlib
import hmac
import json
import uuid

import httpx
import pytest

from rca.api.deps import get_db_session, get_job_queue
from rca.api.factory import create_app
from rca.api.webhooks import normalize_repo_url
from rca.config import Settings
from rca.core.models import RepoCreate
from rca.db.repos import create_repo
from rca.repos.sync import SYNC_REPO, sync_job_id

pytestmark = pytest.mark.anyio
SECRET = "webhook-secret-for-tests"


class FakeQueue:
    """arq's ArqRedis as far as the webhook uses it: SET NX EX, DELETE, enqueue_job with a job id."""

    def __init__(self) -> None:
        self.keys: dict[str, str] = {}
        self.jobs: list[tuple] = []
        self.busy: set[str] = set()

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def delete(self, key):
        self.keys.pop(key, None)

    async def enqueue_job(self, name, *args, _job_id=None, **kwargs):
        if _job_id in self.busy:
            return None
        self.busy.add(_job_id)
        self.jobs.append((name, args, _job_id))
        return object()


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def push(ref: str, url: str, **extra) -> bytes:
    owner_repo = url.removeprefix("https://github.com/")
    return json.dumps({"ref": ref, "before": "0" * 40, "after": "a" * 40, "deleted": False,
                       "repository": {"full_name": owner_repo, "clone_url": f"{url}.git", "html_url": url,
                                      "ssh_url": f"git@github.com:{owner_repo}.git"}, **extra}).encode()


@pytest.fixture
async def setup(db_session):
    name = f"svc-{uuid.uuid4().hex[:6]}"
    url = f"https://github.com/acme/{name}"
    repo = await create_repo(db_session, RepoCreate(name=name, url=f"{url}.git", release_pattern="shop-v*"))
    await db_session.commit()
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key", github_webhook_secret=SECRET))
    queue = FakeQueue()

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    app.dependency_overrides[get_job_queue] = lambda: queue
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async def send(body: bytes, event: str = "push", delivery: str | None = None, signature: str | None = None):
            return await client.post("/webhooks/github", content=body, headers={
                "Content-Type": "application/json", "X-GitHub-Event": event,
                "X-GitHub-Delivery": delivery or str(uuid.uuid4()),
                "X-Hub-Signature-256": signature if signature is not None else sign(body)})
        yield send, repo, url, queue


async def test_bad_or_missing_signature_is_401(setup):
    send, _repo, url, queue = setup
    body = push("refs/heads/main", url)
    assert (await send(body, signature="sha256=" + "0" * 64)).status_code == 401
    assert (await send(body, signature=sign(body, "another-secret"))).status_code == 401
    assert (await send(body + b" ", signature=sign(body))).status_code == 401  # body changed after signing
    assert (await send(body, signature="")).status_code == 401
    assert queue.jobs == []


async def test_a_push_to_the_default_branch_syncs_once_per_delivery(setup):
    send, repo, url, queue = setup
    body = push("refs/heads/main", url)
    first = await send(body, delivery="d-1")
    assert first.status_code == 200 and first.json()["action"] == "sync"
    assert first.json()["syncs"] == [{"repo": repo.name, "ref": "main", "enqueued": True}]
    again = await send(body, delivery="d-1")  # GitHub's redelivery: same id
    assert again.json()["action"] == "duplicate"
    assert queue.jobs == [(SYNC_REPO, (str(repo.id), "main"), sync_job_id(repo.id))]


async def test_release_tags_sync_and_other_refs_are_ignored(setup):
    send, repo, url, queue = setup
    tag = await send(push("refs/tags/shop-v3", url))
    assert tag.json()["syncs"][0]["ref"] == "shop-v3"
    for ref, reason in [("refs/heads/feature/x", "no registered repo tracks this ref"),
                        ("refs/tags/nightly-1", "no registered repo tracks this ref")]:
        r = await send(push(ref, url))
        assert (r.json()["action"], r.json()["reason"]) == ("ignored", reason)
    r = await send(push("refs/heads/main", "https://github.com/someone/else"))
    assert r.json()["reason"] == "repo not registered"
    r = await send(push("refs/heads/main", url, deleted=True))
    assert r.json()["reason"] == "ref deleted"
    assert len(queue.jobs) == 1


async def test_ping_and_other_events(setup):
    send, _repo, _url, queue = setup
    assert (await send(b'{"zen": "hi"}', event="ping")).json()["action"] == "pong"
    assert (await send(b"{}", event="issues")).json()["action"] == "ignored"
    assert (await send(b"not json", event="push")).status_code == 422
    assert queue.jobs == []


async def test_unconfigured_secret_refuses_everything(db_session):
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))
    app.dependency_overrides[get_job_queue] = lambda: FakeQueue()

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/webhooks/github", content=b"{}",
                              headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "x"})
    assert r.status_code == 503


def test_repo_urls_match_in_every_form():
    forms = ["https://github.com/Acme/Shop.git", "https://github.com/acme/shop", "git@github.com:acme/shop.git",
             "ssh://git@github.com/acme/shop.git", "https://github.com/acme/shop/"]
    assert {normalize_repo_url(u) for u in forms} == {"github.com/acme/shop"}
