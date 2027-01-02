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
