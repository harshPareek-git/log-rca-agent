"""Which commits went into a release, and which lines of the release each one changed.

For release R with previous release P (the nearest ancestor of R that is already indexed), the
commits are `git log P..R -- <subdir>` (no merges; at most a cap). Each commit's diff hunks give
the lines it touched *in that commit*; later commits in the range may have moved those lines, so
they are carried forward to R's line numbers through `git diff <commit> R`. The caller intersects
them with R's symbols (rca.graph.indexer): a commit modified a function when one of the lines it
touched is inside that function in R.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

from rca.repos.git import run_git

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
FIELD = "\x1f"
RECORD = "\x1e"


@dataclass(frozen=True, slots=True)
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int


@dataclass
class Commit:
    sha: str
    parents: list[str]
    author: str
    time: str  # ISO 8601, author date
    message: str  # the subject line
    lines: dict[str, list[int]] = field(default_factory=dict)  # path -> touched lines, in the release


def parse_diff(diff: str) -> tuple[dict[str, list[Hunk]], set[str]]:
    """`git diff -U0` output -> hunks per path (new-side path), and the paths deleted."""
    hunks: dict[str, list[Hunk]] = {}
    deleted: set[str] = set()
    old_path: str | None = None
    path: str | None = None
    for line in diff.splitlines():
        if line.startswith("--- "):
            old_path = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            if line == "+++ /dev/null":
                path = None
                if old_path:
                    deleted.add(old_path)
            else:
                path = line[6:] if line.startswith("+++ b/") else line[4:]
                hunks.setdefault(path, [])
        elif path is not None and (m := HUNK.match(line)):
            old_len = 1 if m.group(2) is None else int(m.group(2))
            new_len = 1 if m.group(4) is None else int(m.group(4))
            hunks[path].append(Hunk(int(m.group(1)), old_len, int(m.group(3)), new_len))
    return hunks, deleted


def touched_lines(hunks: list[Hunk]) -> list[int]:
    """New-side lines a commit touched. A pure deletion touches the line it happened at."""
    lines: set[int] = set()
    for h in hunks:
        if h.new_len:
            lines.update(range(h.new_start, h.new_start + h.new_len))
        else:
            lines.add(max(h.new_start, 1))
    return sorted(lines)


def map_line(line: int, hunks: list[Hunk]) -> int:
    """Where old-side `line` is on the new side of a diff. A line that the diff itself changed
    maps to the start of that change (the best we can say about it)."""
    offset = 0
    for h in sorted(hunks, key=lambda h: h.old_start):
        if h.old_len == 0:  # pure insertion after old line h.old_start
            if line > h.old_start:
                offset += h.new_len
                continue
            break
        if line < h.old_start:
            break
        if line < h.old_start + h.old_len:
            return max(h.new_start, 1)
        offset += h.new_len - h.old_len
    return line + offset


def previous_release(checkout: Path, sha: str, known: set[str], limit: int = 10_000) -> str | None:
    """The nearest ancestor of `sha` (excluding itself) that is a known release."""
    if not known:
        return None
    for ancestor in run_git("rev-list", f"--max-count={limit}", sha, cwd=checkout, timeout=120).split()[1:]:
        if ancestor in known:
            return ancestor
    return None


def commits_since(checkout: Path, base: str | None, sha: str, subdir: str | None = None,
                  limit: int = 200) -> tuple[list[Commit], bool]:
    """Commits in base..sha touching `subdir`, newest first, with the lines each touched mapped to
    `sha`. Returns (commits, truncated)."""
    scope = subdir or "."
    rng = f"{base}..{sha}" if base else sha
    out = run_git("log", "--no-merges", f"--max-count={limit + 1}",
                  f"--format={RECORD}%H{FIELD}%P{FIELD}%an{FIELD}%aI{FIELD}%s", rng, "--", scope,
                  cwd=checkout, timeout=120)
    commits: list[Commit] = []
    for record in out.split(RECORD):
        if not record.strip():
            continue
        c_sha, parents, author, time, message = record.strip("\n").split(FIELD, 4)
        commits.append(Commit(c_sha, parents.split(), author, time, message))
    truncated = len(commits) > limit
    commits = commits[:limit]
    for commit in commits:
        diff = run_git("show", "--format=", "--unified=0", "--no-renames", "--no-color", "--no-ext-diff",
                       commit.sha, "--", scope, cwd=checkout, timeout=120, strip=False)
        hunks, _ = parse_diff(diff)
        touched = {path: touched_lines(h) for path, h in hunks.items()}
        if commit.sha != sha and touched:  # carry the lines forward to the release
            later, gone = parse_diff(run_git("diff", "--unified=0", "--no-renames", "--no-color", "--no-ext-diff",
                                             commit.sha, sha, "--", *touched, cwd=checkout, timeout=120,
                                             strip=False))
            touched = {path: sorted({map_line(n, later.get(path, [])) for n in lines})
                       for path, lines in touched.items() if path not in gone}
        commit.lines = {path: lines for path, lines in touched.items() if lines}
    return commits, truncated
