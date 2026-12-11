"""The normalized graph records every parser produces."""

import hashlib
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class SymbolKind(StrEnum):
    FILE = "file"
    CLASS = "class"  # also interfaces, enums, records, structs
    FUNCTION = "function"  # functions and methods
    TEST = "test"  # a test function
    ENDPOINT = "endpoint"  # an HTTP route a handler serves, e.g. "GET /owners/{id}"
    CONFIG = "config"  # a config property, e.g. spring.datasource.url


class RelKind(StrEnum):
    CONTAINS = "CONTAINS"  # file -> class/function, class -> method
    IMPORTS = "IMPORTS"  # file -> file
    CALLS = "CALLS"  # function -> function/class (a constructor call)
    INHERITS = "INHERITS"  # class -> class (extends / implements)
    INJECTS = "INJECTS"  # class -> class it gets injected (DI)
    HANDLES = "HANDLES"  # handler function -> endpoint
    TESTED_BY = "TESTED_BY"  # code -> test that exercises it
    DEPENDS_ON_CONFIG = "DEPENDS_ON_CONFIG"  # code -> config property


class Provenance(StrEnum):
    """Where an edge came from. Shown with every edge so a user can judge how far to trust it."""

    PARSED = "parsed"  # read directly from the code by the parser
    INFERRED = "inferred"  # guessed by a heuristic (e.g. an ambiguous call, a detected HTTP link)
    CURATED = "curated"  # written by a person (overlay.yaml)


class InterfaceKind(StrEnum):
    """Things services talk through. Shared by all repos: that is where two services meet."""

    HTTP_ROUTE = "HttpRoute"  # uid "http:POST /orders/{}"
    TOPIC = "Topic"  # uid "topic:orders.created"
    DATABASE = "Database"  # uid "db:petclinic"


class LinkKind(StrEnum):
    """Code <-> interface relationships. Each points the way a request or data flows, so a call
    chain across services is one directed path: caller -CALLS_HTTP-> route -HANDLED_BY-> handler."""

    CALLS_HTTP = "CALLS_HTTP"  # symbol -> HttpRoute
    HANDLED_BY = "HANDLED_BY"  # HttpRoute -> handler symbol
    PRODUCES = "PRODUCES"  # symbol -> Topic
    CONSUMED_BY = "CONSUMED_BY"  # Topic -> consumer symbol
    READS = "READS"  # symbol -> Database
    WRITES = "WRITES"  # symbol -> Database

    @property
    def inbound(self) -> bool:
        """True when the relationship goes from the interface to the symbol."""
        return self in (LinkKind.HANDLED_BY, LinkKind.CONSUMED_BY)


@dataclass(frozen=True, slots=True)
class InterfaceRecord:
    kind: InterfaceKind
    uid: str
    name: str  # "POST /orders/{}", "orders.created", "petclinic"


@dataclass(frozen=True, slots=True)
class LinkRecord:
    kind: LinkKind
    symbol: str  # qualname of the code side
    interface: str  # InterfaceRecord.uid
    confidence: float
    provenance: Provenance
    evidence: str  # why we think so, e.g. 'httpx.post(f"{INVENTORY}/reserve") at app.py:42'


@dataclass(frozen=True, slots=True)
class NodeRecord:
    kind: SymbolKind
    qualname: str  # unique within a repo, e.g. "samples/shop/app.py::charge_card"
    path: str  # file, relative to the repo root, "/" separators
    start_line: int  # 1-based, includes decorators/annotations where the parser allows
    end_line: int
    content_hash: str  # of the symbol's source text: equal hash = unchanged code, wherever it moved
    language: str | None = None
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EdgeRecord:
    kind: RelKind
    src: str  # qualname
    dst: str  # qualname
    confidence: float  # 1.0 certain; lower when the parser had to guess the target
    provenance: Provenance = Provenance.PARSED
    lines: tuple[int, ...] = ()  # where in src's file the relation appears (e.g. each call site)


@dataclass(frozen=True, slots=True)
class LogStatementRecord:
    """One logger call: what it prints, as a template and as a regex that matches the message."""

    symbol: str  # qualname of the function that logs (or the file, for module-level calls)
    path: str
    line: int
    level: str  # DEBUG, INFO, WARNING, ERROR, CRITICAL (Java WARN -> WARNING, TRACE kept)
    template: str  # as written, e.g. "payment failed for %s" or "payment failed for {}"
    regex: str  # matches the formatted message, e.g. "payment failed for (.+)"
    static: tuple[str, ...]  # literal words in the template, for a cheap prefilter
    logger: str | None  # the logger's name when we can see it ("payment"), else None
    language: str

    @property
    def key(self) -> str:
        """Stable across releases while the function, level and message stay the same."""
        return f"{self.symbol}|{self.level}|{self.template}"


@dataclass
class ParseResult:
    parser: str  # e.g. "code-review-graph 2.4.0"
    nodes: list[NodeRecord]
    edges: list[EdgeRecord]
    # What the parser saw but we left out, e.g. {"unresolved CALLS": 68, "external IMPORTS": 7}
    dropped: dict[str, int] = field(default_factory=dict)
    # Files the parser actually (re)parsed this run, when it reports it: all of them for a full
    # build, only the changed ones for an incremental update.
    parsed_files: int | None = None
    # Cross-service links, filled by rca.code.links after parsing.
    interfaces: list[InterfaceRecord] = field(default_factory=list)
    links: list[LinkRecord] = field(default_factory=list)
    # Logger calls, filled by rca.code.logs after parsing.
    log_statements: list[LogStatementRecord] = field(default_factory=list)

    def sort(self) -> "ParseResult":
        """Stable order, so the same input always gives identical output."""
        self.nodes.sort(key=lambda n: (n.path, n.start_line, n.kind, n.qualname))
        self.edges.sort(key=lambda e: (e.kind, e.src, e.dst))
        self.dropped = dict(sorted(self.dropped.items()))
        self.interfaces.sort(key=lambda i: i.uid)
        self.links.sort(key=lambda link: (link.kind, link.symbol, link.interface))
        self.log_statements.sort(key=lambda s: (s.path, s.line, s.key))
        return self


def content_hash(text: str) -> str:
    """Short, stable hash of source text. Trailing whitespace is ignored."""
    normalized = "\n".join(line.rstrip() for line in text.splitlines())
    return hashlib.sha256(normalized.encode()).hexdigest()[:32]
