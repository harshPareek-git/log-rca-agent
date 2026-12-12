"""Sign-in with an OpenID Connect provider (authorization code flow, via authlib).

    GET /auth/login?next=/ui/incidents/...   -> the provider's login page
    GET /auth/callback                       -> back from it: the session gets the user, then `next`
    GET /auth/logout                         -> the session is cleared
    GET /auth/me                             -> who you are (401 if nobody)

The user's role comes from the ID token's groups claim (OIDC_GROUPS_CLAIM): a group listed in
OIDC_ADMIN_GROUPS makes an admin, one in OIDC_REVIEWER_GROUPS a reviewer, anyone else a viewer.
The session is a signed cookie (SESSION_SECRET), SameSite=Lax: a form or script on another site
can't make a signed-in browser change anything here.
"""

from typing import Any
from urllib.parse import quote

import structlog
from authlib.integrations.base_client import OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response

from rca.api.auth import SESSION_KEY, CurrentUser, LoginRequired
from rca.api.deps import AppSettings
from rca.auth import User, role_from_groups
from rca.config import Settings

router = APIRouter(prefix="/auth", include_in_schema=False)
logger = structlog.get_logger(__name__)
NEXT_KEY = "login_next"
DEFAULT_NEXT = "/ui/incidents"


def safe_next(value: str | None) -> str:
    """Only a path on this site: `//evil.example` or `https://...` would be an open redirect."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return DEFAULT_NEXT
    return value


def oidc_client(app: FastAPI, settings: Settings) -> Any:
    """The app's OIDC client (discovery is fetched on first use, then cached)."""
    client = getattr(app.state, "oidc_client", None)
    if client is None:
        if not settings.oidc_issuer:
            raise HTTPException(503, "sign-in is not configured (OIDC_ISSUER)")
        oauth = OAuth()
        oauth.register(
            "oidc", client_id=settings.oidc_client_id,
            client_secret=settings.oidc_client_secret.get_secret_value() if settings.oidc_client_secret else None,
            server_metadata_url=f"{settings.oidc_issuer.rstrip('/')}/.well-known/openid-configuration",
            client_kwargs={"scope": settings.oidc_scopes, "code_challenge_method": "S256"})
        client = app.state.oidc_client = oauth.create_client("oidc")
    return client


@router.get("/login")
async def login(request: Request, settings: AppSettings, next: str | None = None) -> Response:
    client = oidc_client(request.app, settings)
    request.session[NEXT_KEY] = safe_next(next)
    redirect_uri = f"{settings.public_base_url.rstrip('/')}/auth/callback"
    response: Response = await client.authorize_redirect(request, redirect_uri)
    return response


@router.get("/callback", name="auth_callback")
async def callback(request: Request, settings: AppSettings) -> Response:
    client = oidc_client(request.app, settings)
    try:
        token = await client.authorize_access_token(request)
    except OAuthError as e:
        logger.warning("sign-in failed", error=e.error)
        raise HTTPException(400, f"sign-in failed: {e.error}") from e
    info: dict[str, Any] = dict(token.get("userinfo") or {})
    name = info.get("email") or info.get("preferred_username") or info.get("name") or info.get("sub")
    if not name:
        raise HTTPException(400, "sign-in failed: the ID token names no user")
    role = role_from_groups(info.get(settings.oidc_groups_claim), settings.oidc_admin_groups,
                            settings.oidc_reviewer_groups)
    next_path = safe_next(request.session.get(NEXT_KEY))
    request.session.clear()  # a fresh session for the signed-in user
    request.session[SESSION_KEY] = User(name=str(name)[:100], role=role).model_dump(mode="json")
    logger.info("signed in", user=str(name)[:100], role=role.value)
    return RedirectResponse(next_path, status_code=303)


@router.get("/logout")
async def logout(request: Request) -> Response:
    request.session.clear()
    return RedirectResponse("/ui/incidents", status_code=303)


@router.get("/me")
async def me(user: CurrentUser) -> User:
    return user


def login_redirect(request: Request, exc: Exception) -> Response:
    """LoginRequired -> the login page; for htmx requests, ask htmx to load it (a 303 would be
    followed inside the partial)."""
    assert isinstance(exc, LoginRequired)
    url = f"/auth/login?next={quote(exc.next_path, safe='/')}"
    if request.headers.get("HX-Request"):
        return Response(status_code=401, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)
