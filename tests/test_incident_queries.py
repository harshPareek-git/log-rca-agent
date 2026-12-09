"""rca.db.incidents against the test database, plus IncidentCreate validation."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from rca.core.models import IncidentCreate, IncidentOut, IncidentStatus, IncidentSummary
from rca.db.incidents import create_incident, get_incident, list_incidents

T0 = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)


def new(title, service="payment", minutes=0, **extra):
    return IncidentCreate(title=title, service=service, started_at=T0 + timedelta(minutes=minutes), **extra)


@pytest.mark.anyio
async def test_create_then_get(db_session):
    created = await create_incident(db_session, new("DB timeouts", context_pack={"first_error_line": 131}))
    await db_session.commit()

    found = await get_incident(db_session, created.id)

    out = IncidentOut.model_validate(found)  # ORM object -> API model via from_attributes
    assert out.title == "DB timeouts"
    assert out.status is IncidentStatus.OPEN
    assert out.context_pack == {"first_error_line": 131}
    assert out.created_at is not None


@pytest.mark.anyio
async def test_get_unknown_id_is_none(db_session):
    assert await get_incident(db_session, uuid.uuid4()) is None


@pytest.mark.anyio
async def test_list_newest_first_with_pages_and_total(db_session):
    for minute in range(5):
        await create_incident(db_session, new(f"incident {minute}", minutes=minute))

    page1, total = await list_incidents(db_session, limit=2, offset=0)
    page3, _ = await list_incidents(db_session, limit=2, offset=4)

    assert total == 5
    assert [i.title for i in page1] == ["incident 4", "incident 3"]
    assert [i.title for i in page3] == ["incident 0"]


@pytest.mark.anyio
async def test_list_filters_by_service_and_status(db_session):
    await create_incident(db_session, new("pay open"))
    await create_incident(db_session, new("pay resolved", status=IncidentStatus.RESOLVED))
    await create_incident(db_session, new("api open", service="api"))

    items, total = await list_incidents(db_session, limit=10, offset=0, service="payment",
                                        status=IncidentStatus.OPEN)

    assert total == 1
    assert [IncidentSummary.model_validate(i).title for i in items] == ["pay open"]


def test_incident_create_needs_timezone_and_known_fields():
    with pytest.raises(ValidationError, match="timezone"):
        IncidentCreate(title="x", service="payment", started_at="2026-12-07T14:00:00")
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        IncidentCreate(title="x", service="payment", started_at=T0, titel="typo")
    with pytest.raises(ValidationError):
        IncidentCreate(title="x", service="payment", started_at=T0, status="bogus")
