"""Behavioral tests: run the real release script in a throwaway repo with a local bare origin."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "prepare_release_pr.sh"
# On Windows a bare `bash` can resolve to the WSL launcher, so only accept Git Bash there.
_GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
if os.name == "nt":
    BASH = str(_GIT_BASH) if _GIT_BASH.is_file() else None
else:
    BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash unavailable")


class Repo:
    def __init__(self, tmp_path: Path) -> None:
        self.work = tmp_path / "work"
        self.origin = tmp_path / "origin.git"
        self.output = tmp_path / "github_output"
        stubs = tmp_path / "stubs"
        for directory in (self.work / "scripts", stubs):
            directory.mkdir(parents=True)
        self.env = {
            **os.environ,
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GITHUB_OUTPUT": self.output.as_posix(),
        }
        stub_bodies = {
            "python": f'exec "{Path(sys.executable).as_posix()}" "$@"',
            "uvx": (
                'case "$*" in *--print*) echo "$STUB_NEXT" ;; '
                '*) sed -i.bak "s/^version = .*/version = \\"$STUB_NEXT\\"/" pyproject.toml ;; esac'
            ),
            "cargo": "exit 0",
            "uv": "exit 0",
        }
        for name, body in stub_bodies.items():
            (stubs / name).write_bytes(f"#!/bin/sh\n{body}\n".encode())
            (stubs / name).chmod(0o755)
        for name in ("stamp_release_assets.py", "validate_release_version_parity.py"):
            (self.work / "scripts" / name).write_text("", encoding="utf-8")
        self.git("init", "--bare", str(self.origin))
        self.git("init", "-b", "main")
        self.git("remote", "add", "origin", str(self.origin))

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.work,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, version: str, subject: str) -> str:
        (self.work / "pyproject.toml").write_text(
            f'[project]\nversion = "{version}"\n', encoding="utf-8"
        )
        self.git("add", "-A")
        self.git("commit", "--allow-empty", "-m", subject)
        return self.git("rev-parse", "HEAD")

    def tag(self, name: str) -> None:
        self.git("tag", name)
        self.git("push", "origin", f"refs/tags/{name}")

    def remote_tags(self) -> str:
        return self.git("ls-remote", "--tags", "origin")

    def run(self, next_version: str, release_pr: str = "false") -> subprocess.CompletedProcess[str]:
        env = {
            **self.env,
            "GITHUB_SHA": self.git("rev-parse", "HEAD"),
            "STUB_NEXT": next_version,
            "RELEASE_PR": release_pr,
        }
        assert BASH is not None
        return subprocess.run(
            [BASH, SCRIPT.as_posix()],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def outputs(self) -> list[str]:
        return self.output.read_text(encoding="utf-8").split() if self.output.exists() else []


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path)
    repo.commit("1.2.3", "chore(release): v1.2.3 (#1)")
    repo.tag("v1.2.3")
    return repo


def _stranded(repo: Repo) -> str:
    repo.commit("1.2.4", "chore(release): v1.2.4 (#2)")
    return repo.commit("1.2.4", "fix: later work (#3)")


def test_stranded_version_is_tagged_on_the_current_commit(repo: Repo) -> None:
    sha = _stranded(repo)

    result = repo.run("1.2.4")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=true", "version=1.2.4", "tag=v1.2.4"]
    assert f"{sha}\trefs/tags/v1.2.4" in repo.remote_tags()


def test_merged_release_pr_is_tagged(repo: Repo) -> None:
    sha = repo.commit("1.2.4", "chore(release): v1.2.4 (#2)")

    result = repo.run("1.2.4", release_pr="true")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=true", "version=1.2.4", "tag=v1.2.4"]
    assert f"{sha}\trefs/tags/v1.2.4" in repo.remote_tags()


def test_version_change_outside_a_release_pr_fails(repo: Repo) -> None:
    repo.commit("1.2.4", "chore(release): v1.2.4 (#2)")
    before = repo.remote_tags()

    result = repo.run("1.2.4")

    assert result.returncode != 0
    assert repo.outputs() == []
    assert repo.remote_tags() == before


@pytest.mark.parametrize("fetched", [True, False], ids=["local-tag", "tagless-checkout"])
def test_existing_tag_is_not_released_again(repo: Repo, fetched: bool) -> None:
    repo.commit("1.2.4", "chore(release): v1.2.4 (#2)")
    repo.tag("v1.2.4")
    repo.commit("1.2.4", "docs: later (#3)")
    if not fetched:
        repo.git("tag", "-d", "v1.2.4")
    before = repo.remote_tags()

    result = repo.run("1.2.4")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=false"]
    assert repo.remote_tags() == before


def test_unreadable_origin_fails_closed(repo: Repo) -> None:
    _stranded(repo)
    repo.git("remote", "set-url", "origin", str(repo.work / "missing.git"))

    result = repo.run("1.2.4")

    assert result.returncode != 0
    assert repo.outputs() == []
    assert repo.git("tag", "--list", "v1.2.4") == ""


def test_stranded_version_not_from_a_release_pr_is_refused(repo: Repo) -> None:
    repo.commit("1.2.4", "fix: hand-edited version (#2)")
    repo.commit("1.2.4", "fix: later work (#3)")
    before = repo.remote_tags()

    result = repo.run("1.2.4")

    assert result.returncode != 0
    assert "released=true" not in repo.outputs()
    assert repo.remote_tags() == before


def test_next_version_without_a_change_prepares_a_candidate(repo: Repo) -> None:
    repo.commit("1.2.3", "fix: something (#2)")
    before = repo.remote_tags()

    result = repo.run("1.2.4")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=false", "candidate=1.2.4"]
    assert repo.git("log", "-1", "--format=%s") == "chore(release): v1.2.4"
    assert repo.remote_tags() == before
