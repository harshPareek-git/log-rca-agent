from datetime import datetime
from pathlib import Path

from models import EvidenceLine

LOG_FILE = Path(__file__).resolve().parent / "logs" / "app.log"
MAX_WINDOW_LINES = 300  # keeps the prompt small; a wider window must be narrowed by the caller


class WindowTooLarge(Exception):
    pass


def parse_timestamp(line):
    """The timestamp at the start of a log line, or None for continuation lines (tracebacks)."""
    try:
        return datetime.fromisoformat(line[:19])
    except ValueError:
        return None


def read_window(start, end, path=LOG_FILE, max_lines=MAX_WINDOW_LINES):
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
