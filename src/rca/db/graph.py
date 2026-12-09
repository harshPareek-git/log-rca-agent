"""Store code-graph nodes. Like rca.db.incidents, functions here never commit: the caller does."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Boolean, delete, func, literal_column, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from rca.code.indexer import NodeRecord
from rca.db.models import Node

# 9 bind parameters per row; Postgres allows 65535 per statement.
_CHUNK = 1000


@dataclass(frozen=True, slots=True)
class IndexResult:
    inserted: int
    updated: int
    unchanged: int
    deleted: int

    @property
    def total(self) -> int:
        return self.inserted + self.updated + self.unchanged


async def store_nodes(session: AsyncSession, repo: str, sha: str, records: Sequence[NodeRecord]) -> IndexResult:
    """Make the stored nodes of (repo, sha) exactly `records`.

    New nodes are inserted, changed ones updated in place (keeping their id, so edges pointing
    at them survive), unchanged ones left alone, and nodes no longer in the code deleted
    (their edges go with them via ON DELETE CASCADE). Running it twice changes nothing.
    """
    keys = [r.key for r in records]
    if len(set(keys)) != len(keys):
        # One INSERT ... ON CONFLICT can't touch the same row twice; index_repo dedupes.
        raise ValueError("records contain duplicate (kind, qualname) keys")

    inserted = updated = 0
    for start in range(0, len(records), _CHUNK):
        chunk = records[start : start + _CHUNK]
        stmt = insert(Node).values(
            [
                {
                    "repo": repo,
                    "sha": sha,
                    "kind": r.kind,
                    "qualname": r.qualname,
                    "path": r.path,
                    "start_line": r.start_line,
                    "end_line": r.end_line,
                    "attrs": r.attrs,
                }
                for r in chunk
            ]
        )
        new = stmt.excluded  # the row we tried to insert
        upsert = stmt.on_conflict_do_update(
            constraint="uq_nodes_repo_sha_kind_qualname",
            set_={"path": new.path, "start_line": new.start_line, "end_line": new.end_line, "attrs": new.attrs},
            # Skip rows that are already identical: no dead tuple, and they aren't RETURNed.
            where=tuple_(Node.path, Node.start_line, Node.end_line, Node.attrs).is_distinct_from(
                tuple_(new.path, new.start_line, new.end_line, new.attrs)
            ),
        ).returning(
            # xmax is 0 for a freshly inserted row version and non-zero for one written by
            # the UPDATE branch: a well-known way to tell the two apart.
            literal_column("xmax = 0", Boolean).label("inserted")
        )
        for row in await session.execute(upsert):
            if row.inserted:
                inserted += 1
            else:
                updated += 1

    stale = delete(Node).where(Node.repo == repo, Node.sha == sha)
    if keys:
        stale = stale.where(tuple_(Node.kind, Node.qualname).not_in(keys))
    deleted = (await session.execute(stale.returning(Node.id))).all()

    return IndexResult(inserted, updated, len(records) - inserted - updated, len(deleted))


async def count_nodes(session: AsyncSession, repo: str, sha: str) -> int:
    stmt = select(func.count()).select_from(Node).where(Node.repo == repo, Node.sha == sha)
    return (await session.execute(stmt)).scalar_one()
