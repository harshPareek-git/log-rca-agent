"""Send fake orders to the sample shop and print a summary of the responses.

    uv run python samples/shop/traffic.py --orders 30 [--url http://127.0.0.1:8001] [--seed 1]
"""

import argparse
import random
from collections import Counter

import httpx

SKUS = ["mug", "tshirt", "sticker", "hoodie"]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--orders", type=int, default=30)
    p.add_argument("--url", default="http://127.0.0.1:8001")
    p.add_argument("--seed", type=int, help="same seed = same orders")
    a = p.parse_args()
    rng = random.Random(a.seed)

    statuses: Counter[int] = Counter()
    with httpx.Client(base_url=a.url, timeout=10) as client:
        for _ in range(a.orders):
            items = {sku: rng.randint(1, 3) for sku in rng.sample(SKUS, rng.randint(1, 2))}
            card = f"4242{rng.randint(0, 9999):04d}"
            statuses[client.post("/checkout", json={"items": items, "card": card}).status_code] += 1
    print("responses:", dict(sorted(statuses.items())))


if __name__ == "__main__":
    main()
