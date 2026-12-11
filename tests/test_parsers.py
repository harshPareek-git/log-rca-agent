"""Parser adapter: Python extras (ast), the graph.db conversion (a handmade crg database, always
runs), and real code-review-graph runs on small fixtures (need the tool; fail in CI without it)."""
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from rca.code import outline
from rca.code.parsers import CrgParser, ParserError, Provenance, RelKind, SymbolKind
from rca.code.parsers import python_extras as px
from rca.config import PROJECT_ROOT

SHOP_APP = PROJECT_ROOT / "samples" / "shop" / "app.py"


# --- python_extras -----------------------------------------------------------------------------

ROUTED = '''\
from fastapi import APIRouter, FastAPI

app = FastAPI()
router = APIRouter(prefix="/orders")
other = object()


@app.get("/health")
def health():
    pass


@router.post("", status_code=201)
@some.other.decorator
async def create():
    pass


@router.get(path="/{id}")
def get(id: int):
    pass


@other.get("/not-a-route")
def nope():
    pass
'''


def test_python_extras_finds_routes_with_prefixes_and_decorator_starts():
    facts = px.analyze(ROUTED)
    assert facts.routes == [px.Route(9, "GET", "/health"), px.Route(15, "POST", "/orders"),
                            px.Route(20, "GET", "/orders/{id}")]
    assert facts.decorated_start == {9: 8, 15: 13, 20: 19, 25: 24}


def test_python_extras_unparseable_is_none():
    assert px.analyze("def broken(:\n") is None


# --- graph.db conversion (no crg needed) -------------------------------------------------------

def make_crg_db(data_dir: Path, root: str, nodes: list[dict], edges: list[dict], schema: str = "15") -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data_dir / "graph.db")
    con.execute("CREATE TABLE metadata (key TEXT, value TEXT)")
    con.executemany("INSERT INTO metadata VALUES (?, ?)",
                    [("schema_version", schema), ("repo_root", root), ("build_state", "complete")])
    con.execute("CREATE TABLE nodes (id INTEGER PRIMARY KEY, kind, qualified_name, file_path, line_start, "
                "line_end, language, is_test, signature, extra)")
    con.execute("CREATE TABLE edges (id INTEGER PRIMARY KEY, kind, source_qualified, target_qualified, line, "
                "confidence, confidence_tier, extra)")
    for n in nodes:
        con.execute("INSERT INTO nodes (kind, qualified_name, file_path, line_start, line_end, language, is_test, "
                    "signature, extra) VALUES (?,?,?,?,?,?,?,?,?)",
                    (n["kind"], n["qn"], n.get("file", n["qn"].split("::")[0]), n.get("start"), n.get("end"),
                     n.get("lang", "java"), n.get("test", 0), None, json.dumps(n.get("extra", {}))))
    for e in edges:
        con.execute("INSERT INTO edges (kind, source_qualified, target_qualified, line, confidence, confidence_tier, "
                    "extra) VALUES (?,?,?,?,?,?,?)",
                    (e["kind"], e["src"], e["dst"], e.get("line"), e.get("conf", 1.0), e.get("tier", "EXTRACTED"),
                     json.dumps(e.get("extra", {}))))
    con.commit()
    con.close()


