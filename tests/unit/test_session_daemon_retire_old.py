"""After an update, old session daemons go away without a per-project `session daemon stop`."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tensor_grep.cli import (
    managed_runtime_activation,
    managed_runtime_reader,
    runtime_paths,
    session_daemon,
    session_daemon_start_capture,
    session_daemon_trust,
    version_info,
)


@contextmanager
def _monitored_daemon(root: Path) -> Iterator[tuple[Any, threading.Thread]]:
    server = session_daemon._ThreadedSessionDaemon(root, ("127.0.0.1", 0), token="tok")
    serving = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    stop_event = threading.Event()
    monitor = threading.Thread(
        target=session_daemon._run_daemon_lifecycle_monitor,
        args=(server, stop_event),
        daemon=True,
    )
    serving.start()
    monitor.start()
    try:
        yield server, serving
    finally:
        stop_event.set()
        monitor.join(5)
        server.shutdown()
        serving.join(5)
        server.server_close()


@pytest.fixture
def fast_monitor(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(session_daemon, "_DAEMON_LIFECYCLE_POLL_SECONDS", 0.01)
    # Both limits disabled: retirement on update must not depend on them.
    monkeypatch.setenv(session_daemon._DAEMON_IDLE_SHUTDOWN_SECONDS_ENV, "0")
    monkeypatch.setenv(session_daemon._DAEMON_MAX_UPTIME_SECONDS_ENV, "0")
    runtime_paths._expected_tg_version.cache_clear()
    yield
    runtime_paths._expected_tg_version.cache_clear()


def _dist_info(site: Path, version: str) -> Path:
    path = site / f"tensor_grep-{version}.dist-info"
    path.mkdir()
    (path / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: tensor-grep\nVersion: {version}\n", encoding="utf-8"
    )
    return path


@pytest.fixture
def installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_monitor: None
) -> tuple[Path, Path]:
    """A throwaway installed package (real importlib.metadata reads), not a source checkout."""
    site = tmp_path / "site"
    site.mkdir()
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(version_info, "read_project_version", lambda: None)
    return site, _dist_info(site, "1.0.0")


def _upgrade_in_place(site: Path, old: Path) -> None:
    (old / "METADATA").unlink()
    old.rmdir()
    _dist_info(site, "2.0.0")


def test_in_place_upgrade_ends_the_daemon(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving):
        serving.join(0.5)
        assert serving.is_alive(), "ended although nothing changed"
        _upgrade_in_place(*installed)
        serving.join(30)
        assert not serving.is_alive(), "still serving after another version was installed"


def test_unreadable_installed_version_keeps_serving(
    tmp_path: Path, installed: tuple[Path, Path]
) -> None:
    _site, old = installed
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving):
        time.sleep(0.2)
        # Half-written install. (Removing the whole dist-info would expose the dev venv's own.)
        (old / "METADATA").unlink()
        serving.join(0.5)
        assert serving.is_alive()


def test_retirement_waits_for_requests_in_flight(
    tmp_path: Path, installed: tuple[Path, Path]
) -> None:
    with _monitored_daemon(tmp_path.resolve()) as (server, serving):
        time.sleep(0.2)
        with server._request_lock:
            server.inflight_requests = 1
        _upgrade_in_place(*installed)
        serving.join(0.6)
        assert serving.is_alive(), "ended mid-request"
        with server._request_lock:
            server.inflight_requests = 0
        serving.join(30)
        assert not serving.is_alive()


@pytest.fixture
def selector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fast_monitor: None
) -> dict[str, str | None]:
    """A managed runtime whose selected version is ``state['version']`` (None: unreadable).

    The trust-checking reader has its own tests; only its answer is faked here."""
    state: dict[str, str | None] = {"version": runtime_paths._expected_tg_version()}

    def read(*, trusted_root: Path) -> Any:
        if state["version"] is None:
            raise OSError("managed runtime selection could not be trusted")
        return SimpleNamespace(selection=SimpleNamespace(version=state["version"]))

    monkeypatch.setattr(
        managed_runtime_activation, "managed_windows_install_root", lambda _exe: tmp_path
    )
    monkeypatch.setattr(managed_runtime_reader, "read_managed_runtime", read)
    return state


@pytest.mark.parametrize(
    ("at_start", "later", "ends"),
    [
        ("own", "99.0.0", True),
        ("own", None, False),  # unreadable selector is not a change
        ("own", "own", False),
        ("98.0.0", "98.0.0", False),  # an old client's daemon, started after the switch
    ],
)
def test_managed_runtime_selection(
    tmp_path: Path,
    selector: dict[str, str | None],
    at_start: str,
    later: str | None,
    ends: bool,
) -> None:
    own = selector["version"]
    selector["version"] = own if at_start == "own" else at_start
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving):
        time.sleep(0.2)
        selector["version"] = own if later == "own" else later
        serving.join(30 if ends else 0.6)
        assert serving.is_alive() is not ends


@pytest.mark.parametrize(("recorded", "kept"), [("0.0.0-old", True), ("current", False)])
def test_spawn_leaves_another_versions_record_for_the_new_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: str, kept: bool
) -> None:
    root = tmp_path.resolve()
    version = session_daemon._expected_tg_version() if recorded == "current" else recorded
    session_daemon._write_daemon_metadata(root, {"package_version": version, "pid": 0})
    monkeypatch.setattr(session_daemon_start_capture.subprocess, "Popen", lambda *a, **k: None)
    capture_fd, capture_path = session_daemon._spawn_daemon_subprocess(root)
    session_daemon.cleanup_daemon_start_capture(capture_fd, capture_path)
    assert (session_daemon._read_daemon_metadata(root) is not None) is kept


def test_a_new_daemon_stops_the_old_one_for_its_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real new-daemon server, run in a thread; the old one signs another version."""
    monkeypatch.setattr(session_daemon_trust, "_daemon_running_version", lambda: "0.0.0-old")
    # The product's 0.5 s ping budget is easy to miss on a loaded runner.
    monkeypatch.setattr(session_daemon, "_DAEMON_CONNECT_TIMEOUT_SECONDS", 30.0)
    root = (tmp_path / "root").resolve()
    root.mkdir()
    old = session_daemon._ThreadedSessionDaemon(root, ("127.0.0.1", 0), token="tok")

    def serve() -> None:
        try:
            old.serve_forever(poll_interval=0.02)
        finally:
            old.server_close()

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    old_port = old.server_address[1]
    session_daemon._write_daemon_metadata(
        root,
        {
            "version": 1,
            "root": str(root),
            "host": "127.0.0.1",
            "port": old_port,
            "pid": 0,  # never signalled
            "started_at": "test",
            "token": "tok",
            "package_version": "0.0.0-old",
        },
    )
    new = threading.Thread(
        target=session_daemon.run_session_daemon_server, args=(str(root),), daemon=True
    )
    new.start()
    try:
        serving.join(90)
        assert not serving.is_alive(), "the old daemon is still serving"
        metadata = session_daemon._read_daemon_metadata(root)
        assert metadata is not None and metadata["port"] != old_port
    finally:
        if serving.is_alive():
            old.shutdown()
        metadata = session_daemon._read_daemon_metadata(root)
        if metadata is not None and metadata["port"] != old_port:
            # Not stop_session_daemon: the recorded pid is this test process.
            session_daemon._daemon_request(
                "127.0.0.1", metadata["port"], {"command": "stop"}, token=metadata["token"]
            )
        new.join(30)
        assert not new.is_alive()
