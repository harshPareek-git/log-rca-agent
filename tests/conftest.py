"""Shared fixtures. Database tests need Postgres (deploy/docker-compose.yml) migrated to head;
without it they are skipped, so the rest of the suite still runs anywhere."""
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from rca.config import DatabaseSettings


@pytest.fixture
def anyio_backend():
    return "asyncio"  # async tests run on asyncio (via the anyio pytest plugin)


@pytest.fixture
async def db_session():
    """A session inside a transaction that is rolled back after the test, so tests can commit
    freely and still leave the database exactly as they found it."""
    url = DatabaseSettings(_env_file=None).database_url.get_secret_value()  # DATABASE_URL or default
    engine = create_async_engine(url, connect_args={"timeout": 2})
    try:
        connection = await engine.connect()
    except (OSError, ConnectionError) as e:
        await engine.dispose()
        pytest.skip(f"Postgres not reachable ({e.__class__.__name__}); run: "
                    "docker compose -f deploy/docker-compose.yml up -d")

    transaction = await connection.begin()
    if (await connection.execute(text("SELECT to_regclass('incidents')"))).scalar() is None:
        await transaction.rollback()
        await connection.close()
        await engine.dispose()
        pytest.skip("incidents table missing; run: uv run alembic upgrade head")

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
