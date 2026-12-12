"""Reviewing a report: the state machine and what counts as a hypothesis.

    draft ──(every hypothesis judged)──▶ reviewed ──▶ published
      ▲                                     │             │
      └──────────── reopen (with a note) ◀──┴─────────────┘

- Verdicts (accept or reject, with a note) can be set only while the report is a draft.
- A report becomes `reviewed` only when every hypothesis has a verdict.
- `published` is reached only from `reviewed`; reopening (back to draft) needs a note.

The hypotheses are the report's claims about cause: the root cause, each contributing factor,
and each hypothesis the agent ruled out (a reviewer can disagree that it is ruled out). The
verdicts, kept with the text they judged, are the feedback the evals use.
"""

from typing import Any

from rca.core.models import ReviewStatus

TRANSITIONS: dict[ReviewStatus, frozenset[ReviewStatus]] = {
    ReviewStatus.DRAFT: frozenset({ReviewStatus.REVIEWED}),
    ReviewStatus.REVIEWED: frozenset({ReviewStatus.PUBLISHED, ReviewStatus.DRAFT}),
    ReviewStatus.PUBLISHED: frozenset({ReviewStatus.DRAFT}),
}


class ReviewError(Exception):
    """A review action that isn't allowed now. `status` is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def hypotheses(report: dict[str, Any] | None) -> list[tuple[str, str]]:
    """(key, text) of every hypothesis in a stored RCAReport (as_dict), in report order."""
    if not report:
        return []
    found = [("root_cause", report["root_cause"]["summary"])]
    found += [(f"contributing_factors[{i}]", c["text"]) for i, c in enumerate(report.get("contributing_factors", []))]
    found += [(f"ruled_out[{i}]", f"{r['hypothesis']} (ruled out: {r['reason']})")
              for i, r in enumerate(report.get("ruled_out", []))]
    return found


def check_transition(current: ReviewStatus, to: ReviewStatus, *, judged: set[str], keys: list[str],
                     note: str | None) -> None:
    """Raise ReviewError unless the report can move from `current` to `to`."""
    if to not in TRANSITIONS[current]:
        raise ReviewError(f"a {current.value} report can't become {to.value}")
    if to is ReviewStatus.REVIEWED and (missing := [k for k in keys if k not in judged]):
        raise ReviewError(f"no verdict yet on: {', '.join(missing)}")
    if to is ReviewStatus.DRAFT and not (note and note.strip()):
        raise ReviewError("reopening a report needs a note saying why", status=422)
