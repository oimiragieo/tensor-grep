"""Removing code that is still called is at least as risky as editing it."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import diff_impact, repo_map

_KEEP = "def keep():\n    return 0\n"
_PAY = "\n\ndef pay(x):\n    return x\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "lib.py").write_text(_KEEP + _PAY, encoding="utf-8")
    for i in range(6):
        (tmp_path / f"use{i}.py").write_text(
            f"from lib import pay\n\n\ndef run{i}():\n    return pay({i})\n", encoding="utf-8"
        )
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "--", "lib.py", *(f"use{i}.py" for i in range(6)))
    _git(tmp_path, "commit", "-qm", "i")
    return tmp_path


def _removed(payload: dict[str, Any]) -> list[str]:
    return [s["name"] for s in payload["changed_symbols"] if s.get("removed")]


@pytest.mark.parametrize("new_lib", [_KEEP, _KEEP + _PAY.replace("pay", "pay2"), None])
@pytest.mark.parametrize("side", ["worktree", "staged", "range"])
def test_a_removed_function_that_is_still_called(
    project: Path, new_lib: str | None, side: str
) -> None:
    lib = project / "lib.py"
    if new_lib is None:
        lib.unlink()
    else:
        lib.write_text(new_lib, encoding="utf-8")
    if side != "worktree":
        _git(project, "add", "-u")
    if side == "range":
        _git(project, "commit", "-qm", "r")
    payload = diff_impact.build_diff_blast_radius(
        root=project, staged=side == "staged", ref="HEAD~1..HEAD" if side == "range" else None
    )
    assert "pay" in _removed(payload)
    assert payload["caller_count"] == 6
    assert payload["risk_tier"] == "critical"
    assert "deleted_files_symbols_not_analyzed" not in payload["downgrade_reasons"]


def test_a_removed_function_without_callers_adds_no_risk(project: Path) -> None:
    (project / "use5.py").write_text("from lib import pay\n", encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert _removed(payload) == ["run5"]
    assert payload["caller_count"] == 0
    assert payload["risk_tier"] in {"low", "medium"}


def test_deleting_a_file_that_nobody_uses_is_not_critical(project: Path) -> None:
    (project / "use5.py").unlink()
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert _removed(payload) == ["run5"]
    assert payload["risk_tier"] in {"low", "medium"}


def test_an_edited_function_is_not_called_removed(project: Path) -> None:
    (project / "lib.py").write_text(_KEEP + _PAY.replace("return x", "return x + 1"), "utf-8")
    assert _removed(diff_impact.build_diff_blast_radius(root=project)) == []


def test_an_old_version_that_cannot_be_read_is_disclosed(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "lib.py").write_text(_KEEP, encoding="utf-8")
    monkeypatch.setattr(repo_map, "_max_parse_bytes", lambda: 30)
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert "removed_symbols_not_analyzed" in payload["downgrade_reasons"]


@pytest.mark.parametrize(
    "new_pay",
    [
        "def pay(x, y=1):\n    return x\n",  # new signature
        "def pay(x):\n    return 1\n",  # a name disappears inside it
        "def pay(amount):\n    return amount\n",
    ],
)
def test_a_changed_function_is_reported_once_and_not_as_removed(
    project: Path, new_pay: str
) -> None:
    (project / "lib.py").write_text(_KEEP + "\n\n" + new_pay, encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert [s["name"] for s in payload["changed_symbols"]] == ["pay"]
    assert _removed(payload) == []


def test_a_removed_function_whose_name_stays_in_a_comment(project: Path) -> None:
    (project / "lib.py").write_text(_KEEP + "# pay was here\n", encoding="utf-8")
    assert _removed(diff_impact.build_diff_blast_radius(root=project)) == ["pay"]


def test_a_removed_constant_is_disclosed(project: Path) -> None:
    lib = project / "lib.py"
    lib.write_text("RATE = 3\n" + lib.read_text(encoding="utf-8"), encoding="utf-8")
    _git(project, "commit", "-qam", "c")
    lib.write_text(_KEEP + _PAY, encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert "removed_symbols_not_analyzed" in payload["downgrade_reasons"]
