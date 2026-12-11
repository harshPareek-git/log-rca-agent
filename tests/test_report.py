"""The RCAReport schema and the citation validator."""

import json

from rca.agent.report import RCAReport, check_citations, parse_report, report_format, revision_request

SHA = "f590dc1c34b7a64b8b0fd531712c60eea5af07ea"
EVIDENCE = {
    "E1": "[E1] search_logs\n... KeyError: 'timeout_seconds' ...",
    "E2": "[E2] get_symbol\n{\"lines\": [\"def charge_card(order_id, amount, card):\"]}",
    "E3": f"[E3] changes_between\n{{\"commits\": [{{\"sha\": \"{SHA}\"}}]}}",
}


def report(**changes) -> dict:
    data = {
        "summary": {"text": "Checkout fails since shop-v2.", "evidence": ["E1"]},
        "impact": {"text": "Every checkout returns 500.", "evidence": ["E1"]},
        "timeline": [{"time": "2026-12-11T17:21:39Z", "event": "v2 rolled out", "evidence": ["E3"]}],
        "root_cause": {"summary": "charge_card reads a renamed key", "commit": SHA[:7],
                       "function": "samples/shop/app.py::charge_card", "path": "samples/shop/app.py", "line": 79,
                       "evidence": ["E2", "E3"]},
        "contributing_factors": [{"text": "No test covers the payment config.", "evidence": ["E2"]}],
        "ruled_out": [{"hypothesis": "config change", "reason": "errors began before it", "evidence": ["E1"]}],
        "confidence": "high", "confidence_reason": "the diff and the traceback agree",
        "remediation": [{"action": "roll back to shop-v1", "when": "now"}],
    }
    for key, value in changes.items():
        if "." in key:
            outer, inner = key.split(".")
            data[outer] = {**data[outer], inner: value}
        else:
            data[key] = value
    return data


def problems(**changes) -> list[str]:
    parsed, errors = parse_report(json.dumps(report(**changes)))
    assert parsed is not None, errors
    return check_citations(parsed, EVIDENCE)


def test_a_fully_cited_report_is_valid_and_names_the_commit():
    parsed = RCAReport.model_validate(report())
    assert check_citations(parsed, EVIDENCE) == [] and parsed.root_cause.commit == "f590dc1"


def test_a_claim_citing_a_fake_id_is_rejected():
    assert problems(**{"impact.evidence": ["E1", "E99"]}) == [
        "impact cites E99, which does not exist (the evidence is E1, E2, E3)"]
    assert problems(**{"summary.evidence": ["log line 4"]}) == [
        "summary cites 'log line 4', which is not an evidence id (they look like E3)"]


def test_claims_must_cite_something():
    assert problems(contributing_factors=[{"text": "bad luck", "evidence": []}]) == [
        "contributing_factors[0] cites no evidence"]


def test_the_root_cause_commit_and_function_must_be_in_cited_evidence():
    assert problems(**{"root_cause.evidence": ["E2"]}) == [
        "root_cause.commit f590dc1 does not appear in the evidence root_cause cites"]
    assert problems(**{"root_cause.commit": "deadbeef"}) == [
        "root_cause.commit deadbeef does not appear in the evidence root_cause cites"]
    assert problems(**{"root_cause.commit": "HEAD~1"}) == ["root_cause.commit 'HEAD~1' is not a commit sha"]
    assert problems(**{"root_cause.function": "app.refund_order"}) == [
        "root_cause.function app.refund_order does not appear in the evidence root_cause cites"]
    assert problems(**{"root_cause.commit": None, "root_cause.function": None}) == []  # unknown is allowed


def test_malformed_json_is_reported_field_by_field():
    parsed, errors = parse_report(json.dumps(report(confidence="certain")))
    assert parsed is None and errors and errors[0].startswith("confidence:")
    assert parse_report("not json")[0] is None


def test_the_structured_output_format_is_strict():
    fmt = report_format()
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert set(fmt["schema"]["required"]) == set(RCAReport.model_fields)
    assert "- impact cites E99" in revision_request(["impact cites E99"])
