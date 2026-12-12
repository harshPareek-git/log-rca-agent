"""The arq worker process. Run with: uv run arq rca.worker.WorkerSettings

Importing this reads settings (env / .env) and fails fast on bad ones, like rca.api.app.
The job code lives in rca.jobs, which tests import instead.
"""

import uuid
from typing import Any

from arq import cron, func
from arq.connections import RedisSettings

from rca.agent.runner import RunResult, investigate
from rca.config import get_settings
from rca.correlate.deploy_timeline import snapshot_configs_job
from rca.db.session import make_engine, make_session_factory
from rca.events import publisher
from rca.graph.driver import make_driver
from rca.graph.indexer import GraphIndexer
from rca.graph.runtime import mirror_job
from rca.jobs import BUILD_CONTEXT, INVESTIGATE, QUEUE_NAME, build_context_pack, investigate_incident
from rca.logging_setup import configure_logging
from rca.publish import PUBLISH, publish_report
from rca.repos.sync import SYNC_REPO, sync_repo
from rca.telemetry import setup_tracing

settings = get_settings()


async def startup(ctx: dict[str, Any]) -> None:
    """Once per worker process, before it takes jobs: one engine and session factory, shared."""
    configure_logging(settings.log_level)
    setup_tracing("rca-worker", settings.otel_exporter_otlp_endpoint)
    if settings.worker_metrics_port:
        from prometheus_client import start_http_server

        start_http_server(settings.worker_metrics_port)  # investigations, tools, tokens, cost (rca.telemetry)
    ctx["engine"] = make_engine(settings)
    ctx["session_factory"] = make_session_factory(ctx["engine"])
    ctx["settings"] = settings
    ctx["neo4j"] = make_driver(settings)
    ctx["indexer"] = GraphIndexer(ctx["neo4j"], settings)

    async def investigator(incident_id: uuid.UUID) -> RunResult:
        return await investigate(incident_id, session_factory=ctx["session_factory"], driver=ctx["neo4j"],
                                 settings=settings, on_event=publisher(ctx["redis"], incident_id))

    ctx["investigator"] = investigator


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["engine"].dispose()
    await ctx["neo4j"].close()


class WorkerSettings:
    """arq reads these class attributes to configure the worker."""

    redis_settings = RedisSettings.from_dsn(settings.redis_url.get_secret_value())
    queue_name = QUEUE_NAME
    health_check_interval = 60  # seconds; `arq --check rca.worker.WorkerSettings` (the liveness probe) reads it
    functions = [
        func(
            investigate_incident,
            name=INVESTIGATE,
            timeout=1800,  # seconds; the job is cancelled (and marked failed) after this
            max_tries=1,  # no automatic retries yet; a failed investigation is marked failed
            keep_result=0,  # don't keep the result in Redis, so the same job id can run again later
        ),
        func(build_context_pack, name=BUILD_CONTEXT, timeout=120, max_tries=1, keep_result=0),
        func(sync_repo, name=SYNC_REPO, timeout=1800, max_tries=1, keep_result=0),  # big clones are slow
        func(publish_report, name=PUBLISH, timeout=120, max_tries=1, keep_result=0),
    ]
    # Services, deployments and incidents: make the graph match Postgres every 5 minutes.
    cron_jobs = [cron(mirror_job, name="mirror_runtime", minute=set(range(0, 60, 5)), run_at_startup=True,
                      timeout=300, keep_result=0),
                 # ConfigMap versions (Kubernetes keeps no history) for the deploy timeline, every minute.
                 cron(snapshot_configs_job, name="snapshot_configs", run_at_startup=True, timeout=50, keep_result=0)]
    on_startup = startup
    on_shutdown = shutdown
