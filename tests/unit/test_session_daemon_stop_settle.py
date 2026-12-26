"""Regression tests for V219-04: handle-pinned OS exit barrier in ``stop_session_daemon``."""

from __future__ import annotations

import errno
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

    def __init__(
        self,
        wait_results: list[bool | BaseException],
        *,
        terminate_ok: bool | BaseException = True,
    ) -> None:
        super().__init__(4321)
        self._wait_results = list(wait_results)
        self._terminate_ok = terminate_ok
        self.events: list[str] = []
        self.wait_timeouts: list[float] = []

    def verify(self, created: float) -> bool:
        self.events.append("verify")
        return True

    def terminate(self) -> bool:
        self.events.append("terminate")
        if isinstance(self._terminate_ok, BaseException):
            raise self._terminate_ok
        return self._terminate_ok

    def wait(self, seconds: float) -> bool:
        self.events.append("wait")
        self.wait_timeouts.append(seconds)
        if self._wait_results:
            nxt = self._wait_results.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt
        return False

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
        stopped = False
        try:
            started = sd.start_session_daemon(str(root))
            result = sd.stop_session_daemon(str(root))
            stopped = bool(result.get("stopped"))
            assert stopped is True
            assert result["running"] is False
            assert result["stop_method"] == "cooperative"
            shutil.rmtree(root)
            assert not root.exists()
        finally:
            if not stopped and started is not None and "pid" in started:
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


def test_a_refusal_left_by_an_earlier_stop_does_not_name_this_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trust, "_last_refusal", "no_bound_process_handle")
    test_wedged_daemon_that_never_exits_fails_closed_and_keeps_metadata(tmp_path, monkeypatch)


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


def test_guard_terminate_esrch_rechecks_wait_zero_and_treats_clean_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "esrch_ok").resolve()
    root.mkdir()
    metadata = _fake_metadata(root)
    sd._write_daemon_metadata(root, metadata)

    guard = _FakeBoundGuard(
        [False, True],
        terminate_ok=OSError(errno.ESRCH, "No such process"),
    )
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
    assert result["stop_method"] == "cooperative"
    assert result["proof"] == "cooperative_refused"
    assert guard.events == ["wait", "terminate", "wait", "close"]
    assert guard.wait_timeouts == [2.0, 0.0]
    assert sd._read_daemon_metadata(root) is None


def test_guard_terminate_esrch_with_false_recheck_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "esrch_false").resolve()
    root.mkdir()
    metadata = _fake_metadata(root)
    sd._write_daemon_metadata(root, metadata)

    guard = _FakeBoundGuard(
        [False, False],
        terminate_ok=OSError(errno.ESRCH, "No such process"),
    )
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
    monkeypatch.setattr(sd, "_daemon_pid_state", lambda _m, _r: "gone")

    result = sd.stop_session_daemon(str(root))

    assert result["stopped"] is False
    assert result["running"] is True
    assert result["stop_method"] == "none"
    assert result["unconfirmed_reason"] == "termination_failed"
    assert guard.events == ["wait", "terminate", "wait", "close"]
    assert guard.wait_timeouts == [2.0, 0.0]
    assert sd._read_daemon_metadata(root) is not None


@pytest.mark.parametrize(
    ("wait_results", "terminate_ok", "expected_events"),
    [
        ([OSError(errno.EIO, "wait failed")], True, ["wait", "close"]),
        (
            [False],
            OSError(errno.EPERM, "permission denied"),
            ["wait", "terminate", "close"],
        ),
    ],
)
def test_guard_non_esrch_oserror_returns_unconfirmed_and_closes_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wait_results: list[bool | BaseException],
    terminate_ok: bool | BaseException,
    expected_events: list[str],
) -> None:
    root = (tmp_path / "guard_oserror").resolve()
    root.mkdir()
    metadata = _fake_metadata(root)
    sd._write_daemon_metadata(root, metadata)

    guard = _FakeBoundGuard(wait_results, terminate_ok=terminate_ok)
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
    monkeypatch.setattr(sd, "_daemon_pid_state", lambda _m, _r: "gone")

    result = sd.stop_session_daemon(str(root))

    assert result["stopped"] is False
    assert result["running"] is True
    assert result["stop_method"] == "none"
    assert result["unconfirmed_reason"] == "termination_failed"
    assert guard.events == expected_events
    assert sd._read_daemon_metadata(root) is not None


