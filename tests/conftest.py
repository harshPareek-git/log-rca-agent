"""Shared fixtures.

Database tests run against a separate test database (by default `<dev db>_test`, e.g. rca_test),
recreated at the start of every test run and built by running the real Alembic migrations.
Your dev database is never touched. Without a reachable Postgres, database tests are skipped,
so the rest of the suite still runs anywhere.
"""
import asyncio
import os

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
