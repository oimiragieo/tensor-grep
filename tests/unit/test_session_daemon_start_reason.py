import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import (
    session_daemon,
    session_daemon_start_capture,
    session_daemon_start_diagnostics,
    session_daemon_trust,
)
from tensor_grep.cli.main import app
from tensor_grep.cli.session_daemon_start_diagnostics import DaemonStartError


def test_daemon_launch_ignores_hostile_workspace_and_pythonpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    hostile = project / "tensor_grep" / "cli"
    hostile.mkdir(parents=True)
    marker = tmp_path / "shadow-imported.txt"
    (hostile.parent / "__init__.py").write_text("", encoding="utf-8")
    (hostile / "__init__.py").write_text("", encoding="utf-8")
    (hostile / "session_daemon.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed', encoding='utf-8')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PYTHONPATH", str(project))

    argv = session_daemon_start_capture._trusted_daemon_argv(project)
    assert argv[:5] == [sys.executable, "-I", "-X", "utf8", "-c"]
    assert (
        Path(argv[6]).resolve() == Path(session_daemon_start_capture.__file__).resolve().parents[2]
    )
    assert argv[-2:] == ["--root", str(project)]

    # `--help` exercises the exact fixed runner/import path without leaving a daemon behind.
    completed = subprocess.run(
        [*argv, "--help"],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--root" in completed.stdout
    assert not marker.exists()


def test_start_reports_child_stderr_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 1)
    session_daemon._sessions_dir(project).mkdir(parents=True)
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    def substituted_popen(_argv: object, **kwargs: object) -> subprocess.Popen[bytes]:
        child = real_popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('RuntimeError: cannot establish per-user daemon "
                "secret (secret_dir_untrusted_owner_or_acl); refusing to serve\\n'); sys.exit(1)",
            ],
            **kwargs,
        )
        children.append(child)
        return child

    def probe(_root: Path) -> None:
        if children:
            assert children[0].wait(timeout=5) == 1
        return None

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", substituted_popen)
    monkeypatch.setattr(session_daemon, "_probe_daemon", probe)
    monkeypatch.setattr(session_daemon_start_diagnostics, "diagnose_user_secret", lambda: None)

    with pytest.raises(RuntimeError) as caught:
        session_daemon.start_session_daemon(str(project))

    assert "per-user daemon secret" in str(caught.value)
    assert "secret_dir_untrusted_owner_or_acl" in str(caught.value)
    assert list(session_daemon._sessions_dir(project).glob("daemon-start.*.stderr")) == []


def test_start_reports_final_child_error_after_long_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(session_daemon_start_diagnostics, "diagnose_user_secret", lambda: None)
    final_line = (
        "RuntimeError: cannot establish per-user daemon secret "
        "(secret_dir_untrusted_owner_or_acl); refusing to serve"
    )

    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    def substituted_popen(_argv: object, **kwargs: object) -> subprocess.Popen[bytes]:
        payload = "warning: retrying\n" * 600 + final_line + "\n"
        child = real_popen(
            [sys.executable, "-c", f"import sys; sys.stderr.write({payload!r}); sys.exit(1)"],
            **kwargs,
        )
        children.append(child)
        return child

    def probe(_root: Path) -> None:
        if children:
            assert children[0].wait(timeout=5) == 1
        return None

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", substituted_popen)
    monkeypatch.setattr(session_daemon, "_probe_daemon", probe)

    with pytest.raises(RuntimeError) as caught:
        session_daemon.start_session_daemon(str(project))

    assert final_line in str(caught.value)


def test_start_capture_exists_during_child_and_is_removed_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sessions = session_daemon._sessions_dir(project)
    sessions.mkdir(parents=True)
    result_path = tmp_path / "capture-count.txt"
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 1)
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    def substituted_popen(_argv: object, **kwargs: object) -> subprocess.Popen[bytes]:
        script = (
            "import pathlib, sys; "
            f"p = pathlib.Path({str(result_path)!r}); "
            f"s = pathlib.Path({str(sessions)!r}); "
            "p.write_text(str(len(list(s.glob('daemon-start.*.stderr')))), encoding='utf-8'); "
            "sys.stderr.write('child startup failed\\n'); sys.exit(1)"
        )
        child = real_popen([sys.executable, "-c", script], **kwargs)
        children.append(child)
        return child

    def probe(_root: Path) -> None:
        if children:
            assert children[0].wait(timeout=5) == 1
        return None

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", substituted_popen)
    monkeypatch.setattr(session_daemon, "_probe_daemon", probe)
    monkeypatch.setattr(session_daemon_start_diagnostics, "diagnose_user_secret", lambda: None)

    with pytest.raises(RuntimeError):
        session_daemon.start_session_daemon(str(project))

    assert result_path.read_text(encoding="utf-8") == "1"
    assert list(sessions.glob("daemon-start.*.stderr")) == []


