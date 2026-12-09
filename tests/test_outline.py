from pathlib import Path

import pytest

from rca.code.outline import Symbol, iter_python_files, main, outline_file, outline_source

SOURCE = '''\
import functools


def top(a):
    def inner():
        return a
    return inner()


async def fetch():
    return 1


@functools.cache
@staticmethod
def decorated():
    return 2


class Cart:
    """A cart."""

    limit = 10

    def add(self, item):
        return item

    @property
    def size(self):
        return 0

    async def save(self):
        pass

    class Line:
        def total(self):
            return 0


if True:
    def conditional():
        pass
'''


def test_outline_lists_symbols_in_file_order() -> None:
    assert outline_source(SOURCE) == [
        Symbol("function", "top", 4, 7),
        Symbol("function", "fetch", 10, 11, is_async=True),
        Symbol("function", "decorated", 14, 17),
        Symbol("class", "Cart", 20, 37),
        Symbol("method", "Cart.add", 25, 26),
        Symbol("method", "Cart.size", 28, 30),
        Symbol("method", "Cart.save", 32, 33, is_async=True),
        Symbol("class", "Cart.Line", 35, 37),
        Symbol("method", "Cart.Line.total", 36, 37),
        Symbol("function", "conditional", 41, 42),
    ]


def test_inner_functions_are_skipped() -> None:
    names = [s.name for s in outline_source(SOURCE)]
    assert "inner" not in names
    assert "top.inner" not in names


def test_decorators_extend_start_line() -> None:
    source = "@a\n@b\ndef f():\n    pass\n"
    assert outline_source(source) == [Symbol("function", "f", 1, 4)]


def test_syntax_error_is_raised() -> None:
    with pytest.raises(SyntaxError):
        outline_source("def broken(:\n    pass\n")


def test_empty_source_has_no_symbols() -> None:
    assert outline_source("") == []
    assert outline_source("x = 1\n") == []


def test_iter_python_files_skips_cache_and_hidden(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("")
    (tmp_path / "b.py").write_text("")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "c.py").write_text("")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "d.py").write_text("")
    (tmp_path / "notes.txt").write_text("")

    found = [p.relative_to(tmp_path).as_posix() for p in iter_python_files(tmp_path)]
    assert found == ["b.py", "pkg/a.py"]


def test_shop_sample_outline() -> None:
    path = Path(__file__).resolve().parents[1] / "samples" / "shop" / "app.py"
    names = [(s.kind, s.name) for s in outline_file(path)]
    assert names == [
        ("function", "setup_logging"),
        ("class", "PaymentDeclined"),
        ("class", "OutOfStock"),
        ("function", "reserve_stock"),
        ("function", "release_stock"),
        ("function", "charge_card"),
        ("function", "place_order"),
        ("class", "CheckoutRequest"),
        ("function", "health"),
        ("function", "checkout"),
    ]


def test_main_reports_syntax_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "bad.py").write_text("def broken(:\n")
    (tmp_path / "good.py").write_text("def ok():\n    pass\n")

    assert main([str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "syntax error at line 1" in out
    assert "function       ok" in out


def test_main_rejects_missing_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["/no/such/path"]) == 2
    assert "does not exist" in capsys.readouterr().err
