"""A deterministic stand-in for the model: the evals' baseline, and how cases are recorded without one.

It speaks the Messages API over a mock transport, so the real agent loop runs (tool runner,
evidence, report parsing, citation checks); only the decisions are scripted:

1. the service's error logs (and all its logs), its rollout history, the cluster events, and what
   changed since the deploy before the current one;
2. where the first error comes from (find_log_source on a traceback if there is one), and the
   service's health;
3. blame around the culprit line, and the culprit function's source;
4. the report: the commit that last changed the culprit line, citing what showed it; with no
   culprit, the newest commit of the latest deploy (the classic "blame the last deploy").

It searches from the incident's start, two minutes on: the eval incidents were staged a few
minutes apart, so a wider window would show it a neighbour's errors.

It knows nothing a model wouldn't be given, and it never reads the expected answer. A bug that
isn't a code change (a bad config value, memory, an upstream failure) is out of its reach, which
is what the baseline should show.
"""

import json
import re
from typing import Any

import httpx2
from anthropic import AsyncAnthropic, DefaultAsyncHttpxClient

MODEL = "heuristic"
HEADER = re.compile(r"^\[(E\d+)\] ([a-z_]+)( \(error\))?\n", re.S)
LOG_LINE = re.compile(r'"time":"((?:[^"\\]|\\.)*)","labels":\{[^}]*\},"line":"((?:[^"\\]|\\.)*)"')
DEPLOY = re.compile(r"^deployment recorded \([^)]*\): (\S+) \(")
INFRA_SIGNS = ("OOMKilled", "BackOff", "Unhealthy", "FailedScheduling", "Evicted", "NodeNotReady")
ZERO_USAGE = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def _results(body: dict[str, Any]) -> list[tuple[str, str, bool, Any]]:
    """(evidence id, tool, is_error, parsed output) of each tool result in the last user message."""
    content = body["messages"][-1]["content"]
    found = []
    for block in content if isinstance(content, list) else []:
        if block.get("type") != "tool_result":
            continue
        c = block.get("content")
        raw = c if isinstance(c, str) else "".join(x.get("text", "") for x in c or [])
        m = HEADER.match(raw)
        if not m:
            continue
        rest = raw[m.end():]
        try:
            parsed: Any = json.loads(rest)
        except ValueError:
            parsed = rest
        found.append((m.group(1), m.group(2), bool(m.group(3)), parsed))
    return found


