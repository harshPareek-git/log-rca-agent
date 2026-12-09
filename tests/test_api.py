"""API tests against the committed seed-42 fixture logs/app.log (first ERROR is line 131)."""
from fastapi.testclient import TestClient

from rca.api.factory import create_app
from rca.config import LOG_FILE, Settings
from rca.core import llm

# Explicit settings: no .env read, a fake key, so the tests run anywhere (CI, fresh clone).
TEST_SETTINGS = Settings(
    _env_file=None, env="test", openrouter_api_key="test-key", llm_model="fake-model", log_file=LOG_FILE
)
client = TestClient(create_app(TEST_SETTINGS))


def test_health():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_search_finds_first_db_timeout():
    response = client.get("/logs/search", params={"q": "TIMEOUT"})

    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 11
    first = body["matches"][0]
    assert first["line_no"] == 131
    assert "Charge failed order_id=3712: database timeout" in first["text"]


def test_rca_with_mocked_llm(monkeypatch):
    sent = {}

    def fake_complete(system, user, settings=None, max_tokens=4096):
        sent["user"] = user
        return llm.LLMReply(
            text='{"root_cause": "orders DB query timed out in charge_card",'
                 ' "evidence_line_numbers": [131, 136, 9999], "confidence": 0.9}',
            model="fake-model",
            tokens_in=0,
            tokens_out=0,
        )

    monkeypatch.setattr(llm, "complete", fake_complete)

    response = client.post("/rca", json={"start": "2026-12-07T14:25:00", "end": "2026-12-07T14:40:00"})

    assert response.status_code == 200
    body = response.json()
    assert body["root_cause"] == "orders DB query timed out in charge_card"
    assert body["confidence"] == 0.9
    # 9999 is not in the window, so it is dropped; the others map to the real log text.
    assert [e["line_no"] for e in body["evidence_lines"]] == [131, 136]
    assert "Charge failed order_id=3712" in body["evidence_lines"][0]["text"]
    assert body["evidence_lines"][1]["text"] == "Traceback (most recent call last):"
    # The model was sent numbered lines from the requested window.
    assert "131| 2026-12-07 14:32:06 ERROR [payment]" in sent["user"]
