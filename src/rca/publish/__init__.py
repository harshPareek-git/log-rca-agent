"""Publishing a reviewed report: when a report becomes `published` (rca.review), the worker runs
publish_report, which renders it (rca.publish.markdown) and sends it to the configured targets.

- GitHub: one issue per incident. The first publish opens it; publishing again (after a reopen,
  or a newer investigation's report) updates its title and body and adds a comment, so the
  issue's subscribers see the change. The issue number is kept in `publications`.
- Slack (optional): a short message with links to the incident and the issue, on every publish.

Runs for one incident take a Postgres advisory lock, so two at once can't both open an issue.
A failure is saved on the publication (`last_error`); POST /investigations/{id}/review/publish
tries again.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from rca.agent.evidence import list_evidence
from rca.config import Settings
from rca.connectors.http import ConnectorError
from rca.core.models import ReviewOut, ReviewStatus
from rca.db.models import Incident, Investigation, Publication
from rca.db.reviews import report_of, review_of
from rca.publish.markdown import MARKER, issue_title, render_issue, render_slack, text
from rca.publish.targets import GitHubIssues, post_slack

PUBLISH = "publish_report"
logger = structlog.get_logger(__name__)


def publish_job_id(investigation_id: uuid.UUID | str, key: object) -> str:
    """One job per publish request (`key`: the status change's event id), so a later publish
    isn't swallowed by arq's dedupe of an earlier one."""
    return f"publish:{investigation_id}:{key}"


async def _publication(session: AsyncSession, incident_id: uuid.UUID, target: str) -> Publication:
    pub = await session.scalar(select(Publication).where(Publication.incident_id == incident_id,
                                                         Publication.target == target))
    if pub is None:
        pub = Publication(incident_id=incident_id, target=target, publish_count=0)
        session.add(pub)
        await session.flush()
    return pub


def _done(pub: Publication, run: Investigation) -> None:
    pub.publish_count += 1
    pub.last_published_at = datetime.now(UTC)
    pub.investigation_id = run.id
    pub.last_error = None


async def _github(session: AsyncSession, settings: Settings, incident: Incident, run: Investigation, body: str,
                  published_by: str | None, transport: httpx.AsyncBaseTransport | None) -> str:
    assert settings.publish_github_repo and settings.publish_github_token
    pub = await _publication(session, incident.id, "github")
    try:
        async with GitHubIssues(settings.publish_github_repo, settings.publish_github_token.get_secret_value(),
                                api_url=settings.github_api_url, timeout_s=settings.github_timeout_s,
                                transport=transport) as gh:
            number = int(pub.external_id) if pub.external_id else None
            if number is None and (found := await gh.find(MARKER.format(incident.id))) is not None:
                number = int(found["number"])
            if number is None:
                issue = await gh.create(issue_title(incident), body)
                action = "created"
            else:
                issue = await gh.update(number, issue_title(incident), body)
                await gh.comment(number, f"Re-published{f' by {text(published_by)}' if published_by else ''}: "
                                         f"the report of investigation `{run.id}` "
                                         f"(review: {run.review_status.value}).")
                action = "updated"
    except ConnectorError as e:
        pub.last_error = str(e)[:1000]
        logger.warning("publish failed", target="github", error=pub.last_error)
        return f"github failed: {pub.last_error}"
    pub.external_id, pub.url = str(issue["number"]), issue.get("html_url")
    _done(pub, run)
    return f"github {action} #{pub.external_id}"


async def _slack(session: AsyncSession, settings: Settings, incident: Incident, run: Investigation,
                 report: dict[str, Any], issue_url: str | None, transport: httpx.AsyncBaseTransport | None) -> str:
    assert settings.slack_webhook_url
    pub = await _publication(session, incident.id, "slack")
    payload = render_slack(incident, report, base_url=settings.public_base_url, issue_url=issue_url,
                           update=pub.publish_count > 0)
    try:
        await post_slack(settings.slack_webhook_url.get_secret_value(), payload, transport=transport)
    except ConnectorError as e:
        pub.last_error = str(e)[:1000]
        logger.warning("publish failed", target="slack", error=pub.last_error)
        return f"slack failed: {pub.last_error}"
    _done(pub, run)
    return "slack posted"


async def publish(session: AsyncSession, settings: Settings, investigation_id: uuid.UUID, *,
                  published_by: str | None = None, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Send one investigation's published report to every configured target. Commits."""
    run = await session.get(Investigation, investigation_id)
    if run is None:
        return "skipped: investigation not found"
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"publish:{run.incident_id}"))))
    await session.refresh(run)  # as it is now that we hold the lock
    report = report_of(run)
    if run.review_status is not ReviewStatus.PUBLISHED or report is None:
        return f"skipped: report is {run.review_status.value}"
    incident = await session.get(Incident, run.incident_id)
    assert incident is not None  # the foreign key
    review: ReviewOut = await review_of(session, run)
    body = render_issue(incident, run, report, review, await list_evidence(session, run.id),
                        base_url=settings.public_base_url, published_by=published_by)
    results = []
    if settings.publish_github_repo and settings.publish_github_token:
        results.append(await _github(session, settings, incident, run, body, published_by, transport))
    if settings.slack_webhook_url:
        github = await session.scalar(select(Publication.url).where(Publication.incident_id == incident.id,
                                                                    Publication.target == "github"))
        results.append(await _slack(session, settings, incident, run, report, github, transport))
    await session.commit()
    return "; ".join(results) or "no targets configured (PUBLISH_GITHUB_REPO + PUBLISH_GITHUB_TOKEN, SLACK_WEBHOOK_URL)"


async def publish_report(ctx: dict[str, Any], investigation_id: str, published_by: str | None = None,
                         request_id: str | None = None) -> str:
    """The arq job (rca.worker)."""
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(job_id=ctx.get("job_id"), investigation_id=investigation_id,
                                           request_id=request_id)
    async with ctx["session_factory"]() as session:
        result = await publish(session, ctx["settings"], uuid.UUID(investigation_id), published_by=published_by,
                               transport=ctx.get("publish_transport"))
    logger.info("publish finished", result=result)
    return result
