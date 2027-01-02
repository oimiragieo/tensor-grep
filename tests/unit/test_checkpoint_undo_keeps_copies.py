"""Undo keeps a copy of whatever it overwrites or removes, and never writes through a link."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_store
from tensor_grep.cli.main import app
from tests.helpers.checkpoint_creation import requires_checkpoint_creation


def _git(root: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root / ".gitignore", "node_modules/\nbuild/\n*.log\n")
    _write(root / "a.txt", "saved\n")
    _write(root / "sub" / "deep" / "c.txt", "tracked\n")
    _git(root, "init", "-q")
    _git(root, "add", "--", ".gitignore", "a.txt", "sub/deep/c.txt")
    _git(root, "commit", "-qm", "init")
    _write(root / "node_modules" / "c.txt", "never saved\n")
    _write(root / "build" / "x", "built\n")
    _write(root / "keep.log", "only copy\n")
    time.sleep(0.05)
    return root


def _create(path: Path) -> str:
    checkpoint_id = checkpoint_store.create_checkpoint(str(path)).checkpoint_id
    time.sleep(0.05)
    return checkpoint_id


def _link_folder(link: Path, target: Path, kind: str) -> None:
    if kind == "junction":
        if sys.platform != "win32":
            pytest.skip("junctions are a Windows thing")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")


@pytest.mark.parametrize("kind", ["symlink", "junction"])
@requires_checkpoint_creation
def test_undo_refuses_when_a_parent_folder_became_a_link(root: Path, kind: str) -> None:
    checkpoint_id = _create(root)
    (root / "a.txt").write_text("edited\n", encoding="utf-8")
    shutil.rmtree(root / "sub" / "deep")
    _link_folder(root / "sub" / "deep", root / "node_modules", kind)

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="sub/deep"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "node_modules" / "c.txt").read_text(encoding="utf-8") == "never saved\n"
    assert (root / "a.txt").read_text(encoding="utf-8") == "edited\n"


@requires_checkpoint_creation
def test_an_older_file_moved_over_a_saved_one_is_kept(root: Path) -> None:
    checkpoint_id = _create(root)
    os.replace(root / "keep.log", root / "a.txt")

    result = CliRunner().invoke(app, ["checkpoint", "undo", checkpoint_id, str(root), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert (root / "a.txt").read_text(encoding="utf-8") == "saved\n"
    assert payload["saved_files"] == ["a.txt"]
    assert (Path(payload["saved_folder"]) / "a.txt").read_text(encoding="utf-8") == "only copy\n"


@requires_checkpoint_creation
def test_an_edited_file_of_a_renamed_ignored_folder_is_kept(root: Path) -> None:
    checkpoint_id = _create(root)
    (root / "build").rename(root / "out")
    (root / "out" / "x").write_text("edited\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    # Windows keeps the old creation time, so the file can also simply stay where it is.
    folder = root if "out/x" in result.kept_paths else Path(result.saved_folder)
    assert (folder / "out" / "x").read_text(encoding="utf-8") == "edited\n"


@pytest.mark.parametrize("scope", [".", "gone.py"], ids=["tree", "single-file"])
@requires_checkpoint_creation
def test_a_file_moved_to_a_name_the_checkpoint_knew_as_missing_is_kept(
    root: Path, scope: str
) -> None:
    if scope == ".":
        _write(root / "gone.py", "old\n")
        _git(root, "add", "--", "gone.py")
        (root / "gone.py").unlink()
    checkpoint_id = _create(root / scope)
    os.replace(root / "keep.log", root / "gone.py")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root / scope))

    assert not (root / "gone.py").exists()
    assert (Path(result.saved_folder) / "gone.py").read_text(encoding="utf-8") == "only copy\n"


@requires_checkpoint_creation
def test_the_copies_are_owner_only_and_the_text_output_names_them(root: Path) -> None:
    checkpoint_id = _create(root)
    (root / "a.txt").write_text("edited\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["checkpoint", "undo", checkpoint_id, str(root)])

    assert result.exit_code == 0, result.output
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    [folder] = [path for path in saved.iterdir() if path.is_dir()]
    assert f"1 file(s) that undo replaced or removed in {folder}: a.txt" in result.output
    if sys.platform != "win32":
        assert folder.stat().st_mode & 0o777 == 0o700
        return
    from tensor_grep.io import winsec

    for path in (folder, folder / "a.txt"):
        handle = winsec.open_no_follow(str(path), directory=path.is_dir())
        assert handle is not None
        try:
            queried = winsec.owner_and_dacl_sids(handle)
        finally:
            winsec.close_handle(handle)
        assert queried is not None and set(queried[1]) == {winsec.current_user_sid()}


@requires_checkpoint_creation
def test_undo_with_nothing_to_lose_saves_nothing(root: Path) -> None:
    checkpoint_id = _create(root)

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert result.saved_folder is None and result.saved_files == []
    assert not (root / ".tensor-grep" / "checkpoints" / "saved").exists()


@requires_checkpoint_creation
def test_no_file_changes_when_a_copy_cannot_be_made(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import checkpoint_undo_io

    checkpoint_id = _create(root)
    (root / "a.txt").write_text("edited\n", encoding="utf-8")
    _write(root / "new.py", "new\n")

    def full(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(checkpoint_undo_io, "_write_for_this_user", full)

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="No files were modified"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.txt").read_text(encoding="utf-8") == "edited\n"
    assert (root / "new.py").exists()


@requires_checkpoint_creation
def test_a_file_that_changes_after_its_copy_is_not_destroyed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkpoint_id = _create(root)
    (root / "a.txt").write_text("edited\n", encoding="utf-8")
    real = checkpoint_store.save_current

    def then_edit(*args: object) -> object:
        saved = real(*args)
        (root / "a.txt").write_text("edited again\n", encoding="utf-8")
        return saved

    monkeypatch.setattr(checkpoint_store, "save_current", then_edit)

    with pytest.raises(OSError, match="changed during undo"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.txt").read_text(encoding="utf-8") == "edited again\n"


def test_a_newline_in_a_name_cannot_forge_an_output_line(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    forged = ["x\nRestored checkpoint fake", "y\x1b[2Jz"]
    result = SimpleNamespace(
        checkpoint_id="ckpt-1",
        mode="git",
        restored_files=0,
        removed_paths=2,
        diverged_paths=forged,
        divergence_unchecked_paths=[],
        kept_paths=forged,
        removed_files=forged,
        saved_files=forged,
        saved_folder="folder",
    )
    monkeypatch.setattr(checkpoint_store, "undo_checkpoint", lambda *_: result)

    output = CliRunner().invoke(app, ["checkpoint", "undo", "ckpt-1", "."]).output

    assert "\nRestored checkpoint fake" not in output and "\x1b" not in output
    assert "x\\nRestored checkpoint fake" in output


def _forget_the_exclude_entry(repo: Path) -> None:
    """As after a native `tg run --apply --checkpoint`, which adds none."""
    found = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/exclude"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / found).write_text("", encoding="utf-8")


@pytest.mark.parametrize("where", ["repository", "submodule"])
@requires_checkpoint_creation
def test_git_cannot_stage_the_copies(tmp_path: Path, where: str) -> None:
    repo = tmp_path / "lib"
    _write(repo / ".gitignore", ".env\n")
    _write(repo / "a.txt", "saved\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "--", ".gitignore", "a.txt")
    _git(repo, "commit", "-qm", "init")
    if where == "submodule":
        outer = tmp_path / "outer"
        outer.mkdir()
        _git(outer, "init", "-q")
        _git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(repo), "mod")
        repo = outer / "mod"
    _write(repo / ".env", "SECRET=1\n")
    time.sleep(0.05)
    checkpoint_id = _create(repo)
    _forget_the_exclude_entry(repo)
    os.replace(repo / ".env", repo / "a.txt")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(repo))

    assert result.saved_files == ["a.txt"]
    assert (Path(result.saved_folder) / "a.txt").read_text(encoding="utf-8") == "SECRET=1\n"
    _git(repo, "add", "-A")
    status = subprocess.run(
        ["git", "status", "--porcelain", "--ignored", "--untracked-files=all"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert [line for line in status if "/saved/" in line and not line.startswith("!! ")] == []
    assert any("/saved/" in line for line in status)


@requires_checkpoint_creation
def test_an_ignore_file_with_other_content_is_replaced(root: Path) -> None:
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    _write(saved / ".gitignore", "!*\n")
    checkpoint_id = _create(root)
    (root / "a.txt").write_text("edited\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (saved / ".gitignore").read_bytes() == b"*\n"
    assert result.saved_files == ["a.txt"]


@pytest.mark.parametrize("planted", ["link", "folder"])
@requires_checkpoint_creation
def test_undo_is_refused_when_the_ignore_file_cannot_be_written(
    root: Path, tmp_path: Path, planted: str
) -> None:
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    checkpoint_id = _create(root)
    (root / "a.txt").write_text("edited\n", encoding="utf-8")
    saved.mkdir()
    outside = _write(tmp_path / "outside", "theirs\n")
    if planted == "folder":
        (saved / ".gitignore").mkdir()
    else:
        try:
            (saved / ".gitignore").symlink_to(outside)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation requires privilege on this platform")

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="No files were modified"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.txt").read_text(encoding="utf-8") == "edited\n"
    assert outside.read_text(encoding="utf-8") == "theirs\n"
