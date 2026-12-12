"""Who is calling, and what they may do.

Roles, lowest first: viewer (read), reviewer (also review reports), admin (everything).

The FastAPI dependencies that enforce this are in rca.api.auth. For now a caller is identified
by an API token sent as `Authorization: Bearer <token>`. The settings hold only each token's
SHA-256, never the token itself (API_USERS, a JSON list). Make a token and its entry with:

    uv run python -m rca.auth new-token alice reviewer
"""

import hashlib
import hmac
import json
import secrets
import sys
from enum import StrEnum

from pydantic import BaseModel, Field


class Role(StrEnum):
    VIEWER = "viewer"
    REVIEWER = "reviewer"
    ADMIN = "admin"


RANK = {Role.VIEWER: 0, Role.REVIEWER: 1, Role.ADMIN: 2}


class ApiUser(BaseModel):
    """One API_USERS entry."""

    name: str = Field(min_length=1, max_length=100)
    role: Role
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class User(BaseModel):
    name: str
    role: Role

    def can(self, role: Role) -> bool:
        return RANK[self.role] >= RANK[role]


def role_from_groups(groups: object, admin_groups: list[str], reviewer_groups: list[str]) -> Role:
    """An OIDC user's role from their groups claim; anyone who signs in is at least a viewer."""
    if isinstance(groups, str):
        groups = [groups]
    found = {str(g) for g in groups} if isinstance(groups, list | tuple) else set()
    if found & set(admin_groups):
        return Role.ADMIN
    if found & set(reviewer_groups):
        return Role.REVIEWER
    return Role.VIEWER


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def find_user(users: list[ApiUser], authorization: str | None) -> User | None:
    """The user whose token this `Authorization` header carries; None if none matches."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    digest = token_hash(token.strip())
    match = None
    for u in users:  # compare against every entry, so timing doesn't tell which one matched
        if hmac.compare_digest(u.token_sha256, digest):
            match = u
    return User(name=match.name, role=match.role) if match else None


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] != "new-token" or argv[2] not in set(Role):
        print("usage: python -m rca.auth new-token NAME viewer|reviewer|admin", file=sys.stderr)
        return 2
    token = secrets.token_urlsafe(32)
    entry = ApiUser(name=argv[1], role=Role(argv[2]), token_sha256=token_hash(token))
    print(f"token (give it to {entry.name}; it is not stored anywhere): {token}")
    print(f"API_USERS entry: {json.dumps(entry.model_dump(mode='json'))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
