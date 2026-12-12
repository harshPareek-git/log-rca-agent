"""Where reports go: GitHub issues (create, find again, update, comment) and a Slack webhook."""

from types import TracebackType
from typing import Any, Self

import httpx

from rca.connectors.http import UpstreamError, request_json

LABEL = "rca-report"
FIND_PAGES = 5  # issues with the label, 100 a page, searched for a lost issue's marker


class GitHubIssues:
    def __init__(self, repo: str, token: str, *, api_url: str = "https://api.github.com", timeout_s: float = 15.0,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.repo = repo
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "rca-agent", "Authorization": f"Bearer {token}"}
        self._client = httpx.AsyncClient(base_url=api_url.rstrip("/"), timeout=timeout_s, transport=transport,
                                         headers=headers)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self._client.aclose()

    async def find(self, marker: str) -> dict[str, Any] | None:
        """The labelled issue whose body holds `marker`, open or closed: one created earlier whose
        number was never saved (the job died between GitHub's answer and the commit)."""
        for page in range(1, FIND_PAGES + 1):
            issues = await request_json(self._client, "GET", f"/repos/{self.repo}/issues", what="github list issues",
                                        params={"labels": LABEL, "state": "all", "per_page": 100, "page": page})
            for issue in issues:
                if "pull_request" not in issue and marker in (issue.get("body") or ""):
                    found: dict[str, Any] = issue
                    return found
            if len(issues) < 100:
                return None
        return None

    async def create(self, title: str, body: str) -> dict[str, Any]:
        # retries=0: a retried POST whose first try did succeed would open a second issue.
        issue: dict[str, Any] = await request_json(
            self._client, "POST", f"/repos/{self.repo}/issues", what="github create issue", retries=0,
            json={"title": title, "body": body, "labels": [LABEL]})
        return issue

    async def update(self, number: int, title: str, body: str) -> dict[str, Any]:
        issue: dict[str, Any] = await request_json(
            self._client, "PATCH", f"/repos/{self.repo}/issues/{number}", what="github update issue",
            json={"title": title, "body": body, "state": "open"})
        return issue

    async def comment(self, number: int, body: str) -> None:
        await request_json(self._client, "POST", f"/repos/{self.repo}/issues/{number}/comments",
                           what="github comment", retries=0, json={"body": body})


async def post_slack(webhook_url: str, payload: dict[str, Any], *, timeout_s: float = 10.0,
                     transport: httpx.AsyncBaseTransport | None = None) -> None:
    """Slack incoming webhooks answer `ok` (text, not JSON). Not retried: a retry could post twice."""
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        try:
            response = await client.post(webhook_url, json=payload)
        except httpx.HTTPError as e:
            raise UpstreamError(f"slack: {e.__class__.__name__}") from e
    if response.status_code != 200:
        raise UpstreamError(f"slack: HTTP {response.status_code}: {response.text.strip()[:200]}",
                            response.status_code)
