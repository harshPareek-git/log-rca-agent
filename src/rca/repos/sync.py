"""The sync_repo background job: bring a repo's checkout up to date with its remote.

Run by the arq worker (rca.worker); tests call it directly with their own ctx, which must hold
"session_factory" and "settings".
"""

import asyncio
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca.config import Settings
from rca.core.models import RepoSyncStatus
from rca.db.models import Repo
from rca.repos import git

SYNC_REPO = "sync_repo"
logger = structlog.get_logger(__name__)


def sync_job_id(repo_id: uuid.UUID | str) -> str:
    """One fixed job id per repo: arq won't queue a second sync while one is queued or running,
    so two syncs never write to the same checkout at once."""
    return f"sync:{repo_id}"


def checkout_dir(settings: Settings, repo_name: str) -> Path:
    return settings.repo_cache_dir / repo_name


class SyncError(Exception):
    """A sync failed for a reason worth showing the user (stored in repos.sync_error)."""


def _token(auth_ref: str | None) -> str | None:
    if auth_ref is None:
        return None
    token = os.environ.get(auth_ref)
    if not token:
        raise SyncError(f"env var {auth_ref} is not set")
    return token


async def sync_repo(ctx: dict[str, Any], repo_id: str, ref: str | None = None,
                    request_id: str | None = None) -> str:
    """Returns "synced", "unchanged", "failed" or "missing"."""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(job_id=ctx.get("job_id"), repo_id=repo_id, request_id=request_id)
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    settings: Settings = ctx["settings"]

    async with session_factory() as session:
        repo = await session.get(Repo, uuid.UUID(repo_id))
        if repo is None:
            logger.warning("sync skipped: repo not found")
            return "missing"
        repo.sync_status = RepoSyncStatus.SYNCING
        await session.commit()
        url, name, previous_sha = repo.url, repo.name, repo.synced_sha
        target_ref = ref or repo.default_branch
        auth_ref = repo.auth_ref

    dest = checkout_dir(settings, name)
    started = time.perf_counter()
    try:
        token = _token(auth_ref)
        remote_sha = await asyncio.to_thread(git.remote_head, url, target_ref, token)
        if remote_sha == previous_sha and (dest / ".git").is_dir() \
                and await asyncio.to_thread(git.head, dest) == remote_sha:
            await _finish(session_factory, repo_id, remote_sha)
            logger.info("sync skipped: unchanged", sha=remote_sha, ref=target_ref)
            return "unchanged"
        sha = await asyncio.to_thread(git.sync_checkout, url, dest, target_ref, token)
    except (git.GitError, SyncError) as e:
        await _finish(session_factory, repo_id, None, error=str(e))
        logger.warning("sync failed", error=str(e))
        return "failed"
    except BaseException as e:  # a bug, or cancellation (job timeout): mark failed, then re-raise
        await _finish(session_factory, repo_id, None, error=f"internal error: {e.__class__.__name__}")
        logger.exception("sync failed")
        raise

    await _finish(session_factory, repo_id, sha)
    logger.info("sync done", sha=sha, previous_sha=previous_sha, ref=target_ref,
                seconds=round(time.perf_counter() - started, 2))
    return "synced"


async def _finish(session_factory: async_sessionmaker[AsyncSession], repo_id: str, sha: str | None,
                  error: str | None = None) -> None:
    async with session_factory() as session:
        repo = await session.get(Repo, uuid.UUID(repo_id))
        if repo is None:
            return
        if error is None:
            repo.sync_status = RepoSyncStatus.READY
            repo.synced_sha = sha
            repo.sync_error = None
            repo.last_synced_at = datetime.now(UTC)
        else:
            repo.sync_status = RepoSyncStatus.FAILED
            repo.sync_error = error
        await session.commit()
