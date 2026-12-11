"""Commits since the previous release, and the symbols each one modified (MODIFIED_BY)."""

import pytest
from gitutil import commit, git, make_repo

from rca.code.parsers import NodeRecord, SymbolKind
from rca.graph import store
from rca.graph.indexer import modified_symbols
from rca.repos import history
from rca.repos.history import Hunk

pytestmark = pytest.mark.anyio


def test_parse_diff_and_touched_lines():
    diff = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -3 +3 @@ def f():
-    return 1
+    return 2
@@ -10,2 +9,0 @@ def g():
@@ -20,0 +19,3 @@
diff --git a/old.py b/old.py
--- a/old.py
+++ /dev/null
@@ -1,4 +0,0 @@
"""
    hunks, deleted = history.parse_diff(diff)
    assert hunks == {"app.py": [Hunk(3, 1, 3, 1), Hunk(10, 2, 9, 0), Hunk(20, 0, 19, 3)]}
    assert deleted == {"old.py"}
    assert history.touched_lines(hunks["app.py"]) == [3, 9, 19, 20, 21]


def test_map_line_follows_later_edits():
    later = [Hunk(2, 0, 3, 5), Hunk(10, 3, 15, 1)]  # 5 lines inserted after line 2; lines 10-12 -> 1 line
    assert history.map_line(1, later) == 1
    assert history.map_line(2, later) == 2
    assert history.map_line(3, later) == 8
    assert history.map_line(9, later) == 14
    assert history.map_line(11, later) == 15  # changed again later: where that change is
    assert history.map_line(13, later) == 16  # +5 -2


def nodes_for(path: str, spans: dict[str, tuple[int, int]], length: int) -> list[NodeRecord]:
    return [NodeRecord(SymbolKind.FILE, path, path, 1, length, "h"),
            *(NodeRecord(SymbolKind.FUNCTION, f"{path}::{n}", path, a, b, "h") for n, (a, b) in spans.items())]


def code(funcs: dict[str, str], header: str = "") -> str:
    return header + "".join(f"def {name}():\n    return {body}\n\n" for name, body in funcs.items())


def test_commits_since_maps_each_commit_to_the_release(tmp_path):
    repo = make_repo(tmp_path / "r", {"app.py": code({"a": "1", "b": "1", "c": "1"})})
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, {"app.py": code({"a": "1", "b": "2", "c": "1"})}, "fix b")
    # a later commit pushes everything down 3 lines and changes c
    commit(repo, {"app.py": code({"a": "1", "b": "2", "c": "3"}, "import os\nimport re\n\n")}, "imports; fix c")
    commit(repo, {"README": "x"}, "outside the subdir")  # not in scope when scoped to app.py's dir? (root)
    sha = git(repo, "rev-parse", "HEAD")

    commits, truncated = history.commits_since(repo, base, sha)
    assert not truncated
    assert [c.message for c in commits] == ["outside the subdir", "imports; fix c", "fix b"]
    nodes = nodes_for("app.py", {"a": (4, 5), "b": (7, 8), "c": (10, 11)}, 12)
    modified = {c.message: modified_symbols(c.lines, nodes) for c in commits}
    assert modified["fix b"] == [{"symbol": "app.py::b", "lines": [8]}]  # line 5 then, line 8 now
    assert modified["imports; fix c"] == [{"symbol": "app.py", "lines": [1, 2, 3]},
                                          {"symbol": "app.py::c", "lines": [11]}]
    assert modified["outside the subdir"] == []

    assert history.previous_release(repo, sha, {base, "f" * 40}) == base
    assert history.previous_release(repo, sha, set()) is None
    capped, truncated = history.commits_since(repo, base, sha, limit=2)
    assert truncated and len(capped) == 2


async def test_the_v2_bug_commit_modified_exactly_charge_card(indexed_shop, neo4j_driver):
    repo_id = str(indexed_shop.repo.id)
    v1, v2, main = (indexed_shop.shas[r] for r in ("shop-v1", "shop-v2", "main"))

    v2_commits = await store.release_commits(neo4j_driver, repo_id, v2)
    assert [(c["message"], c["modified"]) for c in v2_commits] == [
        ("shop: use clearer name for payment timeout setting",
         [{"symbol": "samples/shop/app.py::charge_card", "lines": [79]}])]
    assert v2_commits[0]["sha"] == v2

    v1_commits = await store.release_commits(neo4j_driver, repo_id, v1)
    assert [c["message"] for c in v1_commits] == ["initial"]  # the first release: its history
    main_commits = await store.release_commits(neo4j_driver, repo_id, main)
    assert [c["message"] for c in main_commits] == ["change"]
    touched = {m["symbol"] for m in main_commits[0]["modified"]}
    assert "samples/shop/util.py::place_order" in touched
    assert not any(s.startswith("samples/shop/app.py") for s in touched)

    records, _, _ = await neo4j_driver.execute_query(
        """MATCH (r:Release {uid: $uid}) RETURN r.previous_sha AS previous""", uid=store.release_uid(repo_id, v2))
    assert records[0]["previous"] == v1
    assert indexed_shop.index_logs[-1]["commits"] == 1


async def test_reindexing_a_release_rewrites_its_history(indexed_shop, neo4j_driver):
    from rca.repos.sync import sync_repo

    repo_id = str(indexed_shop.repo.id)
    v2 = indexed_shop.shas["shop-v2"]
    before = await store.release_commits(neo4j_driver, repo_id, v2)
    assert await sync_repo(indexed_shop.ctx, repo_id, reindex=True) == "synced"
    assert await store.release_commits(neo4j_driver, repo_id, v2) == before
    records, _, _ = await neo4j_driver.execute_query(
        "MATCH (:Symbol {repo_id: $id})-[e:MODIFIED_BY]->(c:Commit) RETURN c.message AS m, count(e) AS n",
        id=repo_id)
    counts = {r["m"]: r["n"] for r in records}
    assert counts["shop: use clearer name for payment timeout setting"] == 1