def test_real_daemon_starts_with_trusted_secret_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Windows temp and profile ACLs are host-specific; covered by POSIX CI")
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 20.0)
    secret_dir = Path.home() / ".cache" / f"tg-daemon-secret-test-{tmp_path.name}"
    secret_dir.mkdir(mode=0o700, parents=True)
    try:
        monkeypatch.setenv("TG_DAEMON_SECRET_DIR", str(secret_dir))
        assert session_daemon_trust.diagnose_user_secret() is None
        project = tmp_path / "project"
        project.mkdir()
        try:
            assert session_daemon.start_session_daemon(str(project))["running"] is True
        finally:
            session_daemon.stop_session_daemon(str(project))
    finally:
        shutil.rmtree(secret_dir, ignore_errors=True)


def test_spawn_refuses_symlink_at_exact_capture_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    sentinel = tmp_path / "sentinel.txt"
    original = b"must remain intact"
    sentinel.write_bytes(original)
    capture_path = sessions / "daemon-start.deadbeef.stderr"
    try:
        capture_path.symlink_to(sentinel)
    except OSError as exc:
        pytest.skip(f"cannot create symlinks on this host: {exc}")
    monkeypatch.setattr(
        session_daemon_start_capture, "uuid4", lambda: SimpleNamespace(hex="deadbeef")
    )

    def unexpected_popen(*_args: object, **_kwargs: object) -> object:
        pytest.fail("a planted capture path must be refused before spawning")

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", unexpected_popen)

    with pytest.raises(FileExistsError):
        capture_fd, opened_path = session_daemon_start_capture.spawn_daemon_subprocess(
            project, sessions, lambda _root: None
        )
        session_daemon_start_capture.cleanup_daemon_start_capture(capture_fd, opened_path)

    assert sentinel.read_bytes() == original


@pytest.mark.parametrize("starts", [True, False])
def test_start_cleans_capture_after_child_writes_to_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, starts: bool
) -> None:
    monkeypatch.setattr(session_daemon_start_capture.os, "O_TEMPORARY", 0, raising=False)
    project = tmp_path / "project"
    project.mkdir()
    sessions = session_daemon._sessions_dir(project)
    sessions.mkdir(parents=True)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 1)
    live = {"host": "127.0.0.1", "port": 4321, "pid": 7, "started_at": "now"}
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    captures_at_spawn: list[list[Path]] = []

    def substituted_popen(_argv: object, **kwargs: object) -> subprocess.Popen[bytes]:
        assert isinstance(kwargs["stderr"], int)
        captures_at_spawn.append(list(sessions.glob("daemon-start.*.stderr")))
        child = real_popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('child wrote to stderr\\n'); sys.exit(1)",
            ],
            **kwargs,
        )
        children.append(child)
        return child

    def probe(_root: Path) -> dict[str, object] | None:
        if not children:
            return None
        assert children[0].wait(timeout=5) == 1
        return live if starts else None

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", substituted_popen)
    monkeypatch.setattr(session_daemon, "_probe_daemon", probe)

    if starts:
        assert session_daemon.start_session_daemon(str(project))["running"] is True
    else:
        with pytest.raises(DaemonStartError):
            session_daemon.start_session_daemon(str(project))

    assert [len(paths) for paths in captures_at_spawn] == [1]
    assert list(sessions.glob("daemon-start.*.stderr")) == []


