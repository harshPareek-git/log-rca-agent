"""Logger calls -> templates -> regexes, stored as LogStatement nodes versioned per release."""

import ast
import re
import uuid

import pytest
from conftest import SHOP_DIR

from rca.code.logs import detect_log_statements
from rca.code.parsers import NodeRecord, ParseResult, SymbolKind
from rca.code.parsers.records import LogStatementRecord
from rca.graph import store

pytestmark = pytest.mark.anyio
F = SymbolKind.FUNCTION


def parse(tmp_path, files: dict[str, str]) -> ParseResult:
    """A ParseResult with a FILE node per file and a FUNCTION node per top-level def/method
    (enough for detection; the real parser is exercised through indexed_shop)."""
    nodes = []
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
        lines = text.count("\n") + 1
        nodes.append(NodeRecord(SymbolKind.FILE, path, path, 1, lines, "h", None))
        if path.endswith(".py"):
            for n in ast.walk(ast.parse(text)):
                if isinstance(n, ast.FunctionDef):
                    nodes.append(NodeRecord(F, f"{path}::{n.name}", path, n.lineno, n.end_lineno or n.lineno, "h"))
        else:
            for m in re.finditer(r"void (\w+)\(", text):  # a method ends at the next 4-space "}"
                start = text.count("\n", 0, m.start()) + 1
                end = text.count("\n", 0, text.index("\n    }", m.start()) + 1) + 1
                nodes.append(NodeRecord(F, f"{path}::Svc.{m.group(1)}", path, start, end, "h"))
    result = ParseResult("test", nodes, [])
    detect_log_statements(tmp_path, result)
    return result


def by_regex(result: ParseResult) -> dict[str, LogStatementRecord]:
    return {s.regex: s for s in result.log_statements}


PY = '''import logging
log = logging.getLogger("payment")
mod = logging.getLogger(__name__)

def charge(order):
    log.error("payment failed for %s", order)
    log.warning("payment failed for {}".format(order))
    log.info(f"payment failed for {order.id} after {order.tries}s")
    mod.exception("retry %d of %d (%.1f%%)" % (1, 3, 50.0))
    log.log(logging.WARNING, "amount=%(amount)s", {"amount": 1})
    self.logger.debug("cache " + key + " missed")
    math.log(2)
    log.info("%s", order)

mod.info("module loaded")
'''

JAVA = '''class Svc {
    private static final Logger LOG = LoggerFactory.getLogger(Svc.class);

    void charge(String id) {
        LOG.error("payment failed for {}", id);
        LOG.warn(String.format("payment failed for %s (code %d)", id, 7));
        log.info("Owner " + id + " not found, {} \\"retries\\"", n);
    }
}
'''


def test_the_same_message_gives_the_same_regex_however_it_is_written(tmp_path):
    py = parse(tmp_path, {"pay.py": PY}).log_statements
    java = parse(tmp_path, {"Svc.java": JAVA}).log_statements
    regexes = {s.regex for s in py} | {s.regex for s in java}
    assert "payment failed for (.+)" in regexes
    assert {s.template for s in py + java if s.regex == "payment failed for (.+)"} == {
        "payment failed for %s", "payment failed for {}"}


def test_python_formats_levels_and_logger_names(tmp_path):
    found = by_regex(parse(tmp_path, {"pay.py": PY}))
    assert set(found) == {
        "payment failed for (.+)",
        "payment failed for (.+) after (.+)s",
        r"retry (.+) of (.+) \((.+)%\)",
        "amount=(.+)",
        "cache (.+) missed",
        "module loaded",
    }  # math.log isn't a logger; "%s" alone has no text to match on
    f = found["payment failed for (.+) after (.+)s"]
    assert (f.template, f.level, f.logger, f.symbol) == (
        "payment failed for {order.id} after {order.tries}s", "INFO", "payment", "pay.py::charge")
    assert found[r"retry (.+) of (.+) \((.+)%\)"].logger == "pay"  # getLogger(__name__) in pay.py
    assert found[r"retry (.+) of (.+) \((.+)%\)"].level == "ERROR"  # .exception logs at ERROR
    assert found["amount=(.+)"].level == "WARNING"
    assert found["cache (.+) missed"].logger is None
    assert found["module loaded"].symbol == "pay.py"  # module level: the file
    assert found["payment failed for (.+) after (.+)s"].static == ("payment", "failed", "for", "after")
    assert len([s for s in parse(tmp_path, {"pay.py": PY}).log_statements
                if s.regex == "payment failed for (.+)"]) == 2  # %s at ERROR, {} at WARNING


