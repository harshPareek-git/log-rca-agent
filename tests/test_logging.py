"""Structured logging: one request -> JSON lines that share the request_id in X-Request-ID."""
import json

import pytest
from fastapi.testclient import TestClient

from rca.api.factory import create_app
from rca.config import LOG_FILE, Settings
from rca.core import llm

SETTINGS = Settings(_env_file=None, openrouter_api_key="test-key", log_file=LOG_FILE)
VALID_REPLY = '{"root_cause": "orders DB timeout", "evidence_line_numbers": [131], "confidence": 0.9}'


@pytest.fixture
def client():
    # Build the app inside the test so its logging writes to pytest's captured stdout.
    return TestClient(create_app(SETTINGS))


def json_lines(captured_out):
    """Every stdout line parsed as JSON; fails the test if any line isn't JSON."""
    return [json.loads(line) for line in captured_out.splitlines() if line.strip()]


def test_rca_request_logs_share_request_id(client, capsys, monkeypatch):
    replies = iter(["not json", VALID_REPLY])  # first attempt rejected, second ok
    monkeypatch.setattr(
        llm, "complete", lambda *a, **k: llm.LLMReply(next(replies), "fake-model", 100, 20)
    )
    capsys.readouterr()  # drop anything logged while building the app

    response = client.post("/rca", json={"start": "2026-12-07T14:25:00", "end": "2026-12-07T14:40:00"})

    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    lines = json_lines(capsys.readouterr().out)
    assert {line.get("request_id") for line in lines} == {request_id}
    assert [line["event"] for line in lines] == [
        "request started",
        "rca window read",
        "llm attempt failed",
        "llm attempt ok",
        "request finished",
    ]
    assert lines[-1]["status"] == 200
    assert lines[3]["model"] == "fake-model" and lines[3]["tokens_in"] == 100


def test_safe_incoming_request_id_is_reused(client, capsys):
    capsys.readouterr()

    response = client.get("/health", headers={"X-Request-ID": "gateway-42"})

    assert response.headers["X-Request-ID"] == "gateway-42"
    assert {line["request_id"] for line in json_lines(capsys.readouterr().out)} == {"gateway-42"}


def test_unsafe_incoming_request_id_is_replaced(client):
    response = client.get("/health", headers={"X-Request-ID": "x" * 65})

    assert response.headers["X-Request-ID"] != "x" * 65
    assert len(response.headers["X-Request-ID"]) == 32  # a fresh uuid4 hex
