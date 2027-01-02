"""Undo writes only what differs, holds no handle per file, and keeps one set of copies."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_store
from tensor_grep.cli.main import app
from tests.helpers.checkpoint_creation import requires_checkpoint_creation


def _project(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    root = tmp_path / "project"
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    return root, checkpoint_store.create_checkpoint(str(root)).checkpoint_id


def _fail_on(monkeypatch: pytest.MonkeyPatch, name: str, before=lambda: None) -> None:
    publish = checkpoint_store.publish_restored_file

    def failing(root: Path, path: Path, *args: object, **kwargs: object) -> None:
        if path.name == name:
            before()
            raise OSError("disk full")
        publish(root, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", failing)


def _saved_folders(root: Path) -> list[Path]:
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    return sorted(p for p in saved.iterdir() if p.is_dir()) if saved.exists() else []


@requires_checkpoint_creation
def test_unchanged_files_are_not_written(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "b.txt": "b", "sub/c.txt": "c"})
    (root / "a.txt").write_bytes(b"edited")
    os.utime(root / "b.txt", ns=(2**61, 2**61))  # touched: a newer time, the same content
    before = {name: (root / name).stat() for name in ("b.txt", "sub/c.txt")}

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (result.restored_files, result.diverged_paths) == (1, ["a.txt"])
    assert (root / "a.txt").read_bytes() == b"a"
    for name, info in before.items():
        now = (root / name).stat()
        assert (now.st_ino, now.st_mtime_ns) == (info.st_ino, info.st_mtime_ns)


@requires_checkpoint_creation
def test_same_size_and_time_with_other_content_is_restored(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "saved"})
    info = (root / "a.txt").stat()
    (root / "a.txt").write_bytes(b"other")
    os.utime(root / "a.txt", ns=(info.st_atime_ns, info.st_mtime_ns))

    assert checkpoint_store.undo_checkpoint(checkpoint_id, str(root)).restored_files == 1
    assert (root / "a.txt").read_bytes() == b"saved"


@requires_checkpoint_creation
def test_a_name_that_changed_only_its_case_is_restored(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"A.txt": "a"})
    (root / "A.txt").rename(root / "a.txt")

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert [path.name for path in root.glob("*.txt")] == ["A.txt"]


def _open_descriptors() -> int:
    count = 0
    for descriptor in range(1024):
        try:
            os.fstat(descriptor)
        except OSError:
            continue
        count += 1
    return count


@requires_checkpoint_creation
def test_no_descriptor_stays_open_per_restored_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"{i:02}.txt" for i in range(30)]
    root, checkpoint_id = _project(tmp_path, dict.fromkeys(names, "saved"))
    for name in names:
        (root / name).write_bytes(b"edited")
    seen: list[int] = []
    publish = checkpoint_store.publish_restored_file

    def counting(*args: object, **kwargs: object) -> None:
        publish(*args, **kwargs)
        seen.append(_open_descriptors())

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", counting)

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert len(seen) == 30 and max(seen) - seen[0] < 5


@pytest.mark.parametrize("name", ["a.txt", "new.txt"])
@requires_checkpoint_creation
def test_a_rollback_leaves_an_edit_made_in_a_restored_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "saved", "new.txt": "saved", "z.txt": "z"})
    if name == "new.txt":
        (root / name).unlink()  # the undo creates it again
    else:
        (root / name).write_bytes(b"edited")
    (root / "z.txt").write_bytes(b"edited")
    # Written in place, so the file keeps its number.
    _fail_on(monkeypatch, "z.txt", lambda: (root / name).write_bytes(b"mine"))

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="incomplete"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / name).read_bytes() == b"mine"


@requires_checkpoint_creation
def test_a_failed_undo_names_its_copies_and_a_retry_adds_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "z.txt": "z"})
    (root / "a.txt").write_bytes(b"edited a")
    (root / "z.txt").write_bytes(b"edited z")
    _fail_on(monkeypatch, "z.txt")
    command = ["checkpoint", "undo", checkpoint_id, str(root)]

    first = CliRunner().invoke(app, command)
    second = CliRunner().invoke(app, command)

    [folder] = _saved_folders(root)
    marker = folder.parent / ".gitignore"
    marker.unlink()
    assert CliRunner().invoke(app, command).exit_code == 1  # reuses the folder
    assert marker.read_bytes() == b"*\n" and _saved_folders(root) == [folder]
    for result in (first, second):
        assert result.exit_code == 1 and str(folder) in result.output, result.output

    (root / "a.txt").write_bytes(b"edited again")
    third = CliRunner().invoke(app, command)

    folders = _saved_folders(root)
    assert len(folders) == 2
    assert {(f / "a.txt").read_bytes() for f in folders} == {b"edited a", b"edited again"}
    [new] = set(folders) - {folder}
    assert str(new) in third.output


@requires_checkpoint_creation
def test_a_link_beside_a_file_named_like_its_copy(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "a.txt.link": "saved"})
    (root / "a.txt").unlink()
    try:
        (root / "a.txt").symlink_to("elsewhere")
    except OSError:
        pytest.skip("symlink creation requires privilege on this platform")
    (root / "a.txt.link").write_bytes(b"edited")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.txt").read_bytes() == b"a"
    assert (root / "a.txt.link").read_bytes() == b"saved"
    copies = {path.read_bytes() for path in Path(result.saved_folder).iterdir()}
    assert copies == {b"elsewhere", b"edited"}


@pytest.mark.parametrize("other", ["a.link", "a.link/b.txt"], ids=["file", "folder"])
@requires_checkpoint_creation
def test_a_changed_link_beside_a_changed_path_named_like_its_copy(
    tmp_path: Path, other: str
) -> None:
    root = tmp_path / "project"
    (root / other).parent.mkdir(parents=True)
    (root / other).write_bytes(b"saved")
    for name in ("one", "two"):  # a link to nothing is not saved at all
        (root / name).write_bytes(name.encode())
    try:
        (root / "a").symlink_to("one")
    except OSError:
        pytest.skip("symlink creation requires privilege on this platform")
    # Only a Git checkpoint saves links.
    for arguments in (["init", "-q"], ["-c", "core.symlinks=true", "add", "--", "."]):
        subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    (root / "a").unlink()
    (root / "a").symlink_to("two")
    (root / other).write_bytes(b"edited")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert os.readlink(root / "a") == "one"
    assert (root / other).read_bytes() == b"saved"
    folder = Path(result.saved_folder)
    copies = {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }
    assert copies == {other: b"edited", "a.1.link": b"two"}


LONG = ["n" * 235, "é" * (235 if sys.platform == "win32" else 120)]


@pytest.mark.parametrize("name", LONG, ids=["ascii", "accented"])
@requires_checkpoint_creation
def test_a_new_file_with_a_long_name_is_removed(tmp_path: Path, name: str) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a"})
    (root / name).write_bytes(b"new")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert not (root / name).exists()
    assert (Path(result.saved_folder) / name).read_bytes() == b"new"


@pytest.mark.parametrize("name", LONG, ids=["ascii", "accented"])
@requires_checkpoint_creation
def test_a_changed_file_with_a_long_name_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root, checkpoint_id = _project(tmp_path, {name: "saved", "z.txt": "z"})
    (root / name).write_bytes(b"edited")
    (root / "z.txt").write_bytes(b"edited")
    with monkeypatch.context() as patched:
        _fail_on(patched, "z.txt")  # the rollback writes the long name too
        with pytest.raises(OSError, match="disk full"):
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    assert (root / name).read_bytes() == b"edited"

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / name).read_bytes() == b"saved"