def test_failed_start_does_not_follow_planted_stderr_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sessions = session_daemon._sessions_dir(project)
    sessions.mkdir(parents=True)
    sentinel = tmp_path / "sentinel.txt"
    original = b"must remain intact"
    sentinel.write_bytes(original)
    try:
        (sessions / "daemon-start.stderr").symlink_to(sentinel)
        (sessions / "daemon-start.deadbeef.stderr").symlink_to(sentinel)
    except OSError as exc:
        pytest.skip(f"cannot create symlinks on this host: {exc}")

    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 1)
    real_popen = subprocess.Popen
    children: list[subprocess.Popen[bytes]] = []

    planted = {sessions / "daemon-start.stderr", sessions / "daemon-start.deadbeef.stderr"}
    captures_at_spawn: list[set[Path]] = []

    def substituted_popen(_argv: object, **kwargs: object) -> subprocess.Popen[bytes]:
        assert isinstance(kwargs["stderr"], int)
        captures_at_spawn.append(set(sessions.glob("daemon-start.*.stderr")) - planted)
        child = real_popen(
            [sys.executable, "-c", "import sys; sys.stderr.write('child failed\\n'); sys.exit(1)"],
            **kwargs,
        )
        children.append(child)
        return child

    def probe(_root: Path) -> None:
        if children:
            assert children[0].wait(timeout=5) == 1
        return None

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", substituted_popen)
    monkeypatch.setattr(session_daemon, "_probe_daemon", probe)

    with pytest.raises(RuntimeError):
        session_daemon.start_session_daemon(str(project))

    assert [len(paths) for paths in captures_at_spawn] == [1]
    assert sentinel.read_bytes() == original
    assert list(sessions.glob("daemon-start.*.stderr")) == [
        sessions / "daemon-start.deadbeef.stderr"
    ]


def test_successful_start_removes_capture_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sessions = session_daemon._sessions_dir(project)
    sessions.mkdir(parents=True)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    probe_results = iter([
        None,
        {"host": "127.0.0.1", "port": 4321, "pid": 7, "started_at": "now"},
    ])
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: next(probe_results))
    captures_at_spawn: list[int] = []

    def recording_popen(*_args: object, **kwargs: object) -> object:
        assert isinstance(kwargs["stderr"], int)
        captures_at_spawn.append(len(list(sessions.glob("daemon-start.*.stderr"))))
        return object()

    monkeypatch.setattr(session_daemon.subprocess, "Popen", recording_popen)

    result = session_daemon.start_session_daemon(str(project))

    assert result["running"] is True
    assert captures_at_spawn == [1]
    assert list(sessions.glob("daemon-start.*.stderr")) == []


def test_failed_start_preserves_daemon_error_when_capture_unlink_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: True)
    monkeypatch.setattr(session_daemon, "_release_daemon_start_lock", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(session_daemon.subprocess, "Popen", lambda *_a, **_k: object())

    def denied_unlink(_path: Path, *, missing_ok: bool = False) -> None:
        raise PermissionError("capture unlink denied")

    monkeypatch.setattr(session_daemon_start_capture.Path, "unlink", denied_unlink)

    with pytest.raises(DaemonStartError, match="daemon startup timed out"):
        session_daemon.start_session_daemon(str(project))


def test_lock_loser_reports_only_its_own_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: False)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(session_daemon, "diagnose_user_secret", lambda: "secret_dir_unavailable")

    with pytest.raises(DaemonStartError) as caught:
        session_daemon.start_session_daemon(str(project))

    assert caught.value.detail == (
        "daemon startup timed out (another tg process held the start lock) [secret_dir_unavailable]"
    )
    assert caught.value.reason_code == "secret_dir_unavailable"


def test_lock_loser_detail_and_message_include_trust_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: None)
    monkeypatch.setattr(session_daemon, "_try_acquire_daemon_start_lock", lambda _root: False)
    monkeypatch.setattr(session_daemon, "_DAEMON_START_TIMEOUT_SECONDS", 0)
    code = "secret_dir_untrusted_owner_or_acl"
    monkeypatch.setattr(session_daemon, "diagnose_user_secret", lambda: code)

    with pytest.raises(DaemonStartError) as caught:
        session_daemon.start_session_daemon(str(project))

    assert f"[{code}]" in caught.value.detail
    assert f"[{code}]" in str(caught.value)


