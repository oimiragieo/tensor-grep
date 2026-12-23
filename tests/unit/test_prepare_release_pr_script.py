"""Behavioral tests: run the real release script in a throwaway repo with a local bare origin."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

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
        self.stubs = stubs
        self.pulls = tmp_path / "pulls"
        for directory in (self.work / "scripts", stubs, self.pulls):
            directory.mkdir(parents=True)
        self.env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "GITHUB_OUTPUT": self.output.as_posix(),
            "GITHUB_REPOSITORY": "o/r",
            "PULLS": self.pulls.as_posix(),
        }
        stub_bodies = {
            "python": f'exec "{Path(sys.executable).as_posix()}" "$@"',
            "uvx": (
                'case "$*" in *--print*) echo "$STUB_NEXT" ;; '
                '*) sed -i.bak "s/^version = .*/version = \\"$STUB_NEXT\\"/" pyproject.toml ;; esac'
            ),
            # $2 is repos/<repo>/commits/<sha>/pulls
            "gh": 'cat "$PULLS/$(basename "$(dirname "$2")")" 2>/dev/null || echo "[]"',
            "curl": '[ "$STUB_PYPI" = down ] && exit 6; printf %s "$STUB_PYPI"',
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

    def release_pr(self, sha: str, head: str = "automation/release", repo: str = "o/r") -> None:
        """Make the stubbed API report a merged PR for this commit."""
        pull = {
            "merged_at": "2026-01-01T00:00:00Z",
            "merge_commit_sha": sha,
            "head": {"ref": head, "repo": {"full_name": repo}},
            "base": {"ref": "main"},
        }
        (self.pulls / sha).write_text(json.dumps([pull]), encoding="utf-8")

    def tag(self, name: str) -> None:
        self.git("tag", name)
        self.git("push", "origin", f"refs/tags/{name}")

    def remote_tags(self) -> str:
        return self.git("ls-remote", "--tags", "origin")

    def run(
        self,
        next_version: str,
        release_pr: str = "false",
        pypi: str = "404",
        code_tested: str = "true",
    ) -> subprocess.CompletedProcess[str]:
        self.output.unlink(missing_ok=True)
        env = {
            **self.env,
            "GITHUB_SHA": self.git("rev-parse", "HEAD"),
            "STUB_NEXT": next_version,
            "RELEASE_PR": release_pr,
            "STUB_PYPI": pypi,
            "CODE_TESTED": code_tested,
        }
        assert BASH is not None
        return subprocess.run(
            # Prepend inside bash: Git Bash puts its own curl ahead of an inherited PATH.
            [
                BASH,
                "-c",
                'PATH="$(cd "$1" && pwd):$PATH" exec bash "$2"',
                "_",
                self.stubs.as_posix(),
                SCRIPT.as_posix(),
            ],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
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
    repo.release_pr(repo.commit("1.2.4", "chore(release): v1.2.4 (#2)"))
    return repo.commit("1.2.4", "fix: later work (#3)")


def test_stranded_version_is_tagged_on_the_current_commit(repo: Repo) -> None:
    sha = _stranded(repo)

    result = repo.run("1.2.4")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=true", "version=1.2.4", "tag=v1.2.4"]
    assert f"{sha}\trefs/tags/v1.2.4" in repo.remote_tags()


def test_full_rerun_of_a_recovery_releases_again(repo: Repo) -> None:
    sha = _stranded(repo)

    for _ in range(2):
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
def test_tag_on_a_different_commit_is_not_released_again(repo: Repo, fetched: bool) -> None:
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


@pytest.mark.parametrize(
    "pull",
    [None, {"head": "fix/other"}, {"repo": "fork/r"}],
    ids=["title-only", "other-branch", "fork"],
)
def test_stranded_version_not_from_a_release_pr_is_refused(
    repo: Repo, pull: dict[str, str] | None
) -> None:
    bump = repo.commit("1.2.4", "chore(release): v1.2.4 (#2)")
    if pull is not None:
        repo.release_pr(bump, **pull)
    repo.commit("1.2.4", "docs: later work (#3)")
    before = repo.remote_tags()

    result = repo.run("1.2.4")

    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert repo.outputs() == []
    assert repo.remote_tags() == before


@pytest.mark.parametrize("pypi", ["200", "500", "down"])
def test_stranded_version_is_refused_unless_pypi_says_absent(repo: Repo, pypi: str) -> None:
    _stranded(repo)
    before = repo.remote_tags()

    result = repo.run("1.2.4", pypi=pypi)

    assert result.returncode == 1, result.stderr
    assert "::error::" in result.stdout
    assert "Re-run failed jobs" in result.stdout
    assert repo.outputs() == []
    assert repo.remote_tags() == before


def test_full_rerun_after_an_upload_is_refused(repo: Repo) -> None:
    _stranded(repo)
    assert repo.run("1.2.4").returncode == 0

    result = repo.run("1.2.4", pypi="200")

    assert result.returncode == 1, result.stderr
    assert "publish the draft GitHub release by hand" in result.stdout
    assert "Re-run failed jobs" not in result.stdout
    assert repo.outputs() == []


def test_untested_push_leaves_the_version_stranded(repo: Repo) -> None:
    _stranded(repo)
    before = repo.remote_tags()

    result = repo.run("1.2.4", code_tested="false")

    assert result.returncode == 0, result.stderr
    assert "::notice::" in result.stdout
    assert repo.outputs() == ["released=false"]
    assert repo.remote_tags() == before

    assert repo.run("1.2.4").returncode == 0
    assert repo.outputs() == ["released=true", "version=1.2.4", "tag=v1.2.4"]


def test_annotated_tag_on_this_commit_resumes(repo: Repo) -> None:
    _stranded(repo)
    repo.git("tag", "-a", "v1.2.4", "-m", "annotated")
    repo.git("push", "origin", "refs/tags/v1.2.4")

    result = repo.run("1.2.4")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=true", "version=1.2.4", "tag=v1.2.4"]


@pytest.mark.parametrize(
    ("tagged", "next_version"), [(True, "1.2.5"), (False, "1.3.0")], ids=["fix", "feat"]
)
def test_higher_next_version_prepares_a_candidate(
    repo: Repo, tagged: bool, next_version: str
) -> None:
    _stranded(repo)
    if tagged:
        repo.tag("v1.2.4")
        repo.commit("1.2.4", "fix: after the tag (#4)")
    before = repo.remote_tags()

    result = repo.run(next_version)

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=false", f"candidate={next_version}"]
    assert repo.remote_tags() == before


def test_next_version_without_a_change_prepares_a_candidate(repo: Repo) -> None:
    repo.commit("1.2.3", "fix: something (#2)")
    before = repo.remote_tags()

    result = repo.run("1.2.4")

    assert result.returncode == 0, result.stderr
    assert repo.outputs() == ["released=false", "candidate=1.2.4"]
    assert repo.git("log", "-1", "--format=%s") == "chore(release): v1.2.4"
    assert repo.remote_tags() == before


_NODE_HARNESS = """
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor
const context = {sha: 'abc', repo: {}}
const status = Number(process.env.STATUS)
const github = {rest: {repos: {
  listPullRequestsAssociatedWithCommit: async () => ({data: []}),
  getReleaseByTag: async () => {
    if (status !== 200) throw Object.assign(Error('api ' + status), {status})
    return {data: {draft: false}}
  },
}}}
const fakeRequire = () => ({execFileSync: () => 'v1.2.4\\n'})
new AsyncFunction('github', 'context', 'require', process.env.SCRIPT)(github, context, fakeRequire)
  .then(r => console.log('merged=' + r), e => { console.log(e.message); process.exit(1) })
"""


def _release_job() -> dict:
    workflow = yaml.safe_load((SCRIPT.parents[1] / ".github/workflows/ci.yml").read_bytes())
    return workflow["jobs"]["release"]


def _step(step_id: str) -> dict:
    return next(s for s in _release_job()["steps"] if s.get("id") == step_id)


# The by-tag endpoint returns published releases only: a draft or a missing release is a 404.
@pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")
@pytest.mark.parametrize(("status", "code"), [("200", 1), ("404", 0), ("500", 1)])
def test_public_release_blocks_a_rerun_without_a_release_pr(status: str, code: int) -> None:
    env = {**os.environ, "SCRIPT": _step("origin")["with"]["script"], "STATUS": status}

    result = subprocess.run(
        ["node", "-e", _NODE_HARNESS], env=env, capture_output=True, text=True, timeout=600
    )

    assert result.returncode == code, result.stdout + result.stderr


def test_recovery_requires_every_code_test_job() -> None:
    expression = _step("release")["env"]["CODE_TESTED"]
    for job in ("test-python", "test-rust-core", "native-build-smoke"):
        assert f"needs.{job}.result == 'success'" in expression
        assert job in _release_job()["needs"]
    assert "||" not in expression
