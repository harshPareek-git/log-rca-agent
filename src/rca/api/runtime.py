"""Runtime endpoints: services, deployments, and incident questions that need the graph
(similar incidents; what changed in the deployment an incident started under)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response, status

from rca.api.deps import AppSettings, DbSession, GraphDriver
from rca.core.models import DeploymentCreate, DeploymentOut, ServiceCreate, ServiceOut, SimilarIncidents
from rca.correlate import deploy_timeline
from rca.db import incidents as incident_queries
from rca.db import runtime as db
from rca.graph import runtime
from rca.graph.driver import DATABASE

router = APIRouter(tags=["runtime"])


@router.post("/services", response_model=ServiceOut, status_code=status.HTTP_201_CREATED)
async def create_service(body: ServiceCreate, session: DbSession, driver: GraphDriver, response: Response
                         ) -> ServiceOut:
    try:
        service, repo = await db.create_service(session, body.name, body.repo)
    except db.UnknownRepo:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"no repo named {body.repo!r}") from None
    except db.DuplicateService:
        raise HTTPException(status.HTTP_409_CONFLICT, f"a service named {body.name!r} already exists") from None
    await session.commit()
    await runtime.try_upsert(driver, runtime.origin_of(session), services=[runtime.service_row(service, repo)])
    response.headers["Location"] = f"/services/{service.name}"
    return ServiceOut(id=service.id, name=service.name, repo=repo.name, created_at=service.created_at)


@router.get("/services", response_model=list[ServiceOut])
async def list_services(session: DbSession) -> list[ServiceOut]:
    return [ServiceOut(id=s.id, name=s.name, repo=r.name, created_at=s.created_at)
            for s, r in await db.list_services(session)]


@router.post("/deployments", response_model=DeploymentOut, status_code=status.HTTP_201_CREATED)
async def record_deployment(body: DeploymentCreate, session: DbSession, driver: GraphDriver) -> DeploymentOut:
    """Record a rollout (CI/CD calls this). `ref` is resolved to a release in the code graph now;
    if it isn't one yet, `sha` is null and it is resolved after the repo's next sync."""
    try:
        service, repo = await db.get_service(session, body.service)
    except db.UnknownService:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"no service named {body.service!r}") from None
    sha = await runtime.resolve_release(driver, str(repo.id), body.ref, default_branch=repo.default_branch,
                                        synced_sha=repo.synced_sha)
    deployment = await db.create_deployment(session, service, env=body.env, ref=body.ref, sha=sha,
                                            deployed_at=body.deployed_at or datetime.now(UTC))
    await session.commit()
    await runtime.try_upsert(driver, runtime.origin_of(session),
                             deployments=[runtime.deployment_row(deployment, service, repo)])
    return DeploymentOut(id=deployment.id, service=service.name, env=deployment.env, ref=deployment.ref,
                         sha=deployment.sha, deployed_at=deployment.deployed_at)


@router.get("/deployments", response_model=list[DeploymentOut])
async def list_deployments(session: DbSession, service: str | None = None, env: str | None = None,
                           limit: Annotated[int, Query(ge=1, le=500)] = 100) -> list[DeploymentOut]:
    return [DeploymentOut(id=d.id, service=name, env=d.env, ref=d.ref, sha=d.sha, deployed_at=d.deployed_at)
            for d, name in await db.list_deployments(session, service=service, env=env, limit=limit)]


async def _symbol_uids(session: DbSession, driver: GraphDriver, repo: str, symbol: str) -> list[str]:
    """A qualname, or a short name only one symbol in the repo has."""
    repo_ids = await db.repo_ids_by_name(session)
    if repo not in repo_ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"no repo named {repo!r}")
    records, _, _ = await driver.execute_query(
        """MATCH (s:Symbol {repo_id: $repo_id}) WHERE s.qualname = $symbol OR s.name = $symbol
           RETURN s.uid AS uid, s.qualname AS qualname, s.qualname = $symbol AS exact""",
        repo_id=str(repo_ids[repo]), symbol=symbol, database_=DATABASE)
    exact = [r["uid"] for r in records if r["exact"]]
    if exact:
        return exact
    if len(records) > 1:
        raise HTTPException(status.HTTP_409_CONFLICT, {"message": f"{symbol!r} is ambiguous",
                                                       "candidates": sorted(r["qualname"] for r in records)})
    if not records:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no symbol {symbol!r} in {repo!r}")
    return [records[0]["uid"]]


# Declared before /incidents/{incident_id}: these paths must win over the UUID route.
@router.get("/incidents/similar", response_model=SimilarIncidents)
async def similar_incidents(session: DbSession, driver: GraphDriver, service: str | None = None,
                            repo: str | None = None, symbol: str | None = None,
                            limit: Annotated[int, Query(ge=1, le=100)] = 20) -> SimilarIncidents:
    """Past incidents on the same service, or that suspected the same code (`repo` + `symbol`)."""
    if service is None and symbol is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give service, or repo and symbol")
    if symbol is not None and repo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "symbol needs repo")
    symbols = await _symbol_uids(session, driver, repo, symbol) if repo and symbol else []
    items = await runtime.similar_incidents(driver, service=service, symbols=symbols, limit=limit)
    return SimilarIncidents.model_validate({"items": items})


@router.get("/incidents/{incident_id}/similar", response_model=SimilarIncidents)
async def similar_to_incident(incident_id: uuid.UUID, session: DbSession, driver: GraphDriver,
                              limit: Annotated[int, Query(ge=1, le=100)] = 20) -> SimilarIncidents:
    incident = await incident_queries.get_incident(session, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "incident not found")
    _service, symbols = await runtime.incident_suspects(driver, incident_id)
    items = await runtime.similar_incidents(driver, service=incident.service, symbols=symbols,
                                            exclude=incident_id, limit=limit)
    return SimilarIncidents.model_validate({"items": items})


@router.get("/incidents/{incident_id}/changes")
async def incident_changes(incident_id: uuid.UUID, session: DbSession, driver: GraphDriver,
                           env: str | None = None) -> dict[str, Any]:
    """The deployment of the incident's service that was live when it started, its release, and
    every function the commits in that release changed (suspected ones flagged)."""
    if await incident_queries.get_incident(session, incident_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "incident not found")
    found = await runtime.incident_changes(driver, incident_id, env)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "no deployment of this service running a known release before the incident started")
    return found



MAX_TIMELINE = timedelta(days=7)


async def _timeline(settings: AppSettings, session: DbSession, driver: GraphDriver, service: str,
                    start: datetime, end: datetime) -> deploy_timeline.Timeline:
    if start.tzinfo is None or end.tzinfo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "start and end need a timezone")
    if not start < end <= start + MAX_TIMELINE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "need start < end, at most 7 days apart")
    async with deploy_timeline.open_sources(settings) as (k8s, loki):
        try:
            return await deploy_timeline.service_timeline(service=service, start=start, end=end, session=session,
                                                          driver=driver, k8s=k8s, loki=loki)
        except db.UnknownService:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"no service named {service!r}") from None


@router.get("/services/{name}/timeline", response_model=deploy_timeline.Timeline)
async def service_timeline(name: str, settings: AppSettings, session: DbSession, driver: GraphDriver,
                           start: datetime | None = None, end: datetime | None = None) -> deploy_timeline.Timeline:
    """Rollouts (image tag -> commit), ConfigMap changes, recorded deployments and the first error,
    oldest first. Default window: the last 6 hours."""
    end = end or datetime.now(UTC)
    return await _timeline(settings, session, driver, name, start or end - timedelta(hours=6), end)


@router.get("/incidents/{incident_id}/timeline", response_model=deploy_timeline.Timeline)
async def incident_timeline(incident_id: uuid.UUID, settings: AppSettings, session: DbSession, driver: GraphDriver,
                            before_minutes: Annotated[int, Query(ge=1, le=10_080)] = 60,
                            after_minutes: Annotated[int, Query(ge=0, le=1_440)] = 30) -> deploy_timeline.Timeline:
    """The incident's service timeline around when it started."""
    incident = await incident_queries.get_incident(session, incident_id)
    if incident is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "incident not found")
    started = incident.started_at
    return await _timeline(settings, session, driver, incident.service, started - timedelta(minutes=before_minutes),
                           started + timedelta(minutes=after_minutes))
