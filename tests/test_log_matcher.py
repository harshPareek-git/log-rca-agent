"""Log line -> logger call -> function. The accuracy test runs the real shop (v1 and v2) to
produce log lines, takes the truth from Python's own log records (the function that called the
logger), and matches the lines against the templates the indexer stored for each release."""

import contextlib
import importlib.util
import logging
import random
import shutil
import sys

import pytest
from conftest import SHOP_APP_V1, SHOP_APP_V2, SHOP_DIR

from rca.correlate.log_matcher import LogMatcher, Template, load_matcher, parse_line
from rca.graph import store

pytestmark = pytest.mark.anyio
APP = "samples/shop/app.py"
SHOP_FORMAT = "%(asctime)s %(levelname)-5s [%(name)s] %(message)s"


def template(regex, symbol, static=None, level="INFO", logger=None, line=1):
    import re

    words = tuple(dict.fromkeys(re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", re.sub(r"\(\.\+\)", " ", regex))))
    return Template(regex=regex, static=words if static is None else static, symbol=symbol, path="app.py",
                    line=line, level=level, logger=logger)


def test_parse_line_formats():
    p = parse_line("2026-12-11 09:20:01 ERROR [checkout] order_id=1001 Checkout failed\nTraceback ...")
    assert (p.level, p.logger, p.message) == ("ERROR", "checkout", "order_id=1001 Checkout failed")
    p = parse_line("2026-12-11 09:20:01 WARNING [inventory] order_id=7 Low stock sku=mug left=2")
    assert p.level == "WARNING" and p.logger == "inventory"
    p = parse_line("2026-12-11T09:20:01.123Z  WARN 1 --- [petclinic] [nio-8080-exec-1] "
                   "o.s.s.petclinic.owner.OwnerController : Owner 7 not found")
    assert (p.level, p.logger, p.message) == ("WARNING", "o.s.s.petclinic.owner.OwnerController", "Owner 7 not found")
    p = parse_line("2026-12-11 09:20:01,123 ERROR payment failed for 42")
    assert (p.level, p.logger, p.message) == ("ERROR", None, "payment failed for 42")
    assert parse_line("something odd happened").message == "something odd happened"


def test_prefilter_then_regex_and_the_most_specific_wins():
    matcher = LogMatcher([
        template("order_id=(.+) Checkout failed", "app.py::place_order", level="ERROR", logger="checkout"),
        template("(.+) failed", "app.py::generic", level="ERROR"),
        template("order_id=(.+) Checkout started items=(.+) total=(.+)", "app.py::place_order"),
        template("payment failed for (.+)", "app.py::charge"),
        template("(.+)=(.+)", "app.py::dump"),  # no static words: always a candidate
    ])
    assert [t.symbol for t in matcher.candidates("order_id=1 Checkout failed")] == [
        "app.py::place_order", "app.py::generic", "app.py::dump"]
    m = matcher.match("2026-12-11 09:20:01 ERROR [checkout] order_id=1001 Checkout failed")
    assert m is not None and (m.symbol, m.captures, m.ambiguous) == ("app.py::place_order", ("1001",), False)
    m = matcher.match("2026-12-11 09:20:01 ERROR [x] payment failed for 42")
    assert m is not None and m.symbol == "app.py::charge"  # more literal text than "(.+) failed"
    m = matcher.match("2026-12-11 09:20:01 INFO  [x] disk=full")
    assert m is not None and m.symbol == "app.py::dump"
    assert matcher.match("2026-12-11 09:20:01 INFO  [x] nothing like it") is None


def test_logger_and_level_break_ties_and_real_ties_are_flagged():
    matcher = LogMatcher([
        template("retrying (.+)", "a.py::fetch", level="WARNING", logger="http"),
        template("retrying (.+)", "b.py::send", level="WARNING", logger="queue"),
    ])
    m = matcher.match("2026-12-11 09:20:01 WARNING [queue] retrying job 7")
    assert m is not None and (m.symbol, m.ambiguous) == ("b.py::send", False)
    m = matcher.match("2026-12-11 09:20:01 WARNING [other] retrying job 7")
    assert m is not None and m.ambiguous


def test_unknown_format_falls_back_to_searching_the_line():
    matcher = LogMatcher([template("Checkout failed for order (.+)", "app.py::place_order")])
    m = matcher.match('{"ts": 1, "msg": "Checkout failed for order 9"}')
    assert m is not None and m.symbol == "app.py::place_order"


# --- accuracy on the real shop -------------------------------------------------------------


class Capture(logging.Handler):
    """Each record as the shop prints it, plus the function that logged it (the truth)."""

    def __init__(self) -> None:
        super().__init__()
        self.setFormatter(logging.Formatter(SHOP_FORMAT, "%Y-%m-%d %H:%M:%S"))
        self.records: list[tuple[str, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((self.format(record), record.funcName, record.levelname))


def run_shop(tmp_path, version: str, source: str, orders: int) -> list[tuple[str, str, str]]:
    """Import that release's app.py and send it `orders` random checkouts."""
    folder = tmp_path / version
    folder.mkdir()
    (folder / "app.py").write_text(source)
    shutil.copy(SHOP_DIR / "config.toml", folder / "config.toml")
    spec = importlib.util.spec_from_file_location(f"shop_{version}", folder / "app.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    capture = Capture()
    names = ("checkout", "inventory", "payment")
    saved = {n: list(logging.getLogger(n).handlers) for n in names}
    try:
        spec.loader.exec_module(module)  # its setup_logging() adds handlers; ours goes next to them
        for n in names:
            logging.getLogger(n).handlers = [capture]
        rng = random.Random(42)
        random.seed(42)  # the shop's own declines
        for _ in range(orders):
            items = {sku: rng.randint(1, 3) for sku in rng.sample(sorted(module.PRICES), rng.randint(1, 2))}
            with contextlib.suppress(Exception):  # HTTPException: declined, out of stock, or v2's failure
                module.checkout(module.CheckoutRequest(items=items, card="4242424242424242"))
    finally:
        for n in names:
            logging.getLogger(n).handlers = saved[n]
        sys.modules.pop(f"shop_{version}", None)
    return capture.records


async def test_at_least_95_percent_of_error_lines_map_to_the_right_function(indexed_shop, neo4j_driver, tmp_path):
    repo_id = str(indexed_shop.repo.id)
    results = {}
    for version, source, tag in (("v1", SHOP_APP_V1, "shop-v1"), ("v2", SHOP_APP_V2, "shop-v2")):
        records = run_shop(tmp_path, version, source, orders=120)
        matcher = await load_matcher(neo4j_driver, repo_id, indexed_shop.shas[tag])
        assert len(matcher.templates) == 9
        for line, func, level in records:
            m = matcher.match(line)
            results.setdefault(version, []).append((level, m.symbol if m else None, f"{APP}::{func}", line))

    errors = [r for rs in results.values() for r in rs if r[0] in ("WARNING", "ERROR")]
    assert {r[0] for r in errors} == {"WARNING", "ERROR"}  # declines, low stock, and v2's failures
    assert sum(1 for r in results["v2"] if r[0] == "ERROR") >= 50
    right = [r for r in errors if r[1] == r[2]]
    wrong = [(r[3].splitlines()[0], r[1], r[2]) for r in errors if r[1] != r[2]]
    assert len(right) / len(errors) >= 0.95, wrong[:5]
    every = [r for rs in results.values() for r in rs]
    assert sum(1 for r in every if r[1] == r[2]) / len(every) >= 0.95  # INFO lines too
    assert len(errors) >= 100


async def test_store_rows_carry_what_the_matcher_needs(indexed_shop, neo4j_driver):
    rows = await store.release_logs(neo4j_driver, str(indexed_shop.repo.id), indexed_shop.shas["shop-v2"])
    failed = next(r for r in rows if r["template"].endswith("Checkout failed"))
    assert (failed["symbol"], failed["level"], failed["logger"], failed["static"]) == (
        f"{APP}::place_order", "ERROR", "checkout", ["order_id", "Checkout", "failed"])
