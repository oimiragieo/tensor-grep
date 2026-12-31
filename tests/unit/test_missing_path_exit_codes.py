"""B-03: `session open` / `checkpoint create` on a missing PATH exit 2 (error), never 1 (no match)."""

from __future__ import annotations

import errno
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app

runner = CliRunner()


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_session_open_missing_path_exits_2_and_creates_no_state(tmp_path: Path) -> None:
    # CONTROL: an existing directory opens fine.
    ok = tmp_path / "ok"
    ok.mkdir()
    (ok / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    assert runner.invoke(app, ["session", "open", str(ok)]).exit_code == 0

    before = _tree(tmp_path)
    missing = tmp_path / "missing"
    result = runner.invoke(app, ["session", "open", str(missing)])
    assert result.exit_code == 2, result.output
    assert "Path not found" in result.output
    assert not missing.exists()
    assert _tree(tmp_path) == before, "a refused PATH must not write any state"


def test_checkpoint_create_missing_path_exits_2_and_creates_no_state(tmp_path: Path) -> None:
    # CONTROL: an existing directory checkpoints fine.
    ok = tmp_path / "ok"
    ok.mkdir()
    (ok / "a.txt").write_text("hi\n", encoding="utf-8")
    assert runner.invoke(app, ["checkpoint", "create", str(ok)]).exit_code == 0

    before = _tree(tmp_path)
    missing = tmp_path / "missing"
    result = runner.invoke(app, ["checkpoint", "create", str(missing)])
    assert result.exit_code == 2, result.output
    assert "Path not found" in result.output
    assert not missing.exists()
    assert _tree(tmp_path) == before, "a refused PATH must not write any state"


@pytest.mark.parametrize(
    "args",
    [["defs", "{}", "hello"], ["orient", "{}"], ["search", "hello", "{}"], ["run", "foo", "{}"]],
    ids=lambda args: args[0],
)
def test_a_path_without_permission_is_an_error_not_a_traceback(
    args: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit 1 would tell a caller of `tg search` that nothing matched."""
    locked = tmp_path / "locked.py"
    real_stat = Path.stat

    def stat(self: Path, **kwargs: object) -> object:
        if self.name == locked.name:
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return real_stat(self, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "exists", lambda self, **_: bool(self.stat()))

    result = runner.invoke(app, [arg.format(locked) for arg in args])

    assert result.exit_code == 2, result.output
    assert "Permission denied" in result.output
    assert locked.name in result.output
