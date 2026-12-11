"""The sync_repo background job: bring a repo's checkout up to date with its remote.

A sync: ask the remote where the ref and the release tags (repo.release_pattern) point; if the
checkout is already there and every one of those commits is in the graph, stop. Otherwise
clone/fetch, then index each commit the graph doesn't have yet (parse + load into Neo4j).

Run by the arq worker (rca.worker); tests call it directly with their own ctx, which must hold
"session_factory", "settings" and "indexer".
"""

import asyncio
import os
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from neo4j.exceptions import DriverError, Neo4jError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from rca.code.links.overlay import OverlayError
from rca.code.parsers.base import ParserError
from rca.config import Settings
from rca.core.models import RepoSyncStatus
from rca.db.models import Repo
from rca.graph.indexer import Indexer, RepoRef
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


async def _refresh_runtime(ctx: dict[str, Any], repo_id: str) -> None:
    """New releases may be what a recorded deployment runs: link them (best effort)."""
    driver = ctx.get("neo4j")
    if driver is None:
        return
    from rca.graph import runtime  # here: runtime imports db and graph modules this one doesn't need

    try:
        async with ctx["session_factory"]() as session:
            await runtime.refresh_repo(session, driver, uuid.UUID(repo_id))
    except (Neo4jError, DriverError) as e:
        logger.warning("deployment refresh failed", error=e.__class__.__name__)


async def sync_repo(ctx: dict[str, Any], repo_id: str, ref: str | None = None,
                    request_id: str | None = None, reindex: bool = False) -> str:
    """Returns "synced", "unchanged", "failed" or "missing". reindex: parse and load the target
    commit again even if the graph has it (e.g. after editing overlay.yaml)."""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(job_id=ctx.get("job_id"), repo_id=repo_id, request_id=request_id)
    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    settings: Settings = ctx["settings"]
    indexer: Indexer = ctx["indexer"]

    async with session_factory() as session:
        repo = await session.get(Repo, uuid.UUID(repo_id))
        if repo is None:
            logger.warning("sync skipped: repo not found")
            return "missing"
        repo.sync_status = RepoSyncStatus.SYNCING
        await session.commit()
        url, name, previous_sha = repo.url, repo.name, repo.synced_sha
        target_ref = ref or repo.default_branch
        auth_ref, release_pattern = repo.auth_ref, repo.release_pattern
        repo_ref = RepoRef(repo_id, name, repo.subdir)

    dest = checkout_dir(settings, name)
    started = time.perf_counter()
    indexed: list[str] = []
    try:
        token = _token(auth_ref)
        remote_sha = await asyncio.to_thread(git.remote_head, url, target_ref, token)
        tags = await asyncio.to_thread(git.remote_tags, url, release_pattern, token) if release_pattern else {}
        releases: dict[str, list[str]] = {}  # commit -> the refs naming it
        for tag, tag_sha in tags.items():
            releases.setdefault(tag_sha, []).append(tag)
        missing = {s for s in {*releases, remote_sha} if not await indexer.has_release(repo_id, s)}
        if not reindex and remote_sha == previous_sha and not missing and (dest / ".git").is_dir() \
                and await asyncio.to_thread(git.head, dest) == remote_sha:
            await _finish(session_factory, repo_id, remote_sha)
            logger.info("sync skipped: unchanged", sha=remote_sha, ref=target_ref)
            return "unchanged"

        sha = await asyncio.to_thread(git.sync_checkout, url, dest, target_ref, token)
        releases.setdefault(sha, []).append(target_ref)
        # Recomputed against the commit actually checked out (the branch may have moved since).
        missing = {s for s in releases if not await indexer.has_release(repo_id, s)}
        if reindex:
            missing.add(sha)
        # Releases in tag order; the target last, so the checkout ends where it should be.
        for release_sha in [s for s in releases if s in missing and s != sha]:
            await asyncio.to_thread(git.checkout, dest, release_sha)
            await indexer.index(repo_ref, dest, release_sha, releases[release_sha])
            indexed.append(release_sha)
        if indexed:
            await asyncio.to_thread(git.checkout, dest, sha)
        if sha in missing:
            await indexer.index(repo_ref, dest, sha, releases[sha], full=reindex)
            indexed.append(sha)
    except (git.GitError, SyncError, ParserError, OverlayError) as e:
        await _finish(session_factory, repo_id, None, error=str(e))
        logger.warning("sync failed", error=str(e))
        return "failed"
    except (Neo4jError, DriverError) as e:
        await _finish(session_factory, repo_id, None, error=f"graph store: {e.__class__.__name__}: {e}"[:2000])
        logger.warning("sync failed: graph store", error=e.__class__.__name__)
        return "failed"
    except BaseException as e:  # a bug, or cancellation (job timeout): mark failed, then re-raise
        await _finish(session_factory, repo_id, None, error=f"internal error: {e.__class__.__name__}")
        logger.exception("sync failed")
        raise

    await _finish(session_factory, repo_id, sha)
    await _refresh_runtime(ctx, repo_id)
    logger.info("sync done", sha=sha, previous_sha=previous_sha, ref=target_ref, indexed=indexed,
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
