"""Redaction of personal data and secrets in tool output: a table of cases, each also checked for
idempotence (redacting the result again changes nothing)."""

import pytest
from pydantic import ValidationError

from rca.agent.redaction import Redactor, luhn_ok
from rca.config import Settings

JWT = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkFubiJ9."
       "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c")
CASES = [
    # (input, expected)
    ("login failed for ann.lee+shop@example.co.uk", "login failed for [REDACTED:email]"),
    ("Authorization: Bearer abcDEF123456ghiJKL7890", "Authorization: Bearer [REDACTED:bearer]"),
    (f"Authorization: Bearer {JWT}", "Authorization: Bearer [REDACTED:jwt]"),
    (f"session={JWT}; path=/", "session=[REDACTED:jwt]; path=/"),
    ("card 4242 4242 4242 4242 declined", "card [REDACTED:card] declined"),
    ("card=4111-1111-1111-1111", "card=[REDACTED:card]"),
    ("pan 378282246310005 (amex)", "pan [REDACTED:card] (amex)"),
    ("order_id=1048 card=42421234 total=19.98", "order_id=1048 card=42421234 total=19.98"),  # not a card
    ("ts=1765470671123456 trace=4242424242424241", "ts=1765470671123456 trace=4242424242424241"),  # Luhn fails
    ("ANTHROPIC_API_KEY=sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz012345",
     "ANTHROPIC_API_KEY=[REDACTED:api_key]"),
    ("key sk-or-v1-0123456789abcdef0123456789abcdef in use", "key [REDACTED:api_key] in use"),
    ("token ghp_0123456789abcdefghijABCDEFGHIJ012345 expired", "token [REDACTED:api_key] expired"),
    ("aws AKIAIOSFODNN7EXAMPLE", "aws [REDACTED:api_key]"),
    ("stripe sk_live_51H8abcdefghijklmnop", "stripe [REDACTED:api_key]"),
    ("slack xoxb-123456789012-abcdefghij", "slack [REDACTED:api_key]"),
    ("google AIzaSyA-abcdefghijklmnopqrstuvwxyz01234", "google [REDACTED:api_key]"),
    ('{"password": "hunter2!", "user": "ann"}', '{"password": "[REDACTED:secret]", "user": "ann"}'),
    ("db_password=s3cr3t-value&host=db", "db_password=[REDACTED:secret]&host=db"),
    ("client_secret: 9f8e7d6c5b4a", "client_secret: [REDACTED:secret]"),
    ("postgresql://rca:topsecret@db:5432/rca", "postgresql://rca:[REDACTED:url_credentials]@db:5432/rca"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nabc\n-----END RSA PRIVATE KEY----- done",
     "[REDACTED:private_key] done"),
    ("KeyError: 'timeout_seconds'", "KeyError: 'timeout_seconds'"),  # code, not a secret
    ("timeout_s = 2.0  # seconds", "timeout_s = 2.0  # seconds"),
    ("GET /checkout 500 in 12ms", "GET /checkout 500 in 12ms"),
    ('{"input_tokens": 1234, "max_tokens": 4096}', '{"input_tokens": 1234, "max_tokens": 4096}'),
]


@pytest.mark.parametrize(("text", "expected"), CASES)
def test_redaction_table(text, expected):
    redactor = Redactor()
    once = redactor.redact(text)
    assert once == expected
    assert redactor.redact(once) == once  # idempotent


def test_the_table_is_big_enough():
    assert len(CASES) >= 15 and sum(a != b for a, b in CASES) >= 15


def test_nested_values_and_counts():
    redactor = Redactor()
    out = redactor.redact_value({"lines": ["mail bob@example.com", ("card 4242424242424242",)],
                                 "n": 3, "bob@example.com": None})
    assert out == {"lines": ["mail [REDACTED:email]", ("card [REDACTED:card]",)], "n": 3, "[REDACTED:email]": None}
    assert redactor.counts == {"email": 2, "card": 1}


def test_custom_patterns_from_settings():
    settings = Settings(_env_file=None, openrouter_api_key="test-key", redact_patterns=[r"cust-\d{6}"])
    redactor = Redactor.from_settings(settings)
    assert redactor.redact("customer cust-123456 churned") == "customer [REDACTED:custom] churned"
    with pytest.raises(ValidationError, match="not a valid regex"):
        Settings(_env_file=None, openrouter_api_key="test-key", redact_patterns=["(unclosed"])


def test_luhn():
    assert luhn_ok("4242424242424242") and not luhn_ok("4242424242424241")
