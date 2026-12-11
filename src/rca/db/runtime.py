"""Service and deployment queries (Postgres). Callers commit."""

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from rca.db.models import Deployment, Incident, Repo, Service


class UnknownRepo(Exception):
    pass


class UnknownService(Exception):
    pass


class DuplicateService(Exception):
    pass


async def create_service(session: AsyncSession, name: str, repo_name: str) -> tuple[Service, Repo]:
    repo = await session.scalar(select(Repo).where(Repo.name == repo_name))
    if repo is None:
        raise UnknownRepo(repo_name)
    service = Service(name=name, repo_id=repo.id)
    try:
        async with session.begin_nested():  # a savepoint: a duplicate rolls back only this insert
            session.add(service)
            await session.flush()
    except IntegrityError:
        raise DuplicateService(name) from None
    await session.refresh(service)
    return service, repo


async def list_services(session: AsyncSession) -> list[tuple[Service, Repo]]:
    rows = await session.execute(select(Service, Repo).join(Repo, Service.repo_id == Repo.id).order_by(Service.name))
    return [(s, r) for s, r in rows]


async def get_service(session: AsyncSession, name: str) -> tuple[Service, Repo]:
    row = (await session.execute(
        select(Service, Repo).join(Repo, Service.repo_id == Repo.id).where(Service.name == name))).first()
    if row is None:
        raise UnknownService(name)
    return row[0], row[1]


async def create_deployment(session: AsyncSession, service: Service, *, env: str, ref: str, sha: str | None,
                            deployed_at: datetime) -> Deployment:
    deployment = Deployment(service_id=service.id, env=env, ref=ref, sha=sha, deployed_at=deployed_at)
    session.add(deployment)
    await session.flush()
    await session.refresh(deployment)
    return deployment


async def list_deployments(session: AsyncSession, *, service: str | None = None, env: str | None = None,
                           limit: int = 100) -> list[tuple[Deployment, str]]:
    """Newest first, with the service name."""
    query = select(Deployment, Service.name).join(Service, Deployment.service_id == Service.id)
    if service is not None:
        query = query.where(Service.name == service)
    if env is not None:
        query = query.where(Deployment.env == env)
    rows = await session.execute(query.order_by(Deployment.deployed_at.desc(), Deployment.id).limit(limit))
    return [(d, name) for d, name in rows]


async def all_deployments(session: AsyncSession) -> list[tuple[Deployment, Service, Repo]]:
    rows = await session.execute(
        select(Deployment, Service, Repo).join(Service, Deployment.service_id == Service.id)
        .join(Repo, Service.repo_id == Repo.id))
    return [(d, s, r) for d, s, r in rows]


async def recent_incidents(session: AsyncSession, limit: int) -> list[Incident]:
    return list(await session.scalars(select(Incident).order_by(Incident.started_at.desc()).limit(limit)))


async def repo_ids_by_name(session: AsyncSession) -> dict[str, uuid.UUID]:
    return {name: rid for rid, name in (await session.execute(select(Repo.id, Repo.name)))}
