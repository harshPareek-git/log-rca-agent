"""The worker's liveness probe: exit 0 while its arq health-check key exists in Redis.

The worker writes `<queue>:health-check` every `health_check_interval` seconds with a slightly longer
expiry, from its job loop, so the key disappears when the loop is stuck or the process is gone.
`arq --check` does the same but imports the whole app first (seconds of CPU on a small node);
this imports only redis.

    python -m rca.worker_alive        # REDIS_URL from the environment
"""

import os
import sys

import redis

QUEUE_NAME = "rca:queue"  # rca.jobs.QUEUE_NAME; not imported, to keep the probe light (tests check they match)
HEALTH_KEY = f"{QUEUE_NAME}:health-check"


def alive(url: str) -> bool:
    client = redis.Redis.from_url(url, socket_timeout=3, socket_connect_timeout=3)
    try:
        return bool(client.exists(HEALTH_KEY))
    finally:
        client.close()


def main() -> int:
    url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0")
    try:
        ok = alive(url)
    except redis.RedisError as e:
        print(f"redis unreachable: {e.__class__.__name__}", file=sys.stderr)
        return 1
    if not ok:
        print(f"{HEALTH_KEY} is missing: the worker hasn't checked in", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
