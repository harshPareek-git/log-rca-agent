"""The investigation's final report: a typed RCAReport, every claim citing evidence ids.

When the agent stops investigating, it is asked for the report with structured output
(`output_config.format` = RCAReport's JSON schema), so the reply is JSON in that shape. Then
`check_citations` verifies it against the evidence actually collected:

- every claim cites at least one id, and every cited id exists (E7 must have been returned);
- the root cause's commit and function must appear in the output of evidence it cites, so a
  commit the model never saw can't be named.

Problems go back to the model to revise, at most MAX_REVISIONS times.
"""

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, Field, ValidationError

MAX_REVISIONS = 2
EVIDENCE_ID = re.compile(r"^E[1-9]\d*$")


class Claim(BaseModel):
    text: str
    evidence: list[str] = Field(description="Evidence ids that support the claim, e.g. [\"E2\", \"E5\"]")


class TimelineEntry(BaseModel):
    time: str = Field(description="UTC, ISO 8601")
    event: str
    evidence: list[str]


class RootCause(BaseModel):
    summary: str
    commit: str | None = Field(description="Sha (at least 7 characters) of the commit that introduced the fault, "
                                           "if it is a code change")
    function: str | None = Field(description="The function at fault, as the tools named it")
    path: str | None
    line: int | None
    evidence: list[str]


class RuledOut(BaseModel):
    hypothesis: str
    reason: str = Field(description="Why the evidence rules it out")
    evidence: list[str]


class Remediation(BaseModel):
    action: str
    when: Literal["now", "follow_up"]


class RCAReport(BaseModel):
    summary: Claim = Field(description="Two or three sentences: what broke, why, and since when")
    impact: Claim = Field(description="Who or what was affected, how much (error rate, requests, duration)")
    timeline: list[TimelineEntry] = Field(description="Oldest first")
    root_cause: RootCause
    contributing_factors: list[Claim]
    ruled_out: list[RuledOut] = Field(description="Hypotheses checked and rejected (other deploys, config, infra)")
    confidence: Literal["low", "medium", "high"]
    confidence_reason: str
    remediation: list[Remediation]

    def claims(self) -> Iterable[tuple[str, list[str]]]:
        """(where, cited ids) for every citing part of the report."""
        yield "summary", self.summary.evidence
        yield "impact", self.impact.evidence
        for i, t in enumerate(self.timeline):
            yield f"timeline[{i}]", t.evidence
        yield "root_cause", self.root_cause.evidence
        for i, c in enumerate(self.contributing_factors):
            yield f"contributing_factors[{i}]", c.evidence
        for i, r in enumerate(self.ruled_out):
            yield f"ruled_out[{i}]", r.evidence


def report_format() -> dict[str, Any]:
    """The `output_config.format` that makes the reply an RCAReport."""
    return {"type": "json_schema", "schema": anthropic.transform_schema(RCAReport)}


def check_citations(report: RCAReport, evidence: Mapping[str, str]) -> list[str]:
    """Problems with the report's citations, given {evidence id: output}; empty when it's valid."""
    problems = []
    for where, ids in report.claims():
        if not ids:
            problems.append(f"{where} cites no evidence")
        for eid in ids:
            if not EVIDENCE_ID.match(eid):
                problems.append(f"{where} cites {eid!r}, which is not an evidence id (they look like E3)")
            elif eid not in evidence:
                problems.append(f"{where} cites {eid}, which does not exist (the evidence is "
                                f"{', '.join(evidence) or 'empty'})")
    root = report.root_cause
    cited = " ".join(evidence.get(eid, "") for eid in root.evidence)
    if root.commit is not None:
        if not re.fullmatch(r"[0-9a-f]{7,40}", root.commit):
            problems.append(f"root_cause.commit {root.commit!r} is not a commit sha")
        elif root.commit not in cited:
            problems.append(f"root_cause.commit {root.commit} does not appear in the evidence root_cause cites")
    if root.function is not None:
        short = root.function.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
        if short not in cited:
            problems.append(f"root_cause.function {root.function} does not appear in the evidence root_cause cites")
    return problems


def parse_report(text: str) -> tuple[RCAReport | None, list[str]]:
    try:
        return RCAReport.model_validate_json(text), []
    except ValidationError as e:
        return None, [f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in e.errors()[:20]]


REPORT_REQUEST = """\
Stop investigating and write the final RCA report as JSON in the required schema.
Cite evidence ids (E1, E2, ...) for every claim; cite only ids the tools returned. Name the root
cause's commit and function only if cited evidence shows them; otherwise use null and say so in
the summary. List the hypotheses you checked and ruled out."""


def revision_request(problems: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in problems)
    return f"The report was rejected:\n{listed}\nFix these and reply with the corrected report (same schema)."


def text_of(message: Any) -> str:
    return "".join(b.text for b in message.content if getattr(b, "type", None) == "text")


def as_dict(report: RCAReport | None) -> dict[str, Any] | None:
    return None if report is None else json.loads(report.model_dump_json())
