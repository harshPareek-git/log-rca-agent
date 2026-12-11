"""Index one release of a repo: parse the checkout, then load the records into Neo4j."""

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import structlog
from neo4j import AsyncDriver

from rca.code.links import apply_overlay, detect_links, load_overlay
from rca.code.logs import detect_log_statements
from rca.code.parsers.crg import CrgParser
from rca.code.parsers.records import NodeRecord, SymbolKind
from rca.config import Settings
from rca.graph import embeddings, store
from rca.repos import git, history

logger = structlog.get_logger(__name__)
# Above this many changed files a full parse is about as fast and simpler to trust.
MAX_INCREMENTAL_FILES = 500
MAX_COMMITS = 200  # per release; more than this since the previous release is reported as truncated
FIRST_RELEASE_COMMITS = 50  # a repo's first indexed release: only its most recent history
MODIFIABLE = (SymbolKind.FUNCTION, SymbolKind.TEST, SymbolKind.CLASS)
PARSED_MARKER = "parsed_sha"  # in the parser's data_dir: the commit its graph.db reflects


@dataclass(frozen=True)
class RepoRef:
    id: str
    name: str
    subdir: str | None = None


class Indexer(Protocol):
    async def has_release(self, repo_id: str, sha: str) -> bool: ...

    async def index(self, repo: RepoRef, checkout: Path, sha: str, refs: list[str], *, full: bool = False) -> None:
        """Parse `checkout` (which must be at `sha`) and store it as that release. full: re-parse
        everything instead of only what changed since the last parse."""
        ...


class GraphIndexer:
    def __init__(self, driver: AsyncDriver, settings: Settings) -> None:
        self.driver = driver
        self.settings = settings
        self._schema_ready = False
        self.embedder = embeddings.make_embedder(settings)
        self.reports: list[dict[str, Any]] = []  # one per index() call, as logged (last 100)

    async def _ensure_schema(self) -> None:
        if not self._schema_ready:
            await store.ensure_schema(self.driver)
            if self.embedder is not None:
                await embeddings.ensure_index(self.driver)
            self._schema_ready = True

    async def has_release(self, repo_id: str, sha: str) -> bool:
        await self._ensure_schema()
        return await store.has_release(self.driver, repo_id, sha)

    async def index(self, repo: RepoRef, checkout: Path, sha: str, refs: list[str], *, full: bool = False) -> None:
        """Incremental when the parser's last parsed commit is a release already in the graph:
        only files changed since then are re-parsed and rewritten. Otherwise a full parse."""
        await self._ensure_schema()
        data_dir = self.settings.graph_cache_dir / repo.name
        marker = data_dir / PARSED_MARKER
        parser = CrgParser(data_dir, bin=self.settings.parser_bin)

        base = marker.read_text().strip() if marker.exists() else None
        changed: list[str] | None = None
        if base and not full and base != sha and await self.has_release(repo.id, base):
            try:
                changed = await asyncio.to_thread(git.changed_files, checkout, base, sha, repo.subdir)
            except git.GitError:
                changed = None  # e.g. the base commit is gone after a force-push
            if changed is not None and len(changed) > MAX_INCREMENTAL_FILES:
                changed = None
        if changed is None:
            base = None

        started = time.perf_counter()
        marker.unlink(missing_ok=True)  # if parsing fails half-way, the next run does a full build
        result = await asyncio.to_thread(parser.parse, checkout, repo.subdir, base_sha=base)
        marker.write_text(sha)
        parse_seconds = round(time.perf_counter() - started, 2)
        overlay = load_overlay(self.settings.overlay_file)  # read each time: edits apply on the next index
        await asyncio.to_thread(detect_links, checkout, result)
        await asyncio.to_thread(detect_log_statements, checkout, result)
        for warning in apply_overlay(repo.name, result, overlay):
            logger.warning(warning)

        if base is not None and changed is not None:
            stats = await store.load_release_incremental(
                self.driver, repo_id=repo.id, repo_name=repo.name, sha=sha, refs=refs, result=result,
                base_sha=base, changed_paths=changed)
        else:
            stats = await store.load_release(self.driver, repo_id=repo.id, repo_name=repo.name, sha=sha, refs=refs,
                                             result=result)
        embedded = reused = 0
        if self.embedder is not None:
            embedded, reused = await embeddings.embed_bodies(self.driver, self.embedder, checkout, result.nodes)
        commits, truncated = await self._history(repo, checkout, sha, result.nodes)
        report: dict[str, Any] = dict(commits=commits, commits_truncated=truncated, embedded=embedded,
                    embeddings_reused=reused,
                    sha=sha, refs=refs, mode="incremental" if base else "full", base_sha=base,
                    changed_files=None if changed is None else len(changed), parsed_files=result.parsed_files,
                    nodes=stats.nodes, edges=stats.edges, parse_seconds=parse_seconds,
                    load_seconds=stats.seconds, links=len(result.links), log_statements=len(result.log_statements),
                    dropped=result.dropped)
        self.reports = [*self.reports[-99:], report]
        logger.info("release indexed", **report)

    async def _history(self, repo: RepoRef, checkout: Path, sha: str, nodes: list[NodeRecord]) -> tuple[int, bool]:
        """Commits since the previous release, and which symbols each one modified."""
        known = await store.release_shas(self.driver, repo.id) - {sha}
        previous = await asyncio.to_thread(history.previous_release, checkout, sha, known)
        limit = MAX_COMMITS if previous else FIRST_RELEASE_COMMITS
        commits, truncated = await asyncio.to_thread(history.commits_since, checkout, previous, sha, repo.subdir,
                                                     limit)
        rows = [{"sha": c.sha, "parents": c.parents, "author": c.author, "time": c.time, "message": c.message,
                 "modified": modified_symbols(c.lines, nodes)} for c in commits]
        await store.write_history(self.driver, repo_id=repo.id, sha=sha, previous_sha=previous, commits=rows)
        return len(commits), truncated


def modified_symbols(lines: dict[str, list[int]], nodes: list[NodeRecord]) -> list[dict[str, Any]]:
    """Each touched line -> the innermost function/class/test containing it in this release; lines
    outside any (imports, module code) -> the file."""
    by_path: dict[str, list[NodeRecord]] = {}
    files: dict[str, NodeRecord] = {}
    for n in nodes:
        if n.kind in MODIFIABLE:
            by_path.setdefault(n.path, []).append(n)
        elif n.kind is SymbolKind.FILE:
            files[n.path] = n
    hit: dict[str, list[int]] = {}
    for path, touched in lines.items():
        for line in touched:
            inside = [n for n in by_path.get(path, []) if n.start_line <= line <= n.end_line]
            owner = min(inside, key=lambda n: n.end_line - n.start_line) if inside else files.get(path)
            if owner is not None:
                hit.setdefault(owner.qualname, []).append(line)
    return [{"symbol": q, "lines": sorted(set(ls))} for q, ls in sorted(hit.items())]
