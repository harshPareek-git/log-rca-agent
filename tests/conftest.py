"""Shared fixtures.

Database tests run against a separate test database (by default `<dev db>_test`, e.g. rca_test),
recreated at the start of every test run and built by running the real Alembic migrations.
Your dev database is never touched. Without a reachable Postgres, database tests are skipped,
so the rest of the suite still runs anywhere.
"""
import asyncio
import os

# Tests never download an embedding model: the deterministic hash embedder stands in for it.
os.environ.setdefault("EMBEDDINGS", "hash")

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from rca.config import PROJECT_ROOT, DatabaseSettings


def skip_or_fail(reason: str) -> None:
    """Skip locally when Postgres/Redis aren't running; fail in CI (GitHub sets CI=true), where
    they always should be, so a broken setup can't pass as a green run of skipped tests."""
    if os.environ.get("CI"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


@pytest.fixture
def require_service():
    return skip_or_fail


def _test_database_url() -> str:
    """TEST_DATABASE_URL if set, else the dev DATABASE_URL with `_test` added to the db name."""
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        url = make_url(explicit)
    else:
        dev = make_url(DatabaseSettings(_env_file=None).database_url.get_secret_value())
        url = dev.set(database=f"{dev.database}_test")
    # Guard: this database is dropped on every run, so never let it be a real one.
    if not url.database.endswith("_test"):
        raise RuntimeError(f"test database name must end with _test, got {url.database!r}")
    return url.render_as_string(hide_password=False)


async def _recreate_database(test_url: str) -> None:
    url = make_url(test_url)
    # Connect to the server's default `postgres` database to drop/create the test one.
    admin = create_async_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT",
                                connect_args={"timeout": 2})
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
            await conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    finally:
        await admin.dispose()


@pytest.fixture(scope="session")
def test_database_url():
    """Once per test run: fresh test database, migrated to head. Sync on purpose: Alembic's
    env.py calls asyncio.run(), which can't run inside an already-running event loop."""
    url = _test_database_url()
    try:
        asyncio.run(_recreate_database(url))
    except (OSError, ConnectionError) as e:
        skip_or_fail(f"Postgres not reachable ({e.__class__.__name__}); run: "
                     "docker compose -f deploy/docker-compose.yml up -d")

    alembic_cfg = Config(toml_file=str(PROJECT_ROOT / "pyproject.toml"))
    alembic_cfg.attributes["database_url"] = url
    command.upgrade(alembic_cfg, "head")
    return url


@pytest.fixture
def anyio_backend():
    return "asyncio"  # async tests run on asyncio (via the anyio pytest plugin)


@pytest.fixture
async def db_session(test_database_url):
    """A session inside a transaction that is rolled back after the test, so each test starts
    from an empty schema even though tests may commit."""
    engine = create_async_engine(test_database_url)
    connection = await engine.connect()
    transaction = await connection.begin()
    # create_savepoint: the session's commit() only releases a savepoint inside our transaction.
    session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint",
                           expire_on_commit=False)
    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await connection.close()
        await engine.dispose()


@pytest.fixture
async def neo4j_driver():
    """A driver for the Neo4j from deploy/docker-compose.yml (or NEO4J_URL/NEO4J_PASSWORD).
    Community edition has one database, so tests isolate by using fresh repo ids and cleaning up."""
    from neo4j.exceptions import DriverError, Neo4jError

    from rca.config import Settings
    from rca.graph.driver import make_driver
    from rca.graph.store import ensure_schema

    settings = Settings(openrouter_api_key="test-key", _env_file=None)
    driver = make_driver(settings)
    try:
        await driver.verify_connectivity()
        await ensure_schema(driver)
    except (DriverError, Neo4jError, OSError) as e:
        await driver.close()
        skip_or_fail(f"Neo4j not reachable ({e.__class__.__name__}); run: "
                     "docker compose -f deploy/docker-compose.yml up -d")
    yield driver
    await driver.close()


SHOP_DIR = PROJECT_ROOT / "samples" / "shop"
SHOP_APP_V2 = (SHOP_DIR / "app.py").read_text()
SHOP_APP_V1 = SHOP_APP_V2.replace('settings["timeout_seconds"]', 'settings["timeout_s"]')


@pytest.fixture
async def indexed_shop(db_session, neo4j_driver, tmp_path, require_service):
    """A shop repo synced and indexed for real (git + code-review-graph + Neo4j + Postgres):
    tags shop-v1 and shop-v2, then main, which adds traffic.py (it POSTs /checkout) and a second
    place_order in util.py. Plus a registered repo that was never synced."""
    import shutil
    import uuid
    from types import SimpleNamespace

    from gitutil import commit, git, make_repo
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from rca.config import Settings
    from rca.core.models import RepoCreate
    from rca.db.repos import create_repo
    from rca.graph import store
    from rca.graph.embeddings import HashEmbedder
    from rca.graph.indexer import GraphIndexer
    from rca.repos.sync import sync_repo

    if shutil.which("code-review-graph") is None:
        require_service("code-review-graph not installed; run: uv tool install code-review-graph==2.4.0")
    app_path = "samples/shop/app.py"
    origin = make_repo(tmp_path / "origin", {app_path: SHOP_APP_V1})
    git(origin, "tag", "shop-v1")
    commit(origin, {app_path: SHOP_APP_V2}, "shop: use clearer name for payment timeout setting")
    git(origin, "tag", "shop-v2")
    commit(origin, {"samples/shop/traffic.py": (SHOP_DIR / "traffic.py").read_text(),
                    "samples/shop/util.py": "def place_order():\n    pass\n"})

    repo = await create_repo(db_session, RepoCreate(name="shop", url=str(origin), subdir="samples/shop",
                                                    release_pattern="shop-v*"))
    idle = await create_repo(db_session, RepoCreate(name="never-synced", url=str(origin)))
    await db_session.commit()
    settings = Settings(_env_file=None, openrouter_api_key="test-key", repo_cache_dir=tmp_path / "repos",
                        graph_cache_dir=tmp_path / "graphs", embeddings="hash")
    session_factory = async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                                         expire_on_commit=False)
    indexer = GraphIndexer(neo4j_driver, settings)
    # Bodies are shared by every repo using the same model; a model name of its own keeps this
    # test's embedding counts independent of what earlier runs left in Neo4j.
    indexer.embedder = HashEmbedder(f"hash-test-{uuid.uuid4().hex[:8]}")
    ctx = {"session_factory": session_factory, "settings": settings, "indexer": indexer, "job_id": "test"}
    assert await sync_repo(ctx, str(repo.id)) == "synced"
    yield SimpleNamespace(
        repo=repo, idle=idle, origin=origin, settings=settings, ctx=ctx, session_factory=session_factory,
        embedder=indexer.embedder,
        shas={r: git(origin, "rev-parse", r) for r in ("shop-v1", "shop-v2", "main")},
        index_logs=indexer.reports)
    await store.delete_repo(neo4j_driver, str(repo.id))
    await neo4j_driver.execute_query("MATCH (b:Body {model: $m}) DELETE b", m=indexer.embedder.name)
