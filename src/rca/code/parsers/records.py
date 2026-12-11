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

    def sort(self) -> "ParseResult":
        """Stable order, so the same input always gives identical output."""
        self.nodes.sort(key=lambda n: (n.path, n.start_line, n.kind, n.qualname))
        self.edges.sort(key=lambda e: (e.kind, e.src, e.dst))
        self.dropped = dict(sorted(self.dropped.items()))
        return self


def content_hash(text: str) -> str:
    """Short, stable hash of source text. Trailing whitespace is ignored."""
    normalized = "\n".join(line.rstrip() for line in text.splitlines())
    return hashlib.sha256(normalized.encode()).hexdigest()[:32]
