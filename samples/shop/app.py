"""A tiny shop for the RCA agent to investigate: checkout -> inventory -> payment.

Run:     uv run fastapi dev samples/shop/app.py --port 8001
Traffic: uv run python samples/shop/traffic.py --orders 30

Logs go to samples/shop/logs/shop.log (and the console) in the same line format as
logs/app.log, so the RCA agent can read them:
    2026-12-10 14:32:06 ERROR [payment] order_id=1042 Charge failed: ...
followed by a Python traceback when something crashes.
"""

import logging
import random
import tomllib
from itertools import count
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

HERE = Path(__file__).resolve().parent
CONFIG = tomllib.loads((HERE / "config.toml").read_text())
LOG_FILE = HERE / "logs" / "shop.log"


def setup_logging() -> None:
    LOG_FILE.parent.mkdir(exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)-5s [%(name)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    for handler in (logging.FileHandler(LOG_FILE), logging.StreamHandler()):
        handler.setFormatter(formatter)
        for name in ("checkout", "inventory", "payment"):
            logging.getLogger(name).addHandler(handler)
    for name in ("checkout", "inventory", "payment"):
        logging.getLogger(name).setLevel(logging.INFO)
        logging.getLogger(name).propagate = False


setup_logging()
checkout_log = logging.getLogger("checkout")
inventory_log = logging.getLogger("inventory")
payment_log = logging.getLogger("payment")

STOCK = {"mug": 40, "tshirt": 25, "sticker": 200, "hoodie": 8}
PRICES = {"mug": 12.0, "tshirt": 20.0, "sticker": 2.5, "hoodie": 45.0}
order_ids = count(1001)


class PaymentDeclined(Exception):
    pass


class OutOfStock(Exception):
    pass


# --- inventory ---------------------------------------------------------------------------------

def reserve_stock(order_id: int, items: dict[str, int]) -> None:
    for sku, qty in items.items():
        if STOCK.get(sku, 0) < qty:
            raise OutOfStock(f"{sku}: wanted {qty}, have {STOCK.get(sku, 0)}")
    for sku, qty in items.items():
        STOCK[sku] -= qty
        if STOCK[sku] <= CONFIG["inventory"]["low_stock_warning"]:
            inventory_log.warning("order_id=%d Low stock sku=%s left=%d", order_id, sku, STOCK[sku])
    inventory_log.info("order_id=%d Reserved %s for %ds", order_id, items, CONFIG["inventory"]["reserve_ttl_s"])


def release_stock(order_id: int, items: dict[str, int]) -> None:
    for sku, qty in items.items():
        STOCK[sku] += qty
    inventory_log.info("order_id=%d Released reservation %s", order_id, items)


# --- payment -----------------------------------------------------------------------------------

class GatewayError(Exception):
    pass


def call_gateway(path: str, payload: dict[str, object]) -> dict[str, object]:
    """fakepay's HTTP API (simulated): /v1 is the old one; /v2 is not live yet and answers 500."""
    status = 500 if path.startswith("/v2/") else 200
    if status != 200:
        raise GatewayError(f"fakepay {path}: HTTP {status}")
    return {"status": "ok", **payload}


def charge_card(order_id: int, amount: float, card: str) -> str:
    settings = CONFIG["payment"]
    timeout = settings["timeout_s"]
    payment_log.info("order_id=%d Charging %.2f %s via %s (timeout %.1fs)",
                     order_id, amount, CONFIG["shop"]["currency"], settings["gateway"], timeout)
    if random.random() < settings["decline_rate"]:
        raise PaymentDeclined(f"card ending {card[-4:]} declined")
    call_gateway("/v2/charges", {"order_id": order_id, "amount": amount})
    receipt = f"rcpt-{order_id}"
    payment_log.info("order_id=%d Charged ok receipt=%s", order_id, receipt)
    return receipt


# --- checkout ----------------------------------------------------------------------------------

def place_order(items: dict[str, int], card: str) -> dict[str, object]:
    order_id = next(order_ids)
    total = round(sum(PRICES[sku] * qty for sku, qty in items.items()), 2)
    checkout_log.info("order_id=%d Checkout started items=%s total=%.2f", order_id, items, total)
    reserve_stock(order_id, items)
    try:
        receipt = charge_card(order_id, total, card)
    except PaymentDeclined as e:
        release_stock(order_id, items)
        checkout_log.warning("order_id=%d Payment declined: %s", order_id, e)
        raise
    except Exception:
        release_stock(order_id, items)
        checkout_log.exception("order_id=%d Checkout failed", order_id)  # logs the traceback
        raise
    checkout_log.info("order_id=%d Order placed receipt=%s", order_id, receipt)
    return {"order_id": order_id, "total": total, "receipt": receipt}


# --- HTTP --------------------------------------------------------------------------------------

app = FastAPI(title="Sample shop")


class CheckoutRequest(BaseModel):
    items: dict[str, int] = Field(min_length=1)
    card: str = Field(min_length=4)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/checkout")
def checkout(body: CheckoutRequest) -> dict[str, object]:
    unknown = set(body.items) - set(PRICES)
    if unknown:
        raise HTTPException(422, f"unknown sku: {', '.join(sorted(unknown))}")
    try:
        return place_order(body.items, body.card)
    except OutOfStock as e:
        raise HTTPException(409, str(e)) from e
    except PaymentDeclined as e:
        raise HTTPException(402, str(e)) from e
    except Exception as e:
        raise HTTPException(500, "checkout failed") from e
