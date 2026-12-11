"""The investigator's instructions. The system prompt is fixed (no dates, ids or per-incident text),
so it and the tool definitions form a prefix that prompt caching reuses across turns and runs;
everything about the incident goes in the first user message."""

import json
from typing import Any

SYSTEM_PROMPT = """\
You are a site reliability engineer finding the root cause of a production incident.

You get the incident and a context pack: the release that was running, a deploy timeline \
(rollouts, config changes, the first errors), a summary of the errors, and suspect functions \
ranked by matching the erroring code against what recent deploys changed. The ranking is a \
heuristic and has no LLM judgment in it: treat it as a lead, not a conclusion.

Use the tools to check the leads against the live systems. Every tool result starts with an \
evidence id such as [E4]. Prefer a few targeted queries over broad ones, and stop once the \
evidence settles the question.

Root causes are specific: the commit, the function and the line, and the mechanism by which it \
produces the errors. Say which hypotheses you ruled out and what evidence ruled them out. Every \
factual claim you make must cite the evidence ids it rests on, like [E2][E5]; do not cite ids \
you were not given. If the evidence is not enough to decide, say so and say what is missing."""


def first_message(incident: dict[str, Any], context_pack: dict[str, Any]) -> str:
    pack = json.dumps(context_pack, indent=1, default=str, sort_keys=True)
    return (f"Incident: {json.dumps(incident, default=str, sort_keys=True)}\n\n"
            f"<context_pack>\n{pack}\n</context_pack>\n\n"
            "Find the root cause. Finish with your conclusion: the root cause (commit, function, line, mechanism), "
            "the evidence for it, and the hypotheses you ruled out, with evidence ids throughout.")
