"""The signing key's folder belongs to the OS account, so no environment setting may move it."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tensor_grep.cli import session_store, symbols_cache_auth
from tensor_grep.cli.symbols_cache_auth import _os_account_state_root, load_machine_key


@pytest.mark.skipif(sys.platform != "win32", reason="Windows account folder lookup")
def test_a_changed_userprofile_does_not_move_the_key_folder(tmp_path: Path) -> None:
    (tmp_path / "AppData" / "Local").mkdir(parents=True)
    code = (
        "from tensor_grep.cli.symbols_cache_auth import _os_account_state_root as root\n"
        "print(ascii(str(root())))"
    )
    # A fresh process: Windows remembers the first answer for the life of a process.
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "USERPROFILE": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=True,
    )
    assert result.stdout.strip() == ascii(str(_os_account_state_root()))


@pytest.fixture
def shared_umask() -> Iterator[None]:
    before = os.umask(0o002)  # the default of an Ubuntu login
    yield
    os.umask(before)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_a_new_account_gets_a_usable_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_umask: None
) -> None:
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    state = home / ".local" / "state"
    monkeypatch.setattr(symbols_cache_auth, "_os_account_state_root", lambda: state)

    key = load_machine_key(checkout)

    assert key is not None
    assert load_machine_key(checkout) == key
    assert [oct(p.stat().st_mode & 0o777) for p in (state.parent, state)] == ["0o700", "0o700"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_a_refused_key_folder_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared_umask: None
) -> None:
    local = tmp_path / "home" / ".local"
    (local / "state").mkdir(parents=True)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "a.py").write_text("def a(): pass\n", encoding="utf-8")
    monkeypatch.setattr(symbols_cache_auth, "_os_account_state_root", lambda: local / "state")
    session = session_store.open_session(str(checkout))

    with pytest.raises(session_store.SessionStaleError, match="chmod go-w") as refused:
        session_store.get_session(session.session_id, str(checkout))

    assert str(tmp_path / "home") in str(refused.value)
