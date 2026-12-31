"""The signing key's folder belongs to the OS account, so no environment setting may move it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli.symbols_cache_auth import _os_account_state_root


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
