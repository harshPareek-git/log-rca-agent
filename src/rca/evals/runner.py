"""Running eval cases and scoring them; recording new cases from live incidents.

Runs use their own database (`<dev db>_evals`, recreated each time from the migrations), so the
dev database never sees eval incidents. Nothing else live is touched: every tool call is
answered from the case's recording.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from alembic import command
from alembic.config import Config
from neo4j import AsyncDriver
from pydantic import BaseModel
from sqlalchemy import delete, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from rca.agent.evidence import list_evidence
from rca.agent.report import RCAReport
from rca.agent.runner import RunResult, investigate, make_client
from rca.config import PROJECT_ROOT, DatabaseSettings, Settings
from rca.core.models import IncidentStatus
from rca.db.models import Incident, Investigation
from rca.evals.case import Case, Expected, Replayer, Response
from rca.evals.heuristic import MODEL as HEURISTIC
from rca.evals.heuristic import Heuristic

NO_CONNECTORS: dict[str, Any] = {"loki": None, "k8s": None, "prom": None, "code": None, "checkout": None}


class Score(BaseModel):
    case: str
    model: str
    status: str
    stop_reason: str | None
    commit_hit: bool | None  # None: the case expects no commit
    function_hit: bool | None
    root_cause: float  # share of the expected parts found (commit, function)
    citations_valid: bool
    tool_calls: int
    replay_misses: int
    turns: int
    cost_usd: float
    seconds: float
    problems: list[str] = []


# --- the eval database -------------------------------------------------------------------------


def eval_database_url() -> str:
    dev = make_url(DatabaseSettings().database_url.get_secret_value())
    url = dev.set(database=f"{dev.database}_evals")
    assert url.database and url.database.endswith("_evals")  # it is dropped on every run
    return url.render_as_string(hide_password=False)


def recreate_database(url: str) -> None:
    """Drop, create and migrate the eval database. Sync: Alembic's env.py runs its own event loop."""
    parsed = make_url(url)

    async def recreate() -> None:
        admin = create_async_engine(parsed.set(database="postgres"), isolation_level="AUTOCOMMIT")
        try:
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE IF EXISTS "{parsed.database}" WITH (FORCE)'))
                await conn.execute(text(f'CREATE DATABASE "{parsed.database}"'))
        finally:
            await admin.dispose()

    asyncio.run(recreate())
    cfg = Config(toml_file=str(PROJECT_ROOT / "pyproject.toml"))
    cfg.attributes["database_url"] = url
    command.upgrade(cfg, "head")


# --- scoring -----------------------------------------------------------------------------------


def commit_matches(found: str | None, expected: str) -> bool:
    if not found or len(found) < 7:
        return False
    return expected.startswith(found) or found.startswith(expected)


def function_matches(found: str | None, expected: str) -> bool:
    """Exact, or the same name when one side has no path."""
    if not found:
        return False
    if found == expected:
        return True
    if "::" in found and "::" in expected:
        return False
    return found.rsplit("::", 1)[-1] == expected.rsplit("::", 1)[-1]


def score(case: Case, model: str, result: RunResult, replayer: Replayer, seconds: float) -> Score:
    report: RCAReport | None = result.report
    root = report.root_cause if report else None
    exp: Expected = case.expected
    commit_hit = None if exp.commit is None else commit_matches(root.commit if root else None, exp.commit)
    function_hit = None if exp.function is None else function_matches(root.function if root else None, exp.function)
    parts = [h for h in (commit_hit, function_hit) if h is not None]
    return Score(case=case.name, model=model, status=result.status.value, stop_reason=result.stop_reason,
                 commit_hit=commit_hit, function_hit=function_hit,
                 root_cause=sum(parts) / len(parts) if parts else 0.0,
                 citations_valid=report is not None and not result.report_problems,
                 tool_calls=replayer.hits + len(replayer.misses), replay_misses=len(replayer.misses),
                 turns=result.turns, cost_usd=round(result.cost_usd, 6), seconds=round(seconds, 2),
                 problems=result.report_problems[:5])


# --- running -----------------------------------------------------------------------------------


async def run_case(case: Case, model: str, settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                   driver: AsyncDriver) -> Score:
    async with session_factory() as session:
        incident = Incident(title=case.incident["title"], service=case.incident["service"],
                            started_at=datetime.fromisoformat(case.incident["started_at"]),
                            status=IncidentStatus.OPEN, context_pack=case.context_pack,
                            suspects=case.context_pack.get("suspects", []))
        session.add(incident)
        await session.commit()
    replayer = Replayer(case)
    run_settings = settings.model_copy(update={"agent_model": model})
    client = Heuristic(incident.service, case.context_pack).client() if model == HEURISTIC \
        else make_client(run_settings)
    started = time.monotonic()
    result = await investigate(incident.id, session_factory=session_factory, driver=driver, settings=run_settings,
                               client=client, connectors=dict(NO_CONNECTORS), replay=replayer)
    return score(case, model, result, replayer, time.monotonic() - started)


async def run_cases(cases: list[Case], model: str, settings: Settings, database_url: str) -> list[Score]:
    from rca.graph.driver import make_driver  # lazy: never connects, no tool runs against it

    engine = create_async_engine(database_url)
    driver = make_driver(settings)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        return [await run_case(case, model, settings, factory, driver) for case in cases]
    finally:
        await driver.close()
        await engine.dispose()


# --- recording ---------------------------------------------------------------------------------


async def record(incident_id: uuid.UUID, name: str, expected: Expected, settings: Settings, *,
                 investigation_id: uuid.UUID | None = None, description: str = "") -> Case:
    """A case from a live incident (in the configured database): the tool calls of
    `investigation_id`, or of a new heuristic run against the live systems (then deleted again,
    so the incident's own history doesn't show it)."""
    from rca.db.session import make_engine, make_session_factory
    from rca.graph.driver import make_driver

    engine = make_engine(settings)
    driver = make_driver(settings)
    factory = make_session_factory(engine)
    scratch = investigation_id is None
    try:
        async with factory() as session:
            incident = await session.get(Incident, incident_id)
            if incident is None:
                raise SystemExit(f"incident {incident_id} not found")
        if investigation_id is None:
            heuristic = Heuristic(incident.service, dict(incident.context_pack or {}))
            result = await investigate(incident_id, session_factory=factory, driver=driver,
                                       settings=settings.model_copy(update={"agent_model": HEURISTIC}),
                                       client=heuristic.client())
            investigation_id = result.investigation_id
        async with factory() as session:
            run = await session.get(Investigation, investigation_id)
            if run is None or run.incident_id != incident_id:
                raise SystemExit(f"investigation {investigation_id} is not one of incident {incident_id}")
            incident = await session.get(Incident, incident_id)
            assert incident is not None
            evidence = await list_evidence(session, investigation_id)
            case = Case(name=name, description=description,
                        incident={"title": incident.title, "service": incident.service,
                                  "started_at": incident.started_at.isoformat()},
                        context_pack=dict(incident.context_pack or {}), expected=expected,
                        responses=[Response(tool=e.tool, args=e.args, output=e.output, is_error=e.is_error)
                                   for e in evidence],
                        recorded_at=datetime.now(UTC), recorded_with=run.model)
            if scratch:
                await session.execute(delete(Investigation).where(Investigation.id == investigation_id))
                await session.commit()
        return case
    finally:
        await driver.close()
        await engine.dispose()
