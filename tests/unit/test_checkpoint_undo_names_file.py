"""A refused undo names the file that stopped it and puts back what it had already changed."""

import json
import os
import shutil
import sys
import tracemalloc
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_store, checkpoint_undo_io
from tensor_grep.cli.main import app

NAMES = ("a.py", "b.py", "c.py")


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "project"
    root.mkdir()
    for name in NAMES:
        (root / name).write_text("old = 1\n", encoding="utf-8")
    created = checkpoint_store.create_checkpoint(str(root))
    for name in NAMES:
        (root / name).write_text("new = 2\n", encoding="utf-8")
    return root, created.checkpoint_id


def _refused_undo(root: Path, checkpoint_id: str) -> str:
    result = CliRunner().invoke(app, ["checkpoint", "undo", checkpoint_id, str(root), "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "undo_failed"
    return payload["detail"]


def test_a_restore_that_fails_names_the_file(project, monkeypatch) -> None:
    root, checkpoint_id = project
    publish = checkpoint_store.publish_restored_file

    def refuse_b(base: Path, path: Path, *args, **kwargs) -> None:
        if path.name == "b.py":
            raise PermissionError(13, "Access is denied")
        publish(base, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", refuse_b)
    detail = _refused_undo(root, checkpoint_id)
    assert "Access is denied" in detail
    assert str(root / "b.py") in detail
    assert "were put back" in detail
    assert {(root / name).read_text(encoding="utf-8") for name in NAMES} == {"new = 2\n"}


@pytest.mark.parametrize("removable", [True, False])
def test_a_refused_undo_removes_the_folders_it_made(project, monkeypatch, removable) -> None:
    root, _ = project
    deep = root / "a" / "deep" / "x.py"
    deep.parent.mkdir(parents=True)
    deep.write_text("old = 1\n", encoding="utf-8")
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    shutil.rmtree(root / "a")
    (root / "b.py").write_text("edited = 3\n", encoding="utf-8")
    (root / "empty").mkdir()  # the user's own
    before = sorted(root.rglob("*"))
    publish = checkpoint_store.publish_restored_file

    def refuse_b(base: Path, path: Path, *args, **kwargs) -> None:
        if path.name == "b.py":
            assert deep.exists()
            raise PermissionError(13, "Access is denied")
        publish(base, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", refuse_b)
    if not removable:

        def refuse(*_args) -> None:
            raise PermissionError(13, "folder in use")

        monkeypatch.setattr(checkpoint_undo_io, "rmdir_confined", refuse)
    assert "Access is denied" in _refused_undo(root, checkpoint_id)
    left = [p for p in sorted(root.rglob("*")) if "saved" not in p.parts]  # the copies stay
    assert (left == before) is removable


@pytest.fixture
def folder_project(project) -> tuple[Path, str]:
    root, _ = project
    (root / "a" / "deep").mkdir(parents=True)
    (root / "a" / "deep" / "x.py").write_text("old = 1\n", encoding="utf-8")
    (root / "a" / "y.py").write_text("old = 1\n", encoding="utf-8")
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    shutil.rmtree(root / "a")
    (root / "b.py").write_text("newer = 3\n", encoding="utf-8")
    return root, checkpoint_id


def _refuse_b(monkeypatch) -> None:
    publish = checkpoint_store.publish_restored_file

    def refuse_b(base: Path, path: Path, *args, **kwargs) -> None:
        if path.name == "b.py":
            raise PermissionError(13, "Access is denied")
        publish(base, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", refuse_b)


def test_a_file_that_replaced_a_folder_survives_a_refused_undo(folder_project, monkeypatch) -> None:
    root, checkpoint_id = folder_project
    (root / "a").write_text("important", encoding="utf-8")
    _refuse_b(monkeypatch)
    _refused_undo(root, checkpoint_id)
    assert (root / "a").read_text(encoding="utf-8") == "important"


def test_a_file_that_replaced_a_folder_survives_an_interrupted_undo(
    folder_project, monkeypatch
) -> None:
    root, checkpoint_id = folder_project
    (root / "a").write_text("important", encoding="utf-8")
    _refuse_b(monkeypatch)
    remove = checkpoint_store.rollback_removes
    calls: list[int] = []

    def interrupt_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return remove(*args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "rollback_removes", interrupt_once)
    with pytest.raises(KeyboardInterrupt):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    assert len(calls) == 2
    assert (root / "a").read_text(encoding="utf-8") == "important"


def test_an_unreadable_handle_does_not_stop_the_rollback(project, monkeypatch) -> None:
    """Some network and WSL drives cannot describe an open file that was deleted."""
    root, checkpoint_id = project
    (root / "added.txt").write_text("important", encoding="utf-8")
    _refuse_b(monkeypatch)
    remove_empty = checkpoint_store.remove_empty_directories

    def without_fstat(*args) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(checkpoint_undo_io.os, "fstat", _raise_not_found)
            remove_empty(*args)

    monkeypatch.setattr(checkpoint_store, "remove_empty_directories", without_fstat)
    _refused_undo(root, checkpoint_id)
    assert (root / "added.txt").read_text(encoding="utf-8") == "important"


def _raise_not_found(*_args) -> None:
    raise FileNotFoundError(2, "No such file or directory")


def test_an_interrupt_after_everything_was_put_back_is_no_false_alarm(
    folder_project, monkeypatch
) -> None:
    root, checkpoint_id = folder_project
    (root / "a").write_text("important", encoding="utf-8")
    _refuse_b(monkeypatch)
    remove = checkpoint_store.rollback_removes
    calls: list[int] = []

    def interrupt_after(*args, **kwargs):
        calls.append(1)
        failures = remove(*args, **kwargs)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return failures

    monkeypatch.setattr(checkpoint_store, "rollback_removes", interrupt_after)
    with pytest.raises(KeyboardInterrupt):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    assert (root / "a").read_text(encoding="utf-8") == "important"


def test_contents_that_cannot_be_put_back_are_saved(folder_project, monkeypatch) -> None:
    root, checkpoint_id = folder_project
    (root / "a").write_text("important", encoding="utf-8")
    publish = checkpoint_store.publish_restored_file

    def refuse_b(base: Path, path: Path, *args, **kwargs) -> None:
        if path.name == "b.py":
            (root / "a" / "theirs.txt").write_text("other", encoding="utf-8")
            raise PermissionError(13, "Access is denied")
        publish(base, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", refuse_b)
    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError) as caught:
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    (saved,) = root.glob("a.tg-saved-*")
    assert saved.read_text(encoding="utf-8") == "important"
    assert str(saved) in str(caught.value)
    assert (root / "a" / "theirs.txt").read_text(encoding="utf-8") == "other"
    _assert_only_for_this_user(saved)

    monkeypatch.undo()
    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    assert saved.read_text(encoding="utf-8") == "important"


@pytest.mark.parametrize("content", [b"important", checkpoint_undo_io.SymlinkPayload("target.txt")])
def test_a_locked_folder_does_not_lose_the_contents(tmp_path: Path, monkeypatch, content) -> None:
    locked = tmp_path / "locked" / "u.txt"
    lstat = Path.lstat

    def refuse(self: Path) -> os.stat_result:
        if self == locked:
            raise PermissionError(13, "Access is denied")
        return lstat(self)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", refuse)
        note = checkpoint_undo_io.save_unrestored(tmp_path, [locked], [(locked, content)])
    assert str(locked) in note
    if isinstance(content, bytes):
        (saved,) = tmp_path.rglob("u.txt.tg-saved-*")
        assert saved.read_bytes() == content


def test_a_huge_file_in_the_way_is_not_read_completely(tmp_path: Path) -> None:
    path = tmp_path / "u.txt"
    with path.open("wb") as huge:
        huge.truncate(64 * 1024 * 1024)
    tracemalloc.start()
    try:
        note = checkpoint_undo_io.save_unrestored(tmp_path, [path], [(path, b"important")])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    (saved,) = tmp_path.glob("u.txt.tg-saved-*")
    assert saved.read_bytes() == b"important"
    assert str(saved) in note
    assert peak < 8 * 1024 * 1024


def test_only_the_folders_the_undo_made_are_removed(tmp_path: Path) -> None:
    made: dict[Path, tuple[int, int]] = {}
    checkpoint_undo_io.make_parents(tmp_path / "ours" / "deep", made)
    checkpoint_undo_io.make_parents(tmp_path / "new", made)
    (tmp_path / "new").rename(tmp_path / "moved")
    (tmp_path / "new").mkdir()
    checkpoint_undo_io.remove_empty_directories(tmp_path, made, [])
    assert sorted(path.name for path in tmp_path.iterdir()) == ["moved", "new"]


def test_folders_made_twice_are_still_removed_deepest_first(tmp_path: Path) -> None:
    made: dict[Path, tuple[int, int]] = {}
    (tmp_path / "a").mkdir()
    checkpoint_undo_io.make_parents(tmp_path / "a" / "deep", made)
    (tmp_path / "a" / "deep").rmdir()
    (tmp_path / "a").rmdir()
    checkpoint_undo_io.make_parents(tmp_path / "a" / "deep", made)
    checkpoint_undo_io.remove_empty_directories(tmp_path, made, [])
    assert list(tmp_path.iterdir()) == []


def test_a_removed_folder_with_a_link_is_no_false_alarm(tmp_path: Path) -> None:
    folder = tmp_path / "made"
    folder.mkdir()
    parent = checkpoint_undo_io.dir_identity(folder)
    link = checkpoint_undo_io._PublishedSymlinkIdentity((1, 2))
    entries = [(folder / "link", None, None, parent, [link, None], [True])]
    checkpoint_undo_io.remove_empty_directories(tmp_path, {folder: parent}, entries)
    assert not folder.exists()
    assert checkpoint_undo_io.rollback_overwrites(tmp_path, entries) == []


def test_a_folder_outside_the_project_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / "project").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    checkpoint_undo_io.remove_empty_directories(
        tmp_path / "project", {outside: checkpoint_undo_io.dir_identity(outside)}, []
    )
    assert outside.is_dir()


def test_a_moved_folder_with_a_link_is_reported(tmp_path: Path) -> None:
    folder = tmp_path / "made"
    folder.mkdir()
    parent = checkpoint_undo_io.dir_identity(folder)
    link = checkpoint_undo_io._PublishedSymlinkIdentity((1, 2))
    entries = [(folder / "link", None, None, parent, [link, None], [True])]
    folder.rename(tmp_path / "moved")
    checkpoint_undo_io.remove_empty_directories(tmp_path, {folder: parent}, entries)
    assert checkpoint_undo_io.rollback_overwrites(tmp_path, entries) == [folder / "link"]


def _assert_only_for_this_user(path: Path) -> None:
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o077 == 0
        return
    import msvcrt

    from tensor_grep.io import winsec

    with path.open("rb") as handle:
        queried = winsec.owner_and_dacl_sids(msvcrt.get_osfhandle(handle.fileno()))
    assert queried is not None
    assert queried[1] == [winsec.current_user_sid()]


def test_a_link_that_cannot_be_put_back_is_described(tmp_path: Path) -> None:
    link = tmp_path / "link"
    entry = (link, checkpoint_undo_io.SymlinkPayload("target.txt"))
    note = checkpoint_undo_io.save_unrestored(tmp_path, [link], [entry])
    assert str(link) in note
    assert "target.txt" in note
    assert list(tmp_path.iterdir()) == []


def test_a_folder_made_by_someone_else_meanwhile_is_kept(folder_project, monkeypatch) -> None:
    root, checkpoint_id = folder_project
    _refuse_b(monkeypatch)
    mkdir = Path.mkdir

    def race(self: Path, *args, **kwargs) -> None:
        if self in {root / "a", root / "a" / "deep"} and not (root / "a").exists():
            mkdir(root / "a")
        mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", race)
    _refused_undo(root, checkpoint_id)
    assert [path.name for path in (root / "a").parent.glob("a")] == ["a"]
    assert list((root / "a").iterdir()) == []


def test_a_read_only_file_leaves_no_temporary_file_behind(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    target = root / "b.py"
    target.write_text("old = 1\n", encoding="utf-8")
    target.chmod(0o444)
    created = checkpoint_store.create_checkpoint(str(root))
    target.chmod(0o666)
    target.write_text("new = 2\n", encoding="utf-8")
    target.chmod(0o444)
    before = sorted(path.name for path in root.iterdir())
    try:
        result = CliRunner().invoke(app, ["checkpoint", "undo", created.checkpoint_id, str(root)])
        assert sorted(path.name for path in root.iterdir()) == before
        if result.exit_code:  # Windows does not replace a read-only file
            assert str(target) in result.stderr
            assert target.read_text(encoding="utf-8") == "new = 2\n"
        else:
            assert target.read_text(encoding="utf-8") == "old = 1\n"
    finally:
        for path in root.iterdir():
            if path.is_file():
                path.chmod(0o666)


@pytest.mark.skipif(os.name != "nt", reason="Windows cleanup path")
def test_a_failed_cleanup_does_not_hide_the_original_error(tmp_path: Path, monkeypatch) -> None:
    from tensor_grep.io import confined

    def stop(_descriptor: int, temporary: Path) -> None:
        temporary.chmod(0o444)
        monkeypatch.setattr(confined.os, "chmod", refuse)
        raise OSError("original")

    def refuse(*_args, **_kwargs) -> None:
        raise PermissionError("cleanup refused")

    with pytest.raises(OSError, match="original") as caught:
        confined.publish_confined(tmp_path, tmp_path / "a.txt", b"new", temp_ready=stop)
    monkeypatch.undo()
    (left,) = tmp_path.iterdir()
    left.chmod(0o666)
    assert str(left) in " ".join(caught.value.__notes__)


@pytest.mark.parametrize("name", ["b.py", "added.py"])
def test_a_file_with_a_second_hard_link_is_named_with_the_reason(project, name: str) -> None:
    root, checkpoint_id = project
    (root / name).write_text("new = 2\n", encoding="utf-8")
    try:
        os.link(root / name, root.parent / "other.py")
    except OSError:
        pytest.skip("needs hard links")
    detail = _refused_undo(root, checkpoint_id)
    assert str(root / name) in detail
    assert "hard link" in detail
    assert (root / name).read_text(encoding="utf-8") == "new = 2\n"
