"""Cross-service links: detectors (Python ast, Java regex), the overlay, and a two-service
fixture indexed into Neo4j where A -> HTTP route -> handler in B is one path."""
import shutil
import textwrap

import pytest
from gitutil import make_repo
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca.code.links import apply_overlay, detect_links, load_overlay
from rca.code.links.detect import normalize_path, url_path
from rca.code.links.overlay import Overlay, OverlayError
from rca.code.parsers import EdgeRecord, NodeRecord, ParseResult, Provenance, RelKind, SymbolKind
from rca.config import Settings
from rca.core.models import RepoCreate
from rca.db.repos import create_repo
from rca.graph import store
from rca.graph.driver import DATABASE
from rca.graph.indexer import GraphIndexer
from rca.repos.sync import sync_repo


def test_paths_are_normalized_so_both_sides_meet():
    assert normalize_path("/orders/{order_id}/") == normalize_path("orders/{id}") == "/orders/{}"
    assert normalize_path("/a//b?x=1") == "/a/b"
    assert url_path("http://inventory:8000/stock/{}") == "/stock/{}"
    assert url_path("{}/stock") == "/stock"  # base URL from a variable
    assert url_path("https://example.com") == "/"
    assert url_path("not a url") is None


def write(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(textwrap.dedent(text))


def parsed(files: dict[str, str], functions: dict[str, tuple[int, int]], extra_nodes=(), edges=()):
    """A ParseResult like the parser's: a FILE node per file, FUNCTION nodes at the given lines."""
    nodes = [NodeRecord(SymbolKind.FILE, f, f, 1, 99, "h") for f in files]
    nodes += [NodeRecord(SymbolKind.FUNCTION, q, q.split("::")[0], a, b, "h") for q, (a, b) in functions.items()]
    return ParseResult("test", [*nodes, *extra_nodes], list(edges))


PY_CLIENT = '''\
import httpx
from fastapi import FastAPI
from kafka import KafkaConsumer
from sqlalchemy import create_engine

app = FastAPI()
INVENTORY_URL = "http://inventory:8000"
engine = create_engine("postgresql+psycopg://u:p@db:5432/shop")


@app.get("/orders/{order_id}")
def reserve(order_id: int, item: str):
    httpx.post(f"{INVENTORY_URL}/stock/{item}/reserve", json={"order": order_id})
    client.get("/health")
    settings.get("timeout")  # a dict, not HTTP
    producer.send("orders.reserved", b"x")


def listen():
    for message in KafkaConsumer("orders.created"):
        pass
'''


def test_python_detector(tmp_path):
    write(tmp_path, {"app.py": PY_CLIENT})
    result = parsed({"app.py": PY_CLIENT}, {"app.py::reserve": (11, 16), "app.py::listen": (19, 21)})

    detect_links(tmp_path, result)

    links = {(link.kind.value, link.symbol, link.interface): link for link in result.links}
    assert set(links) == {
        ("CALLS_HTTP", "app.py::reserve", "http:POST /stock/{}/reserve"),
        ("CALLS_HTTP", "app.py::reserve", "http:GET /health"),
        ("PRODUCES", "app.py::reserve", "topic:orders.reserved"),
        ("CONSUMED_BY", "app.py::listen", "topic:orders.created"),
        ("READS", "app.py", "db:shop"),
        ("WRITES", "app.py", "db:shop"),
    }  # not the @app.get decorator, not settings.get("timeout")
    call = links[("CALLS_HTTP", "app.py::reserve", "http:POST /stock/{}/reserve")]
    assert call.provenance is Provenance.INFERRED and call.confidence < 1
    assert "app.py:13" in call.evidence
    assert {i.uid for i in result.interfaces} == {link.interface for link in result.links}


JAVA = {
    "src/main/java/a/OrderClient.java": '''\
package a;
class OrderClient {
    Order load(long id) {
        return restTemplate.getForObject("http://orders/api/orders/{id}", Order.class, id);
    }
    void cancel(long id) {
        webClient.delete().uri("/api/orders/{id}").retrieve();
    }
    void publish(Order o) {
        kafkaTemplate.send("orders.cancelled", o);
    }
    @KafkaListener(topics = {"orders.created", "orders.updated"}, groupId = "g")
    void onOrder(Order o) {
    }
}
''',
    "src/main/java/a/OwnerRepository.java": '''\
package a;
public interface OwnerRepository extends JpaRepository<Owner, Integer> {
}
''',
    "src/main/resources/application.properties": "spring.datasource.url=jdbc:postgresql://db:5432/petclinic\n",
    "src/main/resources/application-mysql.properties":
        "# MySQL\nspring.datasource.url=${MYSQL_URL:jdbc:mysql://localhost/clinic_mysql}\n",
}


def test_java_detector(tmp_path):
    write(tmp_path, JAVA)
    client = "src/main/java/a/OrderClient.java::OrderClient"
    props = "src/main/resources/application.properties"
    mysql = "src/main/resources/application-mysql.properties"
    result = parsed(JAVA, {f"{client}.load": (3, 5), f"{client}.cancel": (6, 8), f"{client}.publish": (9, 11),
                           f"{client}.onOrder": (13, 14)},
                    extra_nodes=[
                        NodeRecord(SymbolKind.CLASS, "src/main/java/a/OwnerRepository.java::OwnerRepository",
                                   "src/main/java/a/OwnerRepository.java", 2, 3, "h"),
                        NodeRecord(SymbolKind.CONFIG, f"{props}::spring.datasource.url", props, 1, 1, "h"),
                        NodeRecord(SymbolKind.CONFIG, f"{mysql}::spring.datasource.url", mysql, 2, 2, "h")])

    detect_links(tmp_path, result)

    assert {(link.kind.value, link.symbol.rsplit("::", 1)[1], link.interface) for link in result.links} == {
        ("CALLS_HTTP", "OrderClient.load", "http:GET /api/orders/{}"),
        ("CALLS_HTTP", "OrderClient.cancel", "http:DELETE /api/orders/{}"),
        ("PRODUCES", "OrderClient.publish", "topic:orders.cancelled"),
        ("CONSUMED_BY", "OrderClient.onOrder", "topic:orders.created"),  # annotation above the method
        ("CONSUMED_BY", "OrderClient.onOrder", "topic:orders.updated"),
        ("READS", "OwnerRepository", "db:petclinic"),
        ("WRITES", "OwnerRepository", "db:petclinic"),
        ("READS", "OwnerRepository", "db:clinic_mysql"),  # ${ENV_VAR:default} -> the default
        ("WRITES", "OwnerRepository", "db:clinic_mysql"),
    }


def test_routes_come_from_the_parsers_endpoints(tmp_path):
    endpoint = NodeRecord(SymbolKind.ENDPOINT, "b.py::stock@POST /stock/{sku}", "b.py", 3, 5, "h",
                          attrs={"method": "POST", "route": "/stock/{sku}", "framework": "fastapi"})
    result = parsed({"b.py": ""}, {"b.py::stock": (3, 5)}, extra_nodes=[endpoint],
                    edges=[EdgeRecord(RelKind.HANDLES, "b.py::stock", endpoint.qualname, 1.0)])
    detect_links(tmp_path, result)
    [link] = result.links
    assert (link.kind.value, link.symbol, link.interface, link.provenance) == \
        ("HANDLED_BY", "b.py::stock", "http:POST /stock/{}", Provenance.PARSED)


def test_overlay_wins_over_detection(tmp_path):
    write(tmp_path, {"app.py": PY_CLIENT})
    result = parsed({"app.py": PY_CLIENT}, {"app.py::reserve": (11, 16), "app.py::listen": (19, 21)})
    detect_links(tmp_path, result)
    overlay = Overlay.model_validate({
        "links": [{"repo": "shop", "symbol": "app.py::reserve", "kind": "CALLS_HTTP",
                   "to": "http:post /v2/stock/{sku}/reserve/", "note": "gateway rewrites the path"},
                  {"repo": "shop", "symbol": "app.py::gone", "kind": "PRODUCES", "to": "topic:x"},
                  {"repo": "other", "symbol": "app.py::listen", "kind": "PRODUCES", "to": "topic:y"}],
        "suppress": [{"repo": "shop", "symbol": "app.py::listen", "kind": "CONSUMED_BY",
                      "to": "topic:orders.created"}],
    })

    warnings = apply_overlay("shop", result, overlay)

    by_kind = {}
    for link in result.links:
        by_kind.setdefault((link.symbol, link.kind.value), []).append(link)
    [curated] = by_kind[("app.py::reserve", "CALLS_HTTP")]  # both detected calls replaced
    assert (curated.interface, curated.provenance, curated.confidence) == \
        ("http:POST /v2/stock/{}/reserve", Provenance.CURATED, 1.0)
    assert curated.evidence == "overlay.yaml: gateway rewrites the path"
    assert ("app.py::listen", "CONSUMED_BY") not in by_kind
    assert ("app.py::listen", "PRODUCES") not in by_kind  # another repo's row
    assert warnings == ["overlay: app.py::gone is not in this release of shop"]
    assert "http:GET /health" not in {i.uid for i in result.interfaces}


def test_overlay_file_errors_say_what_is_wrong(tmp_path):
    assert load_overlay(tmp_path / "missing.yaml") == Overlay()
    bad = tmp_path / "overlay.yaml"
    bad.write_text("links:\n  - repo: a\n    symbol: x\n    kind: CALLS_HTTP\n    to: 'ftp:nope'\n")
    with pytest.raises(OverlayError, match="expected 'http:<METHOD> <path>'"):
        load_overlay(bad)


# --- Two services, end to end (git + code-review-graph + Neo4j) ---------------------------------

CHECKOUT = '''\
import os

import httpx
from fastapi import FastAPI

app = FastAPI()
INVENTORY_URL = os.environ.get("INVENTORY_URL", "http://inventory:8001")


def reserve_items(sku: str, qty: int) -> None:
    response = httpx.post(f"{INVENTORY_URL}/stock/{sku}/reserve", json={"qty": qty})
    response.raise_for_status()


@app.post("/checkout")
def checkout(sku: str, qty: int) -> dict:
    reserve_items(sku, qty)
    return {"ok": True}
'''
INVENTORY = '''\
from fastapi import APIRouter, FastAPI

app = FastAPI()
router = APIRouter(prefix="/stock")


def take(sku: str, qty: int) -> None:
    pass


@router.post("/{item}/reserve")
def reserve(item: str, qty: int) -> dict:
    take(item, qty)
    return {"reserved": qty}


app.include_router(router)
'''

PATH = """
MATCH p = (a:Symbol {repo_id: $a})-[:CALLS*0..3]->(:Symbol)-[c:CALLS_HTTP]->(r:HttpRoute)
          -[:HANDLED_BY]->(h:Symbol {repo_id: $b})-[:CALLS*0..3]->(t:Symbol {repo_id: $b})
WHERE a.name = 'checkout' AND t.name = 'take'
RETURN [n IN nodes(p) | coalesce(n.qualname, n.name)] AS path, c.provenance AS provenance
"""


@pytest.fixture
async def two_services(db_session, neo4j_driver, tmp_path, require_service):
    if shutil.which("code-review-graph") is None:
        require_service("code-review-graph not installed; run: uv tool install code-review-graph==2.4.0")
    origin = make_repo(tmp_path / "origin", {"services/checkout/app.py": CHECKOUT,
                                             "services/inventory/app.py": INVENTORY})
    repos = {}
    for name in ("checkout", "inventory"):
        repos[name] = await create_repo(db_session, RepoCreate(name=name, url=str(origin),
                                                               subdir=f"services/{name}"))
    await db_session.commit()
    settings = Settings(_env_file=None, openrouter_api_key="test-key", repo_cache_dir=tmp_path / "repos",
                        graph_cache_dir=tmp_path / "graphs", overlay_file=tmp_path / "overlay.yaml")
    ctx = {"session_factory": async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                                                 expire_on_commit=False),
           "settings": settings, "indexer": GraphIndexer(neo4j_driver, settings), "job_id": "test"}
    yield repos, ctx, settings
    for repo in repos.values():
        await store.delete_repo(neo4j_driver, str(repo.id))


