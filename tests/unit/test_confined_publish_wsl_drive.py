"""Windows drives under WSL hide an open file after it was renamed, but still list it."""

import os
from pathlib import Path

import pytest

from tensor_grep.cli import checkpoint_undo_io
from tensor_grep.io import confined

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX publication")


def _behave_like_such_a_drive(monkeypatch, after_replace=lambda: None) -> None:
    replace, fstat, by_name = os.replace, os.fstat, os.stat
    renamed: list[int] = []

    def replace_and_note(source, target, *, src_dir_fd=None, dst_dir_fd=None) -> None:
        renamed.append(os.stat(source, dir_fd=src_dir_fd).st_ino)
        replace(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        after_replace()

    def fstat_like_9p(descriptor: int) -> os.stat_result:
        result = fstat(descriptor)
        if result.st_ino in renamed:
            raise FileNotFoundError(2, "No such file or directory")
        return result

    def stat_like_9p(path, *args, **kwargs) -> os.stat_result:
        if renamed and path == "a.txt" and kwargs.get("dir_fd") is not None:
            raise FileNotFoundError(2, "No such file or directory")
        return by_name(path, *args, **kwargs)

    monkeypatch.setattr(confined.os, "replace", replace_and_note)
    monkeypatch.setattr(confined.os, "stat", stat_like_9p)
    monkeypatch.setattr(confined.os, "fstat", fstat_like_9p)


def test_an_existing_file_is_replaced(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"old")
    _behave_like_such_a_drive(monkeypatch)
    confined.publish_confined(tmp_path, path, b"new")
    assert path.read_bytes() == b"new"
    assert list(tmp_path.iterdir()) == [path]


def test_a_partly_read_parent_descriptor_works(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"old")
    _behave_like_such_a_drive(monkeypatch)
    parent = os.open(tmp_path, os.O_RDONLY)
    try:
        with os.scandir(parent) as entries:
            list(entries)
        confined.publish_confined(tmp_path, path, b"new", parent_fd=parent)
    finally:
        os.close(parent)
    assert path.read_bytes() == b"new"


def test_a_file_swapped_after_the_rename_is_still_refused(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"old")
    (tmp_path / "other.txt").write_bytes(b"new")

    def swap() -> None:
        (tmp_path / "other.txt").rename(path)

    _behave_like_such_a_drive(monkeypatch, swap)
    with pytest.raises(OSError, match="identity changed"):
        confined.publish_confined(tmp_path, path, b"new")


@pytest.mark.parametrize("swapped", [False, True])
def test_the_undo_opens_a_hidden_file_again(tmp_path: Path, monkeypatch, swapped: bool) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"restored")
    info = path.stat()
    old = os.open(path, os.O_RDONLY)
    pinned = checkpoint_undo_io._PinnedFileIdentity((info.st_dev, info.st_ino), old)
    if swapped:
        (tmp_path / "other.txt").write_bytes(b"foreign")
        (tmp_path / "other.txt").rename(path)

    def lexists_like_9p(name) -> bool:
        try:
            os.fstat(old)
        except OSError:
            return True
        return False

    monkeypatch.setattr(os.path, "lexists", lexists_like_9p)
    try:
        if swapped:
            with pytest.raises(OSError, match="changed before"):
                checkpoint_undo_io._reopen_if_hidden(path, pinned)
            assert pinned._descriptor is None
        else:
            checkpoint_undo_io._reopen_if_hidden(path, pinned)
            assert os.fstat(pinned._descriptor).st_ino == info.st_ino
    finally:
        pinned.close()
