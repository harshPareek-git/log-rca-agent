"""Report reviews in Postgres: verdicts, status changes and their history (rules in rca.review).

Each write locks the investigation row (SELECT ... FOR UPDATE) first, so two reviewers acting at
once are applied one after the other, each seeing the other's result.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from rca.core.models import (
    HypothesisOut,
    PublicationOut,
    ReviewEventOut,
    ReviewOut,
    ReviewStatus,
    RunStatus,
    Verdict,
)
from rca.db.models import HypothesisReview, Investigation, Publication, ReviewEvent
from rca.review import ReviewError, check_transition, hypotheses

REVIEWABLE = (RunStatus.DONE, RunStatus.INCOMPLETE)


def report_of(run: Investigation) -> dict[str, Any] | None:
    """The parsed RCAReport of a run (None if it produced none)."""
    report: dict[str, Any] | None = (run.report or {}).get("report")
    return report


async def _locked(session: AsyncSession, investigation_id: uuid.UUID) -> Investigation:
    run = await session.scalar(select(Investigation).where(Investigation.id == investigation_id)
                               .with_for_update().execution_options(populate_existing=True))
    if run is None:
        raise ReviewError(f"investigation {investigation_id} not found", status=404)
    if run.status not in REVIEWABLE or report_of(run) is None:
        raise ReviewError("only a finished investigation with a report can be reviewed")
    return run


async def _verdicts(session: AsyncSession, investigation_id: uuid.UUID) -> dict[str, HypothesisReview]:
    rows = await session.scalars(select(HypothesisReview).where(HypothesisReview.investigation_id == investigation_id))
    return {r.hypothesis: r for r in rows}


async def set_verdict(session: AsyncSession, investigation_id: uuid.UUID, key: str, verdict: Verdict, note: str,
                      reviewer: str) -> None:
    """Accept or reject one hypothesis of a draft report (replacing an earlier verdict)."""
    run = await _locked(session, investigation_id)
    if run.review_status is not ReviewStatus.DRAFT:
        raise ReviewError(f"the report is {run.review_status.value}; reopen it to change verdicts")
    texts = dict(hypotheses(report_of(run)))
    if key not in texts:
        raise ReviewError(f"the report has no hypothesis {key!r}", status=404)
    row = (await _verdicts(session, investigation_id)).get(key)
    previous = row.verdict.value if row else None
    if row is None:
        row = HypothesisReview(investigation_id=investigation_id, hypothesis=key)
        session.add(row)
    row.text, row.verdict, row.note, row.reviewer = texts[key], verdict, note, reviewer
    row.reviewed_at = datetime.now(UTC)
    session.add(ReviewEvent(investigation_id=investigation_id, actor=reviewer, action="verdict", hypothesis=key,
                            from_value=previous, to_value=verdict.value, note=note))
    await session.flush()


async def change_status(session: AsyncSession, investigation_id: uuid.UUID, to: ReviewStatus, actor: str, *,
                        note: str | None = None, expected: ReviewStatus | None = None) -> ReviewEvent:
    run = await _locked(session, investigation_id)
    if expected is not None and run.review_status is not expected:
        raise ReviewError(f"the report is {run.review_status.value} now, not {expected.value}")
    keys = [k for k, _ in hypotheses(report_of(run))]
    check_transition(run.review_status, to, judged=set(await _verdicts(session, investigation_id)), keys=keys,
                     note=note)
    event = ReviewEvent(investigation_id=investigation_id, actor=actor, action="status",
                        from_value=run.review_status.value, to_value=to.value, note=note)
    session.add(event)
    run.review_status = to
    await session.flush()
    return event


async def review_of(session: AsyncSession, run: Investigation) -> ReviewOut:
    verdicts = await _verdicts(session, run.id)
    items = []
    for key, text in hypotheses(report_of(run)):
        v = verdicts.get(key)
        items.append(HypothesisOut(key=key, text=text, verdict=v.verdict if v else None, note=v.note if v else None,
                                   reviewer=v.reviewer if v else None, reviewed_at=v.reviewed_at if v else None))
    events = await session.scalars(select(ReviewEvent).where(ReviewEvent.investigation_id == run.id)
                                   .order_by(ReviewEvent.id))
    history = [ReviewEventOut.model_validate(e) for e in events]
    pubs = await session.scalars(select(Publication).where(Publication.incident_id == run.incident_id)
                                 .order_by(Publication.target))
    return ReviewOut(investigation_id=run.id, status=run.review_status, hypotheses=items, history=history,
                     publications=[PublicationOut.model_validate(p) for p in pubs])


async def feedback(session: AsyncSession, *, only_published: bool = False) -> list[dict[str, Any]]:
    """Every verdict on reviewed or published reports, for the evals: what the agent claimed,
    and whether people agreed."""
    statuses = [ReviewStatus.PUBLISHED] if only_published else [ReviewStatus.REVIEWED, ReviewStatus.PUBLISHED]
    rows = await session.execute(
        select(HypothesisReview, Investigation.incident_id, Investigation.model)
        .join(Investigation, Investigation.id == HypothesisReview.investigation_id)
        .where(Investigation.review_status.in_(statuses))
        .order_by(Investigation.started_at, HypothesisReview.hypothesis))
    return [{"investigation_id": str(r.investigation_id), "incident_id": str(incident_id), "model": model,
             "hypothesis": r.hypothesis, "text": r.text, "verdict": r.verdict.value, "note": r.note}
            for r, incident_id, model in rows]
