"""Behaviour tests for the Cycle 20 slice E installer findings.

Neither installer is ever run. Each test extracts one block of the script and runs it in a child
shell whose home directory is inside ``tmp_path``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHELLS = ("pwsh", "powershell")


def _script(name: str) -> str:
    return (ROOT / "scripts" / name).read_text(encoding="utf-8")


def _ps_function(name: str) -> str:
    match = re.search(rf"^function {name} \{{.*?^\}}$", _script("install.ps1"), re.M | re.S)
    return match.group(0) if match else ""


def _block(script: str, start_marker: str, end_marker: str) -> str:
    content = _script(script)
    start = content.index(start_marker)
    return content[start : content.index(end_marker, start)]


def _env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("USERPROFILE", "HOME", "TEMP", "TMP"):
        env[key] = str(tmp_path)
    return env


def _run_ps(shell_name: str, script_text: str, tmp_path: Path) -> str:
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} not installed")
    env = _env(tmp_path)
    if shell_name == "powershell":
        env.pop("PSModulePath", None)  # a pwsh parent's module path breaks Windows PowerShell
    harness = tmp_path / "harness.ps1"
    # Pin the home directory inside the harness: the block under test deletes files below it.
    harness.write_text(f"$env:USERPROFILE = '{tmp_path}'\n{script_text}", encoding="utf-8-sig")
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", harness],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    return proc.stdout + proc.stderr


def _find_bash() -> str:
    candidates = []
    if sys.platform == "win32":
        candidates = [
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
        ]
    candidates.append(shutil.which("bash") or "")
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    pytest.skip("working bash not available")


def _run_bash(script_text: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    harness = tmp_path / "harness.sh"
    # Pin HOME inside the harness: the block under test writes below it.
    harness.write_text(
        f"set -e\nexport HOME='{tmp_path.as_posix()}'\n{script_text}",
        encoding="utf-8",
        newline="\n",
    )
    return subprocess.run(
        [_find_bash(), harness.as_posix()],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        env=_env(tmp_path),
    )


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def _run_ps_shim_loop(shell_name: str, tmp_path: Path) -> str:
    functions = "\n".join(
        _ps_function(name)
        for name in (
            "Write-AsciiFile",
            "Write-Utf8NoBomFile",
            "Write-BashFile",
            "Invoke-BridgeVersionProbe",
            "Test-TensorGrepLauncher",
            "Test-ManagedTextShim",
            "Remove-StaleShimLauncherWithRetry",
        )
    )
    stubs = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$frontdoorDir = '{tmp_path}\\.tensor-grep\\bin'\n"
        f"$nativeFrontdoorPath = '{tmp_path}\\missing\\tg.exe'\n"
        "$installedVersion = '0.0.0'\n"
        "$nativeFrontdoorRequestedFlavor = 'cpu'\n"
        "$nativeFrontdoorFlavor = 'cpu'\n"
        "$frontdoorBashContent = '#!/usr/bin/env bash # /x/.tensor-grep/bin/tg'\n"
    )
    loop = _block(
        "install.ps1",
        "    $shimDirs = @(",
        "    # Ensure user PATH resolves managed shims before stale Python Scripts entries.",
    )
    return _run_ps(shell_name, f"{functions}\n{stubs}\n{loop}", tmp_path)


def _assert_dir_skipped(tmp_path: Path, name: str, output: str) -> None:
    flat = "".join(output.split())
    assert "Leaving" in flat and name in flat, output
    assert sorted(p.name for p in (tmp_path / "bin").iterdir()) == [name]
    # Positive control: the other shim directory is still installed.
    assert b"TG_CMD_BRIDGE" in (tmp_path / ".local" / "bin" / "tg.cmd").read_bytes()


@pytest.mark.parametrize("name", ["tg.cmd", "tg.bat", "tg.ps1", "tg", "tg.com", "tg.exe"])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_foreign_launcher_dir_is_left_untouched(
    tmp_path: Path, shell_name: str, name: str
) -> None:
    foreign = tmp_path / "bin" / name
    foreign.parent.mkdir()
    foreign.write_bytes(b"@echo terragrunt %*\r\n")

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert foreign.is_file(), output
    assert foreign.read_bytes() == b"@echo terragrunt %*\r\n"
    _assert_dir_skipped(tmp_path, name, output)


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_symlinked_launcher_is_never_ours(tmp_path: Path, shell_name: str) -> None:
    # The target carries our marker, so only the reparse-point check can protect it.
    target = tmp_path / "other-tool.cmd"
    target.write_bytes(b"rem .tensor-grep\r\n")
    link = tmp_path / "bin" / "tg.cmd"
    link.parent.mkdir()
    _symlink_or_skip(link, target)

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert link.is_symlink(), output
    assert target.read_bytes() == b"rem .tensor-grep\r\n"
    _assert_dir_skipped(tmp_path, "tg.cmd", output)


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_upgrade_replaces_older_managed_shim(tmp_path: Path, shell_name: str) -> None:
    old = tmp_path / "bin" / "tg.cmd"
    old.parent.mkdir()
    old.write_text(f'@echo off\n"{tmp_path}\\.tensor-grep\\.venv\\Scripts\\tg.exe" %*\n')

    _run_ps_shim_loop(shell_name, tmp_path)

    assert b"TG_CMD_BRIDGE" in old.read_bytes()


FRONTDOOR = b"#!/usr/bin/env bash\necho NEW_FRONTDOOR\n"


def _run_sh_shim_loop(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    frontdoor = tmp_path / ".tensor-grep" / "bin" / "tg"
    frontdoor.parent.mkdir(parents=True)
    frontdoor.write_bytes(FRONTDOOR)
    loop = _block(
        "install.sh",
        'SHIM_DIRS=("$HOME/.local/bin" "$HOME/bin")',
        "# 6. Add Alias and PATH wiring to User Profile",
    )
    return _run_bash(f'INSTALL_DIR="$HOME/.tensor-grep"\n{loop}', tmp_path)


@pytest.mark.parametrize("kind", ["file", "symlink", "dangling-symlink", "directory"])
def test_c20_e01_sh_foreign_tg_is_left_untouched(tmp_path: Path, kind: str) -> None:
    body = b'#!/bin/sh\nexec terragrunt "$@"\n'
    shim = tmp_path / "bin" / "tg"
    shim.parent.mkdir()
    target = tmp_path / "other-tool" / "tg"
    target.parent.mkdir()
    if kind == "file":
        shim.write_bytes(body)
    elif kind == "directory":
        shim.mkdir()
    else:
        if kind == "symlink":
            # Our marker in the target: only the symlink check can protect it.
            body = f'exec "{tmp_path.as_posix()}/.tensor-grep/bin/tg" "$@"\n'.encode()
            target.write_bytes(body)
        _symlink_or_skip(shim, target)

    proc = _run_sh_shim_loop(tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert "WARNING" in proc.stderr and "/bin/tg" in proc.stderr, proc.stderr
    if kind == "file":
        assert shim.read_bytes() == body
    elif kind == "directory":
        assert list(shim.iterdir()) == []
    else:
        assert shim.is_symlink()
        assert target.exists() == (kind == "symlink")
        if kind == "symlink":
            assert target.read_bytes() == body
    # Positive control: the other shim directory is still installed.
    assert (tmp_path / ".local" / "bin" / "tg").read_bytes() == FRONTDOOR


@pytest.mark.parametrize(
    "body",
    [
        '#!/usr/bin/env bash\n"{install}/.venv/bin/tg" "$@"\n',
        '#!/usr/bin/env bash\n"{install}/bin/tg" "$@"\n',
        '#!/usr/bin/env bash\nexport TG_SIDECAR_PYTHON="{install}/.venv/bin/python"\n',
    ],
    ids=["gen1", "gen2", "gen3"],
)
def test_c20_e01_sh_upgrade_replaces_each_older_shim_generation(tmp_path: Path, body: str) -> None:
    shim = tmp_path / "bin" / "tg"
    shim.parent.mkdir()
    shim.write_text(
        body.format(install=f"{tmp_path.as_posix()}/.tensor-grep"), encoding="utf-8", newline="\n"
    )

    proc = _run_sh_shim_loop(tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert shim.read_bytes() == FRONTDOOR
    assert [p.name for p in shim.parent.iterdir()] == ["tg"]
