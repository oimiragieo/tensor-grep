"""Undo must not delete a file that the checkpoint never saved because git ignored it then."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_store
from tensor_grep.cli.main import app
from tests.helpers.checkpoint_creation import requires_checkpoint_creation


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "data").mkdir(parents=True)
    _git(tmp_path, "init", "-q", str(root))
    (root / ".gitignore").write_text(".env\ndata/\n", encoding="utf-8")
    (root / "a.py").write_text("a = 1\n", encoding="utf-8")
    _git(root, "add", "--", ".gitignore", "a.py")
    _git(root, "commit", "-qm", "init")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "data" / "d.bin").write_bytes(b"never saved")
    return root


def _create(root: Path, *, old_format: bool) -> str:
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    if old_format:
        metadata_path = checkpoint_store._metadata_path(root, checkpoint_id)
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata.pop("ignored_paths", None)
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return checkpoint_id


@pytest.mark.parametrize("new_rules", ["*.log\n", None], ids=["changed", "deleted"])
@pytest.mark.parametrize("old_format", [False, True], ids=["new-checkpoint", "old-checkpoint"])
@requires_checkpoint_creation
def test_undo_keeps_files_that_were_ignored_when_the_checkpoint_was_made(
    root: Path, new_rules: str | None, old_format: bool
) -> None:
    checkpoint_id = _create(root, old_format=old_format)
    if new_rules is None:
        (root / ".gitignore").unlink()
    else:
        (root / ".gitignore").write_text(new_rules, encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    assert (root / "data" / "d.bin").read_bytes() == b"never saved"
    assert result.kept_paths == [".env", "data/d.bin"]
    assert result.removed_paths == 0
    assert (root / ".gitignore").read_text(encoding="utf-8") == ".env\ndata/\n"


@requires_checkpoint_creation
def test_undo_still_removes_a_new_file_when_the_ignore_rules_changed(root: Path) -> None:
    checkpoint_id = _create(root, old_format=False)
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (root / "new.py").write_text("new\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert not (root / "new.py").exists()
    assert result.removed_paths == 1
    assert (root / ".env").exists()


@requires_checkpoint_creation
def test_an_old_checkpoint_removes_new_files_while_the_ignore_rules_are_unchanged(
    root: Path,
) -> None:
    checkpoint_id = _create(root, old_format=True)
    (root / "new.py").write_text("new\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert not (root / "new.py").exists()
    assert result.kept_paths == []


@requires_checkpoint_creation
def test_the_command_names_the_files_it_kept(root: Path) -> None:
    checkpoint_id = _create(root, old_format=False)
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["checkpoint", "undo", checkpoint_id, str(root)])

    assert result.exit_code == 0, result.output
    assert "Kept 2 file(s) that this checkpoint did not save: .env, data/d.bin" in result.output