@pytest.mark.anyio
async def test_a_call_in_one_service_reaches_the_handler_in_another(two_services, neo4j_driver):
    repos, ctx, settings = two_services
    for repo in repos.values():
        assert await sync_repo(ctx, str(repo.id)) == "synced"

    ids = {"a": str(repos["checkout"].id), "b": str(repos["inventory"].id)}
    records, _, _ = await neo4j_driver.execute_query(PATH, ids, database_=DATABASE)
    assert [r["path"] for r in records] == [[
        "services/checkout/app.py::checkout", "services/checkout/app.py::reserve_items",
        "POST /stock/{}/reserve",
        "services/inventory/app.py::reserve", "services/inventory/app.py::take",
    ]]
    assert records[0]["provenance"] == "inferred"

    # The real gateway rewrites the path: an overlay row overrides the detected link.
    settings.overlay_file.write_text(textwrap.dedent("""\
        links:
          - repo: checkout
            symbol: services/checkout/app.py::reserve_items
            kind: CALLS_HTTP
            to: "http:POST /v2/stock/{sku}/reserve"
            note: gateway rewrites /stock to /v2/stock
        """))
    assert await sync_repo(ctx, str(repos["checkout"].id), reindex=True) == "synced"

    assert (await neo4j_driver.execute_query(PATH, ids, database_=DATABASE)).records == []
    records, _, _ = await neo4j_driver.execute_query(
        """
        MATCH (a:Symbol {repo_id: $a})-[c:CALLS_HTTP]->(r:HttpRoute)
        RETURN r.name AS route, c.provenance AS provenance, c.evidence AS evidence, c.releases AS releases
        """, ids, database_=DATABASE)
    rows = [dict(r) for r in records]
    assert [(r["route"], r["provenance"]) for r in rows] == [("POST /v2/stock/{}/reserve", "curated")]
    assert rows[0]["evidence"] == "overlay.yaml: gateway rewrites /stock to /v2/stock"
