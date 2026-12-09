"""Index a repository's Python code into the graph tables.

    uv run python -m rca.code.index_cli samples/shop --repo shop

The commit sha comes from git (HEAD of the repo containing the path) unless --sha is given.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path

from rca.code.indexer import index_repo
from rca.config import DatabaseSettings
from rca.db.graph import IndexResult, store_nodes
from rca.db.session import make_engine, make_session_factory


def _git(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return result.stdout.strip()


def git_head_sha(root: Path) -> str | None:
    return _git(root, "rev-parse", "HEAD")


def has_uncommitted_changes(root: Path) -> bool:
    return bool(_git(root, "status", "--porcelain", "--", "."))


async def run(root: Path, repo: str, sha: str) -> IndexResult:
    records = index_repo(root)
    engine = make_engine(DatabaseSettings())
    try:
        async with make_session_factory(engine)() as session:
            result = await store_nodes(session, repo, sha, records)
            await session.commit()
    finally:
        await engine.dispose()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rca.code.index_cli", description=__doc__.splitlines()[0])
    parser.add_argument("path", type=Path, help="repository (or sub-directory) to index")
    parser.add_argument("--repo", help="repository name to store (default: the directory name)")
    parser.add_argument("--sha", help="commit the code belongs to (default: git HEAD)")
    args = parser.parse_args(argv)

    root: Path = args.path.resolve()
    if not root.is_dir():
        print(f"error: {args.path} is not a directory", file=sys.stderr)
        return 2
    repo = args.repo or root.name
    sha = args.sha or git_head_sha(root)
    if sha is None:
        print(f"error: {args.path} is not in a git repository; pass --sha", file=sys.stderr)
        return 2
    if args.sha is None and has_uncommitted_changes(root):
        print(f"warning: uncommitted changes under {args.path}; indexing the files as they are on disk")

    result = asyncio.run(run(root, repo, sha))
    print(
        f"indexed {repo}@{sha[:12]}: {result.total} nodes "
        f"({result.inserted} new, {result.updated} updated, {result.unchanged} unchanged, "
        f"{result.deleted} deleted)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
