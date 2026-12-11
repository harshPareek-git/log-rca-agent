"""Redact personal data and secrets from anything a tool returns, before the model (or the
evidence store) sees it.

    redactor = Redactor.from_settings(settings)
    redactor.redact("login failed for ann@example.com")   # 'login failed for [REDACTED:email]'
    redactor.redact_value({"lines": [...]})               # every string inside, recursively

Each finding is replaced by `[REDACTED:<kind>]`. No rule matches a placeholder, so redacting
twice changes nothing (idempotent). Card numbers are only redacted when they pass the Luhn check,
so order ids and timestamps survive. Extra rules come from settings (`redact_patterns`): each one
is a regex and every match becomes `[REDACTED:custom]`.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from rca.config import Settings

PLACEHOLDER = "[REDACTED:{}]"
SECRET_NAMES = (r"(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|access[_-]?key|private[_-]?key"
                r"|token|auth[_-]?token|session[_-]?id|cookie)")


def luhn_ok(digits: str) -> bool:
    total, double = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if double:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        double = not double
    return total % 10 == 0


@dataclass(frozen=True)
class Rule:
    kind: str
    pattern: re.Pattern[str]
    group: int | str = 0  # the part of the match to replace
    check: Callable[[str], bool] | None = None  # the match is only redacted if this says so


def _card(text: str) -> bool:
    digits = re.sub(r"[ -]", "", text)
    return 13 <= len(digits) <= 19 and luhn_ok(digits)


# Order matters: the specific shapes first, so a JWT inside "Bearer ..." is reported as a JWT.
RULES: list[Rule] = [
    Rule("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
                                   re.DOTALL)),
    Rule("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")),
    Rule("api_key", re.compile(
        r"\b(?:sk-ant-[A-Za-z0-9_-]{20,}|sk-(?:proj-|or-v1-)?[A-Za-z0-9_-]{20,}|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"
        r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|xox[abprs]-[A-Za-z0-9-]{10,}"
        r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,})")),
    Rule("bearer", re.compile(r"(?i)\b(?:bearer|token|basic)\s+(?!\[REDACTED)([A-Za-z0-9._~+/=-]{16,})"), group=1),
    Rule("url_credentials", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@\[]+:(?!\[REDACTED)([^@\s/]+)@"), group=1),
    Rule("secret", re.compile(
        r"(?i)[\"']?\b[\w.-]*?" + SECRET_NAMES + r"[\"']?\s*[:=]\s*[\"']?(?!\[REDACTED)([^\s\"',;&}]{4,})"), group=1),
    Rule("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
    Rule("card", re.compile(r"(?<![\d.-])\d(?:[ -]?\d){12,18}(?![\d.-])"), check=_card),
]


@dataclass
class Redactor:
    rules: list[Rule] = field(default_factory=lambda: list(RULES))
    counts: Counter[str] = field(default_factory=Counter)  # what was redacted so far, by kind

    @classmethod
    def from_settings(cls, settings: Settings) -> "Redactor":
        return cls.with_patterns(settings.redact_patterns)

    @classmethod
    def with_patterns(cls, patterns: Iterable[str]) -> "Redactor":
        extra = [Rule("custom", re.compile(p)) for p in patterns]
        return cls(rules=list(RULES) + extra)

    def redact(self, text: str) -> str:
        for rule in self.rules:
            text = rule.pattern.sub(partial(self._replace, rule=rule), text)
        return text

    def _replace(self, match: re.Match[str], rule: Rule) -> str:
        found = match.group(rule.group)
        if found is None or found.startswith("[REDACTED:") or (rule.check is not None and not rule.check(found)):
            return match.group(0)
        self.counts[rule.kind] += 1
        start, end = match.span(rule.group)
        whole_start = match.start()
        text = match.group(0)
        return text[:start - whole_start] + PLACEHOLDER.format(rule.kind) + text[end - whole_start:]

    def redact_value(self, value: Any) -> Any:
        """Strings anywhere inside dicts, lists and tuples (keys too); other values unchanged."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {self.redact(k) if isinstance(k, str) else k: self.redact_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self.redact_value(v) for v in value)
        return value
