"""Run the actual workflow detectors against disposable Git histories."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
GIT = shutil.which("git")
BASH = (
    next(
        (str(p / "bin/bash.exe") for p in Path(GIT).parents if (p / "bin/bash.exe").is_file()), None
    )
    if sys.platform == "win32" and GIT
    else shutil.which("bash")
)
pytestmark = pytest.mark.skipif(not GIT or not BASH, reason="Git and Bash required")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [GIT, "-c", "user.name=CI detector test", "-c", "user.email=ci@example.invalid", *args],
        cwd=root,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()


def _history(root: Path, changed: str) -> str:
    _git(root, "init", "-q")
    for name in ("src/example.py", "docs/example.md", "LICENSE"):
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("before\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / changed).write_text("after\n")
    _git(root, "commit", "-qam", "change")
    return base


def _detect(root: Path, detector: str, base: str, event: str, **env: str):
    for name in ("benchmark_change_scope.py", "ci_scope.py", "verify_github_release_assets.py"):
        target = root / "scripts" / name
        target.parent.mkdir(exist_ok=True)
        shutil.copy2(WORKFLOW.parents[2] / "scripts" / name, target)
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["changes"]["steps"]
    script = next(s["run"] for s in steps if s.get("id") == "code")
    output = root / "github-output"
    result = subprocess.run(
        [BASH, "-c", script],
        cwd=root,
        env={
            **os.environ,
            "BASE": base,
            "HEAD_SHA": _git(root, "rev-parse", "HEAD") if (root / ".git").exists() else "",
            "GITHUB_EVENT_NAME": event,
            "GITHUB_OUTPUT": output.as_posix(),
            "GH_TOKEN": "",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, output.read_text().strip() if output.exists() else ""


@pytest.mark.parametrize("detector", ["code", "docs"])
@pytest.mark.parametrize("changed", ["src/example.py", "docs/example.md", "LICENSE"])
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_detector_valid_comparison(tmp_path, detector, changed, event):
    base = _history(tmp_path, changed)
    result, output = _detect(tmp_path, detector, base, event)
    expected = (
        (not changed.startswith("docs/")) if detector == "code" else changed.startswith("docs/")
    )
    assert result.returncode == 0, result.stderr
    assert f"{detector}={str(expected).lower()}" in output.splitlines()


@pytest.mark.parametrize("detector", ["code", "docs"])
def test_detector_refuses_missing_base(tmp_path, detector):
    _history(tmp_path, "src/example.py")
    result, output = _detect(tmp_path, detector, "f" * 40, "pull_request")
    assert result.returncode == 0, result.stderr
    assert f"{detector}=true" in output.splitlines()


@pytest.mark.parametrize("detector", ["code", "docs"])
def test_non_pr_detector_keeps_full_checks(tmp_path, detector):
    result, output = _detect(tmp_path, detector, "unavailable", "push")
    assert result.returncode == 0, result.stderr
    assert f"{detector}=true" in output.splitlines()


@pytest.fixture(scope="module")
def landed(tmp_path_factory):
    """A clone of main with squash-merged PRs, whose heads exist only as refs/pull/N/head."""
    seed = tmp_path_factory.mktemp("landed")
    origin, work = seed / "origin.git", seed / "work"
    _git(seed, "init", "-q", "--bare", "-b", "main", origin.as_posix())
    seed = seed / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")

    def commit(message: str, **files: str) -> str:
        for name, content in files.items():
            (seed / name).write_text(content)
        _git(seed, "add", ".")
        _git(seed, "commit", "-qm", message)
        return _git(seed, "rev-parse", "HEAD")

    released = {"pyproject.toml": '[project]\nversion = "1.0.0"\n'}
    commits = {"base": commit("base", **released, **{"a.py": "1\n", "b.py": "1\n"})}
    _git(seed, "tag", "v1.0.0")
    # (name, the commit the PR branched from, the files it changes)
    for number, (name, start, files) in enumerate(
        [
            ("tested", "base", {"a.py": "2\n"}),
            # Branched before "tested" landed, yet carries the same change: equal trees, stale base.
            ("behind", "base", {"a.py": "2\n", "b.py": "2\n"}),
            ("untagged", "behind", {"pyproject.toml": '[project]\nversion = "1.1.0"\n'}),
        ],
        start=1,
    ):
        _git(seed, "switch", "-q", "--detach", commits[start])
        commits[f"{name}-head"] = commit(f"{name} head", **files)
        _git(seed, "update-ref", f"refs/pull/{number}/head", "HEAD")
        _git(seed, "switch", "-q", "main")
        commits[name] = commit(f"{name} (#{number})", **files)
    _git(seed, "push", "-q", origin.as_posix(), "main", "v1.0.0", "refs/pull/*:refs/pull/*")
    _git(seed.parent, "clone", "-q", "--no-local", origin.as_posix(), work.as_posix())
    return work, commits


@pytest.fixture
def github():
    """A local GitHub API: `replies` maps a path to its JSON; anything else is a 404."""
    replies: dict[str, object] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            known = self.headers["Authorization"] == "Bearer token" and self.path in replies
            self.send_response(200 if known else 404)
            self.end_headers()
            self.wfile.write(json.dumps(replies.get(self.path)).encode() if known else b"")

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield replies, f"http://127.0.0.1:{server.server_port}"
        server.shutdown()


PASSED = {"conclusion": "success", "app": {"id": 15368}}


def _push(
    landed, github, name="tested", before="base", head=None, ref="topic", checks=(PASSED,), pulls=1
):
    """Run the detector for the push that landed `name`; return its code and benchmark flags."""
    (work, commits), (replies, url) = landed, github
    sha, head = commits[name], commits[head or f"{name}-head"]
    number = ["tested", "behind", "untagged"].index(name) + 1
    pull = {"number": number, "head": {"ref": ref, "sha": head}}
    replies.setdefault(f"/repos/o/r/commits/{sha}/pulls", [pull] * pulls)
    replies[f"/repos/o/r/commits/{head}/check-runs?check_name=ci-required"] = {
        "check_runs": list(checks)
    }
    _git(work, "checkout", "-q", "--detach", sha)
    (work / "github-output").unlink(missing_ok=True)
    result, output = _detect(
        work,
        "code",
        commits[before],
        "push",
        GH_TOKEN="token",
        GITHUB_API_URL=url,
        GITHUB_REPOSITORY="o/r",
    )
    assert result.returncode == 0, result.stderr
    flags = dict(line.split("=") for line in output.splitlines())
    return flags["code"], flags["benchmark"], result.stderr


def test_push_skips_code_jobs_its_pull_request_passed_on_the_same_tree(landed, github):
    code, benchmark, log = _push(landed, github)
    assert (code, benchmark) == ("false", "false"), log
    assert "#1" in log


@pytest.mark.parametrize(
    "push",
    [
        pytest.param({"ref": "automation/release"}, id="release merge publishes"),
        pytest.param({"name": "untagged", "before": "behind"}, id="version still to publish"),
        pytest.param({"name": "behind", "before": "tested"}, id="head lacks the base"),
        pytest.param({"head": "behind-head"}, id="different tree"),
        pytest.param({"pulls": 2}, id="two pull requests"),
        pytest.param({"checks": ()}, id="never checked"),
        pytest.param(
            {"checks": (PASSED, {**PASSED, "conclusion": "failure"})}, id="a check failed"
        ),
        pytest.param({"checks": ({**PASSED, "app": {"id": 1}},)}, id="check from another app"),
    ],
)
def test_push_runs_code_jobs_on_any_doubt(landed, github, push):
    code, _, log = _push(landed, github, **push)
    assert code == "true", log


@pytest.mark.parametrize("annotated", [(), ("-a", "-m", "release")], ids=["light", "annotated"])
def test_full_rerun_of_a_recovery_push_tests_what_it_publishes(landed, github, annotated):
    """Its first attempt tagged this commit; without test results the rerun publishes nothing."""
    work, commits = landed
    _git(work, "tag", *annotated, "v1.1.0", commits["untagged"])
    try:
        code, _, log = _push(landed, github, name="untagged", before="behind")
    finally:
        _git(work, "tag", "-d", "v1.1.0")
    assert code == "true", log


@pytest.mark.parametrize("pulls", [None, [], [{"number": 1}]])
def test_push_runs_code_jobs_when_the_pull_request_is_unclear(landed, github, pulls):
    github[0][f"/repos/o/r/commits/{landed[1]['tested']}/pulls"] = pulls
    code, _, log = _push(landed, github)
    assert code == "true", log


def test_push_detector_can_read_pull_requests_and_checks():
    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["changes"]
    assert job["permissions"] == {"contents": "read", "pull-requests": "read", "checks": "read"}
    step = next(s for s in job["steps"] if s.get("id") == "code")
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"


@pytest.mark.parametrize(
    ("branch", "extra", "code"),
    [
        ("automation/release", "", "false"),
        ("automation/release", "x = 1\n", "true"),
        ("fix/other", "", "true"),
    ],
)
def test_a_release_pull_request_leaves_the_code_jobs_to_the_publishing_run(
    tmp_path, branch, extra, code
):
    def commit(version: str, extra: str = "") -> str:
        (tmp_path / "pyproject.toml").write_text(
            f'[project]\nversion = "{version}"\n', encoding="utf-8"
        )
        (tmp_path / "app.py").write_text(f'VERSION = "{version}"\n{extra}', encoding="utf-8")
        (tmp_path / "CHANGELOG.md").write_text(f"{version} news\n", encoding="utf-8")
        _git(tmp_path, "add", "--", "pyproject.toml", "app.py", "CHANGELOG.md")
        _git(tmp_path, "commit", "-qm", version)
        return _git(tmp_path, "rev-parse", "HEAD").strip()

    _git(tmp_path, "init", "-q")
    base = commit("1.2.3")
    commit("1.2.4", extra)
    result, output = _detect(tmp_path, "code", base, "pull_request", GITHUB_HEAD_REF=branch)
    assert f"code={code}" in output.splitlines(), result.stderr
