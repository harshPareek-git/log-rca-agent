"""The GitHub connector against a fake API, and against this repo on GitHub when a token is
available (GITHUB_TOKEN: CI's workflow token, or e.g. `GITHUB_TOKEN=$(gh auth token)` locally)."""

import os
import subprocess

import httpx
import pytest

from rca.config import PROJECT_ROOT, Settings
from rca.connectors.github import GitHubClient, repo_slug
from rca.connectors.http import ConnectorError, QueryRejected

pytestmark = pytest.mark.anyio
BUG = "f590dc1c34b7a64b8b0fd531712c60eea5af07ea"
PATCH = """@@ -76,7 +76,7 @@ def release_stock(order_id: int, items: dict[str, int]) -> None:
 def charge_card(order_id: int, amount: float, card: str) -> str:
     settings = CONFIG["payment"]
-    timeout = settings["timeout_s"]
+    timeout = settings["timeout_seconds"]"""


def commit(sha, message):
    return {"sha": sha, "html_url": f"https://github.com/o/r/commit/{sha}", "author": {"login": "dev"},
            "commit": {"message": message, "author": {"name": "Dev", "date": "2026-12-09T20:16:40Z"}}}


@pytest.fixture
def api():
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path == "/repos/o/r/compare/shop-v1...shop-v2":
            return httpx.Response(200, json={"status": "ahead", "total_commits": 2, "commits": [
                commit("a" * 40, "docs: readme"), commit(BUG, "shop: use clearer name for payment timeout setting")]})
        if path == f"/repos/o/r/commits/{'a' * 40}":
            return httpx.Response(200, json={"files": [
                {"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ x"}]})
        if path == f"/repos/o/r/commits/{BUG}":
            return httpx.Response(200, json={"files": [
                {"filename": "samples/shop/app.py", "status": "modified", "additions": 1, "deletions": 1,
                 "patch": PATCH}]})
        if path == f"/repos/o/r/commits/{BUG}/pulls":
            return httpx.Response(200, json=[{"number": 7, "title": "Rename timeout setting", "state": "closed",
                                              "user": {"login": "dev"}, "merged_at": "2026-12-09T21:00:00Z",
                                              "html_url": "https://github.com/o/r/pull/7"}])
        return httpx.Response(404, json={"message": "Not Found"})

    client = GitHubClient("o/r", "read-only-token", transport=httpx.MockTransport(handler))
    client.requests = requests
    return client


async def test_changes_between_returns_each_commit_with_its_diff(api):
    async with api:
        changes = await api.changes_between("shop-v1", "shop-v2")
    assert (changes.status, changes.truncated) == ("ahead", False)
    assert [(c.sha, [f.path for f in c.files or []]) for c in changes.commits] == [
        ("a" * 40, ["README.md"]), (BUG, ["samples/shop/app.py"])]
    bug = changes.commits[1]
    assert '+    timeout = settings["timeout_seconds"]' in (bug.files or [])[0].patch
    assert (bug.author, bug.authored_at.year) == ("dev", 2026)
    headers = api.requests[0].headers
    assert headers["authorization"] == "Bearer read-only-token"
    assert headers["accept"] == "application/vnd.github+json"


async def test_changes_for_one_path_and_caps(api):
    async with api:
        only_app = await api.changes_between("shop-v1", "shop-v2", path="samples/shop/app.py")
    assert [c.sha for c in only_app.commits] == [BUG]

    small = GitHubClient("o/r", "t", transport=api._client._transport, max_commits=1, max_patch_chars=20)
    async with small:
        changes = await small.changes_between("shop-v1", "shop-v2")
    assert [c.sha for c in changes.commits] == [BUG] and changes.truncated  # newest only
    file = (changes.commits[0].files or [])[0]
    assert file.patch_truncated and len(file.patch or "") == 20


async def test_pr_for_a_commit(api):
    async with api:
        prs = await api.prs_for_commit(BUG)
    assert [(p.number, p.title, p.author, p.merged_at is not None) for p in prs] == [
        (7, "Rename timeout setting", "dev", True)]


async def test_bad_input_is_rejected_before_sending(api):
    async with api:
        for call in (api.commits_between("v1", "../../user"), api.commits_between("a..b", "c"),
                     api.prs_for_commit("not-a-sha"), api.commit_diff("x y")):
            with pytest.raises(QueryRejected):
                await call
    assert api.requests == []
    with pytest.raises(QueryRejected):
        GitHubClient("not a repo", None)
    with pytest.raises(ConnectorError, match="GITHUB_TOKEN"):
        GitHubClient.from_settings(Settings(_env_file=None, openrouter_api_key="k", github_token=None), "o/r")


def test_repo_slug():
    assert repo_slug("https://github.com/owner/repo.git") == "owner/repo"
    assert repo_slug("git@github.com:owner/repo") == "owner/repo"
    assert repo_slug("https://gitlab.com/owner/repo") is None


def _this_repo() -> str | None:
    if os.environ.get("GITHUB_REPOSITORY"):
        return os.environ["GITHUB_REPOSITORY"]
    try:
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=PROJECT_ROOT, capture_output=True,
                             text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return repo_slug(url)


async def test_changes_between_v1_and_v2_on_github():
    token, repo = os.environ.get("GITHUB_TOKEN"), _this_repo()
    if not token or not repo:
        pytest.skip("set GITHUB_TOKEN (read-only) to query this repo on GitHub")
    settings = Settings(_env_file=None, openrouter_api_key="k", github_token=token)
    async with GitHubClient.from_settings(settings, repo) as gh:
        changes = await gh.changes_between("shop-v1", "shop-v2")
        prs = await gh.prs_for_commit(BUG)
    assert [c.sha for c in changes.commits] == [BUG]
    [file] = changes.commits[0].files or []
    assert file.path == "samples/shop/app.py" and (file.additions, file.deletions) == (1, 1)
    assert '-    timeout = settings["timeout_s"]' in (file.patch or "")
    assert '+    timeout = settings["timeout_seconds"]' in (file.patch or "")
    assert prs == []  # pushed straight to main, no pull request
