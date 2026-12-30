"""tg's git reads never run a hook or signature program a repository names.

Each program only appends to a marker file inside ``tmp_path``.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tensor_grep.cli import diff_impact, evidence_receipt, predictive_test_selector

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
_AGES = itertools.count(5000, 100)


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, input=stdin, timeout=30
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "other.py").write_text("y = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _script(path: Path, marker: Path) -> str:
    path.write_text(f"#!/bin/sh\necho ran >> '{marker.as_posix()}'\n", "utf-8", newline="\n")
    path.chmod(0o755)
    return path.as_posix()


def _make_index_stale(repo: Path) -> None:
    stamp = time.time() - next(_AGES)
    os.utime(repo / "tracked.py", (stamp, stamp))


_READS = {
    "status": lambda repo: evidence_receipt._repo_revision_identity(repo),
    "status-excluding": lambda repo: evidence_receipt._repo_revision_identity(
        repo, exclude_prefixes=["docs"]
    ),
    "diff": lambda repo: diff_impact.extract_diff_hunks_from_git(root=repo),
}


@pytest.mark.parametrize("hook_kind", ["file", "config"])
@pytest.mark.parametrize("read", sorted(_READS))
def test_post_index_change_hook_not_run(tmp_path: Path, read: str, hook_kind: str) -> None:
    repo = _repo(tmp_path)
    (repo / "other.py").write_text("y = 2\n", encoding="utf-8")
    marker = tmp_path / "marker"
    if hook_kind == "file":
        _script(repo / ".git" / "hooks" / "post-index-change", marker)
    else:
        _git(repo, "config", "hook.probe.command", _script(tmp_path / "hook.sh", marker))
        _git(repo, "config", "hook.probe.event", "post-index-change")

    _make_index_stale(repo)
    _git(repo, "status")
    if not marker.exists() and hook_kind == "config":
        pytest.skip("this git has no config-based hooks")
    assert marker.exists(), "fixture is inert: git did not run the hook"
    marker.unlink()

    _make_index_stale(repo)
    if (read, hook_kind) == ("diff", "config"):
        # A hook the project's config defines: `diff` is refused.
        with pytest.raises(diff_impact.DiffError, match="would run a program"):
            _READS[read](repo)
    else:
        assert _READS[read](repo)

    assert not marker.exists()


def test_cochange_log_does_not_run_signature_program(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    # A commit carrying a (bogus) signature header is enough to make git call gpg.program.
    header, _, message = _git(repo, "cat-file", "commit", "HEAD").partition(b"\n\n")
    signature = b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n AAAA\n -----END PGP SIGNATURE-----"
    signed = _git(
        repo,
        "hash-object",
        "-t",
        "commit",
        "-w",
        "--stdin",
        stdin=header + b"\n" + signature + b"\n\n" + message,
    )
    _git(repo, "update-ref", "HEAD", signed.decode("ascii").strip())
    marker = tmp_path / "marker"
    _git(repo, "config", "gpg.program", _script(tmp_path / "gpg.sh", marker))
    _git(repo, "config", "log.showSignature", "true")
    subprocess.run(["git", "-C", str(repo), "log"], capture_output=True, check=False, timeout=30)
    assert marker.exists(), "fixture is inert: git did not run gpg.program"
    marker.unlink()

    related = predictive_test_selector._bounded_git_cochanges(repo, repo / "tracked.py")

    assert any(str(item).endswith("other.py") for item in related)
    assert not marker.exists()


def test_hardened_diff_output_matches_unhardened_with_a_stale_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path)
    (repo / "other.py").write_text("y = 2\n", encoding="utf-8")
    _make_index_stale(repo)  # tracked.py: new mtime, same content
    calls: list[tuple[list[str], bytes]] = []
    original = diff_impact.run_subprocess

    def record(cmd, **kwargs):
        completed = original(cmd, **kwargs)
        calls.append((list(cmd), completed.stdout))
        return completed

    monkeypatch.setattr(diff_impact, "run_subprocess", record)
    diff_impact.extract_diff_hunks_from_git(root=repo)
    [(argv, hardened)] = [call for call in calls if "diff" in call[0]]

    setting = argv.index("diff.autoRefreshIndex=false")
    unhardened = argv[: setting - 1] + argv[setting + 1 :]
    plain = subprocess.run(unhardened, cwd=repo, capture_output=True, check=True, timeout=30)

    assert b"other.py" in hardened and b"tracked.py" not in hardened
    assert hardened == plain.stdout
