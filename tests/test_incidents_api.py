"""Incident endpoints against the test database (rca_test), each test rolled back."""
import uuid

import httpx
import pytest

from rca.api.deps import get_db_session
from rca.api.factory import create_app
from rca.config import Settings

pytestmark = pytest.mark.anyio

NEW = {"title": "Checkout failing: DB timeouts", "service": "payment",
       "started_at": "2026-12-07T14:32:06Z", "context_pack": {"first_error_line": 131}}


@pytest.fixture
async def api(db_session):
    """An HTTP client for the app, whose routes use the test's rolled-back db_session.

    httpx.AsyncClient + ASGITransport calls the app in this test's own event loop. (TestClient
    runs the app in another thread and loop, and an asyncpg connection can't cross loops.)
    """
    app = create_app(Settings(_env_file=None, openrouter_api_key="test-key"))

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session  # FastAPI's way to swap a dependency
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_create_returns_201_with_location(api):
    response = await api.post("/incidents", json=NEW)

    assert response.status_code == 201
    body = response.json()
    assert response.headers["Location"] == f"/incidents/{body['id']}"
    assert body["status"] == "open"
    assert body["started_at"] == "2026-12-07T14:32:06Z"
    assert body["context_pack"] == {"first_error_line": 131}
    assert {"id", "created_at", "updated_at"} <= body.keys()


async def test_get_by_id_and_404(api):
    created = (await api.post("/incidents", json=NEW)).json()

    found = await api.get(f"/incidents/{created['id']}")
    missing = await api.get(f"/incidents/{uuid.uuid4()}")
    malformed = await api.get("/incidents/not-a-uuid")

    assert found.status_code == 200 and found.json() == created
    assert missing.status_code == 404
    assert malformed.status_code == 422


async def test_list_paginates_newest_first(api):
    for minute in range(5):
        await api.post("/incidents", json={**NEW, "title": f"i{minute}",
                                           "started_at": f"2026-12-07T14:0{minute}:00Z"})

    page1 = (await api.get("/incidents", params={"limit": 2})).json()
    page3 = (await api.get("/incidents", params={"limit": 2, "offset": 4})).json()

    assert page1["total"] == 5 and page1["limit"] == 2 and page1["offset"] == 0
    assert [i["title"] for i in page1["items"]] == ["i4", "i3"]
    assert [i["title"] for i in page3["items"]] == ["i0"]
    assert "context_pack" not in page1["items"][0]  # summaries only


async def test_list_filters(api):
    await api.post("/incidents", json=NEW)
    await api.post("/incidents", json={**NEW, "service": "api"})
    await api.post("/incidents", json={**NEW, "status": "resolved"})

    page = (await api.get("/incidents", params={"service": "payment", "status": "open"})).json()

    assert page["total"] == 1


@pytest.mark.parametrize("bad", [
    {**NEW, "started_at": "2026-12-07T14:32:06"},  # no timezone
    {**NEW, "status": "bogus"},
    {**NEW, "title": ""},
    {**NEW, "titel": "typo"},  # unknown field
    {k: v for k, v in NEW.items() if k != "service"},  # missing required field
])
async def test_create_rejects_bad_input(api, bad):
    assert (await api.post("/incidents", json=bad)).status_code == 422


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}, {"status": "bogus"}])
async def test_list_rejects_bad_params(api, params):
    assert (await api.get("/incidents", params=params)).status_code == 422
