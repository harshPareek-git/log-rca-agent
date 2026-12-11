"""Parsers turn a repo checkout into normalized graph records (see records.py).

The rest of the app only sees NodeRecord / EdgeRecord with our own kinds and repo-relative
paths, never a parser's own format, so the parser can be swapped (docs/adr/0001-parser.md).
"""

from rca.code.parsers.base import Parser, ParserError
from rca.code.parsers.crg import CrgParser
from rca.code.parsers.records import EdgeRecord, NodeRecord, ParseResult, Provenance, RelKind, SymbolKind

__all__ = [
    "CrgParser", "EdgeRecord", "NodeRecord", "ParseResult", "Parser", "ParserError", "Provenance", "RelKind",
    "SymbolKind",
]
