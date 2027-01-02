"""Two rules of the diff-impact rating: nothing added lowers it, and incomplete is at least high."""

from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli.diff_impact import build_diff_blast_radius

_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_CORE = "def run():\n    return 1\n"


def _impact(root: Path, files: dict[str, str | bytes], changed: dict[str, int]) -> dict[str, Any]:
    """Write `files` and diff the given line of each `changed` file against itself."""
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())
    diff = ""
    for name, line in changed.items():
        text = str(files[name]).splitlines()[line - 1]
        diff += (
            f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
            f"@@ -{line} +{line} @@\n-{text} \n+{text}\n"
        )
    return build_diff_blast_radius(root=root, diff_text=diff)


def test_score_covers_the_totals_of_all_changed_symbols(tmp_path: Path) -> None:
    files: dict[str, str | bytes] = {}
    for i in range(28):
        files[f"lib{i}.py"] = f"def f{i}():\n    return 1\n"
        files[f"use{i}.py"] = f"from lib{i} import f{i}\n\ndef g{i}():\n    return f{i}()\n"
    payload = _impact(tmp_path, files, {f"lib{i}.py": 2 for i in range(28)})

    assert payload["risk_tier"] == "critical"
    assert payload["blast_radius_score"] >= 0.7


_DOCS: dict[str, str | bytes] = {f"doc{i}.md": "hello\n" for i in range(30)}
_DOC_LINES = dict.fromkeys(_DOCS, 1)
_DYNAMIC = "import core\nname = input()\ngetattr(core, name)()\n"
_UNPARSEABLE = "from core import run\ndef (:\n"

# Each row: a diff, and the same diff with one more file, symbol, use or caller.
_TWINS: dict[str, str | bytes] = {"util.py": _CORE, "leaf.py": _CORE}
_CALLS = "from {} import run\n\ndef {}():\n    return run()\n"

_EXTENSIONS: dict[str, tuple[dict, dict, dict, dict]] = {
    "unused_function_beside_many_documents": (
        _DOCS,
        _DOC_LINES,
        {**_DOCS, "core.py": _CORE},
        {**_DOC_LINES, "core.py": 2},
    ),
    "caller_of_a_symbol_a_test_only_names": (
        {"core.py": _CORE, "test_core.py": "from core import run\n"},
        {"core.py": 2},
        {"core.py": _CORE, "test_core.py": "from core import run\n\ndef test_run():\n    run()\n"},
        {"core.py": 2},
    ),
    "test_reference_beside_dynamic_access": (
        {"core.py": _CORE, "use.py": _DYNAMIC},
        {"core.py": 2},
        {"core.py": _CORE, "use.py": _DYNAMIC, "test_core.py": "from core import run\n"},
        {"core.py": 2},
    ),
    "import_beside_an_unparseable_file": (
        {"core.py": _CORE, "bad.py": _UNPARSEABLE},
        {"core.py": 2},
        {"core.py": _CORE, "bad.py": _UNPARSEABLE, "a.py": "import core\ncore.run\n"},
        {"core.py": 2},
    ),
    "caller_of_one_of_two_definitions": (
        _TWINS,
        {"util.py": 2},
        {**_TWINS, "a.py": _CALLS.format("util", "one")},
        {"util.py": 2},
    ),
    "caller_of_the_other_definition": (
        _TWINS,
        {"util.py": 2},
        {**_TWINS, "b.py": _CALLS.format("leaf", "two")},
        {"util.py": 2},
    ),
}


@pytest.mark.parametrize("name", sorted(_EXTENSIONS))
def test_adding_one_thing_never_lowers_the_rating(name: str, tmp_path: Path) -> None:
    files, lines, more_files, more_lines = _EXTENSIONS[name]
    before = _impact(tmp_path / "before", files, lines)
    after = _impact(tmp_path / "after", more_files, more_lines)

    assert _RANK[after["risk_tier"]] >= _RANK[before["risk_tier"]]
    assert after["blast_radius_score"] >= before["blast_radius_score"]


