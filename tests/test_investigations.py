"""Background investigations: the endpoint's rules (fake queue), the job function, and a real
arq worker processing a job from Redis. All against the rolled-back test database."""
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from arq import create_pool
from arq.connections import RedisSettings
from arq.worker import Worker, func
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca import jobs
from rca.api.deps import get_db_session, get_job_queue
from rca.api.factory import create_app
from rca.config import Settings
from rca.core.models import IncidentCreate, IncidentStatus, InvestigationStatus
from rca.db.incidents import create_incident, set_investigation_status
from rca.db.models import Incident

pytestmark = pytest.mark.anyio
SETTINGS = Settings(_env_file=None, openrouter_api_key="test-key")


async def reload(db_session, incident_id):
    """Read the row fresh from the database. (expire_all() + attribute access would try a hidden
    lazy query, which async SQLAlchemy forbids: MissingGreenlet.)"""
    return await db_session.get(Incident, incident_id, populate_existing=True)


class FakeQueue:
    """Stands in for arq's Redis pool: records enqueue calls, or fails like an unreachable Redis."""

    def __init__(self):
        self.calls = []
        self.fail = False

    async def enqueue_job(self, function, *args, **kwargs):
        if self.fail:
            raise RedisConnectionError("redis down")
        self.calls.append((function, args, kwargs))


@pytest.fixture
def test_session_factory(db_session):
    """Sessions on the test's connection, like the worker's, so jobs see and roll back with it."""
    return async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                              expire_on_commit=False)


@pytest.fixture
async def incident(db_session):
    created = await create_incident(db_session, IncidentCreate(
        title="DB timeouts", service="payment", started_at=datetime(2026, 12, 7, 14, 32, tzinfo=UTC)))
    await db_session.commit()
    return created


@pytest.fixture
async def api(db_session):
    app = create_app(SETTINGS)
    queue = FakeQueue()

    async def test_session():
        yield db_session

    app.dependency_overrides[get_db_session] = test_session
    app.dependency_overrides[get_job_queue] = lambda: queue
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        client.queue = queue
        yield client


# --- The endpoint ------------------------------------------------------------------------------

async def test_first_request_enqueues_once_then_repeats_are_no_ops(api, incident):
    first = await api.post(f"/incidents/{incident.id}/investigate", headers={"X-Request-ID": "req-1"})
    second = await api.post(f"/incidents/{incident.id}/investigate")

    assert first.status_code == 202
    assert first.json() == {"incident_id": str(incident.id), "job_id": f"investigate:{incident.id}",
                            "investigation_status": "queued", "enqueued": True}
    assert second.status_code == 200 and second.json()["enqueued"] is False
    assert api.queue.calls == [(jobs.INVESTIGATE, (str(incident.id),),
                                {"request_id": "req-1", "_job_id": f"investigate:{incident.id}"})]


@pytest.mark.parametrize("current, expect_code, expect_enqueued", [
    (InvestigationStatus.RUNNING, 200, False),
    (InvestigationStatus.DONE, 200, False),  # finished: asking again changes nothing
    (InvestigationStatus.FAILED, 202, True),  # failed: a new request is a retry
])
async def test_rules_by_current_status(api, db_session, incident, current, expect_code, expect_enqueued):
    await set_investigation_status(db_session, incident.id, current)
    await db_session.commit()

    response = await api.post(f"/incidents/{incident.id}/investigate")

    assert response.status_code == expect_code
    assert response.json()["enqueued"] is expect_enqueued
    assert len(api.queue.calls) == (1 if expect_enqueued else 0)


@pytest.mark.parametrize("current, expect_code, expect_enqueued", [
    (InvestigationStatus.DONE, 202, True),  # finished (e.g. out of budget): run it again
    (InvestigationStatus.RUNNING, 200, False),  # never two at once
    (InvestigationStatus.QUEUED, 200, False),
])
async def test_rerun_starts_a_finished_investigation_again(api, db_session, incident, current, expect_code,
                                                           expect_enqueued):
    await set_investigation_status(db_session, incident.id, current)
    await db_session.commit()

    response = await api.post(f"/incidents/{incident.id}/investigate?rerun=true")

    assert response.status_code == expect_code and response.json()["enqueued"] is expect_enqueued
    assert len(api.queue.calls) == (1 if expect_enqueued else 0)


