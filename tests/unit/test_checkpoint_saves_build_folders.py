"""Without git, or below the top of a repository, a checkpoint saves source in build/, dist/, ..."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from tensor_grep.cli import checkpoint_store
from tests.helpers.checkpoint_creation import requires_checkpoint_creation

FOLDERS = ["artifacts", "build", "dist", "site", "target"]
CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _saved(root: Path) -> tuple[str, set[str]]:
    result = checkpoint_store.create_checkpoint(str(root))
    assert result.mode == "filesystem-snapshot"
    metadata = checkpoint_store.load_checkpoint_metadata(result.checkpoint_id, str(root))
    return result.checkpoint_id, set(metadata["entries"])


@pytest.mark.parametrize("folder", FOLDERS)
@requires_checkpoint_creation
def test_undo_restores_source_in_a_folder_with_a_build_name(tmp_path: Path, folder: str) -> None:
    source = _write(tmp_path / "pkg" / folder / "a.py", "before\n")
    checkpoint_id, _ = _saved(tmp_path)
    source.write_text("after\n", encoding="utf-8")
    new = _write(tmp_path / "pkg" / folder / "new.o", "made later\n")

    checkpoint_store.undo_checkpoint(checkpoint_id, str(tmp_path))

    assert source.read_text(encoding="utf-8") == "before\n"
    assert new.exists()  # undo never removes a file below such a folder


@requires_checkpoint_creation
def test_a_file_named_build_is_saved(tmp_path: Path) -> None:
    script = _write(tmp_path / "build", "before\n")
    checkpoint_id, _ = _saved(tmp_path)
    script.write_text("after\n", encoding="utf-8")

    checkpoint_store.undo_checkpoint(checkpoint_id, str(tmp_path))

    assert script.read_text(encoding="utf-8") == "before\n"


@requires_checkpoint_creation
def test_a_tagged_cache_folder_is_not_saved(tmp_path: Path) -> None:
    _write(tmp_path / "a.py", "a\n")
    _write(tmp_path / "target" / "CACHEDIR.TAG", CACHE_TAG)
    _write(tmp_path / "target" / "big.o", "output\n")
    _write(tmp_path / "build" / "CACHEDIR.TAG", "not the signature\n")

    assert _saved(tmp_path)[1] == {"a.py", "build/CACHEDIR.TAG"}


@requires_checkpoint_creation
def test_below_a_repository_only_ignored_build_folders_are_not_saved(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    _write(tmp_path / ".gitignore", "dist/\n/pkg/out/\n")
    _write(tmp_path / "pkg" / "build" / "a.py", "a\n")
    _write(tmp_path / "pkg" / "dist" / "b.js", "output\n")
    _write(tmp_path / "pkg" / "out" / "target" / "c.o", "output\n")

    assert _saved(tmp_path / "pkg")[1] == {"build/a.py"}
