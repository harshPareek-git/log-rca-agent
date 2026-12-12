"""A published report as GitHub markdown, and as a short Slack message.

Everything in a report came from a model reading logs and code, so it is treated as untrusted
text: HTML is escaped, `@` can't mention anyone, table cells can't break the table, and the
body stays under GitHub's size limit.
"""

from typing import Any

from rca.agent.evidence import EvidenceItem
from rca.core.models import ReviewOut
from rca.db.models import Incident, Investigation

MARKER = "<!-- rca-incident:{} -->"  # finds the issue again if its number was never saved
MAX_BODY_CHARS = 60_000  # GitHub refuses bodies over 65,536
ZWSP = "\u200b"


def text(value: object) -> str:
    """Untrusted text, safe inside markdown: no HTML, no @mentions."""
    s = str(value if value is not None else "")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@", "@" + ZWSP)


def cell(value: object) -> str:
    return text(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def code(value: object) -> str:
    s = str(value if value is not None else "").replace("`", "'").replace("\n", " ")
    return f"`{s}`" if s else ""


def cites(ids: list[str]) -> str:
    return f" <sub>[{', '.join(text(i) for i in ids)}]</sub>" if ids else ""


def issue_title(incident: Incident) -> str:
    return f"RCA: {incident.title} ({incident.service}, {incident.started_at:%Y-%m-%d})"[:250]


def incident_url(base_url: str, incident: Incident) -> str:
    return f"{base_url.rstrip('/')}/ui/incidents/{incident.id}"


def render_issue(incident: Incident, run: Investigation, report: dict[str, Any], review: ReviewOut,
                 evidence: list[EvidenceItem], *, base_url: str, published_by: str | None) -> str:
    root = report["root_cause"]
    lines = [
        MARKER.format(incident.id),
        f"**Service** {code(incident.service)} · **Started** {incident.started_at:%Y-%m-%d %H:%M} UTC · "
        f"**Confidence** {text(report.get('confidence'))} · **Review** {review.status.value}",
        "",
        f"[Open the incident]({incident_url(base_url, incident)}) · investigation {code(run.id)} · "
        f"model {code(run.model)}",
        "",
        "## Summary", text(report["summary"]["text"]) + cites(report["summary"]["evidence"]), "",
        "## Impact", text(report["impact"]["text"]) + cites(report["impact"]["evidence"]), "",
        "## Root cause", text(root["summary"]) + cites(root["evidence"]),
    ]
    where = [f"commit {code(root['commit'])}" if root.get("commit") else "",
             f"function {code(root['function'])}" if root.get("function") else "",
             code(f"{root['path']}:{root['line']}" if root.get("line") else root["path"]) if root.get("path") else ""]
    if any(where):
        lines += ["", " · ".join(w for w in where if w)]
    lines += ["", f"_Confidence: {text(report.get('confidence'))}. {text(report.get('confidence_reason'))}_"]
    if report.get("timeline"):
        lines += ["", "## Timeline", "", "| Time (UTC) | Event | Evidence |", "|---|---|---|"]
        lines += [f"| {cell(t['time'])} | {cell(t['event'])} | {cell(', '.join(t['evidence']))} |"
                  for t in report["timeline"]]
    if report.get("contributing_factors"):
        lines += ["", "## Contributing factors"] + [f"- {text(c['text'])}{cites(c['evidence'])}"
                                                    for c in report["contributing_factors"]]
    if report.get("ruled_out"):
        lines += ["", "## Ruled out"] + [f"- **{text(r['hypothesis'])}**: {text(r['reason'])}{cites(r['evidence'])}"
                                         for r in report["ruled_out"]]
    if report.get("remediation"):
        lines += ["", "## Remediation"] + [f"- [ ] {text(r['action'])} ({text(r['when'])})"
                                           for r in report["remediation"]]
    lines += ["", "## Review", "", "| Hypothesis | Verdict | Reviewer | Note |", "|---|---|---|---|"]
    lines += [f"| {cell(h.text)} | {h.verdict.value if h.verdict else '–'} | {cell(h.reviewer or '')} | "
              f"{cell(h.note or '')} |" for h in review.hypotheses]
    if published_by:
        lines += ["", f"Published by {text(published_by)}."]
    if evidence:
        lines += ["", "<details><summary>Evidence</summary>", "", "| Id | Tool | Arguments |", "|---|---|---|"]
        lines += [f"| {e.id} | {code(e.tool)} | {cell(str(e.args)[:200])} |" for e in evidence]
        lines += ["", "</details>"]
    body = "\n".join(lines)
    if len(body) > MAX_BODY_CHARS:
        body = body[:MAX_BODY_CHARS] + "\n\n_(cut: the full report is on the incident page)_"
    return body


def slack(value: object) -> str:
    return str(value if value is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_slack(incident: Incident, report: dict[str, Any], *, base_url: str, issue_url: str | None,
                 update: bool) -> dict[str, Any]:
    head = "RCA updated" if update else "RCA published"
    links = [f"<{incident_url(base_url, incident)}|incident>"] + ([f"<{issue_url}|GitHub issue>"] if issue_url else [])
    body = (f"*{head}: {slack(incident.title)}* ({slack(incident.service)})\n"
            f"*Root cause:* {slack(report['root_cause']['summary'])}\n"
            f"*Confidence:* {slack(report.get('confidence'))} · {' · '.join(links)}")
    return {"text": body[:3000]}
