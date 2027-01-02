"""Module-level UPPER_CASE assignments are definitions, as Go constants are."""

from pathlib import Path

from tensor_grep.cli import repo_map

SOURCE = """MAX_SIZE = 10
LIMIT: int = 5
A = B = 2
DECLARED: int
lower = 3


def f():
    INNER = 4
    return MAX_SIZE


class C:
    ATTRIBUTE = 5
"""


def test_module_constants_are_symbols(tmp_path: Path) -> None:
    path = tmp_path / "consts.py"
    path.write_text(SOURCE, encoding="utf-8")
    _, symbols = repo_map._python_imports_and_symbols(path)
    assert [(s["name"], s["line"]) for s in symbols if s["kind"] == "constant"] == [
        ("MAX_SIZE", 1),
        ("LIMIT", 2),
        ("A", 3),
        ("B", 3),
    ]


def test_defs_and_source_find_a_constant(tmp_path: Path) -> None:
    (tmp_path / "consts.py").write_text(SOURCE, encoding="utf-8")
    defs = repo_map.build_symbol_defs("MAX_SIZE", tmp_path)
    assert [(d["kind"], d["line"]) for d in defs["definitions"]] == [("constant", 1)]
    source = repo_map.build_symbol_source("LIMIT", tmp_path)
    assert [s["source"].strip() for s in source["sources"]] == ["LIMIT: int = 5"]
