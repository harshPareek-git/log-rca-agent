"""Publishing a reviewed report: one GitHub issue per incident, updated (not duplicated) when the
report is published again; the optional Slack message; and what the markdown lets through."""

import json

import httpx
import pytest
from test_alerts import FakeQueue
from test_review import USERS, a_run, auth, report

from rca.api.deps import get_db_session, get_optional_job_queue
from rca.api.factory import create_app
from rca.auth import ApiUser, token_hash
from rca.config import Settings
from rca.core.models import ReviewStatus, Verdict
from rca.db import reviews
from rca.db.models import Incident
from rca.publish import PUBLISH, publish
from rca.publish.markdown import MARKER, render_issue
from rca.publish.targets import LABEL
from rca.review import hypotheses

pytestmark = pytest.mark.anyio
REPO = "acme/incidents"


class FakeGitHub:
    """GitHub's issues API and a Slack webhook, in memory."""

    def __init__(self) -> None:
        self.issues: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.slack: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "hooks.slack.test":
            self.slack.append(json.loads(request.content))
            return httpx.Response(200, text="ok")
        self.calls.append((request.method, request.url.path))
        assert request.headers["authorization"] == "Bearer write-token"
        base = f"/repos/{REPO}/issues"
        path = request.url.path
        if request.method == "GET" and path == base:
            label = request.url.params["labels"]
            found = [i for i in self.issues.values() if label in i["labels"]]
            return httpx.Response(200, json=found if request.url.params["page"] == "1" else [])
        if request.method == "POST" and path == base:
            body = json.loads(request.content)
            n = len(self.issues) + 1
            self.issues[n] = {"number": n, "html_url": f"https://github.test/{REPO}/issues/{n}", "state": "open",
                              **body}
            return httpx.Response(201, json=self.issues[n])
        number = int(path.removeprefix(base + "/").split("/")[0])
        if request.method == "PATCH":
            self.issues[number].update(json.loads(request.content))
            return httpx.Response(200, json=self.issues[number])
        if request.method == "POST" and path.endswith("/comments"):
            self.comments.setdefault(number, []).append(json.loads(request.content)["body"])
            return httpx.Response(201, json={"id": 1})
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture
def github():
    return FakeGitHub()


def settings(**extra) -> Settings:
    options = {"publish_github_repo": REPO, "publish_github_token": "write-token",
               "github_api_url": "https://api.github.test", "public_base_url": "https://rca.example", **extra}
    return Settings(_env_file=None, openrouter_api_key="test-key", **options)


async def judge_all(session, run, to=ReviewStatus.PUBLISHED):
    for key, _ in hypotheses(report()):
        await reviews.set_verdict(session, run.id, key, Verdict.ACCEPTED, "checked @alice", "rita")
    await reviews.change_status(session, run.id, ReviewStatus.REVIEWED, "rita")
    if to is ReviewStatus.PUBLISHED:
        await reviews.change_status(session, run.id, ReviewStatus.PUBLISHED, "rita")
    await session.commit()


async def test_publishing_twice_updates_the_one_issue(db_session, github):
    run = await a_run(db_session)
    await judge_all(db_session, run)
    transport = httpx.MockTransport(github.handler)
    s = settings(slack_webhook_url="https://hooks.slack.test/T/B/x")

    assert await publish(db_session, s, run.id, published_by="rita", transport=transport) == \
        "github created #1; slack posted"
    issue = github.issues[1]
    assert issue["labels"] == [LABEL] and issue["title"].startswith("RCA: checkout 500s (svc-")
    assert MARKER.format(run.incident_id) in issue["body"]
    assert f"https://rca.example/ui/incidents/{run.incident_id}" in issue["body"]
    assert "commit renamed timeout_seconds" in issue["body"] and "Published by rita." in issue["body"]
    assert github.slack[0]["text"].startswith("*RCA published: checkout 500s*")
    assert f"<https://github.test/{REPO}/issues/1|GitHub issue>" in github.slack[0]["text"]

    # reopened, corrected, published again: the same issue is updated, with a comment
    await reviews.change_status(db_session, run.id, ReviewStatus.DRAFT, "ada", note="wrong function")
    await reviews.set_verdict(db_session, run.id, "root_cause", Verdict.REJECTED, "it was the config", "ada")
    await reviews.change_status(db_session, run.id, ReviewStatus.REVIEWED, "ada")
    await reviews.change_status(db_session, run.id, ReviewStatus.PUBLISHED, "ada")
    await db_session.commit()
    assert await publish(db_session, s, run.id, published_by="ada", transport=transport) == \
        "github updated #1; slack posted"
    assert list(github.issues) == [1] and "| rejected | ada | it was the config |" in github.issues[1]["body"]
    assert github.comments[1] == [f"Re-published by ada: the report of investigation `{run.id}` (review: published)."]
    assert github.slack[1]["text"].startswith("*RCA updated:")

    review = await reviews.review_of(db_session, run)
    pubs = {p.target: p for p in review.publications}
    assert pubs["github"].external_id == "1" and pubs["github"].publish_count == 2 and pubs["slack"].publish_count == 2
    assert pubs["github"].url == f"https://github.test/{REPO}/issues/1" and pubs["github"].last_error is None


