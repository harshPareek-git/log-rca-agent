"""Sign-in and roles: OIDC login (the provider faked at the authlib client), the session cookie,
roles from groups, and what each role may do on the API and the UI with AUTH_REQUIRED."""

import httpx
import pytest
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from test_review import a_run

from rca.api.deps import get_db_session, get_graph_driver, get_job_queue, get_optional_job_queue
from rca.api.factory import create_app
from rca.api.oidc import DEFAULT_NEXT, safe_next
from rca.auth import ApiUser, Role, role_from_groups, token_hash
from rca.config import Settings

pytestmark = pytest.mark.anyio
TOKENS = {"vic": Role.VIEWER, "rita": Role.REVIEWER, "ada": Role.ADMIN}


def bearer(name: str) -> dict[str, str]:
    return {"Authorization": f"Bearer token-of-{name}"}


def test_roles_come_from_groups():
    assert role_from_groups(["sre", "rca-admins"], ["rca-admins"], ["rca-reviewers"]) is Role.ADMIN
    assert role_from_groups(["rca-reviewers"], ["rca-admins"], ["rca-reviewers"]) is Role.REVIEWER
    assert role_from_groups("rca-reviewers", [], ["rca-reviewers"]) is Role.REVIEWER  # a single string claim
    assert role_from_groups(None, ["x"], ["y"]) is Role.VIEWER and role_from_groups({"a": 1}, [], []) is Role.VIEWER


@pytest.mark.parametrize(
    ("given", "used"),
    [
        ("/ui/incidents/1", "/ui/incidents/1"),
        ("//evil.example/x", DEFAULT_NEXT),
        ("https://evil.example", DEFAULT_NEXT),
        ("/\\evil.example", DEFAULT_NEXT),
        (None, DEFAULT_NEXT),
        ("ui", DEFAULT_NEXT),
    ],
)
def test_login_only_returns_to_this_site(given, used):
    assert safe_next(given) == used


def test_settings_refuse_an_auth_setup_nobody_can_use():
    with pytest.raises(ValidationError, match="OIDC_CLIENT_ID and SESSION_SECRET"):
        Settings(_env_file=None, openrouter_api_key="k", oidc_issuer="http://idp.test")
    with pytest.raises(ValidationError, match="a way to sign in"):
        Settings(_env_file=None, openrouter_api_key="k", auth_required=True)


class FakeIdP:
    """authlib's client, as the routes use it: the provider sends back these claims."""

    def __init__(self, claims):
        self.claims = claims
        self.redirect_uri = None

    async def authorize_redirect(self, request, redirect_uri):
        self.redirect_uri = redirect_uri
        return RedirectResponse("http://idp.test/auth?client_id=rca", status_code=302)

    async def authorize_access_token(self, request):
        return {"userinfo": self.claims}


@pytest.fixture
def make_client(db_session):
    async def make(claims=None, **settings):
        users = [ApiUser(name=n, role=r, token_sha256=token_hash(f"token-of-{n}")) for n, r in TOKENS.items()]
        options = {
            "auth_required": True,
            "api_users": users,
            "oidc_issuer": "http://idp.test",
            "oidc_client_id": "rca",
            "session_secret": "test-session-secret",
            "oidc_reviewer_groups": ["rca-reviewers"],
            "oidc_admin_groups": ["rca-admins"],
            **settings,
        }
        app = create_app(Settings(_env_file=None, openrouter_api_key="test-key", **options))
        app.state.oidc_client = FakeIdP(claims or {})

        async def test_session():
            yield db_session

        app.dependency_overrides[get_db_session] = test_session
        app.dependency_overrides[get_optional_job_queue] = lambda: None
        app.dependency_overrides[get_job_queue] = lambda: None  # only bodies that fail validation reach these
        app.dependency_overrides[get_graph_driver] = lambda: None
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    return make


async def sign_in(client: httpx.AsyncClient, next_path: str = "/ui/incidents") -> httpx.Response:
    r = await client.get("/auth/login", params={"next": next_path})
    assert r.status_code == 302 and r.headers["location"].startswith("http://idp.test/auth")
    return await client.get("/auth/callback", params={"code": "c", "state": "s"})


