"""The versioned code graph in Neo4j: loads are idempotent, releases share unchanged symbols,
and "the graph as of a release" is one query. Plus the whole sync -> parse -> load path."""
import uuid

import pytest
from gitutil import commit, git, make_repo
from sqlalchemy.ext.asyncio import async_sessionmaker

from rca.code.parsers import EdgeRecord, NodeRecord, ParseResult, RelKind, SymbolKind
from rca.config import PROJECT_ROOT, Settings
from rca.core.models import RepoCreate, RepoSyncStatus
from rca.db.models import Repo
from rca.db.repos import create_repo
from rca.graph import store
from rca.graph.driver import DATABASE
from rca.graph.indexer import GraphIndexer
from rca.repos.sync import sync_repo

pytestmark = pytest.mark.anyio
F = SymbolKind.FUNCTION


def node(qualname, kind=F, start=1, end=2, code=None):
    path = qualname.split("::")[0]
    return NodeRecord(kind, qualname, path, start, end, code or f"hash-of-{qualname}", "python")


def edge(src, dst, kind=RelKind.CALLS):
    return EdgeRecord(kind, src, dst, 1.0)


V1 = ParseResult("test", [node("app.py", SymbolKind.FILE, 1, 30), node("app.py::a"), node("app.py::b", start=4, end=6),
                          node("app.py::c", start=8, end=9)],
                 [edge("app.py::a", "app.py::b"), edge("app.py::b", "app.py::c"),
                  edge("app.py", "app.py::a", RelKind.CONTAINS)])
# v2: b's code changed and moved, c was deleted, d was added; b -> c became b -> d.
V2 = ParseResult("test", [node("app.py", SymbolKind.FILE, 1, 31, "file-v2"), node("app.py::a"),
                          node("app.py::b", start=5, end=7, code="b-v2"), node("app.py::d", start=10, end=11)],
                 [edge("app.py::a", "app.py::b"), edge("app.py::b", "app.py::d"),
                  edge("app.py", "app.py::a", RelKind.CONTAINS)])


@pytest.fixture
async def repo_id(neo4j_driver):
    rid = str(uuid.uuid4())
    yield rid
    await store.delete_repo(neo4j_driver, rid)


async def dump(driver, repo_id):
    """Every node and relationship of the repo with all properties, comparable with ==."""
    records, _, _ = await driver.execute_query(
        """
        MATCH (n) WHERE n.repo_id = $id OR n.id = $id
        OPTIONAL MATCH (n)-[r]->(m)
        RETURN labels(n) AS labels, properties(n) AS props,
               collect([type(r), properties(r), coalesce(m.uid, m.id)]) AS rels
        """, id=repo_id, database_=DATABASE)
    return sorted(str((r["labels"], sorted(r["props"].items()), sorted(map(str, r["rels"])))) for r in records)


async def test_loading_a_release_twice_changes_nothing(neo4j_driver, repo_id):
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=["v1"], result=V1)
    before = await dump(neo4j_driver, repo_id)
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=["v1"], result=V1)
    assert await dump(neo4j_driver, repo_id) == before
    assert await store.has_release(neo4j_driver, repo_id, "s1")
    assert not await store.has_release(neo4j_driver, repo_id, "s2")


async def test_releases_share_symbols_and_each_keeps_its_own_graph(neo4j_driver, repo_id):
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=["v1"], result=V1)
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s2", refs=["v2"], result=V2)

    records, _, _ = await neo4j_driver.execute_query(
        "MATCH (s:Symbol {repo_id: $id}) RETURN s.qualname AS q, s.name AS name ORDER BY q", id=repo_id,
        database_=DATABASE)
    assert [r["q"] for r in records] == ["app.py", "app.py::a", "app.py::b", "app.py::c", "app.py::d"]  # one each

    v1 = {r["qualname"]: r for r in await store.release_graph(neo4j_driver, repo_id, "s1")}
    v2 = {r["qualname"]: r for r in await store.release_graph(neo4j_driver, repo_id, "s2")}
    assert set(v1) == {"app.py", "app.py::a", "app.py::b", "app.py::c"}
    assert set(v2) == {"app.py", "app.py::a", "app.py::b", "app.py::d"}
    assert v1["app.py::b"]["edges"] == [["CALLS", "app.py::c"]]
    assert v2["app.py::b"]["edges"] == [["CALLS", "app.py::d"]]
    assert (v1["app.py::b"]["start_line"], v2["app.py::b"]["start_line"]) == (4, 5)
    unchanged = {q for q in set(v1) & set(v2) if v1[q]["content_hash"] == v2[q]["content_hash"]}
    assert unchanged == {"app.py::a"}


