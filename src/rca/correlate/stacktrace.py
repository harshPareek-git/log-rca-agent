"""Python tracebacks in logs -> the functions (and lines) they ran through, at the deployed release.

    tracebacks = parse_tracebacks(log_text)                 # every traceback in the text
    resolver = await load_resolver(driver, repo_id, sha)    # that release's files and functions
    frames = resolver.resolve(tracebacks[-1])               # each frame -> symbol, or external
    frames[-1].symbol, frames[-1].line                      # samples/shop/app.py::charge_card, 79

Paths in a traceback are where the code ran ("/app/app.py" in a container, a virtualenv's
site-packages, ...), not repo paths. A frame's file is matched to the release's file with the
longest common path suffix ("/app/app.py" -> "samples/shop/app.py"); ties or no match make the
frame external (library code, the standard library). The function is the innermost function
containing that line in the release; if its name differs from the frame's "in <name>", the
match is kept but marked `name_matches=False` (the deployed code may not be the indexed one).
"""

import re
from dataclasses import dataclass, field
from typing import Any, LiteralString

from neo4j import AsyncDriver

from rca.graph import store
from rca.graph.driver import DATABASE

HEADER = "Traceback (most recent call last):"
FRAME = re.compile(r'^\s*File "(?P<file>[^"]+)", line (?P<line>\d+), in (?P<func>\S+)\s*$')
EXCEPTION = re.compile(r"^(?P<type>[A-Za-z_][\w.]*)(?::\s?(?P<msg>.*))?$")  # "KeyError: 'x'", "pkg.Error"
CHAIN_CAUSE = "The above exception was the direct cause of the following exception:"
CHAIN_CONTEXT = "During handling of the above exception, another exception occurred:"
FUNCTION_KINDS = ("function", "test")


@dataclass(frozen=True)
class Frame:
    file: str  # as printed: where the code ran
    line: int
    function: str  # the "in <name>" part
    code: str | None = None  # the source line printed under it, if any


@dataclass
class Traceback:
    exception: str  # e.g. "KeyError"
    message: str  # e.g. "'timeout_seconds'"
    frames: list[Frame]  # outermost first, as Python prints them (the raise is last)
    caused_by: "Traceback | None" = None  # the exception this one was raised from / during


@dataclass(frozen=True)
class ResolvedFrame:
    frame: Frame
    path: str | None  # the repo path, or None for external code
    symbol: str | None  # the innermost function containing the line in the release
    start_line: int | None = None
    end_line: int | None = None
    name_matches: bool = False  # the symbol's short name equals the frame's function name

    @property
    def external(self) -> bool:
        return self.path is None

    @property
    def line(self) -> int:
        return self.frame.line


def parse_tracebacks(text: str) -> list[Traceback]:
    """Every traceback in `text`, chained ones linked: in "raise B from A" output, A is printed
    first, then B; B.caused_by is A. Returned in order of appearance, chained parts included."""
    lines = text.splitlines()
    found: list[Traceback] = []
    i = 0
    pending_link = False
    while i < len(lines):
        if lines[i].strip() != HEADER:
            if lines[i].strip() in (CHAIN_CAUSE, CHAIN_CONTEXT):
                pending_link = True
            i += 1
            continue
        i += 1
        frames: list[Frame] = []
        while i < len(lines):
            m = FRAME.match(lines[i])
            if m:
                code = None
                nxt = lines[i + 1] if i + 1 < len(lines) else ""
                if nxt.startswith("    ") and not FRAME.match(nxt):
                    code = nxt.strip()
                    i += 1
                frames.append(Frame(file=m.group("file"), line=int(m.group("line")), function=m.group("func"),
                                    code=code))
                i += 1
                continue
            stripped = lines[i].strip()
            # skip caret lines (^^^^), "..." and other decoration between frames
            if not stripped or set(stripped) <= set("^~ ") or stripped.startswith("[Previous line repeated"):
                i += 1
                continue
            if lines[i].startswith(" "):
                i += 1
                continue
            break
        exc_type, message = "", ""
        if i < len(lines):
            m = EXCEPTION.match(lines[i].strip())
            if m:
                exc_type, message = m.group("type"), (m.group("msg") or "")
                i += 1
        tb = Traceback(exception=exc_type, message=message, frames=frames)
        if pending_link and found:
            tb.caused_by = found[-1]
        pending_link = False
        found.append(tb)
    return found


@dataclass
class _Function:
    qualname: str
    start: int
    end: int
    name: str


@dataclass
class Resolver:
    """A release's files and function spans, for resolving frames."""

    files: list[str]
    functions: dict[str, list[_Function]] = field(default_factory=dict)

    def repo_path(self, file: str) -> str | None:
        """The release file whose path shares the longest suffix (in whole segments) with `file`;
        None when nothing matches or two files match equally well."""
        parts = [p for p in file.replace("\\", "/").split("/") if p]
        best: list[str] = []
        best_len = 0
        for path in self.files:
            segments = path.split("/")
            n = 0
            while n < min(len(segments), len(parts)) and segments[-1 - n] == parts[-1 - n]:
                n += 1
            if n > best_len:
                best, best_len = [path], n
            elif n == best_len and n > 0:
                best.append(path)
        return best[0] if len(best) == 1 else None

    def resolve_frame(self, frame: Frame) -> ResolvedFrame:
        if "site-packages" in frame.file or "dist-packages" in frame.file or frame.file.startswith("<"):
            return ResolvedFrame(frame=frame, path=None, symbol=None)
        path = self.repo_path(frame.file)
        if path is None:
            return ResolvedFrame(frame=frame, path=None, symbol=None)
        inside = [f for f in self.functions.get(path, []) if f.start <= frame.line <= f.end]
        if not inside:  # module-level code: the file itself
            return ResolvedFrame(frame=frame, path=path, symbol=path, name_matches=frame.function == "<module>")
        fn = min(inside, key=lambda f: f.end - f.start)
        return ResolvedFrame(frame=frame, path=path, symbol=fn.qualname, start_line=fn.start, end_line=fn.end,
                             name_matches=fn.name == frame.function)

    def resolve(self, traceback: Traceback) -> list[ResolvedFrame]:
        return [self.resolve_frame(f) for f in traceback.frames]


RELEASE_FUNCTIONS: LiteralString = """
MATCH (:Release {uid: $uid})-[h:HAS]->(s:Symbol)
WHERE s.kind IN $kinds OR s.kind = 'file'
RETURN s.qualname AS qualname, s.kind AS kind, s.name AS name, h.path AS path,
       h.start_line AS start, h.end_line AS end
"""


def resolver_from_rows(rows: list[dict[str, Any]]) -> Resolver:
    resolver = Resolver(files=sorted({r["path"] for r in rows}))
    for r in rows:
        if r["kind"] in FUNCTION_KINDS:
            resolver.functions.setdefault(r["path"], []).append(
                _Function(qualname=r["qualname"], start=int(r["start"]), end=int(r["end"]), name=r["name"]))
    return resolver


async def load_resolver(driver: AsyncDriver, repo_id: str, sha: str) -> Resolver:
    records, _, _ = await driver.execute_query(RELEASE_FUNCTIONS, uid=store.release_uid(repo_id, sha),
                                               kinds=list(FUNCTION_KINDS), database_=DATABASE)
    return resolver_from_rows([dict(r) for r in records])


def culprit(frames: list[ResolvedFrame]) -> ResolvedFrame | None:
    """The innermost frame in the repo's own code: where the error surfaced in our code."""
    own = [f for f in frames if not f.external]
    return own[-1] if own else None
