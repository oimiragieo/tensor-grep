"""Undo must not delete a file that is older than the checkpoint, which saved no copy of it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_scope, checkpoint_store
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
    time.sleep(0.05)  # file times are coarser than the clock the checkpoint reads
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


both_formats = pytest.mark.parametrize("old_format", [False, True], ids=["new", "old"])


@both_formats
@requires_checkpoint_creation
def test_undo_keeps_an_ignored_file_that_was_added_or_renamed_later(
    root: Path, old_format: bool
) -> None:
    """No ignore file changes here, so nothing but the age of the files tells."""
    checkpoint_id = _create(root, old_format=old_format)
    _git(root, "add", "-f", "--", ".env")
    (root / "data" / "d.bin").rename(root / "d.bin")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert result.kept_paths == [".env", "d.bin"]
    assert (root / ".env").exists() and (root / "d.bin").exists()


@both_formats
@requires_checkpoint_creation
def test_undo_moves_a_renamed_file_back_without_leaving_a_second_copy(
    root: Path, old_format: bool
) -> None:
    checkpoint_id = _create(root, old_format=old_format)
    (root / "a.py").rename(root / "b.py")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.py").exists() and not (root / "b.py").exists()
    assert result.kept_paths == []


@requires_checkpoint_creation
def test_a_new_file_beside_only_ignored_ones_is_removed(root: Path) -> None:
    """Git lists the untracked `pkg/` as ignored too when it holds nothing else."""
    (root / "pkg" / "data").mkdir(parents=True)
    (root / "pkg" / "data" / "x").write_text("x\n", encoding="utf-8")
    checkpoint_id = _create(root, old_format=False)
    (root / "pkg" / "mod.py").write_text("new\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert not (root / "pkg" / "mod.py").exists()
    assert (root / "pkg" / "data" / "x").exists()
    assert result.kept_paths == []


@both_formats
@requires_checkpoint_creation
def test_undo_keeps_a_nested_repository_that_lost_its_git_folder(
    root: Path, old_format: bool
) -> None:
    sub = root / "sub"
    _git(root, "init", "-q", str(sub))
    (sub / "own.py").write_text("own\n", encoding="utf-8")
    _git(sub, "add", "--", "own.py")
    _git(sub, "commit", "-qm", "init")
    checkpoint_id = _create(root, old_format=old_format)
    (sub / ".git").rename(root.parent / "gone")
    (sub / "own.py").write_text("edited later\n", encoding="utf-8")
    (sub / "added.py").write_text("added later\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (sub / "own.py").read_text(encoding="utf-8") == "edited later\n"
    assert result.kept_paths == ["sub/added.py", "sub/own.py"]


@pytest.mark.skipif(sys.platform != "win32", reason="names differ by case only on Windows")
@requires_checkpoint_creation
def test_the_record_ignores_case_on_windows(root: Path) -> None:
    checkpoint_id = _create(root, old_format=False)
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (root / "data").rename(root / "tmp-name")
    (root / "tmp-name").rename(root / "Data")
    (root / "Data" / "d.bin").write_bytes(b"later")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert result.kept_paths == [".env", "Data/d.bin"]


@requires_checkpoint_creation
def test_a_kept_file_in_the_way_is_named_and_nothing_changes(root: Path) -> None:
    (root / "cfg").mkdir()
    (root / "cfg" / "x.ini").write_text("x\n", encoding="utf-8")
    checkpoint_id = _create(root, old_format=False)
    (root / "cfg" / "x.ini").unlink()
    (root / "cfg").rmdir()
    (root / ".env").rename(root / "cfg")
    (root / "a.py").write_text("a = 2\n", encoding="utf-8")

    with pytest.raises(FileExistsError, match="'cfg'"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "cfg").read_text(encoding="utf-8") == "SECRET=1\n"
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 2\n"


@requires_checkpoint_creation
def test_a_native_checkpoint_keeps_what_existed_in_its_second(root: Path) -> None:
    checkpoint_id = _create(root, old_format=True)
    metadata_path = checkpoint_store._metadata_path(root, checkpoint_id)
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["created_at"] = str(int((root / ".env").stat().st_mtime))
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    (root / "new.py").write_text("new\n", encoding="utf-8")
    later = time.time() + 5
    os.utime(root / "new.py", (later, later))
    _git(root, "add", "-f", "--", ".env")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert ".env" in result.kept_paths


@requires_checkpoint_creation
def test_a_repository_without_ignored_files_works(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    _git(tmp_path, "init", "-q", str(root))
    (root / "a.py").write_text("a = 1\n", encoding="utf-8")
    checkpoint_id = _create(root, old_format=False)
    (root / "a.py").write_text("a = 2\n", encoding="utf-8")

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.py").read_text(encoding="utf-8") == "a = 1\n"


@both_formats
@requires_checkpoint_creation
def test_a_staged_file_that_is_gone_does_not_stop_undo(root: Path, old_format: bool) -> None:
    checkpoint_id = _create(root, old_format=old_format)
    (root / "new.py").write_text("new\n", encoding="utf-8")
    _git(root, "add", "--", "new.py")
    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    (root / "a.py").write_text("a = 2\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert result.kept_paths == []


@requires_checkpoint_creation
def test_a_kept_file_is_not_in_the_way_of_a_file_the_checkpoint_knew_as_deleted(
    root: Path,
) -> None:
    (root / "cfg").mkdir()
    (root / "cfg" / "x.ini").write_text("x\n", encoding="utf-8")
    _git(root, "add", "--", "cfg/x.ini")
    (root / "cfg" / "x.ini").unlink()
    (root / "cfg").rmdir()
    (root / "cfg").write_text("own\n", encoding="utf-8")
    (root / ".gitignore").write_text(".env\ndata/\ncfg\n", encoding="utf-8")
    checkpoint_id = _create(root, old_format=False)
    (root / ".gitignore").write_text(".env\ndata/\n", encoding="utf-8")

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "cfg").read_text(encoding="utf-8") == "own\n"


@requires_checkpoint_creation
def test_each_file_is_read_once_when_a_folder_of_equal_sizes_was_renamed(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "old").mkdir()
    for index in range(30):
        (root / "old" / f"{index:02}.txt").write_text(f"{index:02}\n", encoding="utf-8")
    checkpoint_id = _create(root, old_format=False)
    (root / "old").rename(root / "moved")
    read: list[Path] = []
    real = checkpoint_scope._content_digest
    monkeypatch.setattr(
        checkpoint_scope, "_content_digest", lambda path: read.append(path) or real(path)
    )

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert result.kept_paths == []
    assert len(read) == len(set(read)) == 60
    assert os.listdir(root / "moved") == [] and (root / "old" / "00.txt").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="names differ by case only on Windows")
@requires_checkpoint_creation
def test_a_name_changed_only_in_case_is_restored_and_not_reported(root: Path) -> None:
    checkpoint_id = _create(root, old_format=False)
    _git(root, "mv", "a.py", "A.py")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert "a.py" in os.listdir(root)
    assert (root / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    assert result.kept_paths == []


@pytest.mark.skipif(sys.platform != "win32", reason="names differ by case only on Windows")
@requires_checkpoint_creation
def test_a_failed_undo_keeps_the_edit_in_a_file_renamed_only_in_case(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "b.py").write_text("b = 1\n", encoding="utf-8")
    checkpoint_id = _create(root, old_format=False)
    _git(root, "mv", "a.py", "A.py")
    (root / "A.py").write_text("edited\n", encoding="utf-8")
    (root / "b.py").write_text("b = 2\n", encoding="utf-8")
    real = checkpoint_store.publish_restored_file

    def fail_for_b(*args: object, **kwargs: object) -> object:
        if any(isinstance(arg, Path) and arg == root / "b.py" for arg in args):
            raise PermissionError(13, "held by another program")
        return real(*args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", fail_for_b)

    with pytest.raises(PermissionError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.py").read_text(encoding="utf-8") == "edited\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "b = 2\n"


@requires_checkpoint_creation
def test_an_ignore_file_replaced_by_a_link_is_not_read_through_the_link(
    root: Path, tmp_path: Path
) -> None:
    checkpoint_id = _create(root, old_format=True)
    outside = tmp_path / "outside"
    (root / ".gitignore").rename(outside)
    try:
        (root / ".gitignore").symlink_to(outside)
    except OSError:
        pytest.skip("links need a privilege on this computer")
    (root / "new.py").write_text("new\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert "new.py" in result.kept_paths  # same text behind the link, but the ignore file differs
    assert outside.exists() and not (root / ".gitignore").is_symlink()


@pytest.mark.parametrize("in_git", [True, False], ids=["git-subfolder", "no-git"])
@requires_checkpoint_creation
def test_undo_outside_a_repository_top_keeps_a_renamed_folder_it_never_saved(
    tmp_path: Path, in_git: bool
) -> None:
    sub = tmp_path / "proj" / "sub"
    unsaved = sub / ("build" if in_git else ".venv")
    unsaved.mkdir(parents=True)
    if in_git:
        _git(tmp_path, "init", "-q", str(sub.parent))
    (sub.parent / ".gitignore").write_text("build/\n", encoding="utf-8")
    (sub / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (unsaved / "model.bin").write_bytes(b"never saved")
    (sub / "a.py").write_text("a = 1\n", encoding="utf-8")
    time.sleep(0.05)
    checkpoint_id = checkpoint_store.create_checkpoint(str(sub)).checkpoint_id
    time.sleep(0.05)
    unsaved.rename(sub / "keep_model")
    (sub / ".gitignore").write_text("*.tmp\n", encoding="utf-8")  # must not keep new files
    (sub / "new.py").write_text("new\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["checkpoint", "undo", checkpoint_id, str(sub), "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert (sub / "keep_model" / "model.bin").read_bytes() == b"never saved"
    assert payload["kept_paths"] == ["keep_model/model.bin"]
    assert payload["removed_files"] == ["new.py"]
    assert payload["removed_paths"] == 1
    assert not (sub / "new.py").exists()


@requires_checkpoint_creation
def test_the_command_names_the_files_it_removed(root: Path) -> None:
    checkpoint_id = _create(root, old_format=False)
    (root / "new.py").write_text("new\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["checkpoint", "undo", checkpoint_id, str(root)])

    assert result.exit_code == 0, result.output
    assert "Removed 1 file(s) created after the checkpoint: new.py" in result.output
