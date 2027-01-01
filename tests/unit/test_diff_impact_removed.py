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


@pytest.mark.parametrize("note", ["    # was: pay\n", '    """Replaces pay."""\n'])
def test_a_rename_that_mentions_the_old_name(project: Path, note: str) -> None:
    (project / "lib.py").write_text(
        f"{_KEEP}\n\ndef pay2(x):\n{note}    return x\n", encoding="utf-8"
    )
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert _removed(payload) == ["pay"]
    assert payload["caller_count"] == 6


@pytest.mark.parametrize("side", ["staged", "range"])
def test_the_working_tree_does_not_hide_a_removal(project: Path, side: str) -> None:
    lib = project / "lib.py"
    before = lib.read_text(encoding="utf-8")
    lib.write_text(_KEEP + "# pay was here\n", encoding="utf-8")
    _git(project, "add", "-u")
    if side == "range":
        _git(project, "commit", "-qm", "r")
    lib.write_text(before, encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(
        root=project, staged=side == "staged", ref="HEAD~1..HEAD" if side == "range" else None
    )
    assert _removed(payload) == ["pay"]
    assert payload["caller_count"] == 6


@pytest.mark.parametrize("used", [True, False])
def test_a_removed_constant(project: Path, used: bool) -> None:
    lib = project / "lib.py"
    lib.write_text("RATE = 3\n" + lib.read_text(encoding="utf-8"), encoding="utf-8")
    if used:
        (project / "use0.py").write_text(
            "from lib import RATE\n\n\ndef cost():\n    return RATE * 2\n", encoding="utf-8"
        )
    _git(project, "commit", "-qam", "c")
    lib.write_text(_KEEP + _PAY, encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert _removed(payload) == ["RATE"]
    assert bool(payload["caller_count"]) is used
    assert payload["downgrade_reasons"] == []
    if not used:
        assert payload["risk_tier"] in {"low", "medium"}


def test_deleting_unused_code_and_a_text_file_is_not_critical(project: Path) -> None:
    (project / "old.py").write_text("LIMIT = 3\n\n\ndef zz():\n    return LIMIT\n", "utf-8")
    (project / "README.md").write_text("old\n", encoding="utf-8")
    _git(project, "add", "--", "old.py", "README.md")
    _git(project, "commit", "-qm", "o")
    (project / "old.py").unlink()
    (project / "README.md").unlink()
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert sorted(_removed(payload)) == ["LIMIT", "zz"]
    assert payload["risk_tier"] == "low"
    assert payload["downgrade_reasons"] == ["deleted_files_symbols_not_analyzed"]  # the README


def test_a_script_with_its_own_main_does_not_use_the_deleted_one(project: Path) -> None:
    for name in ("one.py", "two.py", "three.py"):
        (project / name).write_text("def main():\n    return 1\n\n\nmain()\n", encoding="utf-8")
    _git(project, "add", "--", "one.py", "two.py", "three.py")
    _git(project, "commit", "-qm", "s")
    (project / "one.py").unlink()
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert payload["caller_count"] == 0
    assert payload["risk_tier"] == "low"


def test_a_caller_with_a_method_of_the_same_name_counts(project: Path) -> None:
    for i in range(6):
        (project / f"use{i}.py").write_text(
            "from lib import pay\n\n\nclass Order:\n    def pay(self):\n        return pay(1)\n",
            encoding="utf-8",
        )
    _git(project, "commit", "-qam", "m")
    (project / "lib.py").write_text(_KEEP, encoding="utf-8")
    assert diff_impact.build_diff_blast_radius(root=project)["caller_count"] >= 6


def test_unused_removed_functions_are_not_searched_one_by_one(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "".join(f"def gone_{i}():\n    return 1\n\n\n" for i in range(50))
    (project / "big.py").write_text(body, encoding="utf-8")
    _git(project, "add", "--", "big.py")
    _git(project, "commit", "-qm", "b")
    (project / "big.py").unlink()
    (project / "lib.py").write_text(_KEEP, encoding="utf-8")
    searched: list[str] = []
    real = diff_impact.build_symbol_blast_radius_from_map
    monkeypatch.setattr(
        diff_impact,
        "build_symbol_blast_radius_from_map",
        lambda m, name, **k: searched.append(name) or real(m, name, **k),
    )
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert len(_removed(payload)) == 51
    assert set(searched) == {"keep", "pay"}  # `keep` is next to the removed lines


def test_a_deadline_while_reading_the_old_version_is_partial(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def late(*_: Any) -> bytes:
        raise diff_impact._BlobDeadline

    (project / "lib.py").unlink()
    monkeypatch.setattr(diff_impact, "_read_blob", late)
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert payload["partial"] is True
    assert "deadline_exceeded" in payload["downgrade_reasons"]


def _commit_files(project: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text, encoding="utf-8")
    _git(project, "add", "--", *files)
    _git(project, "commit", "-qm", "f")


def test_a_method_removed_from_a_base_class_behind_a_re_export(project: Path) -> None:
    child = (
        "from shop import Base\n\n\nclass C(Base):\n    def save(self):\n        super().save()\n"
    )
    base = "class Base:\n    def other(self):\n        return 1\n"
    _commit_files(
        project,
        {
            "shop/__init__.py": "from .billing.core import Base\n",
            "shop/billing/__init__.py": "",
            "shop/billing/core.py": base + "\n    def save(self):\n        return 2\n",
            **{f"child{i}.py": child for i in range(3)},
        },
    )
    (project / "shop/billing/core.py").write_text(base, encoding="utf-8")
    assert diff_impact.build_diff_blast_radius(root=project)["caller_count"] >= 3


def test_a_caller_that_names_the_old_path_of_a_moved_file(project: Path) -> None:
    use = "from lib import pay\n\n\nclass O:\n    def pay(self):\n        return pay(1)\n"
    _commit_files(project, {f"use{i}.py": use for i in range(6)})
    _git(project, "mv", "lib.py", "bank.py")
    (project / "bank.py").write_text(_KEEP, encoding="utf-8")
    _git(project, "add", "--", "bank.py")
    assert diff_impact.build_diff_blast_radius(root=project, staged=True)["caller_count"] >= 6


@pytest.mark.parametrize(
    "pay",
    [
        "export default function pay(x) {\n  return x;\n}\n",
        "function pay(x) {\n  return x;\n}\nexport { pay as default };\n",
        "function pay(x) {\n  return x;\n}\nmodule.exports = pay;\n",
    ],
)
def test_a_removed_default_export_is_disclosed(project: Path, pay: str) -> None:
    keep = "export function keep() {\n  return 0;\n}\n"
    _commit_files(
        project,
        {
            "a.ts": keep + pay,
            "b.ts": "import charge from './a';\nexport function run() {\n  return charge(1);\n}\n",
        },
    )
    (project / "a.ts").write_text(keep, encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert "removed_symbols_not_analyzed" in payload["downgrade_reasons"]


_ANONYMOUS = ["export default function (x) {\n  return x;\n}\n", "export default (x) => x;\n"]


@pytest.mark.parametrize("anonymous", _ANONYMOUS)
@pytest.mark.parametrize("keep", ["", "export function keep() {\n  return 0;\n}\n"])
def test_a_removed_unnamed_default_export_is_disclosed(
    project: Path, anonymous: str, keep: str
) -> None:
    _commit_files(project, {"a.ts": keep + anonymous})
    if keep:
        (project / "a.ts").write_text(keep, encoding="utf-8")
    else:
        (project / "a.ts").unlink()
    payload = diff_impact.build_diff_blast_radius(root=project)
    kind = "removed" if keep else "deleted_files"
    assert f"{kind}_symbols_not_analyzed" in payload["downgrade_reasons"]
    assert payload["risk_cap_evidence"] != "complete"


def test_an_edited_unnamed_default_export_is_not_called_removed(project: Path) -> None:
    _commit_files(project, {"a.ts": "export default (x) => x;\n"})
    (project / "a.ts").write_text("export default (x) => x + 1;\n", encoding="utf-8")
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert "removed_symbols_not_analyzed" not in payload["downgrade_reasons"]


def test_a_deleted_symlink_is_disclosed(project: Path) -> None:
    oid = subprocess.run(
        ["git", "hash-object", "-w", "lib.py"], cwd=project, check=True, capture_output=True
    ).stdout.decode()
    _git(project, "update-index", "--add", "--cacheinfo", f"120000,{oid.strip()},link.py")
    _git(project, "commit", "-qm", "l")
    _git(project, "rm", "-q", "--cached", "link.py")
    payload = diff_impact.build_diff_blast_radius(root=project, staged=True)
    assert payload["downgrade_reasons"] == ["deleted_files_symbols_not_analyzed"]


def test_a_link_replaced_by_a_real_file_is_still_analysed(project: Path) -> None:
    oid = subprocess.run(
        ["git", "hash-object", "-w", "lib.py"], cwd=project, check=True, capture_output=True
    ).stdout.decode()
    _git(project, "update-index", "--add", "--cacheinfo", f"120000,{oid.strip()},link.py")
    _git(project, "commit", "-qm", "l")
    (project / "link.py").write_text("def real(x):\n    return x\n", encoding="utf-8")
    _git(project, "rm", "-q", "--cached", "link.py")
    _git(project, "add", "link.py")
    payload = diff_impact.build_diff_blast_radius(root=project, staged=True)
    assert "real" in [s["name"] for s in payload["changed_symbols"]]


def test_a_deleted_file_in_an_unknown_language_is_disclosed(project: Path) -> None:
    _commit_files(project, {"lib.rb": "def pay(x)\n  x\nend\n"})
    (project / "lib.rb").unlink()
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert payload["downgrade_reasons"] == ["deleted_files_symbols_not_analyzed"]


def test_unused_deleted_code_has_complete_evidence(project: Path) -> None:
    _commit_files(project, {"old.py": "def zz():\n    return 1\n"})
    (project / "old.py").unlink()
    payload = diff_impact.build_diff_blast_radius(root=project)
    assert payload["risk_tier"] == "low"
    assert payload["risk_cap_evidence"] == "complete"
