"""Async engine and session factory.

One engine per process (it owns the connection pool); one session per unit of work, e.g.

    session_factory = make_session_factory(make_engine(settings))
    async with session_factory() as session:
        session.add(incident)
        await session.commit()
"""

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from rca.config import DatabaseSettings


def make_engine(settings: DatabaseSettings) -> AsyncEngine:
    """Accepts the full Settings too (it extends DatabaseSettings)."""
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,  # test a pooled connection before use, so a Postgres restart isn't an error
    )


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit without another query.
    # With async there is no implicit lazy loading, so an expired attribute would raise instead.
    return async_sessionmaker(engine, expire_on_commit=False)
