"""Repo registry endpoints: register a repo, list/get, and trigger a sync. The clone/fetch
runs in the arq worker (rca.repos.sync)."""

import uuid
from typing import Annotated

import structlog
from arq import ArqRedis
from fastapi import APIRouter, HTTPException, Query, Response, status
from redis.exceptions import RedisError

from rca.api.deps import AppSettings, DbSession, JobQueue
from rca.core.models import RepoCreate, RepoOut, RepoPage, SyncRequested
from rca.db import repos as repo_queries
from rca.db.models import Repo
from rca.repos.sync import SYNC_REPO, sync_job_id

router = APIRouter(prefix="/repos", tags=["repos"])
MAX_PAGE_SIZE = 100
logger = structlog.get_logger(__name__)


async def _enqueue_sync(queue: ArqRedis, repo_id: uuid.UUID, ref: str | None = None, reindex: bool = False) -> bool:
    """True if a new job was queued; False if one for this repo is already queued or running."""
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    job = await queue.enqueue_job(SYNC_REPO, str(repo_id), ref, request_id=request_id, reindex=reindex,
                                  _job_id=sync_job_id(repo_id))
    return job is not None


@router.post("", response_model=RepoOut, status_code=status.HTTP_201_CREATED)
async def register_repo(body: RepoCreate, session: DbSession, queue: JobQueue, settings: AppSettings,
                        response: Response) -> Repo:
    """Register a repo and start its first sync (clone) in the background."""
    if body.is_local and settings.env == "prod":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "local paths are not allowed in prod")
    try:
        repo = await repo_queries.create_repo(session, body)
    except repo_queries.DuplicateRepoName:
        raise HTTPException(status.HTTP_409_CONFLICT, f"a repo named {body.name!r} already exists") from None
    # Commit before enqueueing, so the worker always finds the row.
    await session.commit()
    response.headers["Location"] = f"/repos/{repo.id}"
    try:
        await _enqueue_sync(queue, repo.id)
    except (OSError, RedisError) as e:
        # Registered but not syncing: it stays `pending`; POST /repos/{id}/sync starts it later.
        logger.error("enqueue failed", repo_id=str(repo.id), error=e.__class__.__name__)
    else:
        logger.info("repo registered", repo_id=str(repo.id), name=repo.name)
    return repo


@router.get("", response_model=RepoPage)
async def list_repos(
    session: DbSession,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RepoPage:
    items, total = await repo_queries.list_repos(session, limit=limit, offset=offset)
    return RepoPage(items=[RepoOut.model_validate(r) for r in items], total=total, limit=limit, offset=offset)


@router.get("/{repo_id}", response_model=RepoOut)
async def get_repo(repo_id: uuid.UUID, session: DbSession) -> Repo:
    repo = await repo_queries.get_repo(session, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"repo {repo_id} not found")
    return repo


@router.post("/{repo_id}/sync", response_model=SyncRequested, status_code=status.HTTP_202_ACCEPTED,
             responses={200: {"model": SyncRequested, "description": "A sync is already queued or running"}})
async def sync_repo(
    repo_id: uuid.UUID, session: DbSession, queue: JobQueue, response: Response,
    ref: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9._/-]{1,200}$",
                                     description="Branch, tag or sha; default: the default branch")] = None,
    reindex: Annotated[bool, Query(description="Parse and load the commit again even if indexed "
                                                "(e.g. after editing overlay.yaml)")] = False,
) -> SyncRequested:
    """Fetch the latest commits and check out `ref`. Unchanged remote: the job does nothing."""
    repo = await repo_queries.get_repo(session, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"repo {repo_id} not found")
    try:
        enqueued = await _enqueue_sync(queue, repo_id, ref, reindex)
    except (OSError, RedisError) as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "job queue unavailable") from e
    if not enqueued:
        response.status_code = status.HTTP_200_OK
    return SyncRequested(repo_id=repo_id, job_id=sync_job_id(repo_id), enqueued=enqueued)
