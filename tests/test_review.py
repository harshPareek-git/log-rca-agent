"""Report review: the state machine, who may change it, and the history it keeps."""

import json
import uuid

import httpx
import pytest
from test_agent import v2_report

from rca.api.deps import get_db_session
from rca.api.factory import create_app
from rca.auth import ApiUser, Role, find_user, main, token_hash
from rca.config import Settings
from rca.core.models import IncidentCreate, ReviewStatus, RunStatus, Verdict
from rca.db import incidents as incident_queries
from rca.db import reviews
from rca.db.models import Investigation
from rca.review import ReviewError, check_transition, hypotheses

pytestmark = pytest.mark.anyio

USERS = {"rita": Role.REVIEWER, "vic": Role.VIEWER, "ada": Role.ADMIN}


def report() -> dict:
    r = json.loads(v2_report("a1b2c3d4e5f6" * 3, ["E3"]))
    r["contributing_factors"] = [{"text": "no config schema check in CI", "evidence": ["E4"]}]
    return r


def auth(name: str) -> dict[str, str]:
    return {"Authorization": f"Bearer token-of-{name}"}


# --- rules -------------------------------------------------------------------------------------


def test_the_hypotheses_of_a_report():
    keys = [k for k, _ in hypotheses(report())]
    assert keys == ["root_cause", "contributing_factors[0]", "ruled_out[0]"]
    assert dict(hypotheses(report()))["ruled_out[0]"].startswith("infrastructure (ruled out: only charge_card")
    assert hypotheses(None) == []


@pytest.mark.parametrize(("current", "to", "judged", "note", "error"), [
    (ReviewStatus.DRAFT, ReviewStatus.REVIEWED, {"a", "b"}, None, None),
    (ReviewStatus.DRAFT, ReviewStatus.REVIEWED, {"a"}, None, "no verdict yet on: b"),
    (ReviewStatus.DRAFT, ReviewStatus.PUBLISHED, {"a", "b"}, None, "can't become published"),
    (ReviewStatus.REVIEWED, ReviewStatus.PUBLISHED, {"a", "b"}, None, None),
    (ReviewStatus.REVIEWED, ReviewStatus.DRAFT, {"a", "b"}, " ", "needs a note"),
    (ReviewStatus.PUBLISHED, ReviewStatus.DRAFT, {"a", "b"}, "wrong commit", None),
    (ReviewStatus.PUBLISHED, ReviewStatus.REVIEWED, {"a", "b"}, None, "can't become reviewed"),
])
def test_transitions(current, to, judged, note, error):
    if error is None:
        check_transition(current, to, judged=judged, keys=["a", "b"], note=note)
    else:
        with pytest.raises(ReviewError, match=error):
            check_transition(current, to, judged=judged, keys=["a", "b"], note=note)


def test_tokens_are_matched_by_hash_only(capsys):
    users = [ApiUser(name="rita", role=Role.REVIEWER, token_sha256=token_hash("s3cret"))]
    assert find_user(users, "Bearer s3cret").name == "rita"
    assert find_user(users, "bearer s3cret").role is Role.REVIEWER
    for header in (None, "", "Bearer", "Bearer wrong", "Basic s3cret", "s3cret"):
        assert find_user(users, header) is None
    assert main(["new-token", "bob", "admin"]) == 0
    out = capsys.readouterr().out
    token = out.split(": ", 1)[1].splitlines()[0]
    entry = ApiUser.model_validate_json(out.split("API_USERS entry: ", 1)[1])
    assert entry.name == "bob" and entry.role is Role.ADMIN and entry.token_sha256 == token_hash(token)
    assert token not in out.split("API_USERS entry: ", 1)[1]  # the entry holds only the hash
    assert main(["new-token", "bob", "owner"]) == 2


# --- API ---------------------------------------------------------------------------------------


@pytest.fixture
async def api(db_session):
    users = [ApiUser(name=n, role=r, token_sha256=token_hash(f"token-of-{n}")) for n, r in USERS.items()]
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key", api_users=users))

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def a_run(db_session, status=RunStatus.DONE, with_report=True) -> Investigation:
    incident = await incident_queries.create_incident(db_session, IncidentCreate(
        title="checkout 500s", service=f"svc-{uuid.uuid4().hex[:6]}", started_at="2026-12-12T09:00:00Z"))
    run = Investigation(incident_id=incident.id, model="claude-opus-5-5", status=status,
                        report={"text": "", "report": report() if with_report else None, "valid": True})
    db_session.add(run)
    await db_session.commit()
    return run