class Heuristic:
    """One investigation's worth of state; `client()` is the AsyncAnthropic the agent is given."""

    def __init__(self, service: str, context_pack: dict[str, Any]) -> None:
        self.service = service
        self.pack = context_pack
        self.seen: dict[str, tuple[str, bool, Any]] = {}  # tool -> (evidence id, is_error, output); first call wins
        self.phase = 0
        self.calls = 0

    # --- the Messages API --------------------------------------------------------------------

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if "format" in body.get("output_config", {}):
            content, stop = [{"type": "text", "text": json.dumps(self.report())}], "end_turn"
        else:
            for eid, tool, is_error, output in _results(body):
                query = output.get("query", "") if isinstance(output, dict) else str(output)[:200]
                if tool == "search_logs" and "level=" not in query:  # the all-logs search, not the errors one
                    tool = "search_all_logs"
                self.seen.setdefault(tool, (eid, is_error, output))
            content, stop = self.step()
        message = {"id": f"msg_{self.calls}", "type": "message", "role": "assistant", "model": body["model"],
                   "content": content, "stop_reason": stop, "stop_sequence": None, "stop_details": None,
                   "usage": ZERO_USAGE}
        return httpx2.Response(200, json=message)

    def client(self) -> AsyncAnthropic:
        return AsyncAnthropic(api_key="not-used", base_url="http://heuristic.invalid", max_retries=0,
                              http_client=DefaultAsyncHttpxClient(transport=httpx2.MockTransport(self.handler)))

    def _use(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self.calls += 1
        return {"type": "tool_use", "id": f"toolu_{self.calls:03d}", "name": name, "input": args}

    # --- the decisions -----------------------------------------------------------------------

    def previous_release(self) -> str | None:
        """The ref deployed before the latest one, from the context pack's timeline."""
        refs = [m.group(1) for t in self.pack.get("timeline", []) if t.get("kind") == "deployment"
                and (m := DEPLOY.match(t.get("summary", "")))]
        return refs[-2] if len(refs) >= 2 else None

    def _ok(self, tool: str) -> Any:
        eid, is_error, output = self.seen.get(tool, ("", True, None))
        return None if is_error else output

    def log_lines(self) -> list[dict[str, Any]]:
        logs = self._ok("search_logs")
        if isinstance(logs, dict):
            return [ln for ln in logs.get("lines", []) if isinstance(ln, dict)]
        if isinstance(logs, str):  # cut at the evidence size limit, so not JSON: take the whole lines
            return [{"time": json.loads(f'"{t}"'), "line": json.loads(f'"{ln}"')} for t, ln in LOG_LINE.findall(logs)]
        return []

    def error_line(self) -> str | None:
        lines = [ln.get("line", "") for ln in self.log_lines()]
        return next((ln for ln in lines if "Traceback" in ln), lines[0] if lines else None)

    def culprit(self) -> dict[str, Any] | None:
        source = self._ok("find_log_source") or {}
        for tb in source.get("tracebacks") or []:
            if tb.get("culprit"):
                found: dict[str, Any] = tb["culprit"]
                return found
        statement: dict[str, Any] | None = source.get("log_statement")
        return statement

    def step(self) -> tuple[list[dict[str, Any]], str]:
        self.phase += 1
        if self.phase == 1:
            uses = [self._use("search_logs", {"logql": f'{{service="{self.service}", level="ERROR"}}',
                                              "minutes_before": 0, "minutes_after": 2, "limit": 5}),
                    self._use("search_logs", {"logql": f'{{service="{self.service}"}}',
                                              "minutes_before": 0, "minutes_after": 2, "limit": 40}),
                    self._use("rollout_history", {}),
                    self._use("k8s_events", {"minutes_before": 60, "minutes_after": 30})]
            if (previous := self.previous_release()) is not None:
                uses.append(self._use("changes_between", {"from_release": previous}))
            return [{"type": "text", "text": "Checking the errors, the logs, the rollouts, the cluster events "
                                             "and what the last deploy changed."}, *uses], "tool_use"
        if self.phase == 2 and (line := self.error_line()) is not None:
            return [{"type": "text", "text": "Finding the code behind the first error."},
                    self._use("find_log_source", {"log_line": line}),
                    self._use("service_health", {})], "tool_use"
        if self.phase <= 3 and (c := self.culprit()) and c.get("path") and c.get("line"):
            self.phase = 3
            n = int(c["line"])
            uses = [self._use("blame", {"path": c["path"], "start_line": max(1, n - 3), "end_line": n + 3})]
            if c.get("function"):
                uses.append(self._use("get_symbol", {"symbol": c["function"]}))
            return [{"type": "text", "text": "Who last changed the failing line?"}, *uses], "tool_use"
        return [{"type": "text", "text": "Done: writing the report."}], "end_turn"

    def blamed(self, culprit: dict[str, Any] | None) -> str | None:
        blame = self._ok("blame")
        if not blame or not culprit:
            return None
        by_line = {ln.get("line"): ln.get("sha") for ln in blame.get("lines", [])}
        sha: str | None = by_line.get(int(culprit.get("line") or 0))
        if sha is None and blame.get("commits"):  # the most recent commit in the window
            sha = max(blame["commits"].items(), key=lambda kv: kv[1].get("time", ""))[0]
        return sha

    def newest_change(self) -> tuple[str, str] | None:
        changes = self._ok("changes_between")
        commits = changes.get("commits") if isinstance(changes, dict) else None
        if not commits:
            return None
        return commits[0]["sha"][:12], commits[0].get("subject", "")  # newest first

    def report(self) -> dict[str, Any]:
        logs_id = self.seen.get("search_logs", ("",))[0]
        lines = self.log_lines()
        cite_logs = [logs_id] if logs_id else []
        culprit = self.culprit()
        sha = self.blamed(culprit)
        source_id = self.seen.get("find_log_source", ("",))[0]
        blame_id = self.seen.get("blame", ("",))[0]
        suspects = {c.get("sha", "")[:12] for s in self.pack.get("suspects", []) for c in s.get("commits", [])}
        if culprit and sha:
            where = f"{culprit.get('function')} ({culprit.get('path')}:{culprit.get('line')})"
            root = {"summary": f"The errors are raised in {where}, last changed by commit {sha}.",
                    "commit": sha, "function": culprit.get("function"), "path": culprit.get("path"),
                    "line": culprit.get("line"), "evidence": [i for i in (source_id, blame_id) if i]}
            confidence = "high" if sha[:12] in suspects else "medium"
            reason = ("the failing line's last change is also a ranked suspect's commit" if confidence == "high"
                      else "blame names the commit, but no suspect ranking backs it")
        elif (newest := self.newest_change()) is not None:
            changes_id = self.seen["changes_between"][0]
            root = {"summary": f"No failing line points at code; the latest deploy's newest commit {newest[0]} "
                               f"({newest[1]}) is the most likely cause.",
                    "commit": newest[0], "function": None, "path": None, "line": None, "evidence": [changes_id]}
            confidence, reason = "low", "only the deploy timing ties this commit to the incident"
        else:
            root = {"summary": "No code change could be tied to the errors.", "commit": None, "function": None,
                    "path": None, "line": None, "evidence": cite_logs or ([source_id] if source_id else [])}
            confidence, reason = "low", "no traceback or log statement led to a changed line"
        first = lines[0] if lines else {}
        timeline = ([{"time": first.get("time", ""), "event": "first error logged", "evidence": cite_logs}]
                    if first and cite_logs else [])
        ruled_out = []
        k8s_id, k8s_error, events = self.seen.get("k8s_events", ("", True, None))
        if k8s_id and not k8s_error and not any(sign in json.dumps(events) for sign in INFRA_SIGNS):
            ruled_out.append({"hypothesis": "infrastructure (restarts, OOM kills, scheduling)",
                              "reason": "no such Kubernetes events in the window", "evidence": [k8s_id]})
        return {
            "summary": {"text": f"{len(lines)} error lines from {self.service}. {root['summary']}",
                        "evidence": cite_logs or root["evidence"]},
            "impact": {"text": f"{self.service} logged errors from {first.get('time', 'the incident start')}.",
                       "evidence": cite_logs or root["evidence"]},
            "timeline": timeline, "root_cause": root, "contributing_factors": [], "ruled_out": ruled_out,
            "confidence": confidence, "confidence_reason": reason,
            "remediation": [{"action": f"revert or fix commit {sha}" if sha else "investigate further by hand",
                             "when": "now"}]}
