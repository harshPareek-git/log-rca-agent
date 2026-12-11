"""Index one release of a repo: parse the checkout, then load the records into Neo4j."""

import asyncio
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import structlog
from neo4j import AsyncDriver

from rca.code.parsers.crg import CrgParser
from rca.config import Settings
from rca.graph import store

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class RepoRef:
    id: str
    name: str
    subdir: str | None = None


class Indexer(Protocol):
    async def has_release(self, repo_id: str, sha: str) -> bool: ...

    async def index(self, repo: RepoRef, checkout: Path, sha: str, refs: list[str]) -> None:
        """Parse `checkout` (which must be at `sha`) and store it as that release."""
        ...


class GraphIndexer:
    def __init__(self, driver: AsyncDriver, settings: Settings) -> None:
        self.driver = driver
        self.settings = settings
        self._schema_ready = False

    async def _ensure_schema(self) -> None:
        if not self._schema_ready:
            await store.ensure_schema(self.driver)
            self._schema_ready = True

    async def has_release(self, repo_id: str, sha: str) -> bool:
        await self._ensure_schema()
        return await store.has_release(self.driver, repo_id, sha)

    async def index(self, repo: RepoRef, checkout: Path, sha: str, refs: list[str]) -> None:
        await self._ensure_schema()
        parser = CrgParser(self.settings.graph_cache_dir / repo.name, bin=self.settings.parser_bin)
        started = time.perf_counter()
        result = await asyncio.to_thread(parser.parse, checkout, repo.subdir)
        parse_seconds = round(time.perf_counter() - started, 2)
        stats = await store.load_release(self.driver, repo_id=repo.id, repo_name=repo.name, sha=sha, refs=refs,
                                         result=result)
        logger.info("release indexed", sha=sha, refs=refs, nodes=stats.nodes, edges=stats.edges,
                    parse_seconds=parse_seconds, load_seconds=stats.seconds, dropped=result.dropped)
