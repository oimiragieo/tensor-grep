"""Regression tests for V219-04: handle-pinned OS exit barrier in ``stop_session_daemon``."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import session_daemon as sd
from tensor_grep.cli import session_daemon_trust as trust
from tensor_grep.cli.runtime_paths import _expected_tg_version


@pytest.fixture(autouse=True)
def _env(trusted_daemon_secret_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TG_DAEMON_SECRET_DIR", str(trusted_daemon_secret_dir))
    monkeypatch.setattr(sd, "_DAEMON_START_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(sd, "_DAEMON_EXIT_SETTLE_SECONDS", 2.0)


class _FakeBoundGuard(trust._PidGuard):
    level = "stub"
    bound = True

    def __init__(self, wait_results: list[bool], *, terminate_ok: bool = True) -> None:
        super().__init__(4321)
        self._wait_results = list(wait_results)
        self._terminate_ok = terminate_ok
        self.events: list[str] = []

    def verify(self, created: float) -> bool:
        self.events.append("verify")
        return True

    def terminate(self) -> bool:
        self.events.append("terminate")
        return self._terminate_ok

    def wait(self, seconds: float) -> bool:
        self.events.append("wait")
        return self._wait_results.pop(0) if self._wait_results else False

    def close(self) -> None:
        self.events.append("close")


def _fake_metadata(root: Path, *, pid: int = 4321, port: int = 2222) -> dict[str, Any]:
    return {
        "version": 1,
        "package_version": _expected_tg_version(),
        "root": str(root),
        "host": "127.0.0.1",
        "port": port,
        "pid": pid,
        "started_at": "test",
        "token": "tok",
    }


def test_real_daemon_stop_releases_directory_for_immediate_rmtree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5 iterations of real daemon start -> stop -> immediate shutil.rmtree with 0 sleep/retries."""
    monkeypatch.setattr(sd, "_DAEMON_START_TIMEOUT_SECONDS", 20.0)
    for i in range(5):
        root = (tmp_path / f"real_daemon_{i}").resolve()
        root.mkdir()
        started: dict[str, Any] | None = None
        try:
            started = sd.start_session_daemon(str(root))
            result = sd.stop_session_daemon(str(root))
            assert result["stopped"] is True
            assert result["running"] is False
            assert result["stop_method"] == "cooperative"
            shutil.rmtree(root)
            assert not root.exists()
        finally:
            if started is not None and "pid" in started:
                try:
                    import psutil

                    psutil.Process(int(started["pid"])).kill()
                except Exception:
                    pass


def test_wedged_after_socket_close_escalates_through_same_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "wedged_ok").resolve()
    root.mkdir()
    metadata = _fake_metadata(root)
    sd._write_daemon_metadata(root, metadata)

    guard = _FakeBoundGuard([False, True], terminate_ok=True)
    probe_calls = {"n": 0}

    def _probe(_root: Path) -> dict[str, Any] | None:
        probe_calls["n"] += 1
        return metadata if probe_calls["n"] == 1 else None

    monkeypatch.setattr(sd, "_probe_daemon", _probe)
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", lambda _m, _r: guard)
    monkeypatch.setattr(
        sd,
        "_daemon_request",
        lambda *_a, **_kw: {"version": 1, "ok": True, "stopping": True},
    )
    monkeypatch.setattr(sd, "_await_endpoint_refused", lambda *_a, **_kw: True)

    result = sd.stop_session_daemon(str(root))

    assert result["stopped"] is True
    assert result["running"] is False
    assert result["stop_method"] == "pid"
    assert result["proof"] == "pid_refused"
    assert result["pid_reuse_guard"] == "stub"
    assert guard.events == ["wait", "terminate", "wait", "close"]
    assert sd._read_daemon_metadata(root) is None


def test_wedged_daemon_that_never_exits_fails_closed_and_keeps_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "wedged_fail").resolve()
    root.mkdir()
    metadata = _fake_metadata(root)
    sd._write_daemon_metadata(root, metadata)

    guard = _FakeBoundGuard([False, False], terminate_ok=True)
    probe_calls = {"n": 0}

    def _probe(_root: Path) -> dict[str, Any] | None:
        probe_calls["n"] += 1
        return metadata if probe_calls["n"] == 1 else None

    monkeypatch.setattr(sd, "_probe_daemon", _probe)
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", lambda _m, _r: guard)
    monkeypatch.setattr(
        sd,
        "_daemon_request",
        lambda *_a, **_kw: {"version": 1, "ok": True, "stopping": True},
    )
    monkeypatch.setattr(sd, "_await_endpoint_refused", lambda *_a, **_kw: True)
    monkeypatch.setattr(sd, "_daemon_pid_state", lambda _m, _r: "ours")

    result = sd.stop_session_daemon(str(root))

    assert result["stopped"] is False
    assert result["running"] is True
    assert result["stop_method"] == "none"
    assert result["unconfirmed_reason"] == "termination_failed"
    assert guard.events == ["wait", "terminate", "wait", "close"]
    assert sd._read_daemon_metadata(root) is not None


def test_open_verified_daemon_guard_rejects_mismatched_create_time_and_closes_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    psutil = pytest.importorskip("psutil")
    root = (tmp_path / "reuse").resolve()
    root.mkdir()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = float(psutil.Process(proc.pid).create_time())
        argv = ["python", "-m", "tensor_grep.cli.session_daemon", "--root", str(root)]
        secret = trust._load_or_create_user_secret()
        assert secret is not None
        port = 41234
        version = _expected_tg_version()
        meta: dict[str, Any] = {
            "version": 1,
            "package_version": version,
            "root": str(root),
            "host": "127.0.0.1",
            "port": port,
            "pid": proc.pid,
            "started_at": "x",
            "token": "tok",
            "create_time": created,
            "attestation": trust._attestation_hmac(
                secret, proc.pid, created, port, str(root), version
            ),
        }
        monkeypatch.setattr(trust, "_process_info", lambda pid: (list(argv), created))

        # 1. Tampered create_time in metadata is rejected before opening any guard.
        tampered = {**meta, "create_time": created + 10.0}
        assert trust._open_verified_daemon_guard(tampered, root) is None

        # 2. Mismatched handle create_time after open closes the handle and returns None.
        events: list[str] = []

        class _MismatchGuard(trust._PidGuard):
            level = "stub"
            bound = True

            def verify(self, expected_created: float) -> bool:
                events.append("verify")
                return False

            def terminate(self) -> bool:
                events.append("terminate")
                return True

            def close(self) -> None:
                events.append("close")

        monkeypatch.setattr(trust, "_open_pid_guard", lambda pid: _MismatchGuard(pid))
        assert trust._open_verified_daemon_guard(meta, root) is None
        assert events == ["verify", "close"]
        assert proc.poll() is None
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
