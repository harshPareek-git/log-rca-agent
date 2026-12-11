"""GitHub (read-only): what changed between two refs, the PR behind a commit, and a commit's diff.

    async with GitHubClient.from_settings(settings, "owner/repo") as gh:
        changes = await gh.changes_between("shop-v1", "shop-v2")   # commits, each with its diff
        prs = await gh.prs_for_commit(changes.commits[0].sha)
        files = await gh.commit_diff(sha, path="samples/shop/app.py")

Use a token that can only read (a fine-grained token with Contents: read and Pull requests: read,
or a workflow's GITHUB_TOKEN). Bounded: at most `max_commits` commits get their diffs fetched,
patches longer than `max_patch_chars` are cut (`patch_truncated`), and GitHub's own compare limit
(250 commits) is reported as `truncated`.
"""

import re
from datetime import datetime
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from rca.config import Settings
from rca.connectors.http import ConnectorError, QueryRejected, request_json

REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
REF = re.compile(r"^[A-Za-z0-9_./-]{1,250}$")
SHA = re.compile(r"^[0-9a-f]{7,40}$")
GITHUB_URL = re.compile(r"github\.com[/:]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
COMPARE_LIMIT = 250  # GitHub's compare API lists at most this many commits


class FileChange(BaseModel):
    path: str
    status: str  # added, modified, removed, renamed
    additions: int
    deletions: int
    patch: str | None  # unified diff hunks; None for binary or very large files
    patch_truncated: bool = False
    previous_path: str | None = None  # for renames


class Commit(BaseModel):
    sha: str
    message: str
    author: str
    authored_at: datetime | None
    url: str
    files: list[FileChange] | None = None  # filled by changes_between / commit_diff


class PullRequest(BaseModel):
    number: int
    title: str
    state: str
    author: str
    merged_at: datetime | None
    url: str


class Changes(BaseModel):
    repo: str
    base: str
    head: str
    status: str  # ahead, behind, diverged, identical
    commits: list[Commit]  # oldest first
    truncated: bool  # more commits than were listed or given diffs


def repo_slug(url: str) -> str | None:
    """"https://github.com/owner/repo.git" or "git@github.com:owner/repo" -> "owner/repo"."""
    m = GITHUB_URL.search(url.strip())
    return m.group(1) if m else None


def _time(value: Any) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) and value else None


class GitHubClient:
    def __init__(self, repo: str, token: str | None, *, api_url: str = "https://api.github.com",
                 timeout_s: float = 15.0, retries: int = 2, max_commits: int = 50, max_patch_chars: int = 20_000,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not REPO.match(repo):
            raise QueryRejected(f"repo must be owner/name, not {repo!r}")
        self.repo = repo
        self.retries = retries
        self.max_commits = max_commits
        self.max_patch_chars = max_patch_chars
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "rca-agent"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(base_url=api_url.rstrip("/"), timeout=timeout_s, transport=transport,
                                         headers=headers)

    @classmethod
    def from_settings(cls, settings: Settings, repo: str, **kwargs: Any) -> Self:
        if settings.github_token is None:
            raise ConnectorError("GitHub is not configured: set GITHUB_TOKEN (read-only)")
        options: dict[str, Any] = {"api_url": settings.github_api_url, "timeout_s": settings.github_timeout_s,
                                   **kwargs}  # the caller's win
        return cls(repo, settings.github_token.get_secret_value(), **options)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, what: str, **params: Any) -> Any:
        return await request_json(self._client, "GET", f"/repos/{self.repo}{path}", what=what, retries=self.retries,
                                  params=params or None)

    def _file(self, f: dict[str, Any]) -> FileChange:
        patch: str | None = f.get("patch")
        cut = patch is not None and len(patch) > self.max_patch_chars
        if patch is not None and cut:
            patch = patch[:self.max_patch_chars]
        return FileChange(path=f.get("filename", ""), status=f.get("status", ""), additions=int(f.get("additions", 0)),
                          deletions=int(f.get("deletions", 0)), patch=patch,
                          patch_truncated=cut, previous_path=f.get("previous_filename"))

    @staticmethod
    def _commit(c: dict[str, Any]) -> Commit:
        info = c.get("commit", {})
        author = (c.get("author") or {}).get("login") or info.get("author", {}).get("name", "")
        return Commit(sha=c.get("sha", ""), message=info.get("message", ""), author=author,
                      authored_at=_time(info.get("author", {}).get("date")), url=c.get("html_url", ""))

    async def commits_between(self, base: str, head: str) -> Changes:
        """Commits reachable from `head` but not `base` (tags, branches or shas), oldest first."""
        for ref in (base, head):
            if not REF.match(ref) or ".." in ref:
                raise QueryRejected(f"invalid ref {ref!r}")
        body = await self._get(f"/compare/{quote(base, safe='')}...{quote(head, safe='')}", "github compare",
                               per_page=100)
        commits = [self._commit(c) for c in body.get("commits", [])]
        total = int(body.get("total_commits", len(commits)))
        return Changes(repo=self.repo, base=base, head=head, status=body.get("status", ""), commits=commits,
                       truncated=total > len(commits) or total >= COMPARE_LIMIT)

    async def commit_diff(self, sha: str, path: str | None = None) -> list[FileChange]:
        """The files a commit changed, with their patches; only `path` if given."""
        if not SHA.match(sha) and not REF.match(sha):
            raise QueryRejected(f"invalid commit {sha!r}")
        body = await self._get(f"/commits/{quote(sha, safe='')}", "github commit")
        files = [self._file(f) for f in body.get("files", [])]
        return [f for f in files if path is None or f.path == path or f.previous_path == path]

    async def prs_for_commit(self, sha: str) -> list[PullRequest]:
        """The pull requests that contain a commit (usually the one that merged it)."""
        if not SHA.match(sha):
            raise QueryRejected(f"invalid commit sha {sha!r}")
        body = await self._get(f"/commits/{sha}/pulls", "github commit pulls")
        return [PullRequest(number=int(p["number"]), title=p.get("title", ""), state=p.get("state", ""),
                            author=(p.get("user") or {}).get("login", ""), merged_at=_time(p.get("merged_at")),
                            url=p.get("html_url", "")) for p in (body if isinstance(body, list) else [])]

    async def changes_between(self, base: str, head: str, path: str | None = None) -> Changes:
        """commits_between, with each commit's diff (only `path`'s, if given; commits that
        didn't touch it are left out). At most max_commits get diffs: the newest ones."""
        changes = await self.commits_between(base, head)
        recent = changes.commits[-self.max_commits:]
        with_diffs = []
        for commit in recent:
            files = await self.commit_diff(commit.sha, path)
            if path is None or files:
                with_diffs.append(commit.model_copy(update={"files": files}))
        return changes.model_copy(update={"commits": with_diffs,
                                          "truncated": changes.truncated or len(recent) < len(changes.commits)})
