from pathlib import Path, PurePosixPath

import pytest

from rca.code.indexer import NodeRecord, index_repo, module_name
from rca.code.kinds import NodeKind

SHOP = Path(__file__).resolve().parents[1] / "samples" / "shop"


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.mark.parametrize(
    ("rel", "expected"),
    [("app.py", "app"), ("pkg/mod.py", "pkg.mod"), ("pkg/__init__.py", "pkg"), ("__init__.py", "__init__")],
)
def test_module_name(rel: str, expected: str) -> None:
    assert module_name(PurePosixPath(rel)) == expected


def test_index_repo_builds_qualified_nodes(tmp_path: Path) -> None:
    write(tmp_path, "pkg/__init__.py", "")
    write(tmp_path, "pkg/cart.py", (
        "class Cart:\n    async def add(self):\n        pass\n\n\n"
        "def total():\n    return 0\n"
    ))

    assert index_repo(tmp_path) == [
        NodeRecord(NodeKind.MODULE, "pkg", "pkg/__init__.py", 1, 1, {"package": True}),
        NodeRecord(NodeKind.MODULE, "pkg.cart", "pkg/cart.py", 1, 7),
        NodeRecord(NodeKind.CLASS, "pkg.cart.Cart", "pkg/cart.py", 1, 3),
        NodeRecord(NodeKind.FUNCTION, "pkg.cart.Cart.add", "pkg/cart.py", 2, 3, {"method": True, "async": True}),
        NodeRecord(NodeKind.FUNCTION, "pkg.cart.total", "pkg/cart.py", 6, 7, {"method": False, "async": False}),
    ]


def test_redefinitions_get_unique_qualnames(tmp_path: Path) -> None:
    source = (
        "class C:\n"
        "    @property\n"
        "    def x(self):\n"
        "        return 1\n"
        "    @x.setter\n"
        "    def x(self, v):\n"
        "        pass\n"
    )
    write(tmp_path, "m.py", source)
    funcs = [r for r in index_repo(tmp_path) if r.kind is NodeKind.FUNCTION]
    assert [(r.qualname, r.start_line) for r in funcs] == [("m.C.x", 2), ("m.C.x#2", 5)]
    assert funcs[1].attrs["duplicate_of"] == "m.C.x"
    assert len({r.key for r in index_repo(tmp_path)}) == len(index_repo(tmp_path))


def test_unparseable_file_keeps_module_node(tmp_path: Path) -> None:
    write(tmp_path, "bad.py", "x = 1\ndef broken(:\n    pass\n")
    write(tmp_path, "latin.py", "")
    (tmp_path / "latin.py").write_bytes(b"s = '\xe9'\n")

    records = {r.qualname: r for r in index_repo(tmp_path)}
    assert set(records) == {"bad", "latin"}
    assert records["bad"].end_line == 3
    assert "SyntaxError" in records["bad"].attrs["parse_error"]
    assert "line 2" in records["bad"].attrs["parse_error"]
    assert "UnicodeDecodeError" in records["latin"].attrs["parse_error"]


def test_root_inside_hidden_directory_still_indexed(tmp_path: Path) -> None:
    root = tmp_path / ".cache" / "repo"
    write(root, "a.py", "def f():\n    pass\n")
    write(root, ".venv/lib/b.py", "def g():\n    pass\n")
    write(root, "venv/c.py", "")
    assert [r.qualname for r in index_repo(root)] == ["a", "a.f"]


def test_index_repo_rejects_file(tmp_path: Path) -> None:
    write(tmp_path, "a.py", "")
    with pytest.raises(NotADirectoryError):
        index_repo(tmp_path / "a.py")


def test_shop_sample_functions() -> None:
    records = index_repo(SHOP)
    functions = sorted(r.qualname for r in records if r.kind is NodeKind.FUNCTION)
    assert functions == [
        "app.charge_card",
        "app.checkout",
        "app.health",
        "app.place_order",
        "app.release_stock",
        "app.reserve_stock",
        "app.setup_logging",
        "traffic.main",
    ]
    assert [r.qualname for r in records if r.kind is NodeKind.MODULE] == ["app", "traffic"]
    assert all(r.path in {"app.py", "traffic.py"} for r in records)