async def test_a_newer_investigation_of_the_incident_updates_the_same_issue(db_session, github):
    first = await a_run(db_session)
    await judge_all(db_session, first)
    transport = httpx.MockTransport(github.handler)
    await publish(db_session, settings(), first.id, transport=transport)
    second = await a_run(db_session)
    second.incident_id = first.incident_id
    await db_session.commit()
    await judge_all(db_session, second)
    assert await publish(db_session, settings(), second.id, transport=transport) == "github updated #1"
    assert len(github.issues) == 1 and str(second.id) in github.issues[1]["body"]


async def test_an_issue_whose_number_was_lost_is_found_by_its_marker(db_session, github):
    run = await a_run(db_session)
    await judge_all(db_session, run)
    github.issues[7] = {"number": 7, "html_url": "https://github.test/x/7", "labels": [LABEL], "state": "closed",
                        "body": f"old\n{MARKER.format(run.incident_id)}"}
    github.issues[8] = {"number": 8, "html_url": "https://github.test/x/8", "labels": [LABEL], "pull_request": {},
                        "body": MARKER.format(run.incident_id)}  # a PR, not an issue
    assert await publish(db_session, settings(), run.id, transport=httpx.MockTransport(github.handler)) == \
        "github updated #7"
    assert github.issues[7]["state"] == "open"  # reopened
    assert not [c for c in github.calls if c == ("POST", f"/repos/{REPO}/issues")]


async def test_a_failed_create_is_not_retried_blindly_and_is_recorded(db_session, github):
    run = await a_run(db_session)
    await judge_all(db_session, run)
    transport = httpx.MockTransport(github.handler)
    original = github.handler

    def fail_creates(request):
        if request.method == "POST" and request.url.path.endswith("/issues"):
            github.calls.append(("POST", request.url.path))
            return httpx.Response(502, text="bad gateway")
        return original(request)

    result = await publish(db_session, settings(), run.id, transport=httpx.MockTransport(fail_creates))
    assert result == "github failed: github create issue: failed after 1 tries (HTTP 502)"
    assert github.calls.count(("POST", f"/repos/{REPO}/issues")) == 1  # never re-sent: it may have worked
    pub = (await reviews.review_of(db_session, run)).publications[0]
    assert pub.last_error == "github create issue: failed after 1 tries (HTTP 502)" and pub.publish_count == 0

    assert await publish(db_session, settings(), run.id, transport=transport) == "github created #1"
    assert (await reviews.review_of(db_session, run)).publications[0].last_error is None


async def test_only_published_reports_are_sent(db_session, github):
    run = await a_run(db_session)
    await judge_all(db_session, run, to=ReviewStatus.REVIEWED)
    transport = httpx.MockTransport(github.handler)
    assert await publish(db_session, settings(), run.id, transport=transport) == "skipped: report is reviewed"
    assert github.calls == []
    await reviews.change_status(db_session, run.id, ReviewStatus.PUBLISHED, "rita")
    await db_session.commit()
    no_targets = Settings(_env_file=None, openrouter_api_key="test-key")
    assert (await publish(db_session, no_targets, run.id)).startswith("no targets configured")


async def test_the_markdown_does_not_trust_the_report(db_session):
    run = await a_run(db_session)
    bad = report()
    bad["root_cause"]["summary"] = "<img src=x onerror=alert(1)> ping @octocat"
    bad["timeline"][0]["event"] = "a | b\nnext line"
    run.report = {"report": bad}
    await db_session.commit()
    review = await reviews.review_of(db_session, run)
    incident = await db_session.get(Incident, run.incident_id)
    body = render_issue(incident, run, bad, review, [], base_url="https://rca.example", published_by="@rita")
    assert "<img" not in body and "&lt;img src=x onerror=alert(1)&gt;" in body
    assert "@octocat" not in body and "@​octocat" in body and "@rita" not in body
    assert "| a \\| b next line |" in body


# --- API ---------------------------------------------------------------------------------------


@pytest.fixture
async def api(db_session):
    users = [ApiUser(name=n, role=r, token_sha256=token_hash(f"token-of-{n}")) for n, r in USERS.items()]
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key", api_users=users))
    queue = FakeQueue()

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    app.dependency_overrides[get_optional_job_queue] = lambda: queue
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.queue = queue
        yield client


async def test_publishing_through_the_api_queues_the_job(api, db_session):
    run = await a_run(db_session)
    await judge_all(db_session, run, to=ReviewStatus.REVIEWED)
    base = f"/investigations/{run.id}/review"
    assert (await api.post(f"{base}/publish", headers=auth("rita"))).status_code == 409  # not published yet
    r = await api.post(f"{base}/status", json={"to": "published"}, headers=auth("rita"))
    assert r.status_code == 200 and r.json()["publications"] == []
    [(name, args, job_id)] = api.queue.jobs
    assert name == PUBLISH and args == (str(run.id), "rita") and job_id.startswith(f"publish:{run.id}:")
    assert (await api.post(f"{base}/publish", headers=auth("vic"))).status_code == 403
    assert (await api.post(f"{base}/publish", headers=auth("rita"))).json() == {"status": "queued"}
    assert len({j[2] for j in api.queue.jobs}) == 2  # a second job, not deduped into the first