async def test_unknown_incident_is_404(api):
    assert (await api.post(f"/incidents/{uuid.uuid4()}/investigate")).status_code == 404


async def test_queue_down_is_503_and_status_is_put_back(api, db_session, incident):
    api.queue.fail = True

    response = await api.post(f"/incidents/{incident.id}/investigate")

    assert response.status_code == 503
    assert (await reload(db_session, incident.id)).investigation_status is None


# --- The job function --------------------------------------------------------------------------

async def test_job_marks_running_then_done(db_session, test_session_factory, incident):
    await set_investigation_status(db_session, incident.id, InvestigationStatus.QUEUED)
    await db_session.commit()
    ctx = {"session_factory": test_session_factory, "work_seconds": 0, "job_id": "j1", "job_try": 1}

    assert await jobs.investigate_incident(ctx, str(incident.id)) == "done"

    found = await reload(db_session, incident.id)
    assert found.investigation_status is InvestigationStatus.DONE
    assert found.status is IncidentStatus.INVESTIGATING


async def test_job_skips_finished_and_missing(db_session, test_session_factory, incident):
    await set_investigation_status(db_session, incident.id, InvestigationStatus.DONE)
    await db_session.commit()
    ctx = {"session_factory": test_session_factory, "work_seconds": 0}

    assert await jobs.investigate_incident(ctx, str(incident.id)) == "already done"
    assert await jobs.investigate_incident(ctx, str(uuid.uuid4())) == "missing"


async def test_job_failure_marks_failed(db_session, test_session_factory, incident, monkeypatch):
    async def broken_work(_seconds):
        raise RuntimeError("analysis crashed")

    monkeypatch.setattr(jobs.asyncio, "sleep", broken_work)
    ctx = {"session_factory": test_session_factory}

    with pytest.raises(RuntimeError, match="analysis crashed"):
        await jobs.investigate_incident(ctx, str(incident.id))

    assert (await reload(db_session, incident.id)).investigation_status is InvestigationStatus.FAILED


# --- A real worker -----------------------------------------------------------------------------

@pytest.fixture
async def redis_pool(require_service):
    queue_name = f"rca:test:{uuid.uuid4().hex}"  # private queue: a running dev worker won't take these jobs
    try:
        pool = await create_pool(RedisSettings(conn_retries=0), default_queue_name=queue_name)
    except (OSError, RedisConnectionError) as e:
        require_service(f"Redis not reachable ({e.__class__.__name__}); run: "
                        "docker compose -f deploy/docker-compose.yml up -d")
    try:
        yield pool, queue_name
    finally:
        await pool.delete(queue_name)
        await pool.aclose()


async def test_real_worker_picks_up_job_once(db_session, test_session_factory, incident, redis_pool):
    pool, queue_name = redis_pool
    await set_investigation_status(db_session, incident.id, InvestigationStatus.QUEUED)
    await db_session.commit()
    job_id = jobs.investigation_job_id(incident.id)

    first = await pool.enqueue_job(jobs.INVESTIGATE, str(incident.id), _job_id=job_id)
    duplicate = await pool.enqueue_job(jobs.INVESTIGATE, str(incident.id), _job_id=job_id)
    assert first is not None and duplicate is None  # arq refuses a second job with the same id

    # burst=True: process what's queued, then stop. Same job settings as rca.worker.WorkerSettings.
    worker = Worker(
        functions=[func(jobs.investigate_incident, name=jobs.INVESTIGATE, max_tries=1, keep_result=0)],
        redis_pool=pool, queue_name=queue_name, burst=True, handle_signals=False, poll_delay=0.05,
        ctx={"session_factory": test_session_factory, "work_seconds": 0},
    )
    await worker.async_run()

    assert (worker.jobs_complete, worker.jobs_failed) == (1, 0)
    assert (await reload(db_session, incident.id)).investigation_status is InvestigationStatus.DONE