@pytest.fixture
def java_db(tmp_path):
    """A tiny crg database for checkout/svc, as crg would write it for an absolute root."""
    checkout = tmp_path / "checkout"
    src = checkout / "svc" / "src" / "com" / "x"
    src.mkdir(parents=True)
    (src / "Base.java").write_text("package com.x;\nclass Base {}\n")
    (src / "Ctl.java").write_text("package com.x;\nclass Ctl extends Base {\n  @GetMapping(\"/a\")\n"
                                  "  String a() { return helper(); }\n  String helper() { return \"\"; }\n}\n")
    root = "/abs/build/root"  # crg's absolute root differs from where we read files: only the prefix matters
    base, ctl = f"{root}/src/com/x/Base.java", f"{root}/src/com/x/Ctl.java"
    endpoint = f"{ctl}::Ctl.a@GetMapping[0:0] GET /a"
    make_crg_db(tmp_path / "data", root, nodes=[
        {"kind": "File", "qn": base}, {"kind": "File", "qn": ctl},
        {"kind": "Class", "qn": f"{base}::Base", "start": 2, "end": 2},
        {"kind": "Class", "qn": f"{ctl}::Ctl", "start": 2, "end": 6},
        {"kind": "Function", "qn": f"{ctl}::Ctl.a", "start": 4, "end": 4},
        {"kind": "Function", "qn": f"{ctl}::Ctl.helper", "start": 5, "end": 5},
        {"kind": "Endpoint", "qn": endpoint, "file": ctl, "start": 0, "end": 0,
         "extra": {"annotation": "GetMapping", "http_method": "GET", "route": "/a"}},
        {"kind": "YamlPath", "qn": f"{root}/app.yml::server.port", "file": f"{root}/app.yml"},
    ], edges=[
        {"kind": "CONTAINS", "src": ctl, "dst": f"{ctl}::Ctl"},
        {"kind": "CONTAINS", "src": f"{root}/app.yml", "dst": f"{root}/app.yml::server.port"},
        {"kind": "INHERITS", "src": f"{ctl}::Ctl", "dst": "Base", "extra": {"java_type": "com.x.Base"}},
        {"kind": "INHERITS", "src": f"{ctl}::Ctl", "dst": "Serializable",
         "extra": {"java_type": "java.io.Serializable"}},
        {"kind": "CALLS", "src": f"{ctl}::Ctl.a", "dst": f"{ctl}::Ctl.helper", "line": 4},
        {"kind": "CALLS", "src": f"{ctl}::Ctl.a", "dst": f"{ctl}::Ctl.helper", "line": 4, "tier": "INFERRED",
         "conf": 0.8},
        {"kind": "CALLS", "src": f"{ctl}::Ctl.helper", "dst": f"{ctl}::Ctl.a", "tier": "AMBIGUOUS", "conf": 0.4,
         "line": 5},
        {"kind": "CALLS", "src": f"{ctl}::Ctl.a", "dst": "toString", "tier": "UNRESOLVED", "conf": 0.2},
        {"kind": "HANDLES", "src": f"{ctl}::Ctl.a", "dst": endpoint},
        {"kind": "REFERENCES", "src": ctl, "dst": "Base"},
    ])
    return checkout, tmp_path / "data"


def test_conversion_normalizes_paths_kinds_and_confidence(java_db):
    checkout, data = java_db
    result = _read(data, checkout)

    ctl = "svc/src/com/x/Ctl.java"
    nodes = {n.qualname: n for n in result.nodes}
    assert set(nodes) == {"svc/src/com/x/Base.java", ctl, "svc/src/com/x/Base.java::Base", f"{ctl}::Ctl",
                          f"{ctl}::Ctl.a", f"{ctl}::Ctl.helper", f"{ctl}::Ctl.a@GET /a"}
    assert all(n.path.startswith("svc/") for n in result.nodes)
    endpoint = nodes[f"{ctl}::Ctl.a@GET /a"]
    assert endpoint.kind is SymbolKind.ENDPOINT and endpoint.attrs["route"] == "/a"
    assert nodes[f"{ctl}::Ctl"].end_line == 6

    edges = {(e.kind, e.src, e.dst): e for e in result.edges}
    assert edges[(RelKind.INHERITS, f"{ctl}::Ctl", "svc/src/com/x/Base.java::Base")].confidence == 1.0
    call = edges[(RelKind.CALLS, f"{ctl}::Ctl.a", f"{ctl}::Ctl.helper")]
    assert (call.confidence, call.lines, call.provenance) == (1.0, (4,), Provenance.PARSED)  # duplicates merged
    assert edges[(RelKind.CALLS, f"{ctl}::Ctl.helper", f"{ctl}::Ctl.a")].confidence == 0.4  # ambiguous kept, < 1
    assert (RelKind.HANDLES, f"{ctl}::Ctl.a", f"{ctl}::Ctl.a@GET /a") in edges
    assert result.dropped == {"external INHERITS": 1, "skipped edge REFERENCES": 1, "skipped node YamlPath": 1,
                              "skipped-node CONTAINS": 1, "unresolved CALLS": 1}


def _read(data: Path, checkout: Path):
    parser = CrgParser(data)
    parser.__dict__["version"] = "test"  # skip running `code-review-graph --version`
    return parser.read(checkout, "svc")


def test_content_hash_ignores_moves_but_not_edits(java_db, tmp_path):
    checkout, data = java_db
    before = {n.qualname: n.content_hash for n in _read(data, checkout).nodes}
    ctl = checkout / "svc/src/com/x/Ctl.java"
    ctl.write_text(ctl.read_text().replace('return "";', 'return "changed";'))
    after = {n.qualname: n.content_hash for n in _read(data, checkout).nodes}
    changed = {q for q in before if before[q] != after[q]}
    assert changed == {"svc/src/com/x/Ctl.java", "svc/src/com/x/Ctl.java::Ctl", "svc/src/com/x/Ctl.java::Ctl.helper"}


def test_unknown_schema_version_is_refused(tmp_path):
    make_crg_db(tmp_path / "data", "/r", [], [], schema="16")
    with pytest.raises(ParserError, match="schema_version"):
        _read(tmp_path / "data", tmp_path)