def test_a_known_use_is_not_missing_evidence(tmp_path: Path) -> None:
    files: dict[str, str | bytes] = {"core.py": _CORE, "test_core.py": "from core import run\n"}
    payload = _impact(tmp_path, files, {"core.py": 2})

    assert payload["risk_cap_evidence"] == "complete"
    assert payload["risk_tier"] == "low"
    assert "incomplete_evidence" not in payload["risk_reasons"]


_UNSEEN_USE = {
    "import_module": "import importlib\nm = importlib.import_module(input())\ngetattr(m, input())()\n",
    "from_import_module": "from importlib import import_module\ngetattr(import_module(input()), input())\n",
    "module_passed_on": "import core\n\ndef call(m, n):\n    return getattr(m, n)()\n\ncall(core, input())\n",
}


@pytest.mark.parametrize("name", sorted(_UNSEEN_USE))
def test_getattr_that_may_reach_the_changed_module_is_incomplete(name: str, tmp_path: Path) -> None:
    payload = _impact(tmp_path, {"core.py": _CORE, "use.py": _UNSEEN_USE[name]}, {"core.py": 2})

    assert payload["risk_cap_evidence"] == "incomplete"
    assert _RANK[payload["risk_tier"]] >= _RANK["high"]


def test_getattr_in_a_file_that_cannot_reach_the_module_stays_complete(tmp_path: Path) -> None:
    use = "def read(obj, field):\n    return getattr(obj, field)\n"
    payload = _impact(tmp_path, {"core.py": _CORE, "use.py": use}, {"core.py": 2})

    assert payload["risk_cap_evidence"] == "complete"
    assert payload["risk_tier"] == "low"


_CALL = "from core import run\n\ndef {}():\n    return run()\n"


@pytest.mark.parametrize(
    ("path", "second"),
    [
        ("wide.py", _CALL.format("two").encode("utf-16")),
        ("dist/built.py", _CALL.format("two")),
        ("wide.js", "export function two() {\n  return run();\n}\n".encode("utf-16")),
    ],
    ids=["utf16", "skipped_folder", "utf16_js"],
)
def test_one_readable_caller_does_not_hide_an_unread_one(
    path: str, second: str | bytes, tmp_path: Path
) -> None:
    files = {"core.py": _CORE, "one.py": _CALL.format("one"), path: second}
    payload = _impact(tmp_path, files, {"core.py": 2})

    assert _RANK[payload["risk_tier"]] >= _RANK["high"]
    assert "incomplete_evidence" in payload["risk_reasons"]


def test_a_name_defined_in_two_files_stays_doubtful_with_a_caller(tmp_path: Path) -> None:
    files = {**_TWINS, "a.py": _CALLS.format("util", "one")}
    payload = _impact(tmp_path, files, {"util.py": 2})

    assert payload["caller_count"] == 1
    assert _RANK[payload["risk_tier"]] >= _RANK["high"]
    assert "incomplete_evidence" in payload["risk_reasons"]


def test_a_rust_module_of_the_same_name_is_not_a_second_definition(tmp_path: Path) -> None:
    run = "pub fn run() -> u8 {\n    1\n}\n"
    files: dict[str, str | bytes] = {"src/run.rs": run, "src/lib.rs": "pub mod run;\n"}
    payload = _impact(tmp_path, files, {"src/run.rs": 2})

    assert "incomplete_evidence" not in payload["risk_reasons"]


_LITERAL = {
    "import_module": "import importlib\nm = importlib.import_module(input())\ngetattr(m, 'run')()\n",
    "module_passed_on": "import core\n\ndef call(m):\n    return getattr(m, 'run')()\n\ncall(core)\n",
}


@pytest.mark.parametrize("name", sorted(_LITERAL))
def test_a_literal_getattr_of_the_changed_name_is_incomplete(name: str, tmp_path: Path) -> None:
    payload = _impact(
        tmp_path / "same", {"core.py": _CORE, "use.py": _LITERAL[name]}, {"core.py": 2}
    )
    other = _LITERAL[name].replace("'run'", "'stop'")
    harmless = _impact(tmp_path / "other", {"core.py": _CORE, "use.py": other}, {"core.py": 2})

    assert payload["risk_cap_evidence"] == "incomplete"
    assert _RANK[payload["risk_tier"]] >= _RANK["high"]
    assert (harmless["risk_cap_evidence"], harmless["risk_tier"]) == ("complete", "low")
