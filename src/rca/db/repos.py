"""Repo registry queries. Like rca.db.incidents, these don't commit; the caller does."""

import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from rca.core.models import RepoCreate
from rca.db.models import Repo


class DuplicateRepoName(Exception):
    pass


async def create_repo(session: AsyncSession, data: RepoCreate) -> Repo:
    """Insert a repo. Raises DuplicateRepoName if the name is taken (the session stays usable)."""
    repo = Repo(**data.model_dump())
    try:
        async with session.begin_nested():  # a savepoint, so a duplicate doesn't spoil the transaction
            session.add(repo)
            await session.flush()
    except IntegrityError as e:
        raise DuplicateRepoName(data.name) from e
    await session.refresh(repo)
    return repo


async def get_repo(session: AsyncSession, repo_id: uuid.UUID) -> Repo | None:
    return await session.get(Repo, repo_id)


async def list_repos(session: AsyncSession, *, limit: int, offset: int) -> tuple[list[Repo], int]:
    """One page of repos by name, and the total."""
    total = await session.scalar(select(func.count()).select_from(Repo))
    rows = await session.scalars(select(Repo).order_by(Repo.name).limit(limit).offset(offset))
    return list(rows), total or 0
