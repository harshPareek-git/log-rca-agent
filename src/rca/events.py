"""Live progress of investigations: the worker publishes each agent step to Redis, and
`GET /incidents/{id}/events` streams them as Server-Sent Events.

Each event gets a sequence number per incident (INCR), is appended to a capped list (so a client
that connects late, or reconnects with Last-Event-ID, gets what it missed) and is published on a
pub/sub channel (so connected clients get it at once).

    await publish(redis, incident_id, {"type": "tool_call", "tool": "search_logs", ...})
    async for frame in stream(redis, incident_id, after=0): ...   # "id: 3\\nevent: tool_call\\ndata: {...}\\n\\n"
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = structlog.get_logger(__name__)
KEEP = 2000  # events kept per incident for replay
TTL_SECONDS = 7 * 24 * 3600
HEARTBEAT_SECONDS = 15.0
FINAL = "finished"


def _keys(incident_id: uuid.UUID | str) -> tuple[str, str, str]:
    base = f"rca:events:{incident_id}"
    return f"{base}:log", f"{base}:seq", f"{base}:live"


async def publish(redis: Redis, incident_id: uuid.UUID | str, event: dict[str, Any]) -> int:
    """Record and broadcast one event; returns its sequence number."""
    log_key, seq_key, channel = _keys(incident_id)
    seq = int(await redis.incr(seq_key))
    payload = json.dumps({"seq": seq, "time": datetime.now(UTC).isoformat(), **event}, default=str)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.rpush(log_key, payload)
        pipe.ltrim(log_key, -KEEP, -1)
        pipe.expire(log_key, TTL_SECONDS)
        pipe.expire(seq_key, TTL_SECONDS)
        pipe.publish(channel, payload)
        await pipe.execute()
    return seq


def publisher(redis: Redis, incident_id: uuid.UUID | str) -> Any:
    """An `on_event` sink for the agent that never fails the investigation: Redis errors are logged."""
    async def sink(event: dict[str, Any]) -> None:
        try:
            await publish(redis, incident_id, event)
        except (RedisError, OSError) as e:
            logger.warning("event_publish_failed", incident_id=str(incident_id), error=repr(e)[:200])
    return sink


def _decode(raw: Any) -> dict[str, Any]:
    event: dict[str, Any] = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    return event


async def history(redis: Redis, incident_id: uuid.UUID | str, after: int = 0) -> list[dict[str, Any]]:
    """Recorded events with seq > after, oldest first."""
    log_key, _, _ = _keys(incident_id)
    raw_events: list[Any] = await redis.lrange(log_key, 0, -1)  # type: ignore[misc]  # redis-py's sync/async union
    return [e for e in (_decode(raw) for raw in raw_events) if e["seq"] > after]


def frame(event: dict[str, Any]) -> str:
    return f"id: {event['seq']}\nevent: {event.get('type', 'message')}\ndata: {json.dumps(event, default=str)}\n\n"


async def stream(redis: Redis, incident_id: uuid.UUID | str, after: int = 0, follow: bool = False,
                 heartbeat: float = HEARTBEAT_SECONDS) -> AsyncIterator[str]:
    """SSE frames: first the recorded events after `after`, then live ones. Ends after a `finished`
    event (one already recorded last counts), unless `follow` keeps it open for the next run."""
    _, _, channel = _keys(incident_id)
    pubsub = redis.pubsub()
    await pubsub.subscribe(channel)  # before reading the history, so nothing falls in between
    try:
        yield "retry: 3000\n\n"
        past = await history(redis, incident_id, after)
        for event in past:
            yield frame(event)
            after = event["seq"]
        if past and past[-1].get("type") == FINAL and not follow:
            return
        while True:
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=heartbeat)
            if message is None:
                yield ": keep-alive\n\n"
                continue
            event = _decode(message["data"])
            if event["seq"] <= after:
                continue
            after = event["seq"]
            yield frame(event)
            if event.get("type") == FINAL and not follow:
                return
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()  # type: ignore[no-untyped-call]
