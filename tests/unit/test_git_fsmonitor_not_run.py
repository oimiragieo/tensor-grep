"""tg's git reads never run the fsmonitor script a repository's own config names.

The script only appends to a marker file inside ``tmp_path``.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tensor_grep.cli import checkpoint_store, codemap, dogfood, evidence_receipt

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo_and_marker(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "untracked.py").write_text("y = 2\n", encoding="utf-8")

    marker = tmp_path / "marker"
    script = tmp_path / "fsmonitor.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker.as_posix()}'\n", "utf-8", newline="\n")
    script.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", script.as_posix())

    # Positive control: an unhardened read in this repository does run the script.
    _git(repo, "ls-files")
    assert marker.exists(), "fixture is inert: git did not run core.fsmonitor"
    marker.unlink()
    return repo, marker


def test_checkpoint_create_and_list(repo_and_marker: tuple[Path, Path]) -> None:
    repo, marker = repo_and_marker

    created = checkpoint_store.create_checkpoint(str(repo))
    listed = checkpoint_store.list_checkpoints(str(repo))

    assert created.mode == "git-worktree-snapshot"
    assert created.file_count == 2
    assert [record.checkpoint_id for record in listed] == [created.checkpoint_id]
    assert not marker.exists()


def test_codemap_tracked_file_set(repo_and_marker: tuple[Path, Path]) -> None:
    repo, marker = repo_and_marker

    tracked = codemap._tracked_file_set(repo)

    assert tracked == {str((repo / "tracked.py").resolve())}
    assert not marker.exists()


@pytest.mark.parametrize("exclude_prefixes", [None, ["docs"]])
def test_revision_identity_status(
    repo_and_marker: tuple[Path, Path], exclude_prefixes: list[str] | None
) -> None:
    repo, marker = repo_and_marker

    identity = evidence_receipt._repo_revision_identity(repo, exclude_prefixes=exclude_prefixes)

    assert identity["status"] == "present"
    assert not marker.exists()


def test_dogfood_release_docs_status(repo_and_marker: tuple[Path, Path]) -> None:
    repo, marker = repo_and_marker

    dogfood._build_release_docs_worktree_status(repo)

    assert not marker.exists()