def test_guard_acquired_strictly_before_stop_request_and_reused_in_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = (tmp_path / "order_reuse").resolve()
    root.mkdir()
    metadata = _fake_metadata(root)
    sd._write_daemon_metadata(root, metadata)

    guard = _FakeBoundGuard([True], terminate_ok=True)
    call_order: list[str] = []
    probe_calls = {"n": 0}

    def _probe(_root: Path) -> dict[str, Any] | None:
        probe_calls["n"] += 1
        return metadata if probe_calls["n"] == 1 else None

    def _open_guard(_m: Any, _r: Any) -> _FakeBoundGuard:
        call_order.append("open_guard")
        return guard

    def _request(_host: str, _port: int, req: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        call_order.append(f"request:{req.get('command')}")
        return {"version": 1, "ok": False}

    def _forbid_reopen(*_a: Any, **_kw: Any) -> bool:
        raise AssertionError("_terminate_daemon_by_pid should not run when exit_guard is bound")

    monkeypatch.setattr(sd, "_probe_daemon", _probe)
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", _open_guard)
    monkeypatch.setattr(sd, "_daemon_request", _request)
    monkeypatch.setattr(sd, "_terminate_daemon_by_pid", _forbid_reopen)
    monkeypatch.setattr(sd, "_await_endpoint_refused", lambda *_a, **_kw: True)

    result = sd.stop_session_daemon(str(root))

    assert call_order == ["open_guard", "request:stop"]
    assert guard.events == ["terminate", "wait", "close"]
    assert result["stopped"] is True
    assert result["stop_method"] == "pid"
    assert result["pid_reuse_guard"] == "stub"


def test_unbound_live_daemon_polls_pid_state_until_gone_and_fails_closed_when_still_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Transitions from "ours" -> "ours" -> "gone": succeeds.
    root_ok = (tmp_path / "unbound_ok").resolve()
    root_ok.mkdir()
    metadata_ok = _fake_metadata(root_ok)
    sd._write_daemon_metadata(root_ok, metadata_ok)

    probe_ok = {"n": 0}
    states_ok = ["ours", "ours", "gone"]

    monkeypatch.setattr(
        sd,
        "_probe_daemon",
        lambda _r: (
            metadata_ok
            if (probe_ok.__setitem__("n", probe_ok["n"] + 1) or probe_ok["n"] == 1)
            else None
        ),
    )
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", lambda _m, _r: None)
    monkeypatch.setattr(
        sd, "_daemon_pid_state", lambda _m, _r: states_ok.pop(0) if states_ok else "gone"
    )
    monkeypatch.setattr(
        sd,
        "_daemon_request",
        lambda *_a, **_kw: {"version": 1, "ok": True, "stopping": True},
    )
    monkeypatch.setattr(sd, "_await_endpoint_refused", lambda *_a, **_kw: True)

    res_ok = sd.stop_session_daemon(str(root_ok))
    assert res_ok["stopped"] is True
    assert res_ok["running"] is False
    assert res_ok["stop_method"] == "cooperative"
    assert states_ok == []
    assert sd._read_daemon_metadata(root_ok) is None

    # 2. Remains "ours" past settle budget: fails closed and keeps daemon.json.
    root_fail = (tmp_path / "unbound_fail").resolve()
    root_fail.mkdir()
    metadata_fail = _fake_metadata(root_fail)
    sd._write_daemon_metadata(root_fail, metadata_fail)

    probe_fail = {"n": 0}
    monkeypatch.setattr(sd, "_DAEMON_EXIT_SETTLE_SECONDS", 0.05)
    monkeypatch.setattr(
        sd,
        "_probe_daemon",
        lambda _r: (
            metadata_fail
            if (probe_fail.__setitem__("n", probe_fail["n"] + 1) or probe_fail["n"] == 1)
            else None
        ),
    )
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", lambda _m, _r: None)
    monkeypatch.setattr(sd, "_daemon_pid_state", lambda _m, _r: "ours")
    monkeypatch.setattr(
        sd,
        "_daemon_request",
        lambda *_a, **_kw: {"version": 1, "ok": True, "stopping": True},
    )
    monkeypatch.setattr(sd, "_await_endpoint_refused", lambda *_a, **_kw: True)

    res_fail = sd.stop_session_daemon(str(root_fail))
    assert res_fail["stopped"] is False
    assert res_fail["running"] is True
    assert res_fail["stop_method"] == "none"
    assert res_fail["unconfirmed_reason"] == "termination_failed"
    assert sd._read_daemon_metadata(root_fail) is not None


def test_version_skew_stop_waits_on_verified_exit_guard_and_escalates_if_stuck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import socketserver
    import threading

    from tensor_grep.cli import session_daemon_stop as stop_mod

    secret = trust._load_or_create_user_secret()
    assert secret is not None

    def _make_skew_server(root: Path, pid_value: int) -> tuple[Any, int, list[str]]:
        commands: list[str] = []

        class _Handler(socketserver.StreamRequestHandler):
            def handle(self_inner) -> None:
                req = json.loads(self_inner.rfile.readline())
                cmd = str(req.get("command"))
                commands.append(cmd)
                port = int(server.server_address[1])
                if cmd == "ping":
                    nonce = str(req["nonce"])
                    reply = {
                        "version": 1,
                        "ok": True,
                        "pid": pid_value,
                        "root": str(root),
                        "port": port,
                        "proof": trust._daemon_ping_proof(
                            secret, nonce, pid_value, str(root), port
                        ),
                        "package_version": "0.0.0-skewed",
                        "version_proof": trust._daemon_version_proof(
                            secret, nonce, pid_value, str(root), port, "0.0.0-skewed"
                        ),
                    }
                else:
                    reply = {"version": 1, "ok": True, "stopping": True}
                self_inner.wfile.write((json.dumps(reply) + "\n").encode("utf-8"))

        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, int(server.server_address[1]), commands

    # 1. Cooperative version-skew stop waits on exit_guard after endpoint refusal and closes it.
    root_ok = (tmp_path / "skew_ok").resolve()
    root_ok.mkdir()
    server_ok, port_ok, _ = _make_skew_server(root_ok, 4321)
    sd._write_daemon_metadata(
        root_ok,
        {**_fake_metadata(root_ok, pid=4321, port=port_ok), "package_version": "0.0.0-skewed"},
    )
    guard_ok = _FakeBoundGuard([True])
    order_ok: list[str] = []
    real_request = sd._daemon_request

    def _open_ok(_m: Any, _r: Any) -> _FakeBoundGuard:
        order_ok.append("open_guard")
        return guard_ok

    def _req_ok(host: str, port: int, req: dict[str, Any], **kw: Any) -> dict[str, Any]:
        order_ok.append(f"request:{req.get('command')}")
        return real_request(host, port, req, **kw)

    monkeypatch.setattr(sd, "_probe_daemon", lambda _r: None)
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", _open_ok)
    monkeypatch.setattr(sd, "_daemon_request", _req_ok)
    monkeypatch.setattr(stop_mod, "_await_endpoint_refused", lambda *_a, **_kw: True)
    try:
        res_ok = sd.stop_session_daemon(str(root_ok))
    finally:
        server_ok.shutdown()
        server_ok.server_close()
    assert res_ok["stopped"] is True
    assert res_ok["stop_method"] == "cooperative"
    assert order_ok == ["request:ping", "open_guard", "request:stop"]
    assert guard_ok.events == ["wait", "close"]
    assert guard_ok.wait_timeouts == [2.0]
    assert sd._read_daemon_metadata(root_ok) is None

    # 2. Endpoint refuses, exit_guard.wait times out, terminate+wait fails -> fails closed, keeps file.
    root_fail = (tmp_path / "skew_fail").resolve()
    root_fail.mkdir()
    server_fail, port_fail, _ = _make_skew_server(root_fail, 4321)
    sd._write_daemon_metadata(
        root_fail,
        {**_fake_metadata(root_fail, pid=4321, port=port_fail), "package_version": "0.0.0-skewed"},
    )
    guard_fail = _FakeBoundGuard([False, False], terminate_ok=True)
    monkeypatch.setattr(sd, "_open_verified_daemon_guard", lambda _m, _r: guard_fail)
    monkeypatch.setattr(sd, "_daemon_request", real_request)
    monkeypatch.setattr(stop_mod, "_daemon_pid_state", lambda _m, _r: "ours")
    try:
        res_fail = sd.stop_session_daemon(str(root_fail))
    finally:
        server_fail.shutdown()
        server_fail.server_close()
    assert res_fail["stopped"] is False
    assert res_fail["running"] is True
    assert res_fail["stop_method"] == "none"
    assert res_fail["unconfirmed_reason"] == "termination_failed"
    assert guard_fail.events == ["wait", "terminate", "wait", "close"]
    assert sd._read_daemon_metadata(root_fail) is not None
