"""Repo registry: the API (fake queue) and the sync job against local git repos (no network)."""
import uuid

import httpx
import pytest
from gitutil import commit, git, make_repo
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca.api.deps import get_db_session, get_job_queue
from rca.api.factory import create_app
from rca.config import Settings
from rca.core.models import RepoCreate, RepoSyncStatus
from rca.db.models import Repo
from rca.db.repos import create_repo
from rca.repos import git as rgit
from rca.repos.sync import SYNC_REPO, sync_job_id, sync_repo

pytestmark = pytest.mark.anyio


def settings(**kw):
    return Settings(_env_file=None, openrouter_api_key="test-key", **kw)


class FakeQueue:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.queued = set()

    async def enqueue_job(self, function, *args, _job_id=None, **kwargs):
        if self.fail:
            raise RedisConnectionError("redis down")
        if _job_id in self.queued:
            return None  # like arq: same job id already queued
        self.queued.add(_job_id)
        self.calls.append((function, args, kwargs, _job_id))
        return object()


def make_api(db_session, **kw):
    app = create_app(settings(**kw))
    queue = FakeQueue()

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    app.dependency_overrides[get_job_queue] = lambda: queue
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    client.queue = queue
    return client


@pytest.fixture
async def api(db_session):
    async with make_api(db_session) as client:
        yield client


SHOP = {"name": "shop", "url": "/srv/code/rca", "subdir": "samples/shop", "release_pattern": "shop-v*"}


# --- API ---------------------------------------------------------------------------------------

async def test_register_returns_201_and_enqueues_a_sync(api):
    response = await api.post("/repos", json=SHOP, headers={"X-Request-ID": "req-1"})

    assert response.status_code == 201
    body = response.json()
    assert response.headers["Location"] == f"/repos/{body['id']}"
    assert body["sync_status"] == "pending"
    assert body["default_branch"] == "main"
    assert body["subdir"] == "samples/shop"
    assert api.queue.calls == [
        (SYNC_REPO, (body["id"], None), {"request_id": "req-1", "reindex": False}, sync_job_id(body["id"]))]


async def test_duplicate_name_is_409(api):
    assert (await api.post("/repos", json=SHOP)).status_code == 201
    response = await api.post("/repos", json={**SHOP, "url": "https://github.com/x/y.git"})
    assert response.status_code == 409


@pytest.mark.parametrize("change", [
    {"url": "https://user:secret@github.com/x/y.git"},  # credentials in the URL
    {"url": "relative/path"},
    {"url": "ext::sh -c id"},
    {"name": "Bad Name"},
    {"name": "../escape"},
    {"subdir": "../../etc"},
    {"auth_ref": "OPENROUTER_API_KEY"},  # only RCA_GIT_TOKEN_* env vars can be used as tokens
    {"default_branch": "--upload-pack=x"},
])
async def test_invalid_input_is_422(api, change):
    response = await api.post("/repos", json={**SHOP, **change})
    assert response.status_code == 422, response.text
    assert api.queue.calls == []


async def test_local_path_rejected_in_prod(db_session):
    async with make_api(db_session, env="prod") as client:
        response = await client.post("/repos", json=SHOP)
    assert response.status_code == 422
    assert "local paths" in response.text


async def test_register_survives_queue_down(api):
    api.queue.fail = True
    response = await api.post("/repos", json=SHOP)
    assert response.status_code == 201
    assert response.json()["sync_status"] == "pending"


async def test_list_get_and_404(api):
    created = (await api.post("/repos", json=SHOP)).json()
    await api.post("/repos", json={**SHOP, "name": "another", "url": "https://github.com/x/y.git"})

    page = (await api.get("/repos", params={"limit": 1})).json()
    assert page["total"] == 2 and [r["name"] for r in page["items"]] == ["another"]
    assert (await api.get(f"/repos/{created['id']}")).json()["name"] == "shop"
    assert (await api.get(f"/repos/{uuid.uuid4()}")).status_code == 404
    assert (await api.post(f"/repos/{uuid.uuid4()}/sync")).status_code == 404


async def test_sync_endpoint_dedupes_and_reports_queue_down(api):
    repo_id = (await api.post("/repos", json=SHOP)).json()["id"]  # queues sync:<id>

    again = await api.post(f"/repos/{repo_id}/sync")
    assert again.status_code == 200 and again.json()["enqueued"] is False

    api.queue.queued.clear()
    fresh = await api.post(f"/repos/{repo_id}/sync", params={"ref": "shop-v1"})
    assert fresh.status_code == 202 and fresh.json()["enqueued"] is True
    assert api.queue.calls[-1][1] == (repo_id, "shop-v1")

    api.queue.fail = True
    assert (await api.post(f"/repos/{repo_id}/sync")).status_code == 503


# --- The job -----------------------------------------------------------------------------------

@pytest.fixture
def test_session_factory(db_session):
    return async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                              expire_on_commit=False)


@pytest.fixture
def origin(tmp_path):
    repo = make_repo(tmp_path / "origin", {"app.py": "def charge_card():\n    pass\n"})
    git(repo, "tag", "-a", "v1", "-m", "v1")
    return repo


class FakeIndexer:
    """Records which commits the sync job asks to index; no parser or Neo4j needed."""

    def __init__(self):
        self.loaded = {}

    async def has_release(self, repo_id, sha):
        return (repo_id, sha) in self.loaded

    async def index(self, repo, checkout, sha, refs, *, full=False):
        assert rgit.head(checkout) == sha  # the checkout must be at the commit being indexed
        self.loaded[(repo.id, sha)] = refs


