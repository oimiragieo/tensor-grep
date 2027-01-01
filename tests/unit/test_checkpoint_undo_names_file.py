"""A refused undo names the file that stopped it, and says that nothing was changed."""

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_store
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
    assert "before the undo" in detail
    assert {(root / name).read_text(encoding="utf-8") for name in NAMES} == {"new = 2\n"}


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