def test_java_slf4j_string_format_and_concatenation(tmp_path):
    found = {s.template: s for s in parse(tmp_path, {"Svc.java": JAVA}).log_statements}
    assert {t: (s.regex, s.level, s.symbol, s.line) for t, s in found.items()} == {
        "payment failed for {}": ("payment failed for (.+)", "ERROR", "Svc.java::Svc.charge", 5),
        "payment failed for %s (code %d)": (r"payment failed for (.+) \(code (.+)\)", "WARNING",
                                            "Svc.java::Svc.charge", 6),
        'Owner {} not found, {} "retries"': ('Owner (.+) not found, (.+) "retries"', "INFO",
                                             "Svc.java::Svc.charge", 7),
    }


def test_regexes_match_what_the_logger_prints(tmp_path):
    found = by_regex(parse(tmp_path, {"pay.py": PY}))
    assert re.fullmatch(r"retry (.+) of (.+) \((.+)%\)", "retry 1 of 3 (50.0%)")
    assert "retry 1 of 3 (50.0%)" == "retry %d of %d (%.1f%%)" % (1, 3, 50.0)  # noqa: UP031 (what logging does)
    assert re.fullmatch(next(iter(r for r in found if r.startswith("cache"))), "cache user:7 missed")


async def test_every_log_call_in_shop_has_a_template(indexed_shop, neo4j_driver):
    calls = {n.lineno for n in ast.walk(ast.parse((SHOP_DIR / "app.py").read_text()))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id.endswith("_log")}
    assert len(calls) == 9
    repo_id = str(indexed_shop.repo.id)
    for release in ("shop-v1", "shop-v2", "main"):
        logs = await store.release_logs(neo4j_driver, repo_id, indexed_shop.shas[release])
        assert {r["line"] for r in logs if r["path"] == "samples/shop/app.py"} == calls, release
    logs = {r["regex"]: r for r in await store.release_logs(neo4j_driver, repo_id, indexed_shop.shas["main"])}
    charged = logs[r"order_id=(.+) Charged ok receipt=(.+)"]
    assert (charged["symbol"], charged["logger"], charged["level"]) == (
        "samples/shop/app.py::charge_card", "payment", "INFO")
    assert logs["order_id=(.+) Checkout failed"]["symbol"] == "samples/shop/app.py::place_order"
    assert indexed_shop.index_logs[-1]["log_statements"] == 9


@pytest.fixture
async def repo_id(neo4j_driver):
    rid = str(uuid.uuid4())
    yield rid
    await store.delete_repo(neo4j_driver, rid)


def statement(template: str, line: int, symbol: str = "app.py::a") -> LogStatementRecord:
    return LogStatementRecord(symbol=symbol, path="app.py", line=line, level="INFO", template=template,
                              regex=template.replace("%s", "(.+)"), static=(), logger=None, language="python")


async def test_log_statements_are_versioned_per_release(neo4j_driver, repo_id):
    nodes = [NodeRecord(SymbolKind.FILE, "app.py", "app.py", 1, 20, "f", "python"),
             NodeRecord(F, "app.py::a", "app.py", 1, 10, "a", "python")]
    v1 = ParseResult("test", nodes, [], log_statements=[statement("started %s", 2), statement("old message", 3)])
    # v2: one message moved down a line, one was reworded
    v2 = ParseResult("test", nodes, [], log_statements=[statement("started %s", 4), statement("new message", 5)])
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=[], result=v1)
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s2", refs=[], result=v2)

    def summary(rows):
        return sorted((r["template"], r["line"], r["symbol"]) for r in rows)

    assert summary(await store.release_logs(neo4j_driver, repo_id, "s1")) == [
        ("old message", 3, "app.py::a"), ("started %s", 2, "app.py::a")]
    assert summary(await store.release_logs(neo4j_driver, repo_id, "s2")) == [
        ("new message", 5, "app.py::a"), ("started %s", 4, "app.py::a")]
    records, _, _ = await neo4j_driver.execute_query(
        "MATCH (l:LogStatement {repo_id: $id}) RETURN count(l) AS n", id=repo_id)
    assert records[0]["n"] == 3  # "started %s" is one node shared by both releases

    # reloading s2 without "new message" removes it; nothing else references it
    v2b = ParseResult("test", nodes, [], log_statements=[statement("started %s", 4)])
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s2", refs=[], result=v2b)
    assert summary(await store.release_logs(neo4j_driver, repo_id, "s2")) == [("started %s", 4, "app.py::a")]
    records, _, _ = await neo4j_driver.execute_query(
        "MATCH (l:LogStatement {repo_id: $id}) RETURN count(l) AS n", id=repo_id)
    assert records[0]["n"] == 2
