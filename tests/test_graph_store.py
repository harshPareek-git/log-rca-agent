"""rca.db.graph against the test database."""

from pathlib import Path

import pytest
from sqlalchemy import select

from rca.code.indexer import NodeRecord, index_repo
from rca.code.kinds import EdgeKind, NodeKind
from rca.db.graph import count_nodes, store_nodes
from rca.db.models import Edge, Node

SHOP = Path(__file__).resolve().parents[1] / "samples" / "shop"
REPO, SHA = "shop", "a" * 40


def fn(qualname: str, start: int = 1, end: int = 2) -> NodeRecord:
    return NodeRecord(NodeKind.FUNCTION, qualname, "m.py", start, end, {"method": False, "async": False})


async def nodes(session, sha=SHA):
    stmt = select(Node).where(Node.repo == REPO, Node.sha == sha).order_by(Node.id)
    return (await session.execute(stmt.execution_options(populate_existing=True))).scalars().all()


@pytest.mark.anyio
async def test_index_shop_stores_every_function_once(db_session):
    records = index_repo(SHOP)

    first = await store_nodes(db_session, REPO, SHA, records)
    second = await store_nodes(db_session, REPO, SHA, records)

    assert (first.inserted, first.updated, first.unchanged, first.deleted) == (len(records), 0, 0, 0)
    assert (second.inserted, second.updated, second.unchanged, second.deleted) == (0, 0, len(records), 0)
    assert await count_nodes(db_session, REPO, SHA) == len(records)

    functions = {n.qualname for n in await nodes(db_session) if n.kind is NodeKind.FUNCTION}
    assert {"app.checkout", "app.charge_card", "app.place_order", "traffic.main"} <= functions
    assert len(functions) == 8


@pytest.mark.anyio
async def test_changed_node_is_updated_in_place(db_session):
    await store_nodes(db_session, REPO, SHA, [fn("m.f", 1, 2), fn("m.g", 4, 5)])
    before = {n.qualname: n.id for n in await nodes(db_session)}

    result = await store_nodes(db_session, REPO, SHA, [fn("m.f", 1, 2), fn("m.g", 10, 12)])

    assert (result.inserted, result.updated, result.unchanged) == (0, 1, 1)
    after = {n.qualname: n for n in await nodes(db_session)}
    assert after["m.g"].id == before["m.g"]  # same row, so edges to it survive
    assert (after["m.g"].start_line, after["m.g"].end_line) == (10, 12)


@pytest.mark.anyio
async def test_removed_code_is_deleted_with_its_edges(db_session):
    await store_nodes(db_session, REPO, SHA, [fn("m.f"), fn("m.g")])
    ids = {n.qualname: n.id for n in await nodes(db_session)}
    db_session.add(Edge(src=ids["m.f"], dst=ids["m.g"], kind=EdgeKind.CALLS))
    await db_session.flush()

    result = await store_nodes(db_session, REPO, SHA, [fn("m.f")])

    assert result.deleted == 1
    assert [n.qualname for n in await nodes(db_session)] == ["m.f"]
    assert (await db_session.execute(select(Edge))).scalars().all() == []


@pytest.mark.anyio
async def test_other_commits_and_repos_are_untouched(db_session):
    await store_nodes(db_session, REPO, SHA, [fn("m.f")])
    await store_nodes(db_session, "other", SHA, [fn("m.f")])

    await store_nodes(db_session, REPO, "b" * 40, [fn("m.g")])
    await store_nodes(db_session, REPO, SHA, [])  # empty code: deletes only (shop, SHA)

    assert await count_nodes(db_session, REPO, SHA) == 0
    assert await count_nodes(db_session, REPO, "b" * 40) == 1
    assert await count_nodes(db_session, "other", SHA) == 1


@pytest.mark.anyio
async def test_duplicate_keys_are_rejected(db_session):
    with pytest.raises(ValueError, match="duplicate"):
        await store_nodes(db_session, REPO, SHA, [fn("m.f"), fn("m.f", 5, 6)])
