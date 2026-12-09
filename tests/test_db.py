"""Incident model against real Postgres, plus the app's database lifespan."""
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from rca.api.factory import create_app
from rca.config import Settings
from rca.db.models import Incident, IncidentStatus

STARTED = datetime(2026, 12, 7, 14, 32, 6, tzinfo=UTC)


@pytest.mark.anyio
async def test_incident_round_trip(db_session):
    incident = Incident(title="Checkout failing: DB timeouts", service="payment", started_at=STARTED)
    db_session.add(incident)
    await db_session.commit()

    found = (await db_session.execute(select(Incident).where(Incident.id == incident.id))).scalar_one()
    await db_session.refresh(found)  # load values Postgres filled in (created_at, updated_at)

    assert found.status is IncidentStatus.OPEN
    assert found.context_pack == {}
    assert found.started_at == STARTED
    assert found.created_at is not None


@pytest.mark.anyio
async def test_context_pack_is_queryable_jsonb(db_session):
    db_session.add_all([
        Incident(title="a", service="payment", started_at=STARTED,
                 context_pack={"first_error_line": 131, "lines": [131, 136]}),
        Incident(title="b", service="payment", started_at=STARTED, context_pack={"first_error_line": 7}),
    ])
    await db_session.commit()

    # JSONB containment (@>): find incidents whose context_pack includes this key/value.
    stmt = select(Incident.title).where(Incident.context_pack.contains({"first_error_line": 131}))
    assert (await db_session.execute(stmt)).scalars().all() == ["a"]


@pytest.mark.anyio
async def test_database_rejects_unknown_status(db_session):
    # Raw SQL bypasses the Python enum, so this checks the CHECK constraint in Postgres itself.
    with pytest.raises(IntegrityError, match="ck_incidents_status"):
        async with db_session.begin_nested():
            await db_session.execute(text(
                "INSERT INTO incidents (title, service, started_at, status) "
                "VALUES ('x', 'payment', now(), 'bogus')"
            ))


def test_lifespan_creates_and_disposes_engine():
    # Needs no database: the engine connects lazily, on first use.
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))
    assert not hasattr(app.state, "db_engine")  # nothing allocated just by building the app

    with TestClient(app):  # `with` runs the lifespan: startup on enter, shutdown on exit
        assert isinstance(app.state.db_engine, AsyncEngine)
        assert isinstance(app.state.session_factory, async_sessionmaker)
