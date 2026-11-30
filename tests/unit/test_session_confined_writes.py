from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tensor_grep.cli import _index_lock, session_store
from tensor_grep.io import confined


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0'\n")
    (root / "app.py").write_text("value = 1\n")
    return root


def test_open_session_refuses_linked_storage_parent(tmp_path: Path) -> None:
    root = _project(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    state = root / ".tensor-grep"
    try:
        state.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlink creation unavailable")

    with pytest.raises(OSError):
        session_store.open_session(str(root))

    assert not list(outside.iterdir())


def test_open_session_parent_swap_after_pin_never_writes_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    sessions = session_store._sessions_dir(root)
    sessions.mkdir(parents=True)
    parked = sessions.with_name("sessions-parked")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("outside")
    real_pin = confined.pin_confined_directory
    attempted = False
    swapped = False
    blocked: OSError | None = None

    @contextmanager
    def swap_after_pin(pin_root: Path, directory: Path) -> Iterator[int | None]:
        nonlocal attempted, swapped, blocked
        with real_pin(pin_root, directory) as parent_fd:
            if Path(os.path.abspath(directory)) == sessions and not attempted:
                attempted = True
                try:
                    sessions.rename(parked)
                except OSError as exc:
                    blocked = exc
                else:
                    sessions.symlink_to(outside, target_is_directory=True)
                    swapped = True
            yield parent_fd

    monkeypatch.setattr(confined, "pin_confined_directory", swap_after_pin)
    if os.name == "nt":
        opened = session_store.open_session(str(root))
        assert session_store._session_payload_path(root, opened.session_id).is_file()
    else:
        with pytest.raises(OSError):
            session_store.open_session(str(root))

    assert attempted
    assert sentinel.read_text() == "outside"
    assert list(outside.iterdir()) == [sentinel]
    if os.name == "nt":
        assert not swapped
        assert blocked is not None
        assert getattr(blocked, "winerror", None) in {5, 32}
        sessions.rename(parked)
        parked.rename(sessions)
    else:
        assert swapped
        sessions.unlink()
        parked.rename(sessions)


def test_open_session_confined_storage_positive_control(tmp_path: Path) -> None:
    root = _project(tmp_path)

    opened = session_store.open_session(str(root))

    assert session_store._session_payload_path(root, opened.session_id).is_file()
    assert session_store._index_path(root).is_file()


def test_open_session_refuses_hardlinked_sidecar_without_touching_outside(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path)
    sessions = session_store._sessions_dir(root)
    sessions.mkdir(parents=True)
    outside = tmp_path / "outside-lock"
    outside.write_bytes(b"outside sentinel")
    before = outside.stat()
    sidecar = _index_lock._os_lock_path_for(session_store._index_path(root))
    try:
        os.link(outside, sidecar)
    except OSError as exc:
        pytest.skip(f"hard-link creation unavailable: {exc}")

    with pytest.raises(OSError, match="linked or non-regular sidecar"):
        session_store.open_session(str(root))

    after = outside.stat()
    assert outside.read_bytes() == b"outside sentinel"
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_open_session_refuses_dangling_sidecar_without_creating_outside(tmp_path: Path) -> None:
    root = _project(tmp_path)
    sessions = session_store._sessions_dir(root)
    sessions.mkdir(parents=True)
    outside = tmp_path / "outside-lock"
    sidecar = _index_lock._os_lock_path_for(session_store._index_path(root))
    try:
        sidecar.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlink creation unavailable: {exc}")

    with pytest.raises(OSError):
        session_store.open_session(str(root))

    assert not outside.exists()
