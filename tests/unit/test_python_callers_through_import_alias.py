"""`from m import symbol as other` must not hide the callers and references of `symbol`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import repo_map


def _rows(tmp_path: Path, source: str, symbol: str = "work") -> tuple[list[Any], list[Any]]:
    path = tmp_path / "use.py"
    path.write_text(source, encoding="utf-8")
    references, calls = repo_map._python_references_and_calls(path, symbol)
    return (
        [(row["line"], row["ref_kind"], row.get("alias")) for row in references],
        [(row["line"], row.get("alias")) for row in calls],
    )


def test_a_call_through_the_alias_is_found(tmp_path: Path) -> None:
    source = "from lib import work as w\n\ndef f():\n    return w(1)\n"
    assert _rows(tmp_path, source) == ([(4, "call", "w")], [(4, "w")])


def test_a_type_through_the_alias_is_found(tmp_path: Path) -> None:
    source = "from lib import Tool as T\n\ndef f(t: T):\n    return T()\n"
    references, calls = _rows(tmp_path, source, "Tool")
    assert references == [(3, "type", "T"), (4, "call", "T")]
    assert calls == [(4, "T")]


@pytest.mark.parametrize(
    "source",
    [
        "def f():\n    from lib import work as w\n    w()\n\ndef g():\n    w()\n",
        "from lib import work as w\nw()\n\n\ndef g(w):\n    w()\n",
        "from lib import work as w\nx = 1\nw()\ng = lambda w: w()\n",
    ],
    ids=["import inside another function", "parameter", "lambda parameter"],
)
def test_the_same_name_elsewhere_is_not_the_alias(tmp_path: Path, source: str) -> None:
    assert len(_rows(tmp_path, source)[1]) == 1


def test_only_the_symbol_itself_gives_an_alias(tmp_path: Path) -> None:
    source = "from lib import rework as w, other as o\nimport work as m\nw()\no()\nm()\n"
    assert _rows(tmp_path, source) == ([], [])


def test_callers_lists_the_function_that_calls_the_alias(tmp_path: Path) -> None:
    (tmp_path / "lib.py").write_text("def work(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "use.py").write_text(
        "from lib import work as w\n\n\ndef f():\n    return w(1)\n", encoding="utf-8"
    )
    payload = repo_map.build_symbol_callers("work", tmp_path)
    assert [(Path(c["file"]).name, c["line"]) for c in payload["callers"]] == [("use.py", 5)]