def test_start_json_error_contains_reason_code_and_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failure = DaemonStartError(
        tmp_path,
        "child failed [secret_dir_untrusted_owner_or_acl]",
        "secret_dir_untrusted_owner_or_acl",
    )
    monkeypatch.setattr(
        session_daemon,
        "start_session_daemon",
        lambda _path: (_ for _ in ()).throw(failure),
    )

    result = CliRunner().invoke(app, ["session", "daemon", "start", str(tmp_path), "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error"]["reason_code"] == "secret_dir_untrusted_owner_or_acl"
    assert payload["error"]["detail"] == "child failed [secret_dir_untrusted_owner_or_acl]"


def test_child_secret_refusal_names_diagnostic_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_daemon, "_load_or_create_user_secret", lambda: None)
    monkeypatch.setattr(
        session_daemon, "diagnose_user_secret", lambda: "secret_dir_untrusted_owner_or_acl"
    )

    with pytest.raises(RuntimeError, match="cannot establish per-user daemon secret") as caught:
        session_daemon.run_session_daemon_server(str(tmp_path))

    assert "(secret_dir_untrusted_owner_or_acl)" in str(caught.value)


def test_child_unavailable_secret_reason_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_daemon_start_diagnostics, "diagnose_user_secret", lambda: None)
    captured = (
        b"RuntimeError: cannot establish per-user daemon secret (secret_unavailable); "
        b"refusing to serve\n"
    )

    error = session_daemon_start_diagnostics.daemon_start_failure(Path("root"), captured)

    assert error.reason_code == "secret_unavailable"
    assert "secret_unavailable" in error.detail


def test_spawn_daemon_subprocess_falls_back_when_breakaway_is_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(session_daemon_start_capture, "_is_windows", lambda: True)
    monkeypatch.setattr(session_daemon_start_capture.os, "O_TEMPORARY", 0, raising=False)
    monkeypatch.setattr(
        session_daemon_start_capture.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    monkeypatch.setattr(
        session_daemon_start_capture.subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0x00000200,
        raising=False,
    )
    monkeypatch.setattr(
        session_daemon_start_capture.subprocess,
        "CREATE_BREAKAWAY_FROM_JOB",
        0x01000000,
        raising=False,
    )

    seen_flags: list[int] = []

    def fake_popen(_argv: object, **kwargs: object) -> object:
        flags = int(kwargs["creationflags"])  # type: ignore[arg-type]
        seen_flags.append(flags)
        if flags & 0x01000000:
            err = OSError("Access is denied")
            err.winerror = 5
            raise err
        return SimpleNamespace(pid=12345)

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", fake_popen)

    capture_fd, capture_path = session_daemon_start_capture.spawn_daemon_subprocess(
        project, sessions, lambda _root: None
    )
    try:
        assert seen_flags == [0x08000000 | 0x00000200 | 0x01000000, 0x08000000 | 0x00000200]
        assert capture_path.exists()
    finally:
        session_daemon_start_capture.cleanup_daemon_start_capture(capture_fd, capture_path)
    assert not capture_path.exists()


def test_spawn_daemon_subprocess_fails_closed_when_win_job_no_breakaway_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sessions = tmp_path / "sessions"
    monkeypatch.setenv("TG_WIN_JOB_NO_BREAKAWAY", "1")
    monkeypatch.setattr(session_daemon_start_capture, "_is_windows", lambda: True)
    monkeypatch.setattr(session_daemon_start_capture.os, "O_TEMPORARY", 0, raising=False)
    monkeypatch.setattr(
        session_daemon_start_capture.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False
    )
    monkeypatch.setattr(
        session_daemon_start_capture.subprocess,
        "CREATE_NEW_PROCESS_GROUP",
        0x00000200,
        raising=False,
    )
    monkeypatch.setattr(
        session_daemon_start_capture.subprocess,
        "CREATE_BREAKAWAY_FROM_JOB",
        0x01000000,
        raising=False,
    )

    seen_flags: list[int] = []

    def fake_popen(_argv: object, **kwargs: object) -> object:
        flags = int(kwargs["creationflags"])  # type: ignore[arg-type]
        seen_flags.append(flags)
        err = OSError("Access is denied")
        err.winerror = 5
        raise err

    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", fake_popen)

    with pytest.raises(OSError) as caught:
        session_daemon_start_capture.spawn_daemon_subprocess(project, sessions, lambda _root: None)

    assert getattr(caught.value, "winerror", None) == 5
    assert seen_flags == [0x08000000 | 0x00000200 | 0x01000000]
    assert list(sessions.glob("daemon-start.*.stderr")) == []
