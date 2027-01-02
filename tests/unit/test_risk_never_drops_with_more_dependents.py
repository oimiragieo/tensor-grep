"""Adding a dependent never lowers the blast-radius score or the diff-impact rating."""

from itertools import pairwise
from pathlib import Path

import pytest

from tensor_grep.cli import repo_map
from tensor_grep.cli.diff_impact import build_diff_blast_radius

_TIERS = ("low", "medium", "high", "critical")
_DIFF = (
    "diff --git a/app/core.py b/app/core.py\n"
    "--- a/app/core.py\n"
    "+++ b/app/core.py\n"
    "@@ -1,2 +1,2 @@\n"
    " def run():\n"
    "-    return 1\n"
    "+    return 2\n"
)


def _caller(name: str, statement: str) -> str:
    return f"{statement}\n\ndef {name}():\n    return run()\n"


# Each shape is a list of files added one at a time.
_SHAPES: dict[str, list[tuple[str, str]]] = {
    "callers": [(f"c{i}.py", _caller(f"c{i}", "from app.core import run")) for i in range(6)],
    "importers_only": [(f"i{i}.py", "import app.core\n") for i in range(6)],
    "second_level_through_the_package": [
        ("app/call0.py", _caller("call0", "from app.core import run")),
        *[(f"w{i}.py", "from app import call0\n") for i in range(3)],
        *[(f"v{i}.py", f"from app import w{i}\n") for i in range(3)],
    ],
    "second_level_by_module": [
        ("app/call0.py", _caller("call0", "from app.core import run")),
        *[(f"w{i}.py", "from app.call0 import call0\n") for i in range(5)],
    ],
    "tests_then_callers": [
        ("tests/test_core.py", _caller("test_run", "from app.core import run")),
        ("c0.py", _caller("c0", "from app.core import run")),
    ],
}


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_score_and_rating_only_grow(tmp_path: Path, shape: str) -> None:
    (tmp_path / "app").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    (tmp_path / "app" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "app" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    seen: list[tuple[float, int, float]] = []
    for name, text in [("", ""), *_SHAPES[shape]]:
        if name:
            (tmp_path / name).write_text(text, encoding="utf-8")
        radius = repo_map.build_symbol_blast_radius("run", tmp_path)
        diff = build_diff_blast_radius(root=tmp_path, diff_text=_DIFF)
        seen.append((
            diff["blast_radius_score"],
            _TIERS.index(diff["risk_tier"]),
            radius["blast_radius_score"],
        ))
    for before, after in pairwise(seen):
        assert all(new >= old for old, new in zip(before, after, strict=True)), seen
