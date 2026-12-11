"""Semantic code search: embed each unique symbol body once, into a Neo4j vector index.

    (:Body {uid: "<model>|<content_hash>", model, hash, embedding})

A Body is keyed by the symbol's content_hash, so the same code in many releases (or many repos)
is embedded once, and re-indexing a release embeds only bodies that changed. Search embeds the
question, asks the vector index for the nearest bodies, and maps them back to the symbols of the
pinned release whose HAS.content_hash matches.
"""

import asyncio
import hashlib
import math
import re
import threading
from pathlib import Path
from typing import Any, LiteralString, Protocol

import structlog
from neo4j import AsyncDriver

from rca.code.parsers.records import NodeRecord, SymbolKind
from rca.config import PROJECT_ROOT, Settings
from rca.graph.driver import DATABASE

logger = structlog.get_logger(__name__)
DIMS = 384
INDEX = "body_embedding"
EMBED_KINDS = (SymbolKind.FUNCTION, SymbolKind.CLASS, SymbolKind.TEST)
MAX_CHARS = 4000  # beyond this the model truncates anyway
BATCH = 64
MODEL_CACHE = PROJECT_ROOT / ".cache" / "models"


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashEmbedder:
    """No model, no download: identifier tokens hashed into a vector. Lexical, not semantic, but
    deterministic; used in tests and as a fallback."""

    def __init__(self, name: str = "hash-384") -> None:
        self.name = name

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    @staticmethod
    def _one(text: str) -> list[float]:
        vector = [0.0] * DIMS
        words = re.findall(r"[A-Za-z][a-z]+|[A-Z]+(?![a-z])|\d+", text)
        for word in words:
            digest = hashlib.blake2b(word.lower().encode(), digest_size=4).digest()
            bucket = int.from_bytes(digest[:3], "big") % DIMS
            vector[bucket] += 1.0 if digest[3] & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]


class FastEmbedder:
    """A local ONNX sentence-embedding model (fastembed). Downloaded once into .cache/models;
    code never leaves the machine."""

    def __init__(self, model: str, cache_dir: Path = MODEL_CACHE) -> None:
        self.name = model
        self.cache_dir = cache_dir
        self._model: Any = None
        self._lock = threading.Lock()  # embed() runs in worker threads; load and run one at a time

    def embed(self, texts: list[str]) -> list[list[float]]:
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding  # slow import; only when used

                self._model = TextEmbedding(model_name=self.name, cache_dir=str(self.cache_dir))
            return [[float(x) for x in v] for v in self._model.embed(texts, batch_size=BATCH)]


def make_embedder(settings: Settings) -> Embedder | None:
    if settings.embeddings == "off":
        return None
    if settings.embeddings == "hash":
        return HashEmbedder()
    return FastEmbedder(settings.embedding_model)


async def ensure_index(driver: AsyncDriver) -> None:
    await driver.execute_query(
        "CREATE CONSTRAINT body_uid IF NOT EXISTS FOR (b:Body) REQUIRE b.uid IS UNIQUE", database_=DATABASE)
    await driver.execute_query(
        f"""CREATE VECTOR INDEX {INDEX} IF NOT EXISTS FOR (b:Body) ON b.embedding
            OPTIONS {{indexConfig: {{`vector.dimensions`: {DIMS}, `vector.similarity_function`: 'cosine'}}}}""",
        database_=DATABASE)


def body_text(node: NodeRecord, lines: list[str]) -> str:
    code = "\n".join(lines[node.start_line - 1:node.end_line])
    return f"{node.qualname.rsplit('::', 1)[-1]}\n{code}"[:MAX_CHARS]


async def embed_bodies(driver: AsyncDriver, embedder: Embedder, checkout: Path,
                       nodes: list[NodeRecord]) -> tuple[int, int]:
    """Embed the bodies not embedded yet. Returns (embedded now, already there)."""
    wanted: dict[str, NodeRecord] = {}
    for node in nodes:
        if node.kind in EMBED_KINDS:
            wanted.setdefault(node.content_hash, node)
    if not wanted:
        return 0, 0
    records, _, _ = await driver.execute_query(
        "UNWIND $uids AS uid MATCH (b:Body {uid: uid}) RETURN b.hash AS hash",
        uids=[f"{embedder.name}|{h}" for h in wanted], database_=DATABASE)
    have = {r["hash"] for r in records}
    missing = [(h, n) for h, n in wanted.items() if h not in have]
    files: dict[str, list[str]] = {}
    texts = []
    for _, node in missing:
        if node.path not in files:
            try:
                files[node.path] = (checkout / node.path).read_text(errors="replace").splitlines()
            except OSError:
                files[node.path] = []
        texts.append(body_text(node, files[node.path]))
    for i in range(0, len(missing), BATCH):
        vectors = await asyncio.to_thread(embedder.embed, texts[i:i + BATCH])
        rows = [{"uid": f"{embedder.name}|{h}", "hash": h, "embedding": v}
                for (h, _), v in zip(missing[i:i + BATCH], vectors, strict=True)]
        await driver.execute_query(
            """
            UNWIND $rows AS row
            MERGE (b:Body {uid: row.uid})
            SET b.model = $model, b.hash = row.hash, b.embedding = row.embedding
            """, rows=rows, model=embedder.name, database_=DATABASE)
    return len(missing), len(have)


SEARCH: LiteralString = """
CALL db.index.vector.queryNodes($index, $k, $vector) YIELD node, score
WHERE node.model = $model
WITH node.hash AS hash, score
MATCH (:Release {uid: $release_uid})-[h:HAS]->(s:Symbol) WHERE h.content_hash = hash
RETURN s.qualname AS qualname, s.kind AS kind, s.repo_id AS repo_id, h.path AS path,
       h.start_line AS start_line, h.end_line AS end_line, score
ORDER BY score DESC, qualname LIMIT $limit
"""


async def search(driver: AsyncDriver, embedder: Embedder, release_uid: str, query: str,
                 limit: int) -> list[dict[str, Any]]:
    [vector] = await asyncio.to_thread(embedder.embed, [query])
    # Ask for more neighbours than needed: some belong to other releases or repos.
    records, _, _ = await driver.execute_query(
        SEARCH, index=INDEX, k=min(limit * 20, 1000), vector=vector, model=embedder.name,
        release_uid=release_uid, limit=limit, database_=DATABASE)
    return [dict(r) for r in records]
