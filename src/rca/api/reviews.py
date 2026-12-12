"""Reviewing an investigation's report: verdicts per hypothesis, then draft → reviewed → published.
Reading is open; changing needs the reviewer role (rca.api.auth)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, status

from rca.api.auth import Reviewer
from rca.api.deps import DbSession
from rca.core.models import HYPOTHESIS_KEY_PATTERN, ReviewOut, StatusChangeIn, VerdictIn
from rca.db import investigations as runs
from rca.db import reviews
from rca.review import ReviewError

router = APIRouter(tags=["review"])

HypothesisKey = Annotated[str, Path(pattern=HYPOTHESIS_KEY_PATTERN, description="e.g. root_cause, ruled_out[0]")]


async def _review(session: DbSession, investigation_id: uuid.UUID) -> ReviewOut:
    run = await runs.get_investigation(session, investigation_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"investigation {investigation_id} not found")
    return await reviews.review_of(session, run)


@router.get("/investigations/{investigation_id}/review", response_model=ReviewOut)
async def get_review(investigation_id: uuid.UUID, session: DbSession) -> ReviewOut:
    """The report's review status, each hypothesis with its verdict, and the full history."""
    return await _review(session, investigation_id)


@router.put("/investigations/{investigation_id}/review/hypotheses/{key}", response_model=ReviewOut)
async def set_verdict(investigation_id: uuid.UUID, key: HypothesisKey, body: VerdictIn, session: DbSession,
                      user: Reviewer) -> ReviewOut:
    """Accept or reject one hypothesis, with a note. Only while the report is a draft."""
    try:
        await reviews.set_verdict(session, investigation_id, key, body.verdict, body.note, user.name)
    except ReviewError as e:
        raise HTTPException(e.status, str(e)) from e
    await session.commit()
    return await _review(session, investigation_id)


@router.post("/investigations/{investigation_id}/review/status", response_model=ReviewOut)
async def change_status(investigation_id: uuid.UUID, body: StatusChangeIn, session: DbSession,
                        user: Reviewer) -> ReviewOut:
    """Move the report: draft → reviewed (every hypothesis judged) → published; reviewed or
    published → draft to reopen (needs a note). 409 if the move isn't allowed now."""
    try:
        await reviews.change_status(session, investigation_id, body.to, user.name, note=body.note,
                                    expected=body.expected)
    except ReviewError as e:
        raise HTTPException(e.status, str(e)) from e
    await session.commit()
    return await _review(session, investigation_id)
