"""After an update, old session daemons go away without a per-project `session daemon stop`."""

from __future__ import annotations

import threading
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
    version_info,
)


class _Ticks(threading.Event):
    """The monitor's stop event. It calls ``wait`` once per loop pass, so each call proves that
    the start-of-day read, or the previous pass, is complete."""

    def __init__(self) -> None:
        super().__init__()
        self._count = 0
        self._changed = threading.Condition()

    def wait(self, timeout: float | None = None) -> bool:
        with self._changed:
            self._count += 1
            self._changed.notify_all()
        return super().wait(timeout)

    def passes(self, n: int) -> bool:
        """True once ``n`` whole passes ran after this call; False if the monitor gave up."""
        with self._changed:
            # 60 s: the first pass imports modules, slow on a loaded box.
            target = self._count + n + 1
            return self._changed.wait_for(lambda: self._count >= target, timeout=60)


@contextmanager
def _monitored_daemon(root: Path) -> Iterator[tuple[Any, threading.Thread, _Ticks]]:
    server = session_daemon._ThreadedSessionDaemon(root, ("127.0.0.1", 0), token="tok")
    serving = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    stop_event = _Ticks()
    monitor = threading.Thread(
        target=session_daemon._run_daemon_lifecycle_monitor,
        args=(server, stop_event),
        daemon=True,
    )
    serving.start()
    monitor.start()
    try:
        assert stop_event.passes(0), "the monitor never reached its loop"
        yield server, serving, stop_event
    finally:
        stop_event.set()
        monitor.join(5)
        server.shutdown()
        serving.join(5)
        server.server_close()


@pytest.fixture
def fast_monitor(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(session_daemon, "_DAEMON_LIFECYCLE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(session_daemon, "_DAEMON_VERSION_CHECK_POLL_INTERVALS", 1)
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
    old = _dist_info(site, "1.0.0")
    # The daemon's own version, fixed before its monitor thread exists.
    assert runtime_paths._expected_tg_version() == "1.0.0"
    return site, old


def _upgrade_in_place(site: Path, old: Path) -> None:
    (old / "METADATA").unlink()
    old.rmdir()
    _dist_info(site, "2.0.0")


def test_in_place_upgrade_ends_the_daemon(tmp_path: Path, installed: tuple[Path, Path]) -> None:
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving, ticks):
        assert ticks.passes(3) and serving.is_alive(), "ended although nothing changed"
        _upgrade_in_place(*installed)
        serving.join(30)
        assert not serving.is_alive(), "still serving after another version was installed"


def test_unreadable_installed_version_keeps_serving(
    tmp_path: Path, installed: tuple[Path, Path]
) -> None:
    _site, old = installed
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving, ticks):
        # Half-written install. (Removing the whole dist-info would expose the dev venv's own.)
        (old / "METADATA").unlink()
        assert ticks.passes(3) and serving.is_alive()


def test_retirement_waits_for_requests_in_flight(
    tmp_path: Path, installed: tuple[Path, Path]
) -> None:
    with _monitored_daemon(tmp_path.resolve()) as (server, serving, ticks):
        with server._request_lock:
            server.inflight_requests = 1
        _upgrade_in_place(*installed)
        assert ticks.passes(5) and serving.is_alive(), "ended mid-request"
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
    # ``state['once']``, when set, answers the next read only.

    def read(*, trusted_root: Path) -> Any:
        version = state.pop("once", None) or state["version"]
        if version is None:
            raise OSError("managed runtime selection could not be trusted")
        return SimpleNamespace(selection=SimpleNamespace(version=version))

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
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving, ticks):
        selector["version"] = own if later == "own" else later
        if ends:
            serving.join(30)
            assert not serving.is_alive()
        else:
            assert ticks.passes(3) and serving.is_alive()


def test_one_odd_read_does_not_retire(tmp_path: Path, selector: dict[str, str | None]) -> None:
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving, ticks):
        selector["once"] = "99.0.0"
        assert ticks.passes(4), "retired on a single differing read"
        assert "once" not in selector and serving.is_alive()


@pytest.mark.parametrize(
    ("direct", "ends"),
    [
        (["99.0.0"], True),  # reinstalled with another version
        (["own"], False),  # the same version reinstalled
        ([], False),  # .venv not there yet
        ([None], False),  # half written: no METADATA
        (["own", "99.0.0"], False),  # half replaced: two versions
    ],
)
def test_reinstall_removes_the_selection(
    tmp_path: Path,
    selector: dict[str, str | None],
    monkeypatch: pytest.MonkeyPatch,
    direct: list[str | None],
    ends: bool,
) -> None:
    # A daemon from an updated generation: its own environment is not <root>/.venv.
    own = selector["version"]
    with _monitored_daemon(tmp_path.resolve()) as (_server, serving, ticks):
        site = tmp_path / ".venv" / "Lib" / "site-packages"
        site.mkdir(parents=True)
        for version in direct:
            if version is None:
                (site / "tensor_grep-99.0.0.dist-info").mkdir()
            else:
                _dist_info(site, str(own) if version == "own" else version)
        monkeypatch.setattr(managed_runtime_reader, "read_managed_runtime", lambda **_: None)
        if ends:
            serving.join(30)
            assert not serving.is_alive(), "still serving after the reinstall"
        else:
            assert ticks.passes(4) and serving.is_alive()
