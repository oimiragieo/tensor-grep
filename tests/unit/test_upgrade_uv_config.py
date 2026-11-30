from __future__ import annotations

import sys

from tensor_grep.cli.pip_isolation import is_config_blind_pip_command


def test_upgrade_ignores_path_uv_and_uses_isolated_target_python(tmp_path, monkeypatch):
    from tensor_grep.cli import main

    planted_uv = tmp_path / "uv.exe"
    marker = tmp_path / "planted-uv-ran"
    planted_uv.write_text(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    target_python = str(tmp_path / "managed" / "python.exe")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "executable", target_python)

    attempts = main._upgrade_attempts("tensor-grep==1.2.3")
    assert len(attempts) == 1 and attempts[0][0] == "pip"
    command = attempts[0][1]
    assert command[0] == target_python
    assert is_config_blind_pip_command(command)
    assert command[6:] == [
        "install",
        "--upgrade",
        "--no-cache-dir",
        "--index-url",
        "https://pypi.org/simple",
        "tensor-grep==1.2.3",
    ]
    assert not marker.exists()
