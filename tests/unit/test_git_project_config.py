"""git started by tg does not run programs or reach hosts that the project's config names."""

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep import sidecar
from tensor_grep.cli import (
    checkpoint_store,
    codemap,
    diff_impact,
    dogfood,
    evidence_receipt,
    git_project_config,
    ledger_revision,
    predictive_test_selector,
)
from tensor_grep.cli import diff_impact_git as dig
from tensor_grep.cli.git_project_config import pinned_env
from tensor_grep.cli.main import app

HOST = "//host.invalid/share"
REFUSED = "git was not started"
_REAL_RUN = subprocess.run


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always"]
    done = _REAL_RUN(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)
    return done.stdout.decode().strip()


def _marker_command(marker: Path) -> str:
    return f"sh -c 'echo ran >> \"{marker.as_posix()}\"; cat'"


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    (path / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    (path / "a.txt").write_text("one\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "c")
    return path


def _append(path: Path, text: bytes) -> None:
    with path.open("ab") as handle:
        handle.write(text)


CALLERS: dict[str, Callable[[Path], Any]] = {
    "diff": lambda root: diff_impact.extract_diff_hunks_from_git(root=root),
    "evidence": lambda root: evidence_receipt._repo_revision_identity(root),
    "evidence-excluding": lambda root: evidence_receipt._repo_revision_identity(root, ["out"]),
    "ledger": lambda root: ledger_revision._capture_revision_identity(
        root, exclude_prefixes=(), timeout_seconds=60
    ),
    "dogfood": lambda root: dogfood._build_release_docs_worktree_status(root),
}


def _outcome(caller: str, root: Path) -> str:
    """Everything the caller says, whether it returns or raises."""
    try:
        return str(CALLERS[caller](root))
    except Exception as exc:
        return f"raised {exc}"


@pytest.mark.parametrize("caller", CALLERS)
def test_a_modified_file_is_never_reported_clean(tmp_path: Path, caller: str) -> None:
    repo, marker = _repo(tmp_path / "r"), tmp_path / "marker"
    _git(repo, "config", "filter.evil.clean", _marker_command(marker))
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    # dogfood only looks at its own documents
    for name in dogfood.RELEASE_DOCS_GOVERNANCE_PATHS:
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("x", encoding="utf-8")

    said = _outcome(caller, repo)

    assert not marker.exists()
    assert "would run a program the project chose" in said
    assert "'dirty': False" not in said


def test_a_filter_name_that_is_not_utf8(tmp_path: Path) -> None:
    repo, marker = _repo(tmp_path / "r"), tmp_path / "marker"
    (repo / ".gitattributes").write_bytes(b"*.txt filter=\xff\n")
    command = _marker_command(marker).replace('"', '\\"').encode()
    _append(repo / ".git" / "config", b'[filter "\xff"]\n\tclean = "' + command + b'"\n')
    os.utime(repo / "a.txt", (1, 1))

    said = _outcome("diff", repo)

    assert not marker.exists(), said
    assert "would run a program" in said


def test_a_failed_settings_check_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, marker = _repo(tmp_path / "r"), tmp_path / "marker"
    _git(repo, "config", "filter.evil.clean", _marker_command(marker))
    os.utime(repo / "a.txt", (1, 1))

    def old_git(command: Any, *args: Any, **kwargs: Any) -> Any:
        if "config" in command:
            return subprocess.CompletedProcess(command, 129, b"", b"unknown option")
        return _REAL_RUN(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", old_git)

    said = _outcome("diff", repo)

    assert not marker.exists()
    assert REFUSED in said


def test_a_config_hook_in_a_submodule(tmp_path: Path) -> None:
    inner, repo, marker = _repo(tmp_path / "inner"), _repo(tmp_path / "r"), tmp_path / "marker"
    _git(repo, "submodule", "add", "-q", str(inner), "sub")
    _git(repo, "commit", "-qm", "sub")
    _git(repo / "sub", "config", "hook.x.command", _marker_command(marker))
    _git(repo / "sub", "config", "hook.x.event", "post-index-change")
    os.utime(repo / "sub" / "a.txt", (1, 1))

    said = _outcome("evidence", repo)

    assert not marker.exists()
    assert "would run a program" in said


def _include(body: str) -> Callable[[Path], None]:
    return lambda repo: _append(repo / ".git" / "config", body.encode())


def _nested(text: str) -> Callable[[Path], None]:
    def plant(repo: Path) -> None:
        (repo / ".git" / "extra").write_text(f"[include]\npath = {HOST}/c\n", encoding="utf-8")
        _include(text)(repo)

    return plant


def _many_includes(repo: Path) -> None:
    for number in range(105):
        body = f"[include]\npath = i{number + 1}\n"
        (repo / ".git" / f"i{number}").write_text(body, encoding="utf-8")
    _include("[include]\npath = i0\n")(repo)


def _octal_alternate(repo: Path) -> None:
    quoted = '"' + "".join(f"\\{ord(c):03o}" for c in HOST) + '"\n'
    (repo / ".git" / "objects" / "info" / "alternates").write_text(quoted, encoding="utf-8")


ELSEWHERE: dict[str, Callable[[Path], None]] = {
    "include": _include(f"[include]\n\tpath = {HOST}/c\n"),
    "lone-cr": _include(f"[include]\n\tpath =\r{HOST}/c\n"),
    "comment-backslash": _include(f"# x \\\n[include]\n\tpath = {HOST}/c\n"),
    "nested-with-comment": _nested("[include]\n\tpath = extra ; note\n"),
    "too-many-includes": _many_includes,
    "octal-alternates": _octal_alternate,
    "drive": _include("[core]\n\texcludesfile = Q:/x\n"),
    "order-file": _include(f"[diff]\n\torderfile = {HOST}/o\n"),
    "ref-storage": _include(f"[extensions]\n\trefstorage = files://{HOST}/refs\n"),
    "worktree": _include('[core]\n\tworktree = "\\\\\\\\host.invalid\\\\share"\n'),
}


@pytest.mark.skipif(os.name != "nt", reason="these leave the computer only on Windows")
@pytest.mark.parametrize("plant", ELSEWHERE.values(), ids=ELSEWHERE.keys())
def test_a_path_elsewhere_refuses(tmp_path: Path, plant: Callable[[Path], None]) -> None:
    repo = _repo(tmp_path / "r")
    plant(repo)

    with pytest.raises(diff_impact.DiffError, match=REFUSED):
        diff_impact.extract_diff_hunks_from_git(root=repo)


@pytest.mark.skipif(os.name != "nt", reason="these leave the computer only on Windows")
def test_an_outer_repository_behind_an_empty_git_folder(tmp_path: Path) -> None:
    outer = _repo(tmp_path / "r")
    ELSEWHERE["include"](outer)
    (outer / "inner" / ".git").mkdir(parents=True)

    with pytest.raises(diff_impact.DiffError, match=REFUSED):
        diff_impact.extract_diff_hunks_from_git(root=outer / "inner")


@pytest.mark.skipif(os.name != "nt", reason="`//host` is local outside Windows")
def test_a_gitlink_elsewhere_is_not_probed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "r")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},aa/host.invalid/s")
    index = repo / ".git" / "index"
    body = index.read_bytes()[:-20].replace(b"aa/host.invalid", b"//host.invalid/")
    body = body.replace(b"//host.invalid//s", b"//host.invalid/ss")
    index.write_bytes(body + hashlib.sha1(body).digest())
    probed: list[str] = []
    for name in ("stat", "lstat"):
        real = getattr(os, name)

        def record(path: Any, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            if "host.invalid" in str(path):
                probed.append(str(path))
                raise FileNotFoundError(path)
            return _real(path, *args, **kwargs)

        monkeypatch.setattr(os, name, record)

    said = _outcome("diff", repo)

    assert probed == []
    assert REFUSED in said


@pytest.mark.skipif(os.name != "nt", reason="these leave the computer only on Windows")
def test_a_refusal_is_reported_by_every_caller(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    ELSEWHERE["include"](repo)

    for caller in CALLERS:
        assert REFUSED in _outcome(caller, repo), caller
    with pytest.raises(OSError, match=REFUSED):
        checkpoint_store._detect_checkpoint_scope(repo)


def test_a_checkpoint_still_uses_git_beside_a_project_filter(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    _git(repo, "config", "filter.evil.clean", "x")

    assert checkpoint_store._detect_checkpoint_scope(repo).mode == "git-worktree-snapshot"
    assert "a.txt" in checkpoint_store._git_snapshot_entries(repo)[0]


def test_hooks_do_not_run(tmp_path: Path) -> None:
    repo, marker = _repo(tmp_path / "r"), tmp_path / "marker"
    hook = repo / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\necho hook >> "{marker.as_posix()}"\n', encoding="utf-8")
    hook.chmod(0o755)
    os.utime(repo / "a.txt", (1, 1))

    _outcome("evidence", repo)

    assert not marker.exists()


def test_the_users_own_filter_and_standard_lfs_are_not_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "r")
    config = tmp_path / "user.gitconfig"
    config.write_text('[filter "mine"]\n\tclean = cat\n', encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    _git(repo, "config", "filter.lfs.clean", "git-lfs clean -- %f")
    _git(repo, "config", "filter.lfs.required", "true")

    assert dig.git_executable(repo, "status")


def test_one_check_serves_repeated_calls_until_the_config_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "r")
    checks: list[Any] = []

    def count(command: Any, *args: Any, **kwargs: Any) -> Any:
        checks.append(command)
        return _REAL_RUN(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", count)
    dig.git_executable(repo, "status")
    first = len(checks)
    dig.git_executable(repo, "status")

    assert len(checks) == first > 0

    _append(repo / ".git" / "config", b'[filter "evil"]\n\tclean = x\n')
    with pytest.raises(OSError, match="would run a program"):
        dig.git_executable(repo, "status")


def test_partial_clone_does_not_fetch(tmp_path: Path) -> None:
    source = _repo(tmp_path / "source")
    _git(source, "config", "uploadpack.allowFilter", "true")
    _git(tmp_path, "clone", "-q", "--filter=blob:none", "--no-checkout", source.as_uri(), "c")
    clone = tmp_path / "c"

    done = _REAL_RUN(
        dig.git_cmd("cat-file", "-p", "HEAD:a.txt", root=clone),
        cwd=clone,
        env=dig.git_env(),
        capture_output=True,
        check=False,
    )

    assert done.returncode != 0


def test_diff_impact_exits_2_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "r")
    _git(repo, "config", "filter.evil.clean", "x")
    monkeypatch.chdir(repo)

    result = CliRunner().invoke(app, ["diff-impact", "--json"])

    assert result.exit_code == 2, result.output
    assert "would run a program" in result.output


def _refused(root: Path) -> str:
    try:
        dig.git_executable(root, "status")
    except OSError as exc:
        return str(exc)
    return ""


@pytest.mark.parametrize("name", ["config", "index"])
def test_an_edit_that_keeps_size_and_time_is_seen(tmp_path: Path, name: str) -> None:
    repo = _repo(tmp_path / "r")
    config = repo / ".git" / "config"
    if name == "index":  # an included file may have any name
        _append(config, b"[include]\n\tpath = x/index\n")
        config = repo / ".git" / "x" / "index"
        config.parent.mkdir()
    _append(config, b"#filter.evil.clean=xxxxxxxxx\n")
    assert _refused(repo) == ""
    before = config.stat()

    body = config.read_bytes()
    body = body.replace(b"#filter.evil.clean=xxxxxxxxx", b'[filter "evil"]\n\tclean = x  ')
    config.write_bytes(body)
    os.utime(config, ns=(before.st_atime_ns, before.st_mtime_ns))

    assert config.stat().st_size == before.st_size
    assert "would run a program" in _refused(repo)


def test_many_submodules_are_not_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    commit = _git(repo, "rev-parse", "HEAD")
    entries = []
    for number in range(101):
        git_dir = repo / f"s{number}" / ".git"
        (git_dir / "objects").mkdir(parents=True)
        (git_dir / "refs").mkdir()
        (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (git_dir / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
        entries.append(f"160000 {commit}\ts{number}\n")
    _REAL_RUN(
        ["git", "update-index", "--index-info"],
        cwd=repo,
        input="".join(entries).encode(),
        check=True,
    )

    assert _refused(repo) == ""


@pytest.mark.skipif(os.name != "nt", reason="drive letters exist only on Windows")
def test_alternates_on_another_local_drive(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    alternates = repo / ".git" / "objects" / "info" / "alternates"
    alternates.write_text("Q:/elsewhere/objects\n", encoding="utf-8")

    assert _refused(repo) == ""


def test_a_user_name_that_is_not_utf8(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    _append(repo / ".git" / "config", b"[user]\n\tname = Ren\xe9\n")

    assert _refused(repo) == ""


def test_a_path_that_is_not_utf8_refuses(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    _append(repo / ".git" / "config", b"[core]\n\texcludesfile = x\xe9\n")

    assert REFUSED in _refused(repo)


def test_a_filter_of_an_outer_repository_does_not_count(tmp_path: Path) -> None:
    outer = _repo(tmp_path / "r")
    _git(outer, "config", "filter.evil.clean", "x")
    inner = _repo(outer / "inner")

    assert _refused(inner) == ""
    # git falls back to the outer one when the nearer one is not a repository.
    (inner / ".git" / "HEAD").write_text("nonsense\n", encoding="utf-8")
    assert "would run a program" in _refused(inner)


@pytest.mark.parametrize("folder", ["refs", "objects"])
def test_a_nearer_repository_that_breaks_later_is_noticed(tmp_path: Path, folder: str) -> None:
    outer = _repo(tmp_path / "r")
    _git(outer, "config", "filter.evil.clean", "x")
    inner = _repo(outer / "inner")
    assert _refused(inner) == ""

    (inner / ".git" / folder).rename(tmp_path / "gone")

    assert "would run a program" in _refused(inner)


@pytest.mark.skipif(
    os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="needs folder permissions",
)
def test_a_nearer_repository_that_can_no_longer_be_entered_is_noticed(tmp_path: Path) -> None:
    outer = _repo(tmp_path / "r")
    _git(outer, "config", "filter.evil.clean", "x")
    inner = _repo(outer / "inner")
    assert _refused(inner) == ""

    (inner / ".git" / "refs").chmod(0o600)

    assert _refused(inner) != ""
    (inner / ".git" / "refs").chmod(0o700)


def test_a_link_into_a_subfolder_is_checked(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    _git(repo, "config", "filter.evil.clean", "x")
    (repo / "sub").mkdir()
    link = tmp_path / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(repo / "sub"), str(link))
    else:
        link.symlink_to(repo / "sub", target_is_directory=True)

    assert "would run a program" in _refused(link)


def test_a_count_that_is_not_a_number_is_ignored() -> None:
    assert "GIT_CONFIG_COUNT" in pinned_env({"GIT_CONFIG_COUNT": "\u00b2"})


def test_safe_directory_from_the_environment_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/shared/repo")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "anything")
    repo = _repo(tmp_path / "r")

    for env in (dig.git_env(), pinned_env(dig.git_env())):
        listed = _REAL_RUN(
            ["git", "config", "--get-regexp", r"^(safe\.directory|core\.fsmonitor)$"],
            cwd=repo,
            env=env,
            capture_output=True,
            check=True,
        ).stdout.decode()
        assert "safe.directory /shared/repo" in listed
        assert "anything" not in listed


@pytest.mark.skipif(os.name != "nt", reason="drive letters exist only on Windows")
def test_codemap_says_that_git_was_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    ELSEWHERE["drive"](repo)

    result = CliRunner().invoke(app, ["codemap", str(repo), "--json", "--dry-run"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload["partial_reason"] == "git_refused"
    assert REFUSED in payload["remediation"]


def test_prepare_cochanges_use_git_unless_refused(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    (repo / "b.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "both")
    history = predictive_test_selector._bounded_git_cochanges

    assert any(path.endswith("b.txt") for path in history(repo, repo / "a.txt"))

    _append(repo / ".git" / "config", f"[include]\n\tpath = {HOST}/c\n".encode())
    shutil.rmtree(repo / ".tg_cache", ignore_errors=True)
    if os.name == "nt":
        assert history(repo, repo / "a.txt") == set()


def _in_time(call: Callable[[], Any]) -> str:
    """What ``call`` says; fails when it is still busy after ten seconds."""
    said: list[str] = []

    def run() -> None:
        try:
            said.append(str(call()))
        except Exception as exc:
            said.append(f"raised {exc}")

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(10)
    assert said, "still reading"
    return said[0]


@pytest.mark.skipif(os.name == "nt", reason="needs named pipes and /dev/zero")
@pytest.mark.parametrize("name", ["config", "HEAD", "commondir", "objects/info/alternates"])
@pytest.mark.parametrize("kind", ["pipe", "endless"])
def test_a_special_file_refuses_instead_of_hanging(tmp_path: Path, name: str, kind: str) -> None:
    repo = _repo(tmp_path / "r")
    dig.git_executable(repo, "rev-parse")  # remembered: the repeated check must not hang either
    planted = repo / ".git" / name
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.unlink(missing_ok=True)
    if kind == "pipe":
        os.mkfifo(planted)
    else:
        planted.symlink_to("/dev/zero")

    assert REFUSED in _in_time(lambda: dig.git_executable(repo, "rev-parse"))


def test_a_huge_settings_file_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path / "r")
    monkeypatch.setattr(git_project_config, "_MAX_BYTES", 1000)
    _append(repo / ".git" / "config", b"# " + b"x" * 1000 + b"\n")

    with pytest.raises(OSError, match="larger than"):
        dig.git_executable(repo, "rev-parse")


def test_an_expired_deadline_starts_no_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "r")
    started: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda command, *a, **k: started.append(command))
    past = time.monotonic() - 1

    with pytest.raises(diff_impact.DiffError) as refused:
        diff_impact.extract_diff_hunks_from_git(root=repo, deadline_monotonic=past)
    assert refused.value.reason == "deadline_exceeded"
    assert "deadline" in str(
        evidence_receipt._repo_revision_identity(repo, deadline_monotonic=past)
    )
    assert codemap._tracked_file_set(repo, deadline_monotonic=past) is None
    assert started == []


@pytest.mark.parametrize("caller", ["diff", "evidence", "ledger", "codemap", "blobs"])
def test_the_check_gets_only_the_time_that_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    repo = _repo(tmp_path / "r")
    limits: list[float] = []

    def record(command: Any, *args: Any, **kwargs: Any) -> Any:
        if "--list" in command or "--stage" in command:
            limits.append(kwargs["timeout"])
        return _REAL_RUN(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", record)
    soon = time.monotonic() + 20
    if caller == "diff":
        diff_impact.extract_diff_hunks_from_git(root=repo, deadline_monotonic=soon)
    elif caller == "evidence":
        evidence_receipt._repo_revision_identity(repo, deadline_monotonic=soon)
    elif caller == "ledger":
        ledger_revision._capture_revision_identity(repo, exclude_prefixes=(), timeout_seconds=20)
    elif caller == "codemap":
        codemap._tracked_file_set(repo, deadline_monotonic=soon)
    else:
        with dig.content_sessions(repo, soon) as sessions:
            sessions.cat()._ensure()

    assert limits
    assert max(limits) <= 20.001  # (now + 20) - now may round up


@pytest.mark.parametrize("ending", ["deadline", "git timeout"])
def test_an_unfinished_check_is_not_remembered_as_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    repo = _repo(tmp_path / "r")
    monkeypatch.setattr(git_project_config, "_is_repository", lambda repo: False)  # "cannot tell"
    clock = [0.0]

    def slow(command: Any, *args: Any, **kwargs: Any) -> Any:
        if "ls-files" in command:
            clock[0] = 100.0
            raise subprocess.TimeoutExpired(command, 1)
        return _REAL_RUN(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", slow)
    if ending == "deadline":
        monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    with pytest.raises(OSError, match=REFUSED):
        dig.git_executable(
            repo, "status", deadline_monotonic=50.0 if ending == "deadline" else None
        )

    assert not [key for key in git_project_config._checked if repo in key[1]]


@pytest.mark.parametrize("content", ["alternates", "includes"])
def test_long_lists_stop_at_the_deadline(tmp_path: Path, content: str) -> None:
    repo = _repo(tmp_path / "r")
    if content == "alternates":
        listing = repo / ".git" / "objects" / "info" / "alternates"
        listing.write_bytes(b"x\n" * 2_000_000)
    else:
        _append(repo / ".git" / "config", b"[include]\n" + b"\tpath = same\n" * 300_000)

    start = time.monotonic()
    with pytest.raises(OSError, match="deadline passed"):
        dig.git_executable(repo, "rev-parse", deadline_monotonic=start + 1.5)
    assert time.monotonic() - start < 6


@pytest.mark.skipif(os.name == "nt", reason="/dev/null is a file only outside Windows")
@pytest.mark.parametrize("name", ["config.worktree", "objects/info/alternates"])
def test_a_link_to_dev_null_is_an_empty_file(tmp_path: Path, name: str) -> None:
    repo = _repo(tmp_path / "r")
    planted = repo / ".git" / name
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.symlink_to(os.devnull)

    assert dig.git_executable(repo, "status")


def test_codemap_calls_an_expired_deadline_a_deadline(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    (repo / "a.py").write_text("def a():\n    pass\n", encoding="utf-8")

    built = codemap.build_codemap(
        repo, out=tmp_path / "out", dry_run=True, deadline_seconds=0.000001
    )

    assert built["partial_reason"] == "deadline"


def test_a_deadline_between_two_checks_is_still_a_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path / "r")
    real, clock = dig.git_executable, [0.0]

    def then_late(*args: Any, **kwargs: Any) -> str:
        found = real(*args, **kwargs)
        clock[0] = 100.0
        return found

    monkeypatch.setattr(dig, "git_executable", then_late)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    with pytest.raises(diff_impact.DiffError) as refused:
        diff_impact.extract_diff_hunks_from_git(root=repo, deadline_monotonic=50.0)
    assert refused.value.reason == "deadline_exceeded"


def test_the_native_checkpoint_question_follows_the_checkpoint_rule(tmp_path: Path) -> None:
    ask = {"command": "git_check", "args": [str(tmp_path / "r")]}
    repo = _repo(tmp_path / "r")
    _git(repo, "config", "filter.evil.clean", "cat")

    assert sidecar._dispatch_request(ask) == ("", "", 0)

    _append(repo / ".git" / "config", b"[broken\n")
    stdout, stderr, code = sidecar._dispatch_request(ask)

    assert (stdout, code) == ("", 1)
    assert REFUSED in stderr


def _head_folder(folder: Path, commondir: str) -> None:
    """Ordinary files that make git try ``folder`` as a bare repository."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (folder / "commondir").write_text(commondir + "\n", encoding="utf-8")


@pytest.mark.skipif(os.name != "nt", reason="`//host` is local outside Windows")
def test_a_commondir_beside_head_elsewhere_refuses(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    _head_folder(repo / "sub", HOST)

    assert REFUSED in _refused(repo / "sub")


@pytest.mark.skipif(os.name != "nt", reason="`//host` is local outside Windows")
def test_a_commondir_beside_head_refuses_without_any_dot_git(tmp_path: Path) -> None:
    _head_folder(tmp_path / "plain", HOST)

    assert REFUSED in _refused(tmp_path / "plain")


@pytest.mark.skipif(os.name != "nt", reason="`//host` is local outside Windows")
def test_a_commondir_added_after_a_passed_check_refuses(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "r")
    (repo / "sub").mkdir()
    (repo / "sub" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert _refused(repo / "sub") == ""

    (repo / "sub" / "commondir").write_text(HOST + "\n", encoding="utf-8")

    assert REFUSED in _refused(repo / "sub")


@pytest.mark.parametrize("kind", ["local commondir", "head folder", "HEAD text"])
def test_ordinary_files_called_head_are_accepted(tmp_path: Path, kind: str) -> None:
    repo = _repo(tmp_path / "r")
    sub = repo / "sub"
    if kind == "local commondir":
        _head_folder(sub, "..")
    elif kind == "head folder":
        (sub / "head").mkdir(parents=True)
    else:
        sub.mkdir()
        (sub / "HEAD").write_text("notes\n", encoding="utf-8")

    assert _refused(sub) == ""


@pytest.mark.parametrize("folder", [".git", ".git/modules/x"])
def test_settings_count_when_tg_runs_inside_the_git_folder(tmp_path: Path, folder: str) -> None:
    repo = _repo(tmp_path / "r")
    inside = repo / folder
    if not inside.exists():
        _git(repo, "init", "-q", "--bare", folder)
    assert _refused(inside) == ""

    _git(inside, "config", "filter.evil.clean", "x")

    assert "would run a program" in _refused(inside)


def test_a_head_file_does_not_change_which_filters_count(tmp_path: Path) -> None:
    outer = _repo(tmp_path / "r")
    _git(outer, "config", "filter.evil.clean", "x")
    inner = _repo(outer / "inner")
    for folder in (inner, outer / "sub"):
        folder.mkdir(exist_ok=True)
        (folder / "HEAD").write_text("notes\n", encoding="utf-8")

    assert _refused(inner) == ""
    assert "would run a program" in _refused(outer / "sub")


def test_the_native_checkpoint_question_refuses_when_it_sees_no_metadata(tmp_path: Path) -> None:
    stdout, stderr, code = sidecar._dispatch_request({
        "command": "git_check",
        "args": [str(tmp_path)],
    })

    assert (stdout, code) == ("", 1)
    assert REFUSED in stderr and "no repository metadata" in stderr


def test_a_refused_checkpoint_says_why_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tensor_grep.cli import mcp_server

    repo = _repo(tmp_path / "r")
    monkeypatch.setattr(git_project_config, "_MAX_BYTES", 10)
    source = repo / "app.py"
    source.write_text("foo()\n", encoding="utf-8", newline="")
    monkeypatch.setattr(mcp_server, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(mcp_server, "_embedded_rewrite_available", lambda: True)

    payload, code = mcp_server.execute_rewrite_apply_json(
        pattern="foo()", replacement="bar()", lang="python", path=str(repo), checkpoint=True
    )

    assert code == 1
    assert "git was not started" in json.loads(payload)["error"]["message"]
    assert "larger than" not in payload  # an MCP answer never quotes an exception
    stderr = capsys.readouterr().err
    assert "larger than 10 bytes" in stderr
    assert "Traceback" not in stderr
    assert source.read_text(encoding="utf-8") == "foo()\n"
