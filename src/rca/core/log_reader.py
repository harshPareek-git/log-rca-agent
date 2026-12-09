from datetime import datetime
from pathlib import Path

from rca.config import LOG_FILE
from rca.core.models import EvidenceLine

MAX_WINDOW_LINES = 300  # keeps the prompt small; a wider window must be narrowed by the caller


class WindowTooLarge(Exception):
    pass


def parse_timestamp(line: str) -> datetime | None:
    """The timestamp at the start of a log line, or None for continuation lines (tracebacks)."""
    try:
        return datetime.fromisoformat(line[:19])
    except ValueError:
        return None


def search(query: str, path: Path = LOG_FILE, limit: int = 100) -> list[EvidenceLine]:
    """Lines containing query (case-insensitive), numbered from 1 like the file; at most limit."""
    needle = query.lower()
    matches = []
    with open(path) as f:
        for line_no, line in enumerate(f, start=1):
            if needle in line.lower():
                matches.append(EvidenceLine(line_no=line_no, text=line.rstrip("\n")))
                if len(matches) == limit:
                    break
    return matches


def read_window(
    start: datetime, end: datetime, path: Path = LOG_FILE, max_lines: int = MAX_WINDOW_LINES
) -> list[EvidenceLine]:
    """Lines with start <= timestamp <= end, numbered from 1 like the file.

    Traceback lines have no timestamp, so they take the timestamp of the entry above them
    and are kept or dropped together with it.
    """
    selected = []
    current_ts = None
    with open(path) as f:
        for line_no, line in enumerate(f, start=1):
            current_ts = parse_timestamp(line) or current_ts
            if current_ts is None or current_ts < start:
                continue
            if current_ts > end:
                break  # the log is in time order, so nothing later can match
            selected.append(EvidenceLine(line_no=line_no, text=line.rstrip("\n")))
            if len(selected) > max_lines:
                raise WindowTooLarge(f"more than {max_lines} log lines in this window; narrow start/end")
    return selected