async def test_reviewing_a_report_end_to_end(api, db_session):
    run = await a_run(db_session)
    base = f"/investigations/{run.id}/review"
    review = (await api.get(base)).json()
    assert review["status"] == "draft" and [h["verdict"] for h in review["hypotheses"]] == [None, None, None]

    accept = {"verdict": "accepted", "note": "diff and traceback agree"}
    assert (await api.put(f"{base}/hypotheses/root_cause", json=accept)).status_code == 401
    assert (await api.put(f"{base}/hypotheses/root_cause", json=accept, headers=auth("vic"))).status_code == 403
    r = await api.put(f"{base}/hypotheses/root_cause", json=accept, headers=auth("rita"))
    assert r.status_code == 200 and r.json()["hypotheses"][0]["reviewer"] == "rita"

    # not every hypothesis judged yet
    r = await api.post(f"{base}/status", json={"to": "reviewed"}, headers=auth("rita"))
    assert r.status_code == 409 and "contributing_factors[0], ruled_out[0]" in r.json()["detail"]

    await api.put(f"{base}/hypotheses/contributing_factors[0]", headers=auth("rita"),
                  json={"verdict": "rejected", "note": "CI does check the schema"})
    await api.put(f"{base}/hypotheses/ruled_out[0]", headers=auth("ada"), json={"verdict": "accepted", "note": "ok"})
    # a changed mind: replaces the verdict, and the change is in the history
    await api.put(f"{base}/hypotheses/root_cause", headers=auth("ada"), json={"verdict": "rejected", "note": "no"})
    await api.put(f"{base}/hypotheses/root_cause", headers=auth("ada"), json={"verdict": "accepted", "note": "yes"})

    r = await api.post(f"{base}/status", json={"to": "published"}, headers=auth("rita"))
    assert r.status_code == 409  # draft can't skip review
    r = await api.post(f"{base}/status", json={"to": "reviewed", "expected": "draft"}, headers=auth("rita"))
    assert r.status_code == 200 and r.json()["status"] == "reviewed"
    r = await api.post(f"{base}/status", json={"to": "published", "expected": "draft"}, headers=auth("rita"))
    assert r.status_code == 409 and "reviewed now, not draft" in r.json()["detail"]  # someone moved it first
    r = await api.put(f"{base}/hypotheses/root_cause", headers=auth("rita"), json=accept)
    assert r.status_code == 409 and "reopen" in r.json()["detail"]  # verdicts are frozen once reviewed
    assert (await api.post(f"{base}/status", json={"to": "published"}, headers=auth("vic"))).status_code == 403
    assert (await api.post(f"{base}/status", json={"to": "published"}, headers=auth("rita"))).json()["status"] \
        == "published"

    assert (await api.post(f"{base}/status", json={"to": "draft"}, headers=auth("rita"))).status_code == 422
    r = await api.post(f"{base}/status", json={"to": "draft", "note": "wrong commit"}, headers=auth("ada"))
    review = r.json()
    assert review["status"] == "draft"
    assert [h["verdict"] for h in review["hypotheses"]] == ["accepted", "rejected", "accepted"]  # kept on reopen
    history = [(e["actor"], e["action"], e["hypothesis"], e["from_value"], e["to_value"]) for e in review["history"]]
    assert history == [
        ("rita", "verdict", "root_cause", None, "accepted"),
        ("rita", "verdict", "contributing_factors[0]", None, "rejected"),
        ("ada", "verdict", "ruled_out[0]", None, "accepted"),
        ("ada", "verdict", "root_cause", "accepted", "rejected"),
        ("ada", "verdict", "root_cause", "rejected", "accepted"),
        ("rita", "status", None, "draft", "reviewed"),
        ("rita", "status", None, "reviewed", "published"),
        ("ada", "status", None, "published", "draft"),
    ]
    assert review["history"][-1]["note"] == "wrong commit"
    assert (await api.get(f"/investigations/{run.id}")).json()["review_status"] == "draft"


async def test_what_cannot_be_reviewed(api, db_session):
    running = await a_run(db_session, status=RunStatus.RUNNING)
    no_report = await a_run(db_session, with_report=False)
    done = await a_run(db_session)
    verdict = {"verdict": "accepted", "note": "fine"}
    for run in (running, no_report):
        r = await api.put(f"/investigations/{run.id}/review/hypotheses/root_cause", json=verdict, headers=auth("rita"))
        assert r.status_code == 409 and "finished investigation with a report" in r.json()["detail"]
    base = f"/investigations/{done.id}/review/hypotheses"
    assert (await api.put(f"{base}/ruled_out[5]", json=verdict, headers=auth("rita"))).status_code == 404
    assert (await api.put(f"{base}/summary", json=verdict, headers=auth("rita"))).status_code == 422  # not a hypothesis
    assert (await api.put(f"{base}/root_cause", json={"verdict": "accepted", "note": ""},
                          headers=auth("rita"))).status_code == 422  # a note is required
    missing = uuid.uuid4()
    assert (await api.get(f"/investigations/{missing}/review")).status_code == 404
    r = await api.put(f"/investigations/{missing}/review/hypotheses/root_cause", json=verdict, headers=auth("rita"))
    assert r.status_code == 404


async def test_verdicts_of_reviewed_reports_are_the_eval_feedback(db_session):
    draft, done = await a_run(db_session), await a_run(db_session)
    for run in (draft, done):
        for key, _ in hypotheses(report()):
            await reviews.set_verdict(db_session, run.id, key, Verdict.ACCEPTED, "checked", "rita")
    await reviews.change_status(db_session, done.id, ReviewStatus.REVIEWED, "rita")
    rows = [r for r in await reviews.feedback(db_session) if r["investigation_id"] in (str(draft.id), str(done.id))]
    assert {r["investigation_id"] for r in rows} == {str(done.id)}  # drafts are not feedback yet
    assert {r["hypothesis"] for r in rows} == {"root_cause", "contributing_factors[0]", "ruled_out[0]"}
    root = next(r for r in rows if r["hypothesis"] == "root_cause")
    assert root["text"].startswith("commit renamed") and root["verdict"] == "accepted" and root["model"]
    assert not [r for r in await reviews.feedback(db_session, only_published=True)
                if r["investigation_id"] == str(done.id)]


async def test_the_ui_shows_the_review(api, db_session):
    run = await a_run(db_session)
    await api.put(f"/investigations/{run.id}/review/hypotheses/root_cause", headers=auth("rita"),
                  json={"verdict": "rejected", "note": "<script>alert(1)</script> not the cause"})
    page = (await api.get(f"/ui/incidents/{run.incident_id}/run")).text
    assert 'badge review-draft' in page and 'badge verdict-rejected' in page and "History (1)" in page
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)&lt;/script&gt; not the cause" in page
