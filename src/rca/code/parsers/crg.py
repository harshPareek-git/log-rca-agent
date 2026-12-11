"""code-review-graph (crg) adapter: run crg on a checkout, read its graph.db, and convert it
to our records. Decision and caveats: docs/adr/0001-parser.md.

crg is a separate pinned tool (`uv tool install code-review-graph==2.4.0`), run as a subprocess,
so its dependencies never mix with ours. Its database lives in `data_dir`, outside the checkout.
What we change on the way:
- absolute paths -> paths relative to the checkout (crg stores the absolute path of the root);
- calls crg could not resolve are dropped and only counted; ambiguous ones keep confidence < 1;
- crg's kinds -> SymbolKind / RelKind; YAML/JSON paths and doc sections are left out;
- Python: start lines include decorators, and FastAPI routes become endpoints (python_extras).
"""

import functools
import json
import re
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from rca.code.parsers import python_extras
from rca.code.parsers.base import ParserError
from rca.code.parsers.records import (
    EdgeRecord,
    NodeRecord,
    ParseResult,
    Provenance,
    RelKind,
    SymbolKind,
    content_hash,
)

SUPPORTED_SCHEMA = "15"
NODE_KINDS = {
    "File": SymbolKind.FILE,
    "Class": SymbolKind.CLASS,
    "Function": SymbolKind.FUNCTION,
    "Test": SymbolKind.TEST,
    "Endpoint": SymbolKind.ENDPOINT,
    "ConfigProperty": SymbolKind.CONFIG,
}
EDGE_KINDS = {
    "CONTAINS": RelKind.CONTAINS,
    "IMPORTS_FROM": RelKind.IMPORTS,
    "CALLS": RelKind.CALLS,
    "INHERITS": RelKind.INHERITS,
    "INJECTS": RelKind.INJECTS,
    "HANDLES": RelKind.HANDLES,
    "TESTED_BY": RelKind.TESTED_BY,
    "DEPENDS_ON_CONFIG": RelKind.DEPENDS_ON_CONFIG,
}
CODE_KINDS = {SymbolKind.CLASS, SymbolKind.FUNCTION, SymbolKind.TEST}
NAME_RESOLVED_CONFIDENCE = 0.8  # target found by a unique simple-name match, not by the parser
GENERICS = re.compile(r"<.*>$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
# "Full build: 2 files, ..." / "Incremental: 1 files updated, ..."
PARSED_FILES_RE = re.compile(r"(?:Full build|Incremental): (\d+) files?", re.IGNORECASE)


class CrgParser:
    name = "code-review-graph"

    def __init__(self, data_dir: Path, bin: str = "code-review-graph", timeout: float = 1800) -> None:
        self.data_dir = data_dir  # crg's graph.db for this repo; reused by incremental updates
        self.bin = bin
        self.timeout = timeout

    @functools.cached_property
    def version(self) -> str:
        return self._run("--version").strip().rsplit(" ", 1)[-1]

    def parse(self, checkout: Path, subdir: str | None = None, *, base_sha: str | None = None) -> ParseResult:
        """Full build; or, with base_sha (the commit data_dir's graph.db was last built at), an
        incremental update that re-parses only the files changed since base_sha."""
        root = _parse_root(checkout, subdir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if base_sha is not None and (self.data_dir / "graph.db").exists():
            if not SHA_RE.match(base_sha):
                raise ParserError(f"base_sha must be a full commit sha, got {base_sha!r}")
            out = self._run("update", "--base", base_sha, "--repo", str(root), "--data-dir", str(self.data_dir),
                            "--skip-flows")
        else:
            out = self._run("build", "--repo", str(root), "--data-dir", str(self.data_dir), "--skip-flows")
        result = self.read(checkout, subdir)
        reported = PARSED_FILES_RE.search(out)
        result.parsed_files = int(reported.group(1)) if reported else None
        return result

    def read(self, checkout: Path, subdir: str | None = None) -> ParseResult:
        """Convert the graph.db already in data_dir (from a build of checkout/subdir)."""
        db = self.data_dir / "graph.db"
        if not db.exists():
            raise ParserError(f"no graph.db in {self.data_dir}")
        with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            meta = dict(con.execute("SELECT key, value FROM metadata").fetchall())
            if meta.get("schema_version") != SUPPORTED_SCHEMA:
                raise ParserError(f"crg schema_version {meta.get('schema_version')!r}, expected {SUPPORTED_SCHEMA}; "
                                  "check the pinned code-review-graph version")
            if meta.get("build_state", "complete") != "complete":
                raise ParserError(f"crg build_state is {meta.get('build_state')!r}")
            nodes = con.execute("SELECT * FROM nodes ORDER BY id").fetchall()
            edges = con.execute("SELECT * FROM edges ORDER BY id").fetchall()
        converter = _Converter(checkout, subdir, meta["repo_root"])
        return converter.convert(nodes, edges, f"{self.name} {self.version}")

    def _run(self, *args: str) -> str:
        try:
            proc = subprocess.run([self.bin, *args], capture_output=True, text=True, timeout=self.timeout,
                                  check=False)
        except FileNotFoundError:
            raise ParserError(f"{self.bin} not found; install it: uv tool install code-review-graph==2.4.0") from None
        except subprocess.TimeoutExpired:
            raise ParserError(f"code-review-graph {args[0]} timed out after {self.timeout:.0f}s") from None
        if proc.returncode != 0:
            raise ParserError(f"code-review-graph {args[0]} failed: {(proc.stderr or proc.stdout).strip()[-2000:]}")
        return proc.stdout


def _parse_root(checkout: Path, subdir: str | None) -> Path:
    checkout = checkout.resolve()
    root = (checkout / subdir).resolve() if subdir else checkout
    if not root.is_relative_to(checkout):
        raise ParserError(f"subdir {subdir!r} is outside the checkout")
    if not root.is_dir():
        raise ParserError(f"{subdir!r} is not a folder in the checkout")
    return root


class _Converter:
    def __init__(self, checkout: Path, subdir: str | None, crg_root: str) -> None:
        self.checkout = checkout.resolve()
        self.crg_prefix = crg_root.rstrip("/") + "/"
        self.rel_prefix = f"{subdir.strip('/')}/" if subdir else ""
        self.dropped: Counter[str] = Counter()
        self._texts: dict[str, list[str]] = {}

    def rel(self, value: str) -> str:
        """crg's absolute path or qualified name -> relative to the checkout. Values outside the
        root (library names like "logging") come back unchanged."""
        if value.startswith(self.crg_prefix):
            return self.rel_prefix + value[len(self.crg_prefix):]
        return value

    def lines(self, path: str) -> list[str]:
        if path not in self._texts:
            try:
                text = (self.checkout / path).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            self._texts[path] = text.splitlines()
        return self._texts[path]

    def convert(self, rows: list[sqlite3.Row], edge_rows: list[sqlite3.Row], parser: str) -> ParseResult:
        # crg names an endpoint "<handler>@GetMapping[0:0] GET /x"; ours is "<handler>@GET /x".
        handler_of = {self.rel(e["target_qualified"]): self.rel(e["source_qualified"])
                      for e in edge_rows if e["kind"] == "HANDLES"}
        renamed: dict[str, str] = {}
        nodes: dict[str, NodeRecord] = {}
        skipped: set[str] = set()
        for row in rows:
            node = self._node(row, handler_of)
            if node is None:
                skipped.add(self.rel(row["qualified_name"]))
                continue
            renamed[self.rel(row["qualified_name"])] = node.qualname
            if node.qualname in nodes:
                self.dropped["duplicate qualname"] += 1
                continue
            nodes[node.qualname] = node

        edges: dict[tuple[RelKind, str, str], EdgeRecord] = {}
        resolver = _NameResolver(nodes.values())
        for row in edge_rows:
            kind = EDGE_KINDS.get(row["kind"])
            if kind is None:
                self.dropped[f"skipped edge {row['kind']}"] += 1
                continue
            if row["confidence_tier"] == "UNRESOLVED":
                self.dropped[f"unresolved {kind}"] += 1
                continue
            src = renamed.get(self.rel(row["source_qualified"]), self.rel(row["source_qualified"]))
            dst = renamed.get(self.rel(row["target_qualified"]), self.rel(row["target_qualified"]))
            if src in skipped or dst in skipped:
                self.dropped[f"skipped-node {kind}"] += 1  # e.g. a file CONTAINS a YAML path
                continue
            confidence = min(max(float(row["confidence"] if row["confidence"] is not None else 1.0), 0.0), 1.0)
            targets = [(dst, confidence)] if dst in nodes else resolver.resolve(kind, dst, _json(row["extra"]), src)
            if src not in nodes or not targets:
                self.dropped[f"external {kind}"] += 1  # e.g. an import of a library module
                continue
            line = (row["line"],) if row["line"] else ()
            for target, target_confidence in targets:
                self._add_edge(edges, EdgeRecord(kind, src, target, min(confidence, target_confidence),
                                                 Provenance.PARSED, line))

        self._python_extras(nodes, edges)
        return ParseResult(parser, list(nodes.values()), list(edges.values()), dict(self.dropped)).sort()

    def _node(self, row: sqlite3.Row, handler_of: dict[str, str]) -> NodeRecord | None:
        kind = NODE_KINDS.get(row["kind"])
        if kind is None:
            self.dropped[f"skipped node {row['kind']}"] += 1
            return None
        if kind is SymbolKind.FUNCTION and row["is_test"]:
            kind = SymbolKind.TEST
        path = self.rel(row["file_path"])
        qualname = self.rel(row["qualified_name"])
        lines = self.lines(path)
        start = row["line_start"] or 1
        end = max(row["line_end"] or len(lines) or 1, start)
        if kind is SymbolKind.FILE:
            start, end = 1, max(len(lines), 1)
        attrs: dict[str, Any] = {}
        if row["signature"] and kind in CODE_KINDS:
            attrs["signature"] = row["signature"]

        if kind is SymbolKind.ENDPOINT:
            extra = _json(row["extra"])
            handler = handler_of.get(qualname, qualname.split("@", 1)[0])
            method, route = str(extra.get("http_method") or "ANY").upper(), str(extra.get("route") or "")
            qualname = f"{handler}@{method} {route}"
            attrs = {"method": method, "route": route, "framework": "spring", "annotation": extra.get("annotation")}
            digest = content_hash(f"{method} {route} {handler}")
        elif kind is SymbolKind.FILE:
            digest = content_hash("\n".join(lines))
        else:
            digest = content_hash("\n".join(lines[start - 1:end]))
        return NodeRecord(kind, qualname, path, start, end, digest, row["language"] or None, attrs)

    @staticmethod
    def _add_edge(edges: dict[tuple[RelKind, str, str], EdgeRecord], edge: EdgeRecord) -> None:
        """One edge per (kind, src, dst): the best confidence, every line it appears on."""
        key = (edge.kind, edge.src, edge.dst)
        old = edges.get(key)
        if old is not None:
            edge = replace(old, confidence=max(old.confidence, edge.confidence),
                           lines=tuple(sorted(set(old.lines) | set(edge.lines))))
        edges[key] = edge

    def _python_extras(self, nodes: dict[str, NodeRecord], edges: dict[tuple[RelKind, str, str], EdgeRecord]) -> None:
        by_file: dict[str, list[NodeRecord]] = {}
        for node in nodes.values():
            if node.language == "python" and node.kind in CODE_KINDS:
                by_file.setdefault(node.path, []).append(node)
        for path, file_nodes in by_file.items():
            facts = python_extras.analyze("\n".join(self.lines(path)))
            if facts is None:
                continue
            at_line = {n.start_line: n for n in file_nodes if n.kind is not SymbolKind.CLASS}
            for route in facts.routes:
                handler = at_line.get(route.def_line)
                if handler is None:
                    continue
                endpoint = NodeRecord(
                    SymbolKind.ENDPOINT, f"{handler.qualname}@{route.method} {route.path}", path,
                    facts.decorated_start.get(route.def_line, route.def_line), handler.end_line,
                    content_hash(f"{route.method} {route.path} {handler.qualname}"), "python",
                    {"method": route.method, "route": route.path, "framework": "fastapi"},
                )
                nodes.setdefault(endpoint.qualname, endpoint)
                self._add_edge(edges, EdgeRecord(RelKind.HANDLES, handler.qualname, endpoint.qualname, 1.0))
            for node in file_nodes:
                start = facts.decorated_start.get(node.start_line)
                if start is not None and start < node.start_line:
                    lines = self.lines(path)
                    nodes[node.qualname] = replace(
                        node, start_line=start, content_hash=content_hash("\n".join(lines[start - 1:node.end_line])))


class _NameResolver:
    """Finds the node for a target crg left as a bare name, e.g. INHERITS -> "BaseEntity"."""

    def __init__(self, nodes: Any) -> None:
        self.classes: dict[str, list[NodeRecord]] = {}
        self.configs: dict[str, list[NodeRecord]] = {}
        for node in nodes:
            if node.kind is SymbolKind.CLASS:
                simple = node.qualname.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
                self.classes.setdefault(simple, []).append(node)
            elif node.kind is SymbolKind.CONFIG:
                self.configs.setdefault(node.qualname.rsplit("::", 1)[-1], []).append(node)

    def resolve(self, kind: RelKind, target: str, extra: dict[str, Any], src: str) -> list[tuple[str, float]]:
        if kind is RelKind.DEPENDS_ON_CONFIG:
            key = target.removeprefix("config:")
            found = self.configs.get(key, [])
            confidence = 1.0 if len(found) == 1 else NAME_RESOLVED_CONFIDENCE  # same key in several profiles
            return [(n.qualname, confidence) for n in found]
        if kind not in (RelKind.INHERITS, RelKind.INJECTS, RelKind.CALLS):
            return []
        name = GENERICS.sub("", target).rsplit(".", 1)[-1]
        candidates = self.classes.get(name, [])
        java_type = GENERICS.sub("", str(extra.get("java_type") or ""))
        if java_type:
            # org.x.model.BaseEntity -> a class BaseEntity in a file ending org/x/model/BaseEntity.java
            suffix = java_type.replace(".", "/") + ".java"
            exact = [n for n in candidates if ("/" + n.path).endswith("/" + suffix)]
            if len(exact) == 1:
                return [(exact[0].qualname, 1.0)]
        same_file = [n for n in candidates if n.path == src.split("::", 1)[0]]
        if len(same_file) == 1:
            return [(same_file[0].qualname, 1.0)]
        if len(candidates) == 1:
            return [(candidates[0].qualname, NAME_RESOLVED_CONFIDENCE)]
        return []  # unknown or ambiguous: better no edge than a wrong one


def _json(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
