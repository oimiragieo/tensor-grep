"""Without git, or below the top of a repository, a checkpoint saves source in build/, dist/, ..."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import checkpoint_store
from tensor_grep.cli.checkpoint_create import build_output_check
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


@pytest.mark.parametrize("scope", ["ign", "ign/sub"])
@requires_checkpoint_creation
def test_build_folders_below_an_ignored_folder_are_not_saved(tmp_path: Path, scope: str) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, capture_output=True)
    _write(tmp_path / ".gitignore", "ign/\n")
    _write(tmp_path / scope / "a.py", "a\n")
    _write(tmp_path / scope / "build" / "b.py", "output\n")
    _write(tmp_path / scope / "x" / "dist" / "c.py", "output\n")

    assert _saved(tmp_path / scope)[1] == {"a.py"}


@requires_checkpoint_creation
def test_the_rules_of_a_nested_repository_count(tmp_path: Path) -> None:
    app = tmp_path / "app"
    subprocess.run(["git", "init", "-q", str(app)], check=True, capture_output=True)
    _write(app / ".gitignore", "dist/\n")
    _write(app / "dist" / "big.js", "output\n")
    _write(app / "build" / "a.py", "a\n")

    assert _saved(tmp_path)[1] == {"app/.gitignore", "app/build/a.py"}


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist on Windows only")
@requires_checkpoint_creation
def test_a_junction_with_a_build_name_is_not_followed(tmp_path: Path) -> None:
    _write(tmp_path / "outside" / "secret.txt", "secret\n")
    root = tmp_path / "project"
    _write(root / "a.py", "a\n")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(root / "build"), str(tmp_path / "outside")],
        check=True,
        capture_output=True,
    )

    assert _saved(root)[1] == {"a.py"}


@requires_checkpoint_creation
def test_a_nested_repository_that_git_may_not_read_does_not_stop_the_checkpoint(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "p" / ".git", "gitdir: //192.0.2.1/share/x\n")
    _write(tmp_path / "p" / "build" / "a.py", "a\n")

    assert _saved(tmp_path)[1] == {"p/build/a.py"}


def test_a_folder_is_saved_when_git_takes_too_long(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / "build").mkdir()

    def too_slow(root: Path, *options: str) -> list[str]:
        raise subprocess.TimeoutExpired("git", 1)

    assert not build_output_check(too_slow)(tmp_path / "build")


def test_nothing_is_read_through_a_link_with_a_build_name(tmp_path: Path) -> None:
    (tmp_path / "outside").mkdir()
    (tmp_path / "project").mkdir()
    link = tmp_path / "project" / "build"
    try:
        link.symlink_to(tmp_path / "outside", target_is_directory=True)
    except OSError:
        pytest.skip("this account may not create symlinks")

    assert build_output_check(lambda *_: [])(link)  # skipped, before any look at the target
