"""The regression gate: today's scores against a committed baseline (evals/baseline.json).

A case regresses when its root-cause score drops by more than the tolerance, its citations stop
being valid, or it stops finishing (`done`). A case missing from the run also fails. The mean
is shown but not gated: a new, harder case lowers the mean without anything getting worse.
"""

import json
from pathlib import Path

from pydantic import BaseModel

from rca.config import PROJECT_ROOT
from rca.evals.runner import Score

BASELINE = PROJECT_ROOT / "evals" / "baseline.json"


class Baseline(BaseModel):
    model: str
    scores: list[Score]


class Delta(BaseModel):
    case: str
    before: float | None  # None: a new case
    after: float | None  # None: missing from this run
    citations_before: bool | None
    citations_after: bool | None
    regressions: list[str]


def load_baseline(path: Path = BASELINE) -> Baseline:
    return Baseline.model_validate_json(path.read_text())


def write_baseline(scores: list[Score], model: str, path: Path = BASELINE) -> None:
    stable = [s.model_copy(update={"seconds": 0.0}) for s in scores]  # timing noise doesn't belong in git
    path.write_text(json.dumps(Baseline(model=model, scores=stable).model_dump(mode="json"), indent=1) + "\n")


def compare(scores: list[Score], baseline: Baseline, *, tolerance: float = 0.0,
            only: set[str] | None = None) -> list[Delta]:
    """One row per case in either; `only`: the cases this run was asked for (others aren't missing)."""
    now = {s.case: s for s in scores}
    before = {s.case: s for s in baseline.scores if only is None or s.case in only}
    deltas = []
    for name in sorted(set(now) | set(before)):
        b, a = before.get(name), now.get(name)
        problems = []
        if b is not None and a is None:
            problems.append("missing from this run")
        if b is not None and a is not None:
            if a.root_cause < b.root_cause - tolerance:
                problems.append(f"root cause {b.root_cause:.2f} -> {a.root_cause:.2f}")
            if b.citations_valid and not a.citations_valid:
                problems.append("citations no longer valid")
            if b.status == "done" and a.status != "done":
                problems.append(f"status {a.status}")
        deltas.append(Delta(case=name, before=b.root_cause if b else None, after=a.root_cause if a else None,
                            citations_before=b.citations_valid if b else None,
                            citations_after=a.citations_valid if a else None, regressions=problems))
    return deltas


def _num(x: float | None) -> str:
    return "–" if x is None else f"{x:.2f}"


def _change(d: Delta) -> str:
    if d.before is None or d.after is None:
        return "new" if d.before is None else "–"
    diff = d.after - d.before
    return f"{diff:+.2f}" if diff else "0"


def _mean(values: list[float | None]) -> float | None:
    found = [v for v in values if v is not None]
    return sum(found) / len(found) if found else None


def markdown(deltas: list[Delta], model: str, baseline_model: str) -> str:
    """The delta table, for a CI job summary or a PR comment."""
    failed = [d for d in deltas if d.regressions]
    lines = [f"### Evals: `{model}` vs baseline (`{baseline_model}`)", "",
             f"**{'FAIL' if failed else 'PASS'}**: {len(failed)} regression(s) in {len(deltas)} case(s)", "",
             "| case | baseline | now | change | citations | regression |", "|---|---:|---:|---:|---|---|"]
    for d in deltas:
        cites = "–" if d.citations_after is None else ("valid" if d.citations_after else "**invalid**")
        lines.append(f"| {d.case} | {_num(d.before)} | {_num(d.after)} | {_change(d)} | {cites} | "
                     f"{'; '.join(d.regressions) or ''} |")
    b, a = _mean([d.before for d in deltas]), _mean([d.after for d in deltas])
    change = f"{a - b:+.2f}" if a is not None and b is not None else "–"
    lines.append(f"| **mean** | {_num(b)} | {_num(a)} | {change} | | |")
    return "\n".join(lines) + "\n"
