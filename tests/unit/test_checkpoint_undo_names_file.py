"""A refused undo names the file that stopped it and puts back what it had already changed."""

import json
import os
import shutil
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
    assert (sorted(root.rglob("*")) == before) is removable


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
