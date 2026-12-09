"""Generate a fake app log: normal traffic, then a DB-timeout incident with one traceback.

Line format: YYYY-MM-DD HH:MM:SS LEVEL [service] sim-NNNN message
Fixture:     uv run python scripts/gen_logs.py --seed 42 --start 2026-12-07T14:00:00
"""

import argparse
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "logs" / "app.log"

# (service, level, template). Uniform pick, so more entries = more traffic for that service.
NORMAL = [
    ("api", "INFO", "GET /cart 200 in {ms}ms"),
    ("api", "INFO", "GET /products?page={page} 200 in {ms}ms"),
    ("api", "INFO", "POST /checkout 200 in {ms}ms"),
    ("api", "DEBUG", "Auth token validated user_id={user_id}"),
    ("checkout", "INFO", "Order placed order_id={order_id} total={total}"),
    ("checkout", "INFO", "Cart validated items={items}"),
    ("checkout", "DEBUG", "Applying discount code none"),
    ("payment", "INFO", "Card charged order_id={order_id} amount={total}"),
    ("payment", "WARN", "Card declined order_id={order_id}, asking user to retry"),
    ("db", "DEBUG", "Query ok on orders in {ms}ms"),
    ("db", "INFO", "Connection pool usage {pool}/20"),
]
CHARGE_FAILED = ("payment", "ERROR", "Charge failed order_id={order_id}: database timeout")
INCIDENT = [
    ("db", "WARN", "Slow query on orders in {slow_ms}ms"),
    ("db", "ERROR", "Query timed out after 5000ms on orders"),
    ("db", "WARN", "Connection pool exhausted {busy_pool}/20"),
    CHARGE_FAILED,
    ("checkout", "WARN", "Retrying payment order_id={order_id} (attempt {attempt}/3)"),
    ("api", "ERROR", "POST /checkout 504 in {slow_ms}ms"),
]
RANGES = {
    "ms": (5, 120), "slow_ms": (2500, 5000), "page": (1, 20), "user_id": (100, 999),
    "order_id": (1000, 9999), "items": (1, 6), "pool": (2, 12), "busy_pool": (18, 20),
    "attempt": (1, 3),
}
INCIDENT_SHARE = 0.6      # share of lines inside the incident window that are incident lines
NEW_REQUEST_CHANCE = 0.7  # otherwise a line continues the previous request (same sim_id)
TRACEBACK_AT = 3          # the Nth incident line is a charge failure followed by the traceback

TRACEBACK = """\
Traceback (most recent call last):
  File "/app/checkout/handlers.py", line 52, in place_order
    receipt = payment.charge_card(order)
  File "/app/payment/service.py", line 88, in charge_card
    result = db.execute(CHARGE_SQL, params, timeout=5)
  File "/app/db/client.py", line 41, in execute
    raise TimeoutError("query on orders exceeded 5000ms")
TimeoutError: query on orders exceeded 5000ms"""


def generate(lines=200, minutes=50, incident_at=32, start=None, seed=None):
    """Return the log as a list of lines."""
    rng = random.Random(seed)
    start = start or datetime.now().replace(microsecond=0) - timedelta(minutes=minutes)
    incident_start = start + timedelta(minutes=incident_at)
    max_gap = 2 * minutes * 60 / lines - 1  # gaps in [1, max_gap] average minutes*60/lines

    t, request, incident_lines, out = start, 0, 0, []
    for _ in range(lines):
        if rng.random() < NEW_REQUEST_CHANCE:
            request += 1

        with_traceback = False
        if t >= incident_start and rng.random() < INCIDENT_SHARE:
            incident_lines += 1
            with_traceback = incident_lines == TRACEBACK_AT
            service, level, template = CHARGE_FAILED if with_traceback else rng.choice(INCIDENT)
        else:
            service, level, template = rng.choice(NORMAL)

        values = {k: rng.randint(*r) for k, r in RANGES.items()}
        values["total"] = f"{rng.uniform(5, 300):.2f}"
        out.append(f"{t:%Y-%m-%d %H:%M:%S} {level:<5} [{service}] sim-{request:04d} {template.format(**values)}")
        if with_traceback:
            out += TRACEBACK.splitlines()

        t += timedelta(seconds=rng.uniform(1, max_gap))

    if incident_lines < TRACEBACK_AT:
        print("warning: incident window too short, no traceback written", file=sys.stderr)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--lines", type=int, default=200, help="log entries (the traceback adds 7 more lines)")
    p.add_argument("--minutes", type=int, default=50, help="how long the log spans")
    p.add_argument("--incident-at", type=int, default=32, help="minutes after start when the incident begins")
    p.add_argument("--start", type=datetime.fromisoformat, help="e.g. 2026-12-07T14:00:00 (default: --minutes ago)")
    p.add_argument("--seed", type=int, help="same seed + same --start = same file")
    p.add_argument("--out", default=str(DEFAULT_OUT),
                   help="output file, or - for stdout (default: <repo>/logs/app.log)")
    a = p.parse_args()
    if a.lines < 1 or not 0 <= a.incident_at < a.minutes:
        p.error("need --lines >= 1 and 0 <= --incident-at < --minutes")

    text = "\n".join(generate(a.lines, a.minutes, a.incident_at, a.start, a.seed)) + "\n"
    if a.out == "-":
        sys.stdout.write(text)
        return
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(f"wrote {text.count(chr(10))} lines to {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
