"""Kubernetes probes: /healthz says the process is up; /readyz checks Postgres, Redis and Neo4j."""

import asyncio

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca.api.factory import create_app
from rca.auth import ApiUser, Role, token_hash
from rca.config import Settings

pytestmark = pytest.mark.anyio


class Up:
    async def ping(self):
        return True

    async def verify_connectivity(self):
        return None


class Down:
    async def ping(self):
        raise ConnectionError("redis is down")

    async def verify_connectivity(self):
        raise OSError("neo4j is down")


@pytest.fixture
def app(db_session):
    users = [ApiUser(name="vic", role=Role.VIEWER, token_sha256=token_hash("t"))]
    app = create_app(Settings(_env_file=None, openrouter_api_key="k", auth_required=True, api_users=users))
    app.state.session_factory = async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint")
    return app


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_probes_need_no_sign_in_and_say_what_is_missing(app):
    app.state.job_queue, app.state.job_queue_lock, app.state.neo4j = Up(), asyncio.Lock(), Up()
    async with client(app) as api:
        assert (await api.get("/healthz")).json() == {"status": "ok"}
        r = await api.get("/readyz")
        assert r.status_code == 200 and r.json()["checks"] == {"postgres": "ok", "redis": "ok", "neo4j": "ok"}

        app.state.job_queue = app.state.neo4j = Down()
        r = await api.get("/readyz")
        assert r.status_code == 503 and r.json()["status"] == "not ready"
        checks = r.json()["checks"]
        assert checks["postgres"] == "ok" and checks["redis"].startswith("failed")
        assert checks["neo4j"] == "failed: OSError"
        assert (await api.get("/healthz")).status_code == 200  # liveness doesn't follow the dependencies


def test_the_worker_probe_reads_the_key_the_worker_writes(monkeypatch):
    from arq.worker import Worker

    from rca import worker_alive
    from rca.config import get_settings
    from rca.jobs import QUEUE_NAME

    monkeypatch.setenv("OPENROUTER_API_KEY", "not-used")  # rca.worker reads the settings when imported (CI has none)
    get_settings.cache_clear()
    from rca.worker import WorkerSettings

    assert worker_alive.QUEUE_NAME == QUEUE_NAME == WorkerSettings.queue_name
    worker = Worker(functions=WorkerSettings.functions, queue_name=QUEUE_NAME,
                    redis_settings=WorkerSettings.redis_settings,
                    health_check_interval=WorkerSettings.health_check_interval)
    assert worker.health_check_key == worker_alive.HEALTH_KEY

    monkeypatch.setattr(worker_alive, "alive", lambda url: True)
    assert worker_alive.main() == 0
    monkeypatch.setattr(worker_alive, "alive", lambda url: False)
    assert worker_alive.main() == 1
