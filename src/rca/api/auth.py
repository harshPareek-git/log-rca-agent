"""Who is calling, for routes: an API token (`Authorization: Bearer`, rca.auth) or the signed-in
session (rca.api.oidc).

- `user: Reviewer` in a route's signature lets only reviewers and admins in: 401 with no user,
  403 when the role is too low.
- api_gate / ui_gate guard whole routers when AUTH_REQUIRED is on. Reading needs viewer; any
  other method needs the router's write role. A UI page without a user redirects to the login.
"""

from typing import Annotated, Any

from fastapi import Depends, Header, HTTPException, Request, status

from rca.api.deps import AppSettings
from rca.auth import Role, User, find_user

SESSION_KEY = "user"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
OPEN_PATHS = frozenset({"/health", "/healthz", "/readyz", "/metrics"})


class LoginRequired(Exception):
    """A UI page needs a signed-in user: answered with a redirect to /auth/login (rca.api.oidc)."""

    def __init__(self, next_path: str) -> None:
        super().__init__(next_path)
        self.next_path = next_path


def session_user(request: Request) -> User | None:
    data: Any = request.session.get(SESSION_KEY) if "session" in request.scope else None
    if not isinstance(data, dict):
        return None
    try:
        return User.model_validate(data)
    except ValueError:
        return None


def optional_user(request: Request, settings: AppSettings,
                  authorization: Annotated[str | None, Header()] = None) -> User | None:
    """The API token's user if a token was sent, else the session's (None for neither)."""
    if authorization:
        return find_user(settings.api_users, authorization)
    return session_user(request)


OptionalUser = Annotated[User | None, Depends(optional_user)]


def current_user(user: OptionalUser) -> User:
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign in, or send a valid API token",
                            headers={"WWW-Authenticate": "Bearer"})
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require(role: Role) -> Any:
    """A dependency: the caller, if their role is at least `role`; 401 / 403 otherwise."""

    def check(user: CurrentUser) -> User:
        if not user.can(role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"needs the {role.value} role")
        return user

    return Depends(check)


Reviewer = Annotated[User, require(Role.REVIEWER)]


def _needed(request: Request, write_role: Role) -> Role:
    return Role.VIEWER if request.method in READ_METHODS else write_role


def api_gate(write_role: Role) -> Any:
    """A router dependency (with AUTH_REQUIRED): reads need a viewer, writes `write_role`."""

    def gate(request: Request, settings: AppSettings, user: OptionalUser) -> None:
        request.state.user = user
        if not settings.auth_required or request.url.path in OPEN_PATHS:
            return
        if user is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign in, or send a valid API token",
                                headers={"WWW-Authenticate": "Bearer"})
        if not user.can(needed := _needed(request, write_role)):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"needs the {needed.value} role")

    return Depends(gate)


def ui_gate(request: Request, settings: AppSettings, user: OptionalUser) -> None:
    """The UI router's dependency: sets request.state.user for the templates; with AUTH_REQUIRED,
    no user means the login page, and changes (POSTs) need a reviewer."""
    request.state.user = user
    if not settings.auth_required:
        return
    if user is None:
        raise LoginRequired(request.url.path)
    if not user.can(needed := _needed(request, Role.REVIEWER)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"needs the {needed.value} role")
