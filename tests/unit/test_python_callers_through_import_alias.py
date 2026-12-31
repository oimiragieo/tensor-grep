"""`from m import symbol as other` must not hide the callers and references of `symbol`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from lsprotocol.types import Location, Position, Range

from tensor_grep.cli import repo_map
from tensor_grep.cli.lsp_position_encoding import resolve_symbol_location_and_span
from tensor_grep.cli.lsp_rename_python import ConfinedDocument, plan_python_workspace_rename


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
        "from lib import work as w\nw()\n\ndef g():\n    w = print\n    w()\n",
        "from lib import work as w\nw()\n\ndef g():\n    from os import sep as w\n    w()\n",
        "from lib import work as w\nw()\nx = [w() for w in y]\n",
        "from lib import work as w\nw()\n\ndef g():\n    try:\n        pass\n"
        "    except E as w:\n        w()\n",
        "@w()\ndef f():\n    from lib import work as w\n    w()\n",
        "from lib import work as w\nw()\n\nclass C:\n    w = print\n    w()\n",
    ],
    ids=[
        "import inside another function",
        "parameter",
        "lambda parameter",
        "assignment",
        "other import",
        "comprehension",
        "except",
        "decorator outside the import",
        "class body",
    ],
)
def test_the_same_name_elsewhere_is_not_the_alias(tmp_path: Path, source: str) -> None:
    assert len(_rows(tmp_path, source)[1]) == 1


@pytest.mark.parametrize(
    "source",
    [
        "from lib import work as w\n\ndef f(w=w()):\n    pass\n",
        "from lib import work as w\n\n@w()\ndef f(w):\n    pass\n",
        "from lib import work as w\n\ndef f(k=lambda w: 1):\n    w()\n",
        "from lib import (\n    work  # why\n    as w,\n)\nw()\n",
        "try:\n    from lib import work as w\nexcept ImportError:\n    w = None\nw()\n",
        "from lib import work as w\nx = [w(i) for i in y]\n",
        "from lib import work as w\nx = [v for w in w() for v in w]\n",
        "from lib import work as w\n\nclass C:\n    w = 1\n    def f(self):\n        w()\n",
        "class C:\n    from lib import work as w\n    x = w()\n",
    ],
    ids=[
        "default",
        "decorator",
        "nested lambda",
        "comment",
        "fallback",
        "comprehension",
        "first iterable",
        "method",
        "class body",
    ],
)
def test_the_alias_is_found_in(tmp_path: Path, source: str) -> None:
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


def test_the_editor_position_of_a_reference_is_the_alias() -> None:
    line = Range(start=Position(line=2, character=0), end=Position(line=2, character=8))
    location, span = resolve_symbol_location_and_span(
        {"name": "work", "alias": "w", "line": 3},
        Location(uri="file:///repo/use.py", range=line),
        text="from lib import work as w\n\nx = w(1)\n",
        encoding="utf-16",
        is_definition=False,
        ast_spans=({}, {}),
    )
    assert span == (4, 5)
    assert (location.range.start.character, location.range.end.character) == (4, 5)


def test_a_rename_edits_the_import_and_leaves_the_alias(tmp_path: Path) -> None:
    sources = {
        "lib.py": "def work(x):\n    return x\n",
        "use.py": "from lib import work as w\nfrom vendor.lib import *\nw(1)\n",
    }
    docs = {}
    for name, text in sources.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        docs[str(path)] = ConfinedDocument(path.resolve(), path.as_uri(), text)
    use = str(tmp_path / "use.py")

    plan = plan_python_workspace_rename(
        workspace_root=tmp_path,
        target_def_doc=docs[str(tmp_path / "lib.py")],
        symbol="work",
        candidate_docs=docs,
        ref_entries_by_file={use: [{"name": "work", "alias": "w", "line": 3}]},
        new_name="labour",
    )

    assert plan is not None
    assert {Path(key).name: spans for key, spans in plan.items()} == {
        "lib.py": {0: [(4, 8)]},
        "use.py": {0: [(16, 20)]},
    }


def test_the_symbol_itself_wins_on_a_line_that_also_uses_the_alias(tmp_path: Path) -> None:
    (tmp_path / "lib.py").write_text("def work(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "use.py").write_text(
        "from lib import work, work as w\nx = w(work)\n", encoding="utf-8"
    )
    rows = repo_map.build_symbol_refs("work", tmp_path)["references"]
    assert [row.get("alias") for row in rows if row["line"] == 2 and "w(work)" in row["text"]] == [
        None
    ]
