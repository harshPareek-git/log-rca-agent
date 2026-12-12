"""An eval case: one incident, the tool responses recorded from the live systems, and the right answer.

Cases are JSON files in evals/cases/. Replaying one answers each tool call with the recorded
response for the same call, so a run needs no Loki, Prometheus, Kubernetes, git or code graph,
and gives the same answers every time.

Matching a call to a recording, in order:
1. the same tool with the same arguments;
2. the same tool with the same arguments apart from the window and size ones (minutes_before,
   minutes_after, limit, depth): a model asking for 45 minutes instead of 30 gets the recording;
3. otherwise an error result saying nothing was recorded for that call. These count as misses:
   many misses mean the case needs recording again with more calls.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from rca.config import PROJECT_ROOT

CASES_DIR = PROJECT_ROOT / "evals" / "cases"
LOOSE_ARGS = frozenset({"minutes_before", "minutes_after", "limit", "depth"})


class Expected(BaseModel):
    """The real root cause: the commit (a sha prefix, 7+ characters) and/or the function at fault."""

    commit: str | None = Field(default=None, pattern=r"^[0-9a-f]{7,40}$")
    function: str | None = None  # as the tools name it: path::name
    notes: str = ""


class Response(BaseModel):
    tool: str
    args: dict[str, Any]
    output: str  # exactly what the model got (redacted, trimmed), without the [E7] header
    is_error: bool = False


class Case(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    description: str = ""
    incident: dict[str, Any]  # title, service, started_at
    context_pack: dict[str, Any]
    expected: Expected
    responses: list[Response]
    recorded_at: datetime | None = None
    recorded_with: str = ""  # the model (or heuristic) whose calls were recorded


def key(args: dict[str, Any], loose: bool = False) -> str:
    return json.dumps({k: v for k, v in args.items() if not (loose and k in LOOSE_ARGS)}, sort_keys=True, default=str)


class Replayer:
    """Answers tool calls from a case's recording (an EvidenceStore `replay`); counts hits and misses."""

    def __init__(self, case: Case) -> None:
        self.exact: dict[tuple[str, str], Response] = {}
        self.loose: dict[tuple[str, str], Response] = {}
        for r in case.responses:
            self.exact.setdefault((r.tool, key(r.args)), r)
            self.loose.setdefault((r.tool, key(r.args, loose=True)), r)
        self.hits = 0
        self.misses: list[dict[str, Any]] = []

    def __call__(self, tool: str, args: dict[str, Any]) -> tuple[str, bool]:
        found = self.exact.get((tool, key(args))) or self.loose.get((tool, key(args, loose=True)))
        if found is not None:
            self.hits += 1
            return found.output, found.is_error
        self.misses.append({"tool": tool, "args": args})
        recorded = sorted({k for t, k in self.exact if t == tool})[:5]
        hint = f" Recorded calls of {tool}: {'; '.join(recorded)}" if recorded else f" {tool} was never called."
        return f"ToolError: no recorded response for this call (eval replay).{hint}", True


def load_cases(directory: Path = CASES_DIR, names: list[str] | None = None) -> list[Case]:
    cases = [Case.model_validate_json(p.read_text()) for p in sorted(directory.glob("*.json"))]
    if names:
        missing = set(names) - {c.name for c in cases}
        if missing:
            raise SystemExit(f"no such case: {', '.join(sorted(missing))} (in {directory})")
        cases = [c for c in cases if c.name in names]
    return cases


def save_case(case: Case, directory: Path = CASES_DIR) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{case.name}.json"
    path.write_text(case.model_dump_json(indent=1) + "\n")
    return path
