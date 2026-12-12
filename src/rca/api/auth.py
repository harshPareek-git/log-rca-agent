"""Route dependencies for rca.auth: `user: Reviewer` in a route's signature lets only reviewers
(and admins) in; others get 401 (no or unknown token) or 403 (role too low)."""

from typing import Annotated

from fastapi import Depends, Header, HTTPException, status

from rca.api.deps import AppSettings
from rca.auth import Role, User, find_user


def current_user(settings: AppSettings, authorization: Annotated[str | None, Header()] = None) -> User:
    user = find_user(settings.api_users, authorization)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing or unknown API token",
                            headers={"WWW-Authenticate": "Bearer"})
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require(role: Role) -> object:
    """A dependency: the caller, if their role is at least `role`; 401 / 403 otherwise."""

    def check(user: CurrentUser) -> User:
        if not user.can(role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"needs the {role.value} role")
        return user

    return Depends(check)


Reviewer = Annotated[User, require(Role.REVIEWER)]
