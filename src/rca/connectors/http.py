"""What every connector shares: one HTTP call with a timeout, retried on transient failures."""

import asyncio
from typing import Any

import httpx
import structlog

logger = structlog.get_logger(__name__)
RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_S = 5.0


class ConnectorError(Exception):
    """A connector couldn't answer."""


class QueryRejected(ConnectorError):
    """Refused before anything was sent: over a cap, or not a valid question."""


class UpstreamError(ConnectorError):
    """The system answered with an error, or didn't answer after the retries."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "")
    try:
        return min(float(value), MAX_RETRY_AFTER_S)
    except ValueError:
        return None


async def request_json(client: httpx.AsyncClient, method: str, url: str, *, what: str, retries: int = 2,
                       backoff_s: float = 0.25, **kwargs: Any) -> Any:
    """Send, retrying timeouts, connection errors, 429 and 5xx (exponential backoff, or the
    server's Retry-After up to 5 s). Other 4xx are not retried. Returns the parsed JSON body."""
    last = "no attempt"
    wait = backoff_s
    for attempt in range(retries + 1):
        if attempt:
            await asyncio.sleep(wait)
        wait = backoff_s * 2 ** (attempt + 1)
        try:
            response = await client.request(method, url, **kwargs)
        except httpx.TimeoutException:
            last = "timed out"
            continue
        except httpx.TransportError as e:
            last = f"{e.__class__.__name__}: {e}"
            continue
        if response.status_code in RETRY_STATUS:
            last = f"HTTP {response.status_code}"
            wait = _retry_after(response) or wait
            continue
        if response.status_code >= 400:
            raise UpstreamError(f"{what}: HTTP {response.status_code}: {response.text.strip()[:500]}",
                                response.status_code)
        try:
            return response.json()
        except ValueError:
            raise UpstreamError(f"{what}: response is not JSON", response.status_code) from None
    logger.warning("connector gave up", what=what, tries=retries + 1, error=last)
    raise UpstreamError(f"{what}: failed after {retries + 1} tries ({last})")