@pytest.fixture
def ctx(test_session_factory, tmp_path):
    return {"session_factory": test_session_factory, "settings": settings(repo_cache_dir=tmp_path / "cache"),
            "indexer": FakeIndexer(), "job_id": "test"}


async def register(db_session, **kw) -> Repo:
    repo = await create_repo(db_session, RepoCreate(**{"name": "shop", "url": "/x", **kw}))
    await db_session.commit()
    return repo


async def reload(db_session, repo_id):
    return await db_session.get(Repo, repo_id, populate_existing=True)


async def test_sync_clones_then_skips_unchanged_then_fetches_new_commits(db_session, ctx, origin):
    repo = await register(db_session, url=str(origin))
    checkout = ctx["settings"].repo_cache_dir / "shop"

    assert await sync_repo(ctx, str(repo.id)) == "synced"
    repo = await reload(db_session, repo.id)
    assert repo.sync_status is RepoSyncStatus.READY
    assert repo.synced_sha == git(origin, "rev-parse", "HEAD") == rgit.head(checkout)
    assert (checkout / "app.py").exists()
    first_synced_at = repo.last_synced_at

    assert ctx["indexer"].loaded == {(str(repo.id), repo.synced_sha): ["main"]}

    assert await sync_repo(ctx, str(repo.id)) == "unchanged"
    assert (await reload(db_session, repo.id)).synced_sha == repo.synced_sha

    commit(origin, {"app.py": "def charge_card():\n    return 1\n"})
    assert await sync_repo(ctx, str(repo.id)) == "synced"
    repo = await reload(db_session, repo.id)
    assert repo.synced_sha == git(origin, "rev-parse", "HEAD") == rgit.head(checkout)
    assert repo.last_synced_at > first_synced_at


async def test_sync_a_tag_and_keep_tool_folders(db_session, ctx, origin):
    repo = await register(db_session, url=f"file://{origin}")
    commit(origin, {"later.py": "x = 1\n"})
    checkout = ctx["settings"].repo_cache_dir / "shop"

    assert await sync_repo(ctx, str(repo.id), ref="v1") == "synced"
    assert not (checkout / "later.py").exists()
    (checkout / ".code-review-graph").mkdir()  # a parser's cache inside the checkout
    (checkout / "stray.txt").write_text("untracked")

    assert await sync_repo(ctx, str(repo.id)) == "synced"  # main
    assert (checkout / "later.py").exists()
    assert not (checkout / "stray.txt").exists()
    assert (checkout / ".code-review-graph").is_dir()


async def test_sync_indexes_release_tags_then_ends_on_the_branch(db_session, ctx, origin):
    commit(origin, {"app.py": "def charge_card():\n    return 2\n"})
    git(origin, "tag", "v2")
    commit(origin, {"other.py": "y = 1\n"})
    repo = await register(db_session, url=str(origin), release_pattern="v*")

    assert await sync_repo(ctx, str(repo.id)) == "synced"

    shas = {r: git(origin, "rev-parse", f"{r}^{{commit}}") for r in ("v1", "v2", "main")}
    assert ctx["indexer"].loaded == {(str(repo.id), shas["v1"]): ["v1"], (str(repo.id), shas["v2"]): ["v2"],
                                     (str(repo.id), shas["main"]): ["main"]}
    assert rgit.head(ctx["settings"].repo_cache_dir / "shop") == shas["main"]

    git(origin, "tag", "v2.1", "v2")  # a new tag on a commit already indexed: nothing to do
    assert await sync_repo(ctx, str(repo.id)) == "unchanged"

    # A release cut from a side branch while main didn't move: the sync still picks it up.
    git(origin, "checkout", "-q", "-b", "hotfix", "v2")
    commit(origin, {"app.py": "def charge_card():\n    return 3\n"})
    git(origin, "tag", "v3")
    git(origin, "checkout", "-q", "main")
    assert await sync_repo(ctx, str(repo.id)) == "synced"
    assert ctx["indexer"].loaded[(str(repo.id), git(origin, "rev-parse", "v3"))] == ["v3"]
    assert rgit.head(ctx["settings"].repo_cache_dir / "shop") == shas["main"]


async def test_sync_failures_are_recorded(db_session, ctx, tmp_path, monkeypatch):
    repo = await register(db_session, url=str(tmp_path / "no-such-repo"))
    assert await sync_repo(ctx, str(repo.id)) == "failed"
    repo = await reload(db_session, repo.id)
    assert repo.sync_status is RepoSyncStatus.FAILED
    assert "ls-remote failed" in repo.sync_error

    monkeypatch.delenv("RCA_GIT_TOKEN_TEST", raising=False)
    other = await register(db_session, name="private", url="https://example.invalid/x.git",
                           auth_ref="RCA_GIT_TOKEN_TEST")
    assert await sync_repo(ctx, str(other.id)) == "failed"
    assert (await reload(db_session, other.id)).sync_error == "env var RCA_GIT_TOKEN_TEST is not set"


async def test_sync_unknown_ref_fails_and_missing_repo_is_skipped(db_session, ctx, origin):
    repo = await register(db_session, url=str(origin))
    assert await sync_repo(ctx, str(repo.id), ref="nope") == "failed"
    assert "not found" in (await reload(db_session, repo.id)).sync_error
    assert await sync_repo(ctx, str(uuid.uuid4())) == "missing"


def test_token_is_sent_as_header_not_in_argv_or_errors(monkeypatch):
    env = rgit._env("s3cret-token")
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert "s3cret-token" not in env["GIT_CONFIG_VALUE_0"]  # base64-encoded in a Basic header
    with pytest.raises(rgit.GitError) as err:
        rgit.run_git("ls-remote", "--", "/nonexistent/s3cret-token", token="s3cret-token")
    assert "s3cret-token" not in str(err.value)