async def test_what_each_role_may_do_on_the_api(make_client):
    incident = {"title": "t", "service": "shop", "started_at": "2026-12-12T09:00:00Z"}
    async with await make_client() as api:
        assert (await api.get("/incidents")).status_code == 401
        assert (await api.get("/incidents", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert (await api.get("/incidents", headers=bearer("vic"))).status_code == 200
        assert (await api.post("/incidents", json=incident, headers=bearer("vic"))).status_code == 403
        assert (await api.post("/incidents", json=incident, headers=bearer("rita"))).status_code == 201
        assert (await api.post("/repos", json={}, headers=bearer("rita"))).status_code == 403  # admin only
        assert (await api.post("/repos", json={}, headers=bearer("ada"))).status_code == 422  # let in
        for open_path in ("/health", "/metrics"):
            assert (await api.get(open_path)).status_code == 200
        r = await api.post("/webhooks/github", content=b"{}")
        assert r.status_code not in (401, 403)  # webhooks check their own signature, not a login


async def test_the_ui_sends_strangers_to_the_login(make_client):
    async with await make_client() as ui:
        r = await ui.get("/ui/incidents/abc?x=1")
        assert r.status_code == 303 and r.headers["location"] == "/auth/login?next=/ui/incidents/abc"
        r = await ui.get("/ui/incidents/rows", headers={"HX-Request": "true"})
        assert r.status_code == 401 and r.headers["HX-Redirect"] == "/auth/login?next=/ui/incidents/rows"
        assert (await ui.get("/ui/static/app.css")).status_code == 200  # static files stay open


async def test_signing_in_with_oidc(make_client):
    async with await make_client({"sub": "u1", "email": "rita@example.test", "groups": ["rca-reviewers"]}) as ui:
        r = await sign_in(ui, "/ui/incidents?status=open")
        assert r.status_code == 303 and r.headers["location"] == "/ui/incidents?status=open"
        assert "rca_session" in r.headers["set-cookie"] and "samesite=lax" in r.headers["set-cookie"].lower()
        assert (await ui.get("/auth/me")).json() == {"name": "rita@example.test", "role": "reviewer"}
        page = await ui.get("/ui/incidents")
        assert page.status_code == 200 and "rita@example.test" in page.text and "Sign out" in page.text
        assert (await ui.get("/incidents")).status_code == 200  # the session works for the API too
        await ui.get("/auth/logout")
        assert (await ui.get("/auth/me")).status_code == 401
        assert (await ui.get("/ui/incidents")).status_code == 303


async def test_a_viewer_cannot_review_and_a_reviewer_can(make_client, db_session):
    run = await a_run(db_session)
    form = {"verdict": "accepted", "note": "checked the diff"}
    htmx = {"HX-Request": "true"}
    async with await make_client({"sub": "u2", "preferred_username": "vic"}) as viewer:
        await sign_in(viewer)
        assert (await viewer.get("/auth/me")).json()["role"] == "viewer"
        panel = await viewer.get(f"/ui/incidents/{run.incident_id}/run")
        assert panel.status_code == 200 and 'class="verdict"' not in panel.text  # no review controls
        r = await viewer.post(f"/ui/investigations/{run.id}/review/root_cause", data=form, headers=htmx)
        assert r.status_code == 403
        r = await viewer.put(f"/investigations/{run.id}/review/hypotheses/root_cause", json=form)
        assert r.status_code == 403
    async with await make_client({"sub": "u3", "email": "rita@example.test", "groups": ["rca-reviewers"]}) as rev:
        await sign_in(rev)
        panel = await rev.get(f"/ui/incidents/{run.incident_id}/run")
        assert 'class="verdict"' in panel.text and "Mark reviewed" in panel.text
        r = await rev.post(f"/ui/investigations/{run.id}/review/root_cause", data=form)
        assert r.status_code == 403  # not from the page (no HX-Request): a cross-site form can't do this
        r = await rev.post(f"/ui/investigations/{run.id}/review/root_cause", data=form, headers=htmx)
        assert r.status_code == 200 and "badge verdict-accepted" in r.text and "rita@example.test" in r.text
        r = await rev.post(f"/ui/investigations/{run.id}/review-status", data={"to": "reviewed"}, headers=htmx)
        assert "no verdict yet on: contributing_factors[0], ruled_out[0]" in r.text  # the rule, shown in the panel
        review = (await rev.get(f"/investigations/{run.id}/review")).json()
        assert review["history"][0]["actor"] == "rita@example.test"