async def test_reloading_with_fewer_symbols_prunes(neo4j_driver, repo_id):
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=[], result=V1)
    smaller = ParseResult("test", V1.nodes[:2], [])
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=[], result=smaller)

    graph = await store.release_graph(neo4j_driver, repo_id, "s1")
    assert [r["qualname"] for r in graph] == ["app.py", "app.py::a"]
    assert all(r["edges"] == [] for r in graph)
    records, _, _ = await neo4j_driver.execute_query(
        "MATCH (s:Symbol {repo_id: $id}) RETURN count(s) AS n", id=repo_id, database_=DATABASE)
    assert records[0]["n"] == 2  # b and c were in no release any more: deleted


# --- sync -> parse -> load, end to end (real git, code-review-graph and Neo4j) ------------------

SHOP_V2 = (PROJECT_ROOT / "samples" / "shop" / "app.py").read_text()
SHOP_V1 = SHOP_V2.replace('settings["timeout_seconds"]', 'settings["timeout_s"]')


@pytest.fixture
async def synced_shop(db_session, neo4j_driver, tmp_path, require_service):
    import shutil
    if shutil.which("code-review-graph") is None:
        require_service("code-review-graph not installed; run: uv tool install code-review-graph==2.4.0")
    assert SHOP_V1 != SHOP_V2
    origin = make_repo(tmp_path / "origin", {"README.md": "monorepo\n", "samples/shop/app.py": SHOP_V1})
    git(origin, "tag", "shop-v1")
    commit(origin, {"samples/shop/app.py": SHOP_V2}, "config key renamed")
    git(origin, "tag", "shop-v2")
    commit(origin, {"README.md": "monorepo, later\n"}, "docs only")  # main: same shop code as v2

    repo = await create_repo(db_session, RepoCreate(name="shop", url=str(origin), subdir="samples/shop",
                                                    release_pattern="shop-v*"))
    await db_session.commit()
    settings = Settings(_env_file=None, openrouter_api_key="test-key", repo_cache_dir=tmp_path / "repos",
                        graph_cache_dir=tmp_path / "graphs")
    ctx = {"session_factory": async_sessionmaker(bind=db_session.bind, join_transaction_mode="create_savepoint",
                                                 expire_on_commit=False),
           "settings": settings, "indexer": GraphIndexer(neo4j_driver, settings), "job_id": "test"}
    yield repo, origin, ctx
    await store.delete_repo(neo4j_driver, str(repo.id))


async def test_sync_indexes_every_release_and_unchanged_functions_are_shared(synced_shop, neo4j_driver, db_session):
    repo, origin, ctx = synced_shop
    assert await sync_repo(ctx, str(repo.id)) == "synced"
    repo = await db_session.get(Repo, repo.id, populate_existing=True)
    assert repo.sync_status is RepoSyncStatus.READY

    v1_sha, v2_sha, main_sha = (git(origin, "rev-parse", r) for r in ("shop-v1", "shop-v2", "main"))
    records, _, _ = await neo4j_driver.execute_query(
        "MATCH (:Repo {id: $id})-[:HAS_RELEASE]->(r:Release) RETURN r.sha AS sha, r.refs AS refs",
        id=str(repo.id), database_=DATABASE)
    assert {r["sha"]: r["refs"] for r in records} == {v1_sha: ["shop-v1"], v2_sha: ["shop-v2"], main_sha: ["main"]}

    v1 = {r["qualname"]: r for r in await store.release_graph(neo4j_driver, str(repo.id), v1_sha)}
    v2 = {r["qualname"]: r for r in await store.release_graph(neo4j_driver, str(repo.id), v2_sha)}
    functions = {q for q, r in v1.items() if r["kind"] == "function"}
    assert functions == {q for q, r in v2.items() if r["kind"] == "function"}
    changed = {q for q in functions if v1[q]["content_hash"] != v2[q]["content_hash"]}
    assert changed == {"samples/shop/app.py::charge_card"}
    assert ["CALLS", "samples/shop/app.py::charge_card"] in v1["samples/shop/app.py::place_order"]["edges"]

    assert await sync_repo(ctx, str(repo.id)) == "unchanged"  # every release already in the graph


# --- Incremental loads (RCA-23) ----------------------------------------------------------------

