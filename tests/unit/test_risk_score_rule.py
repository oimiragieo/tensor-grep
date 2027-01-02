"""The blast-radius score follows the tier thresholds; incomplete evidence never rates below high."""

from pathlib import Path

import pytest

from tensor_grep.cli.diff_impact import build_diff_blast_radius
from tensor_grep.cli.diff_impact_risk import blast_radius_score


def test_score_only_grows_with_files_and_callers() -> None:
    for fixed in (0, 7, 30, 80):
        for scores in (
            [blast_radius_score(n, fixed) for n in range(200)],
            [blast_radius_score(fixed, n) for n in range(200)],
        ):
            assert scores == sorted(scores)
            assert scores[-1] < 1.0


@pytest.mark.parametrize(
    ("files", "callers", "score"),
    [(0, 0, 0.0), (10, 0, 0.4), (0, 20, 0.4), (25, 0, 0.7), (0, 50, 0.7), (50, 0, 0.85)],
)
def test_score_fixed_points(files: int, callers: int, score: float) -> None:
    assert blast_radius_score(files, callers) == score


def _diff(path: str, line: int, text: str) -> str:
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -{line} +{line} @@\n-{text} \n+{text}\n"
    )


def _impact(root: Path, files: dict[str, str], changed: str, line: int = 1, **options):
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    text = files[changed].splitlines()[line - 1]
    return build_diff_blast_radius(root=root, diff_text=_diff(changed, line, text), **options)


_CORE = "def run():\n    return 1\n"


def test_one_caller_in_the_same_file_is_low(tmp_path: Path) -> None:
    source = _CORE + "\ndef other():\n    return run()\n"
    payload = _impact(tmp_path, {"core.py": source}, "core.py", 2)

    assert payload["risk_cap_evidence"] == "complete"
    assert (payload["risk_tier"], payload["blast_radius_score"]) == ("low", 0.04)


def test_documentation_only_change_is_low(tmp_path: Path) -> None:
    payload = _impact(tmp_path, {"README.md": "hello\n"}, "README.md")

    assert payload["risk_tier"] == "low"


def test_changed_constant_follows_the_same_rule(tmp_path: Path) -> None:
    source = "LIMIT = 1\n\ndef g():\n    return LIMIT\n"
    payload = _impact(tmp_path, {"core.py": source}, "core.py")

    assert payload["risk_cap_evidence"] == "complete"
    assert (payload["risk_tier"], payload["blast_radius_score"]) == ("low", 0.04)


_INCOMPLETE = {
    "dynamic_access": (
        {"core.py": _CORE, "use.py": "import core\nname = input()\ngetattr(core, name)()\n"},
        "core.py",
        {},
    ),
    "unparseable_file": (
        {"core.py": _CORE, "bad.py": "from core import run\ndef (:\n"},
        "core.py",
        {},
    ),
    "ambiguous_symbol": ({"core.py": _CORE, "twin.py": _CORE}, "core.py", {}),
    "capped_scan": ({"core.py": _CORE, "a.py": "x = 1\n"}, "core.py", {"max_repo_files": 1}),
    "deadline": ({"core.py": _CORE}, "core.py", {"deadline_seconds": 0.000001}),
    "language_without_callers": ({"core.kt": "fun run(): Int {\n    return 1\n}\n"}, "core.kt", {}),
}


@pytest.mark.parametrize("kind", sorted(_INCOMPLETE))
def test_incomplete_evidence_is_at_least_high(tmp_path: Path, kind: str) -> None:
    files, changed, options = _INCOMPLETE[kind]
    payload = _impact(tmp_path, files, changed, **options)

    assert payload["risk_tier"] in {"high", "critical"}, payload
    assert payload["blast_radius_score"] >= 0.4
    assert "incomplete_evidence" in payload["risk_reasons"]


def test_unreadable_diff_is_at_least_high(tmp_path: Path) -> None:
    payload = build_diff_blast_radius(root=tmp_path, diff_text="diff --git a/x.py b/x.py\n@@ junk")

    assert payload["partial"] is True
    assert (payload["risk_tier"], payload["blast_radius_score"]) == ("high", 0.4)


def test_unused_module_variable_is_low(tmp_path: Path) -> None:
    payload = _impact(tmp_path, {"core.py": "x = 1\n"}, "core.py")

    assert (payload["risk_tier"], payload["blast_radius_score"]) == ("low", 0.04)


def test_getattr_in_an_unrelated_file_keeps_the_evidence_complete(tmp_path: Path) -> None:
    other = "def pick(options):\n    return getattr(options, 'x', None)\n"
    payload = _impact(tmp_path, {"core.py": _CORE, "other.py": other}, "core.py", 2)

    assert payload["risk_cap_evidence"] == "complete"
    assert payload["risk_tier"] == "low"
