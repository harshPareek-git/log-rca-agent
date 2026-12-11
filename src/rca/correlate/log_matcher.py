"""Match a raw log line to the logger call that printed it, and so to the function.

    matcher = await load_matcher(driver, repo_id, sha)        # the release's LogStatements
    m = matcher.match("2026-12-11 09:20:01 ERROR [checkout] order_id=1001 Checkout failed")
    m.symbol, m.path, m.line, m.captures  # samples/shop/app.py::place_order, ..., ('1001',)

1. Parse the line: timestamp, level, logger and message, for the common formats (Python's
   "%(asctime)s %(levelname)s [%(name)s] %(message)s", Spring Boot's default, or just
   "<timestamp> LEVEL message"); otherwise the whole line is the message.
2. Prefilter on static words: an inverted index from each word of a template's literal text to
   the templates using it. Only templates all of whose words appear in the message are tried.
3. Regex: each candidate's pattern must match the whole message. The most specific match wins
   (most literal characters), then a matching logger name, then a matching level.

Only the first line of a multi-line entry (a traceback) is used.
"""

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from neo4j import AsyncDriver

from rca.graph import store

STATIC_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")  # as rca.code.logs extracts them
LEVELS = {"TRACE": "TRACE", "DEBUG": "DEBUG", "INFO": "INFO", "WARN": "WARNING", "WARNING": "WARNING",
          "ERROR": "ERROR", "SEVERE": "ERROR", "CRITICAL": "CRITICAL", "FATAL": "CRITICAL"}
FORMATS = [
    # 2026-12-11 09:20:01 ERROR [checkout] message   (Python logging, the shop)
    re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\s+"
               r"(?P<level>[A-Z]+)\s+\[(?P<logger>[^\]]+)\]\s(?P<msg>.*)$"),
    # 2026-12-11T09:20:01.123Z  INFO 1 --- [app] [main] o.s.s.p.PetController : message   (Spring Boot)
    re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2}T\S+)\s+(?P<level>[A-Z]+)\s+\d+\s+---\s+(?:\[[^\]]*\]\s+)+"
               r"(?P<logger>\S+)\s*:\s(?P<msg>.*)$"),
    # 2026-12-11 09:20:01,123 ERROR message   (anything with a timestamp and a level)
    re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\S+(?:\s\d{2}:\d{2}:\d{2}\S*)?)\s+(?P<level>[A-Z]+)\s+(?P<msg>.*)$"),
]


@dataclass(frozen=True)
class ParsedLine:
    message: str
    level: str | None = None
    logger: str | None = None
    timestamp: str | None = None


@dataclass(frozen=True)
class Template:
    regex: str
    static: tuple[str, ...]
    symbol: str  # qualname of the function that logs it
    path: str
    line: int
    level: str | None = None
    logger: str | None = None
    template: str = ""
    uid: str = ""
    pattern: re.Pattern[str] = field(init=False, repr=False, compare=False)
    specificity: int = field(init=False, compare=False)  # literal characters in the pattern

    def __post_init__(self) -> None:
        object.__setattr__(self, "pattern", re.compile(self.regex, re.DOTALL))
        literal = re.sub(r"\(\.\+\)", "", self.regex).replace("\\", "")
        object.__setattr__(self, "specificity", len(literal))


@dataclass(frozen=True)
class Match:
    template: Template
    captures: tuple[str, ...]
    parsed: ParsedLine
    ambiguous: bool  # another template matched as well and scored the same

    @property
    def symbol(self) -> str:
        return self.template.symbol

    @property
    def path(self) -> str:
        return self.template.path

    @property
    def line(self) -> int:
        return self.template.line


def parse_line(raw: str) -> ParsedLine:
    first = raw.split("\n", 1)[0].rstrip("\r")
    for fmt in FORMATS:
        m = fmt.match(first)
        if m and m.group("level") in LEVELS:
            groups = m.groupdict()
            return ParsedLine(message=groups["msg"], level=LEVELS[groups["level"]], logger=groups.get("logger"),
                              timestamp=groups["ts"])
    return ParsedLine(message=first)


class LogMatcher:
    def __init__(self, templates: Iterable[Template]) -> None:
        self.templates = list(templates)
        self._by_word: dict[str, list[int]] = defaultdict(list)
        self._wordless: list[int] = []  # no static words: always candidates
        for i, t in enumerate(self.templates):
            if t.static:
                for word in set(t.static):
                    self._by_word[word].append(i)
            else:
                self._wordless.append(i)

    def candidates(self, message: str) -> list[Template]:
        """Templates whose static words all occur in the message."""
        words = set(STATIC_WORD.findall(message))
        hits: dict[int, int] = defaultdict(int)
        for word in words:
            for i in self._by_word.get(word, ()):
                hits[i] += 1
        found = [i for i, n in hits.items() if n == len(set(self.templates[i].static))]
        return [self.templates[i] for i in sorted(found + self._wordless)]

    def match(self, raw: str) -> Match | None:
        parsed = parse_line(raw)
        scored = []
        for t in self.candidates(parsed.message):
            m = t.pattern.fullmatch(parsed.message)
            if m is None and parsed.level is None:  # unknown format: the message may sit inside the line
                m = t.pattern.search(parsed.message)
            if m is None:
                continue
            score = (t.specificity, parsed.logger is not None and parsed.logger == t.logger,
                     parsed.level is not None and parsed.level == t.level)
            scored.append((score, t, m.groups()))
        if not scored:
            return None
        scored.sort(key=lambda s: s[0], reverse=True)
        best_score, best, captures = scored[0]
        ambiguous = len(scored) > 1 and scored[1][0] == best_score and scored[1][1].symbol != best.symbol
        return Match(template=best, captures=tuple(captures), parsed=parsed, ambiguous=ambiguous)

    def match_many(self, lines: Iterable[str]) -> list[Match | None]:
        return [self.match(line) for line in lines]


def templates_from_rows(rows: Iterable[dict[str, Any]]) -> list[Template]:
    """store.release_logs() rows -> templates."""
    return [Template(regex=r["regex"], static=tuple(r.get("static") or ()), symbol=r["symbol"], path=r["path"],
                     line=int(r["line"]), level=r.get("level"), logger=r.get("logger"),
                     template=r.get("template", ""), uid=r.get("uid", "")) for r in rows]


async def load_matcher(driver: AsyncDriver, repo_id: str, sha: str) -> LogMatcher:
    """A matcher over every log statement of one release in the graph."""
    return LogMatcher(templates_from_rows(await store.release_logs(driver, repo_id, sha)))