W1 = ParseResult("test", [
    node("a.py", SymbolKind.FILE, 1, 9), node("a.py::a"), node("a.py::b", start=4, end=5),
    node("c.py", SymbolKind.FILE, 1, 9), node("c.py::c"),
    node("d.py", SymbolKind.FILE, 1, 9), node("d.py::d"),
], [edge("a.py::a", "a.py::b"), edge("a.py::b", "c.py::c"), edge("a.py::a", "d.py::d"),
    edge("a.py", "a.py::a", RelKind.CONTAINS), edge("c.py", "c.py::c", RelKind.CONTAINS)])
# c.py changed (c edited, c2 added, b now calls c2 too), d.py deleted, a.py untouched.
W2 = ParseResult("test", [
    node("a.py", SymbolKind.FILE, 1, 9), node("a.py::a"), node("a.py::b", start=4, end=5),
    node("c.py", SymbolKind.FILE, 1, 12, "c-file-v2"), node("c.py::c", code="c-v2"), node("c.py::c2", start=5, end=6),
], [edge("a.py::a", "a.py::b"), edge("a.py::b", "c.py::c"), edge("a.py::b", "c.py::c2"),
    edge("a.py", "a.py::a", RelKind.CONTAINS), edge("c.py", "c.py::c", RelKind.CONTAINS),
    edge("c.py", "c.py::c2", RelKind.CONTAINS)])


@pytest.fixture
async def other_repo_id(neo4j_driver):
    rid = str(uuid.uuid4())
    yield rid
    await store.delete_repo(neo4j_driver, rid)


async def test_incremental_load_equals_a_full_load(neo4j_driver, repo_id, other_repo_id):
    await store.load_release(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s1", refs=["v1"], result=W1)
    v1_before = await store.release_graph(neo4j_driver, repo_id, "s1")

    await store.load_release_incremental(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s2", refs=["v2"],
                                         result=W2, base_sha="s1", changed_paths=["c.py", "d.py"])
    await store.load_release(neo4j_driver, repo_id=other_repo_id, repo_name="t", sha="s2", refs=["v2"], result=W2)

    incremental = await store.release_graph(neo4j_driver, repo_id, "s2")
    assert incremental == await store.release_graph(neo4j_driver, other_repo_id, "s2")
    assert {r["qualname"] for r in incremental} == {n.qualname for n in W2.nodes}  # d.py is gone
    assert await store.release_graph(neo4j_driver, repo_id, "s1") == v1_before  # v1 untouched

    # And loading it again, either way, changes nothing.
    before = await dump(neo4j_driver, repo_id)
    await store.load_release_incremental(neo4j_driver, repo_id=repo_id, repo_name="t", sha="s2", refs=["v2"],
                                         result=W2, base_sha="s1", changed_paths=["c.py", "d.py"])
    assert await dump(neo4j_driver, repo_id) == before


SHOP_TRAFFIC = (PROJECT_ROOT / "samples" / "shop" / "traffic.py").read_text()


async def test_a_one_file_commit_reparses_only_that_file(synced_shop, neo4j_driver):
    from structlog.testing import capture_logs

    repo, origin, ctx = synced_shop
    commit(origin, {"samples/shop/traffic.py": SHOP_TRAFFIC}, "add traffic generator")
    assert await sync_repo(ctx, str(repo.id)) == "synced"
    before_sha = git(origin, "rev-parse", "main")

    commit(origin, {"samples/shop/traffic.py": SHOP_TRAFFIC.replace("def main", "def main_entry")}, "rename")
    with capture_logs() as logs:
        assert await sync_repo(ctx, str(repo.id)) == "synced"
    after_sha = git(origin, "rev-parse", "main")

    [indexed] = [e for e in logs if e["event"] == "release indexed"]
    assert (indexed["mode"], indexed["base_sha"], indexed["changed_files"], indexed["parsed_files"]) == \
        ("incremental", before_sha, 1, 1)
    assert indexed["parse_seconds"] >= 0 and indexed["load_seconds"] >= 0  # timing is logged

    before = {r["qualname"]: r for r in await store.release_graph(neo4j_driver, str(repo.id), before_sha)}
    after = {r["qualname"]: r for r in await store.release_graph(neo4j_driver, str(repo.id), after_sha)}
    assert set(before) ^ set(after) == {"samples/shop/traffic.py::main", "samples/shop/traffic.py::main_entry"}
    assert after["samples/shop/app.py::place_order"] == before["samples/shop/app.py::place_order"]
