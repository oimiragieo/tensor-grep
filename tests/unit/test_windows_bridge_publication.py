import sys
from pathlib import Path

import pytest

from tensor_grep.cli import main as cli_main


def _symlink_or_skip(link_path: Path, target: Path) -> None:
    try:
        link_path.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create a symlink on this host: {exc}")


def test_windows_bridge_refresh_refuses_symlink_leaf(monkeypatch, tmp_path: Path) -> None:
    native_binary = tmp_path / "native.exe"
    victim = tmp_path / "victim.exe"
    bridge = tmp_path / "tg.com"
    native_binary.write_bytes(b"trusted native")
    victim.write_bytes(b"outside victim")
    _symlink_or_skip(bridge, victim)
    monkeypatch.setattr(sys, "platform", "win32")

    with pytest.raises(OSError, match="linked target"):
        cli_main._refresh_windows_tensor_grep_com_bridges("0.33.0", native_binary, [bridge])

    assert victim.read_bytes() == b"outside victim"


def test_windows_bridge_marker_refuses_symlink_leaf(tmp_path: Path) -> None:
    native_binary = tmp_path / "tg.exe"
    native_binary.write_bytes(b"trusted native")
    marker = cli_main._windows_exe_bridge_marker_path(native_binary)
    victim = tmp_path / "victim.txt"
    victim.write_text("outside victim", encoding="utf-8")
    _symlink_or_skip(marker, victim)

    with pytest.raises(OSError, match="linked target"):
        cli_main._write_windows_exe_bridge_marker(native_binary)

    assert victim.read_text(encoding="utf-8") == "outside victim"
