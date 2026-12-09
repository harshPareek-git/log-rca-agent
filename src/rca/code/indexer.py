"""Walk a repository and turn its Python files into code-graph node records.

Pure: reads files, touches no database. rca.db.graph stores the records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from rca.code.kinds import NodeKind
from rca.code.outline import iter_python_files, outline_source


@dataclass(frozen=True, slots=True)
class NodeRecord:
    kind: NodeKind
    qualname: str  # module-qualified, e.g. "app.Cart.add"
    path: str  # relative to the repo root, "/" separators
    start_line: int
    end_line: int
    attrs: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[NodeKind, str]:
        """What identifies the node within one (repo, sha)."""
        return (self.kind, self.qualname)


def module_name(rel_path: PurePosixPath) -> str:
    """'pkg/mod.py' -> 'pkg.mod', 'pkg/__init__.py' -> 'pkg', 'app.py' -> 'app'."""
    parts = list(rel_path.with_suffix("").parts)
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


def _line_count(source: str) -> int:
    return max(1, len(source.splitlines()))


def index_file(path: Path, root: Path) -> list[NodeRecord]:
    """The module node for one file, then its classes and functions in file order.

    A file that can't be parsed still gets its module node, with the error in attrs, so it
    shows up in the graph instead of silently disappearing.
    """
    rel = PurePosixPath(path.relative_to(root).as_posix())
    module = module_name(rel)
    module_attrs: dict[str, Any] = {}
    if rel.name == "__init__.py":
        module_attrs["package"] = True

    try:
        source = path.read_text(encoding="utf-8")
        symbols = outline_source(source, filename=str(rel))
    except (SyntaxError, ValueError) as e:  # ValueError: bad encoding or NUL bytes
        lineno = getattr(e, "lineno", None)
        where = f" (line {lineno})" if lineno else ""
        module_attrs["parse_error"] = f"{type(e).__name__}: {getattr(e, 'msg', e)}{where}"
        try:
            line_count = _line_count(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            line_count = 1
        return [NodeRecord(NodeKind.MODULE, module, str(rel), 1, line_count, module_attrs)]

    records = [NodeRecord(NodeKind.MODULE, module, str(rel), 1, _line_count(source), module_attrs)]
    for s in symbols:
        qualname = f"{module}.{s.name}"
        if s.kind == "class":
            records.append(NodeRecord(NodeKind.CLASS, qualname, str(rel), s.start, s.end))
        else:
            attrs = {"method": s.kind == "method", "async": s.is_async}
            records.append(NodeRecord(NodeKind.FUNCTION, qualname, str(rel), s.start, s.end, attrs))
    return records


def _dedupe(records: list[NodeRecord]) -> list[NodeRecord]:
    """Give repeated (kind, qualname) pairs a '#2', '#3' suffix.

    Python allows redefining a name (a @property and its @x.setter, an if/else defining the
    same function twice, pkg.py next to pkg/__init__.py). All definitions matter for an RCA,
    but the database needs a unique key per node.
    """
    seen: dict[tuple[NodeKind, str], int] = {}
    out: list[NodeRecord] = []
    for r in records:
        n = seen.get(r.key, 0) + 1
        seen[r.key] = n
        if n == 1:
            out.append(r)
        else:
            attrs = {**r.attrs, "duplicate_of": r.qualname}
            out.append(NodeRecord(r.kind, f"{r.qualname}#{n}", r.path, r.start_line, r.end_line, attrs))
    return out


def index_repo(root: Path) -> list[NodeRecord]:
    """Node records for every Python file under root, in path order, with unique keys."""
    root = root.resolve()
    if not root.is_dir():
        raise NotADirectoryError(root)
    records: list[NodeRecord] = []
    for path in iter_python_files(root):
        records.extend(index_file(path, root))
    return _dedupe(records)
