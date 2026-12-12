"""Alembic environment: runs migrations against DATABASE_URL using the async engine.

The URL comes from rca.config.DatabaseSettings (env var or .env), not from alembic.ini, so
there is one source of truth and no password in a committed file.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

import rca.db.models  # noqa: F401  (registers every model on Base.metadata)
from rca.config import DatabaseSettings
from rca.db.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# What autogenerate compares the live database against.
target_metadata = Base.metadata


def database_url() -> str:
    # Code calling Alembic (e.g. the test setup) can pass a URL; the CLI uses DATABASE_URL.
    return config.attributes.get("database_url") or DatabaseSettings().database_url.get_secret_value()


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it."""
    context.configure(
        url=database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


# Several processes may migrate at once (in Kubernetes, the API's and the worker's init containers):
# a session-level advisory lock makes them take turns, so the later ones find nothing left to do.
MIGRATION_LOCK = 72_620_055


def do_run_migrations(connection: Connection) -> None:
    connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MIGRATION_LOCK})
    connection.commit()
    try:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    finally:
        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK})
        connection.commit()


async def run_async_migrations() -> None:
    # NullPool: a one-off command needs one connection, not a pool.
    engine = create_async_engine(database_url(), poolclass=pool.NullPool)
    async with engine.connect() as connection:
        # Alembic's migration API is synchronous; run_sync runs it on the async connection.
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
