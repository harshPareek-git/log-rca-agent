"""List the functions, classes and methods in Python source with their line ranges.

Run as a script:  uv run python -m rca.code.outline samples/shop
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Kind = Literal["function", "class", "method"]
FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class Symbol:
    kind: Kind
    name: str  # qualified within the file, e.g. "Cart.add"
    start: int  # first line, including decorators (1-based)
    end: int  # last line (inclusive)
    is_async: bool = False


def _start_line(node: FunctionNode | ast.ClassDef) -> int:
    return min([node.lineno, *(d.lineno for d in node.decorator_list)])


class _Collector(ast.NodeVisitor):
    """Collect top-level functions, classes, and the methods of those classes.

    Functions nested inside functions are skipped: they are implementation detail
    of their parent, whose line range already covers them.
    """

    def __init__(self) -> None:
        self.symbols: list[Symbol] = []
        self._class_stack: list[str] = []

    def _add(self, kind: Kind, node: FunctionNode | ast.ClassDef) -> None:
        name = ".".join([*self._class_stack, node.name])
        end = node.end_lineno if node.end_lineno is not None else node.lineno
        is_async = isinstance(node, ast.AsyncFunctionDef)
        self.symbols.append(Symbol(kind, name, _start_line(node), end, is_async))

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._add("class", node)
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()

    def _visit_function(self, node: FunctionNode) -> None:
        self._add("method" if self._class_stack else "function", node)
        # Do not descend: inner functions/classes are not part of the outline.

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function


def outline_source(source: str, filename: str = "<string>") -> list[Symbol]:
    """Parse source and return its symbols in file order. Raises SyntaxError."""
    collector = _Collector()
    collector.visit(ast.parse(source, filename=filename))
    return collector.symbols


def outline_file(path: Path) -> list[Symbol]:
    return outline_source(path.read_text(encoding="utf-8"), filename=str(path))


SKIP_DIRS = frozenset({"__pycache__", "node_modules", "site-packages", "venv"})


def iter_python_files(root: Path) -> Iterator[Path]:
    """Yield .py files under root in sorted order, skipping hidden, cache and venv directories.

    Only the part of each path below root is checked, so a root that itself sits inside a
    hidden directory (e.g. ~/.cache/repo) still works.
    """
    if root.is_file():
        yield root
        return
    for path in sorted(root.rglob("*.py")):
        dirs = path.relative_to(root).parts[:-1]
        if not any(d.startswith(".") or d in SKIP_DIRS for d in dirs):
            yield path


def format_symbol(symbol: Symbol) -> str:
    kind = f"async {symbol.kind}" if symbol.is_async else symbol.kind
    return f"  {symbol.start:>5}-{symbol.end:<5} {kind:<14} {symbol.name}"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m rca.code.outline <file-or-directory>", file=sys.stderr)
        return 2
    root = Path(args[0])
    if not root.exists():
        print(f"error: {root} does not exist", file=sys.stderr)
        return 2

    status = 0
    for path in iter_python_files(root):
        print(path)
        try:
            symbols = outline_file(path)
        except SyntaxError as e:
            print(f"  syntax error at line {e.lineno}: {e.msg}")
            status = 1
            continue
        for symbol in symbols:
            print(format_symbol(symbol))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
