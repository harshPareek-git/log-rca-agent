"""The Parser interface."""

from pathlib import Path
from typing import Protocol

from rca.code.parsers.records import ParseResult


class ParserError(Exception):
    """The parser failed or produced output we can't trust (e.g. an unknown schema version)."""


class Parser(Protocol):
    name: str

    def parse(self, checkout: Path, subdir: str | None = None) -> ParseResult:
        """Parse checkout/subdir (or the whole checkout). Paths in the result are relative to
        `checkout`, so they match `git show <sha>:<path>`."""
        ...