def test_subdir_outside_checkout_is_refused(tmp_path):
    with pytest.raises(ParserError, match="outside"):
        CrgParser(tmp_path / "data").parse(tmp_path, "../elsewhere")


# --- Real code-review-graph runs ---------------------------------------------------------------

@pytest.fixture
def crg(require_service, tmp_path):
    if shutil.which("code-review-graph") is None:
        require_service("code-review-graph not installed; run: uv tool install code-review-graph==2.4.0")
    return lambda name="data": CrgParser(tmp_path / name)


@pytest.fixture
def shop_checkout(tmp_path):
    checkout = tmp_path / "repo"
    (checkout / "samples" / "shop").mkdir(parents=True)
    shutil.copy(SHOP_APP, checkout / "samples" / "shop" / "app.py")
    return checkout


def test_crg_shop_matches_the_ast_outline(crg, shop_checkout):
    result = crg().parse(shop_checkout, "samples/shop")

    path = "samples/shop/app.py"
    parsed = {(n.qualname.split("::", 1)[1], n.start_line, n.end_line) for n in result.nodes
              if n.path == path and n.kind in (SymbolKind.CLASS, SymbolKind.FUNCTION)}
    oracle = {(s.name, s.start, s.end) for s in outline.outline_file(SHOP_APP)}
    assert parsed == oracle
    endpoints = {n.qualname for n in result.nodes if n.kind is SymbolKind.ENDPOINT}
    assert endpoints == {f"{path}::health@GET /health", f"{path}::checkout@POST /checkout"}
    calls = {(e.src, e.dst) for e in result.edges if e.kind is RelKind.CALLS}
    assert (f"{path}::place_order", f"{path}::charge_card") in calls
    assert (f"{path}::checkout", f"{path}::place_order") in calls
    assert result.parser == "code-review-graph 2.4.0"


def test_crg_same_input_gives_identical_output(crg, shop_checkout):
    first = crg("a").parse(shop_checkout, "samples/shop")
    second = crg("b").parse(shop_checkout, "samples/shop")
    assert (first.nodes, first.edges, first.dropped) == (second.nodes, second.edges, second.dropped)


SPRING = {
    "src/main/java/com/acme/Base.java": "package com.acme;\n\npublic abstract class Base {\n    Long id;\n}\n",
    "src/main/java/com/acme/OrderRepository.java":
        "package com.acme;\n\npublic interface OrderRepository {\n    Order find(Long id);\n}\n",
    "src/main/java/com/acme/Order.java": "package com.acme;\n\npublic class Order extends Base {\n}\n",
    "src/main/java/com/acme/OrderController.java": """package com.acme;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

@RestController
public class OrderController {
    private final OrderRepository orders;

    public OrderController(OrderRepository orders) {
        this.orders = orders;
    }

    @GetMapping("/orders/{id}")
    public Order show(Long id) {
        return load(id);
    }

    private Order load(Long id) {
        return orders.find(id);
    }
}
""",
}


def test_crg_java_fixture(crg, tmp_path):
    checkout = tmp_path / "java"
    for name, text in SPRING.items():
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_text(text)

    result = crg().parse(checkout)

    ctl = "src/main/java/com/acme/OrderController.java::OrderController"
    nodes = {n.qualname: n for n in result.nodes}
    assert nodes[f"{ctl}.show@GET /orders/{{id}}"].kind is SymbolKind.ENDPOINT
    edges = {(e.kind, e.src, e.dst) for e in result.edges}
    assert (RelKind.HANDLES, f"{ctl}.show", f"{ctl}.show@GET /orders/{{id}}") in edges
    assert (RelKind.CALLS, f"{ctl}.show", f"{ctl}.load") in edges
    assert (RelKind.INHERITS, "src/main/java/com/acme/Order.java::Order",
            "src/main/java/com/acme/Base.java::Base") in edges
    assert all(not n.path.startswith("/") for n in result.nodes)


def test_crg_incremental_update_equals_a_full_build(crg, tmp_path):
    from gitutil import commit, git, make_repo

    repo = make_repo(tmp_path / "git", {"svc/app.py": SHOP_APP.read_text(), "svc/util.py": "def helper():\n    pass\n"})
    base = git(repo, "rev-parse", "HEAD")
    parser = crg("inc")
    parser.parse(repo, "svc")
    commit(repo, {"svc/util.py": "def helper():\n    return 1\n\n\ndef extra():\n    helper()\n"})

    incremental = parser.parse(repo, "svc", base_sha=base)
    full = crg("full").parse(repo, "svc")

    assert (incremental.nodes, incremental.edges) == (full.nodes, full.edges)
    assert incremental.parsed_files == 1
    assert full.parsed_files == 2
    with pytest.raises(ParserError, match="full commit sha"):
        parser.parse(repo, "svc", base_sha="--evil")
