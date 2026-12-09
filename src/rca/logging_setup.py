"""JSON logging for the whole process: our structlog loggers, stdlib `logging`, and uvicorn.

Every line is one JSON object on stdout, e.g.
{"event": "rca attempt failed", "attempt": 1, "level": "warning", "logger": "rca.core.analysis",
 "timestamp": "2026-12-09T10:15:02.123Z", "request_id": "9f1c..."}

Values bound with structlog.contextvars.bind_contextvars (like request_id) are added to every
line logged in the same request, including lines from stdlib loggers.
"""

import logging
import sys
from typing import TextIO

import structlog
from structlog.typing import Processor

# Run on every line, whether it came from structlog or from a stdlib logger.
SHARED_PROCESSORS: list[Processor] = [
    structlog.contextvars.merge_contextvars,  # adds request_id and anything else bound per request
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="iso", utc=True),
]


class _StdoutHandler(logging.StreamHandler[TextIO]):
    """Writes to whatever sys.stdout is *now*, so pytest's capture (capsys) sees the lines."""

    @property
    def stream(self) -> TextIO:
        return sys.stdout

    @stream.setter
    def stream(self, _: TextIO) -> None:
        pass


def configure_logging(level: str = "INFO") -> None:
    """Send all logs as JSON to stdout. Safe to call more than once."""
    structlog.configure(
        processors=[*SHARED_PROCESSORS, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=SHARED_PROCESSORS,  # for lines from stdlib loggers (uvicorn, libraries)
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            # Exceptions as structured JSON, not a text blob. No locals: they bloat logs and can
            # hold secrets or user data.
            structlog.processors.ExceptionRenderer(
                structlog.tracebacks.ExceptionDictTransformer(show_locals=False)
            ),
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = _StdoutHandler()
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())

    # uvicorn and the arq CLI install their own plain-text handlers; send their logs through ours.
    for name in ("uvicorn", "uvicorn.error", "arq"):
        library_logger = logging.getLogger(name)
        library_logger.handlers = []
        library_logger.propagate = True
    # Our middleware logs each request with its request_id, so uvicorn's access line is a duplicate.
    logging.getLogger("uvicorn.access").disabled = True
    # The HTTP client libraries (used by the OpenAI SDK and TestClient) log every call at INFO;
    # keep only their warnings. Both package names are installed, so quiet both.
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
