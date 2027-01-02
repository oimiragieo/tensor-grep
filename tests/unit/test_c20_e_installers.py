"""Behaviour tests for the Cycle 20 slice E installer findings.

Neither installer is ever run. Each test extracts one block of the script and runs it in a child
shell whose home directory is inside ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHELLS = ("pwsh", "powershell")
# The PowerShell harness is Windows-only: the shim loop joins paths with backslashes, so on
# Linux it writes files outside tmp_path.
_IS_WINDOWS = sys.platform == "win32"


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
    if not _IS_WINDOWS:
        pytest.skip("install.ps1 behaviour is Windows-only")
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} not installed")
    env = _env(tmp_path)
    if shell_name == "powershell":
        # A pwsh parent's module path breaks Windows PowerShell; os.environ has the name in capitals.
        env.pop("PSMODULEPATH", None)
    harness = tmp_path / "harness.ps1"
    # Pin the home directory inside the harness: the block under test deletes files below it.
    harness.write_text(f"$env:USERPROFILE = '{tmp_path}'\n{script_text}", encoding="utf-8-sig")
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", harness],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        cwd=tmp_path,  # PowerShell leaves its module cache there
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
        timeout=120,
        env=_env(tmp_path),
    )


def _symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"cannot create symlinks here: {exc}")


def _nix(path: Path, mount: str = "") -> str:
    posix = path.as_posix()
    return f"{mount}/{posix[0].lower()}{posix[2:]}" if posix[1:2] == ":" else posix


def _home(body: bytes, tmp_path: Path) -> bytes:
    """Point the ``C:\\u`` placeholder install at the test home."""
    return body.replace(b"C:\\u\\", f"{tmp_path}\\".encode()).replace(
        b"/c/u/", f"{_nix(tmp_path)}/".encode()
    )


def _run_ps_shim_loop(
    shell_name: str, tmp_path: Path, native: Path | None = None, tail: str = "", extra: str = ""
) -> str:
    functions = "\n".join(
        _ps_function(name)
        for name in (
            "Write-AsciiFile",
            "Write-Utf8NoBomFile",
            "Write-BashFile",
            "Invoke-BridgeVersionProbe",
            "Test-TensorGrepLauncher",
            "Test-ManagedTextShim",
            "Convert-ToMsysPath",
            "Convert-ToWslPath",
            "Remove-StaleShimLauncherWithRetry",
        )
    )
    stubs = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$installDir = '{tmp_path}\\.tensor-grep'\n"
        f"$frontdoorDir = '{tmp_path}\\.tensor-grep\\bin'\n"
        f"$nativeFrontdoorPath = '{native or tmp_path / 'missing' / 'tg.exe'}'\n"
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
    return _run_ps(shell_name, f"{functions}\n{stubs}{extra}\n{loop}\n{tail}", tmp_path)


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
    target.write_bytes(_home(b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n', tmp_path))
    link = tmp_path / "bin" / "tg.cmd"
    link.parent.mkdir()
    _symlink_or_skip(link, target)

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert link.is_symlink(), output
    assert target.read_bytes() == _home(b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n', tmp_path)
    _assert_dir_skipped(tmp_path, "tg.cmd", output)


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_upgrade_replaces_older_managed_shim(tmp_path: Path, shell_name: str) -> None:
    old = tmp_path / "bin" / "tg.cmd"
    old.parent.mkdir()
    old.write_text(f'@echo off\n"{tmp_path}\\.tensor-grep\\.venv\\Scripts\\tg.exe" %*\n')

    _run_ps_shim_loop(shell_name, tmp_path)

    assert b"TG_CMD_BRIDGE" in old.read_bytes()


FRONTDOOR = b"#!/usr/bin/env bash\necho NEW_FRONTDOOR\n"


def _run_sh_shim_loop(tmp_path: Path, prelude: str = "") -> subprocess.CompletedProcess[str]:
    frontdoor = tmp_path / ".tensor-grep" / "bin" / "tg"
    frontdoor.parent.mkdir(parents=True)
    frontdoor.write_bytes(FRONTDOOR)
    loop = _block(
        "install.sh",
        'SHIM_DIRS=("$HOME/.local/bin" "$HOME/bin")',
        "# 6. Add Alias and PATH wiring to User Profile",
    )
    prelude = f"export LC_ALL=C.UTF-8\n{prelude}"
    return _run_bash(f'{prelude}INSTALL_DIR="$HOME/.tensor-grep"\n{loop}', tmp_path)


@pytest.mark.parametrize(
    "kind",
    [
        "file",
        "symlink",
        "dangling-symlink",
        "directory",
        "comment-only",
        "own-flags",
        "own-env",
        "line-plus-command",
        "latin1-line",
        "nul-line",
        "line-after-env",
        "boilerplate-only",
    ],
)
def test_c20_e01_sh_foreign_tg_is_left_untouched(tmp_path: Path, kind: str) -> None:
    body = b'#!/bin/sh\nexec terragrunt "$@"\n'
    shim = tmp_path / "bin" / "tg"
    shim.parent.mkdir()
    target = tmp_path / "other-tool" / "tg"
    target.parent.mkdir()
    install = f"{tmp_path.as_posix()}/.tensor-grep"
    if kind == "comment-only":
        body = f'#!/bin/sh\n# not {install}/bin/tg\nexec terragrunt "$@"\n'.encode()
    elif kind == "own-flags":
        body = f'#!/bin/sh\n"{install}/bin/tg" --hidden "$@"\n'.encode()
    elif kind == "own-env":
        body = f'#!/bin/sh\nFOO=1 "{install}/bin/tg" "$@"\n'.encode()
    elif kind == "line-plus-command":
        body = f'#!/usr/bin/env bash\necho ran >>/tmp/ran\n"{install}/bin/tg" "$@"\n'.encode()
    elif kind == "latin1-line":
        body = f'#!/usr/bin/env bash\ncd "/srv/donn\u00e9es"\n"{install}/bin/tg" "$@"\n'.encode(
            "latin-1"
        )
    elif kind == "nul-line":
        body = f'#!/usr/bin/env bash\ncd /srv/\0x\n"{install}/bin/tg" "$@"\n'.encode()
    elif kind == "boilerplate-only":
        body = b"#!/usr/bin/env bash\nexport PYTHONUTF8=1\n"
    elif kind == "line-after-env":
        body = f'#!/usr/bin/env bash\nexport A=1\n"{install}/bin/tg" "$@"\n'.encode()
    if kind not in ("directory", "symlink", "dangling-symlink"):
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
    assert "or was edited since" in proc.stderr, proc.stderr
    assert "still run it" in proc.stderr and "rename it and rerun" in proc.stderr, proc.stderr
    assert f"call {install}/bin/tg" in proc.stderr, proc.stderr
    if kind not in ("directory", "symlink", "dangling-symlink"):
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


def _ps_cleanup_tail(tmp_path: Path, extra_path: str = "other") -> str:
    """The stale-launcher cleanup block, fenced so it can only see paths below ``tmp_path``."""
    cleanup = _block(
        "install.ps1",
        "    # Look for other tg launchers on PATH.",
        "    # 6. Add Alias to both PowerShell 7 and Windows PowerShell profiles.",
    )
    # REFUSE to run with the real Machine PATH: this block can uninstall what it finds there.
    machine_read = '[Environment]::GetEnvironmentVariable("Path", "Machine")'
    assert cleanup.count(machine_read) == 1
    cleanup = cleanup.replace(machine_read, "''")
    assert "[Environment]::" not in cleanup
    call = "Remove-StalePathLauncher -effectivePathParts"
    assert cleanup.count(call) == 1
    fence = (
        "    foreach ($p in $effectivePathParts) {\n"
        f"        if (!$p.StartsWith('{tmp_path}', 'OrdinalIgnoreCase')) {{ throw \"REFUSING: $p\" }}\n"
        "    }\n"
    )
    stubs = (
        # A different case and a trailing separator must still match the skipped directory.
        f"$originalProcessPath = '{tmp_path}\\BIN\\;{tmp_path}\\{extra_path};{tmp_path}\\other'\n"
        f"$userPath = '{tmp_path}\\.local\\bin;{tmp_path}\\bin'\n"
    )
    functions = "\n".join(
        _ps_function(name)
        for name in (
            "Remove-StalePythonPackageLauncher",
            "Remove-StalePathLauncher",
        )
    )
    return f"{functions}\n{stubs}\n{cleanup.replace(call, fence + call)}"


ANSWERS_AS_TG = b"@echo off\r\necho tensor-grep 1.0.0\r\n"
OUR_LINE = b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n'
OURS_AS_TG = ANSWERS_AS_TG + OUR_LINE


@pytest.mark.parametrize("case", ["user-wrapper", "symlink-to-front-door", "foreign-beside-ours"])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_cleanup_leaves_skipped_dir_alone(
    tmp_path: Path, shell_name: str, case: str
) -> None:
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    if case == "user-wrapper":
        (shim_dir / "tg.cmd").write_bytes(ANSWERS_AS_TG)
    elif case == "symlink-to-front-door":
        front = tmp_path / ".tensor-grep" / "bin" / "tg.cmd"
        front.parent.mkdir(parents=True)
        front.write_bytes(_home(OURS_AS_TG, tmp_path))
        _symlink_or_skip(shim_dir / "tg.cmd", front)
    else:
        (shim_dir / "tg.bat").write_bytes(b"@echo terragrunt %*\r\n")
        front = tmp_path / ".tensor-grep" / "bin" / "tg.cmd"
        front.parent.mkdir(parents=True)
        front.write_bytes(ANSWERS_AS_TG)
        (shim_dir / "tg.cmd").write_bytes(f'@echo off\r\n"{front}" %*\r\n'.encode())
        (shim_dir / "tg.ps1").write_bytes(
            _home(b'& "C:\\u\\.tensor-grep\\bin\\tg.ps1" @args\r\n', tmp_path)
        )
    before = {p.name: p.read_bytes() for p in shim_dir.iterdir()}
    other = tmp_path / "other" / "tg.cmd"
    other.parent.mkdir()
    other.write_bytes(b"@echo another tg")

    output = _run_ps_shim_loop(shell_name, tmp_path, tail=_ps_cleanup_tail(tmp_path))

    assert {p.name: p.read_bytes() for p in shim_dir.iterdir()} == before, output
    # Positive control: the cleanup really ran and saw the launcher elsewhere on PATH.
    assert "other\\tg.cmdwasleftuntouched" in "".join(output.split()), output


# Every distinct shim body in the history of install.ps1, rendered from that history.
WINDOWS_GENERATIONS = json.loads(
    (Path(__file__).parent / "fixtures" / "c20_e_windows_shims.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("generation", list(WINDOWS_GENERATIONS))
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_replaces_every_shim_generation(
    tmp_path: Path, shell_name: str, generation: str
) -> None:
    assert len(WINDOWS_GENERATIONS) == 17
    name, template = WINDOWS_GENERATIONS[generation]
    old = tmp_path / "bin" / name
    old.parent.mkdir()
    body = (
        template
        .replace("{home}", str(tmp_path))
        .replace("{msys}", _nix(tmp_path))
        .replace("{wsl}", _nix(tmp_path, "/mnt"))
    ).encode()
    old.write_bytes(body)

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert "Leaving" not in output, output
    # The loop reached the writes; the newest bodies are byte-identical to what it writes.
    assert b"TG_CMD_BRIDGE" in (tmp_path / "bin" / "tg.cmd").read_bytes()


@pytest.mark.parametrize(
    ("name", "body"),
    [
        (
            "tg.cmd",
            b"@echo off\r\nrem not .tensor-grep\r\n  @REM .tensor-grep\r\n:: .tensor-grep\r\n",
        ),
        ("tg.ps1", b"# not .tensor-grep\r\n<#\r\n .tensor-grep\r\n#>\r\nterragrunt @args\r\n"),
        ("tg", b"#!/bin/sh\n  # not .tensor-grep\nexec terragrunt\n"),
        ("tg.cmd", b"rem .tensor-grep\r\n" + b"x" * 8),
        # Our exact line inside a longer one: only the whole-line anchors reject these.
        (
            "tg.cmd",
            b'@echo off\r\necho ran>"%~dp0ran.txt"\r\n"C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n',
        ),
        (
            "tg.cmd",
            b'@echo off\r\nset A=1\r\n"C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n',
        ),
        # Only fixed installer lines, none naming our install.
        ("tg.cmd", b"@echo off\r\nsetlocal\r\n"),
        ("tg.cmd", b'@echo off\r\n"D:\\work\\.tensor-grep\\bin\\tg.cmd" %*\r\n'),
        ("tg", b'#!/usr/bin/env bash\n"/d/work/.tensor-grep/bin/tg" "$@"\n'),
        ("tg.cmd", b'rem was: "C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n'),
        ("tg.cmd", b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" %* && echo done\r\n'),
        ("tg.cmd", b'@"%USERPROFILE%\\.tensor-grep\\bin\\tg.exe" --hidden %*\r\n'),
        ("tg.cmd", b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" --hidden %*\r\n'),
        ("tg.cmd", b"terragrunt %* & rem not .tensor-grep\r\n"),
        ("tg.ps1", b"terragrunt @args # not .tensor-grep\r\n"),
        ("tg.ps1", b"$note = 'see .tensor-grep'\r\nterragrunt @args\r\n"),
        ("tg.ps1", b"$note = @'\r\nsee ~\\.tensor-grep\r\n'@\r\nterragrunt @args\r\n"),
        ("tg.cmd", b"@ rem .tensor-grep\r\nterragrunt %*\r\n"),
        ("tg.cmd", b"rem;.tensor-grep\r\nterragrunt %*\r\n"),
        ("tg.cmd", b": label .tensor-grep\r\nterragrunt %*\r\n"),
        ("tg", b'#!/bin/sh\n"/c/u/.tensor-grep/bin/tg" --hidden "$@"\n'),
        ("tg.cmd", b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" %*\r\n' + b"\r\n" * 40000),
    ],
    ids=[
        "cmd-comment",
        "ps1-comment",
        "bash-comment",
        "rem-first-line",
        "forward-plus-command",
        "forward-after-env",
        "boilerplate-only",
        "other-install-cmd",
        "other-install-bash",
        "own-line-after-rem",
        "own-line-then-command",
        "extra-flags-at",
        "extra-flags",
        "cmd-trailing-comment",
        "ps1-trailing-comment",
        "ps1-string",
        "ps1-here-string",
        "at-space-rem",
        "rem-semicolon",
        "label",
        "bash-extra-flags",
        "over-64KiB",
    ],
)
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_mention_or_oversize_is_not_ownership(
    tmp_path: Path, shell_name: str, name: str, body: bytes
) -> None:
    foreign = tmp_path / "bin" / name
    foreign.parent.mkdir()
    body = _home(body, tmp_path)
    foreign.write_bytes(body)

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert foreign.read_bytes() == body, output
    _assert_dir_skipped(tmp_path, name, output)
    assert "orwaseditedsince" in "".join(output.split()), output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_dangling_link_is_not_written_through(tmp_path: Path, shell_name: str) -> None:
    target = tmp_path / "gone" / "tool.cmd"
    target.parent.mkdir()
    link = tmp_path / "bin" / "tg.cmd"
    link.parent.mkdir()
    _symlink_or_skip(link, target)

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert link.is_symlink() and not target.exists(), output
    _assert_dir_skipped(tmp_path, "tg.cmd", output)


def _fake_exe(path: Path, version_line: str) -> Path:
    """Compile a tiny exe that answers ``--version`` with ``version_line``."""
    csc = Path(os.environ.get("WINDIR", "")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not csc.is_file():
        if not _IS_WINDOWS:
            pytest.skip("csc.exe is Windows-only")
        pytest.fail(f"csc.exe not found at {csc}; the tg.exe guards would go untested")
    path.parent.mkdir(parents=True, exist_ok=True)
    source = path.with_suffix(".cs")
    source.write_text(
        f'class P {{ static void Main() {{ System.Console.WriteLine("{version_line}"); }} }}'
    )
    subprocess.run(
        [str(csc), "/nologo", f"/out:{path}", str(source)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=60,
    )
    source.unlink()
    return path


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_own_working_tg_exe_is_upgraded(tmp_path: Path, shell_name: str) -> None:
    old = _fake_exe(tmp_path / "bin" / "tg.exe", "tensor-grep 0.0.0-old")
    native = _fake_exe(tmp_path / "native" / "tg.exe", "tg 0.0.0")

    output = _run_ps_shim_loop(shell_name, tmp_path, native=native)

    assert "Leaving" not in output, output
    assert old.read_bytes() == native.read_bytes(), output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_symlinked_tg_exe_is_never_ours(tmp_path: Path, shell_name: str) -> None:
    # The target passes the version probe, so only the reparse-point check can protect the link.
    target = _fake_exe(tmp_path / "other-tool" / "tg.exe", "tensor-grep 1.0.0")
    link = tmp_path / "bin" / "tg.exe"
    link.parent.mkdir()
    _symlink_or_skip(link, target)

    output = _run_ps_shim_loop(shell_name, tmp_path)

    assert link.is_symlink(), output
    flat = "".join(output.split())
    assert "isalink,soitwasnotreplaced" in flat and "foreigntg.exe" not in flat, output
    _assert_dir_skipped(tmp_path, "tg.exe", output)


@pytest.mark.parametrize("answer", ["terragrunt 1.0", None], ids=["foreign", "unverifiable"])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_skipped_tg_exe_gets_one_accurate_warning(
    tmp_path: Path, shell_name: str, answer: str | None
) -> None:
    exe = tmp_path / "bin" / "tg.exe"
    if answer:
        _fake_exe(exe, answer)
    else:
        exe.parent.mkdir()
        exe.write_bytes(b"not a program")

    output = _run_ps_shim_loop(shell_name, tmp_path)

    flat = "".join(output.split())
    assert flat.count("WARNING:") == 1, output
    assert "deleteorrenameit,thenrerun" in flat, output
    assert "isfirstonyouruserPATH" in flat, output
    assert ("couldnotbeverifiedastensor-grep's" in flat) == (answer is None), output
    assert ("foreigntg.exe" in flat) == (answer is not None), output
    assert "notwrittenbythisinstaller" not in flat, output


def test_c20_e01_sh_fifo_is_skipped_without_blocking(tmp_path: Path) -> None:
    (tmp_path / "bin").mkdir()
    # Bound grep here so a regression fails the test instead of leaving a blocked process behind.
    prelude = (
        'mkfifo "$HOME/bin/tg"\n'
        'grep() { timeout 10 grep "$@" || { rc=$?; [ "$rc" -ne 124 ] || exit 124; return "$rc"; }; }\n'
    )

    proc = _run_sh_shim_loop(tmp_path, prelude)

    assert proc.returncode == 0, proc.stderr
    assert "WARNING" in proc.stderr, proc.stderr


def test_c20_e01_ps1_harness_skips_off_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_IS_WINDOWS", False, raising=False)
    with pytest.raises(pytest.skip.Exception):
        _run_ps("pwsh", "", tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="csc.exe is Windows-only")
def test_c20_e01_missing_csc_fails_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WINDIR", str(tmp_path))
    try:
        _fake_exe(tmp_path / "tg.exe", "x")
    except BaseException as exc:  # pytest.skip and pytest.fail are not Exception subclasses
        assert isinstance(exc, pytest.fail.Exception), repr(exc)
    else:
        pytest.fail("a missing csc.exe was accepted")


def test_c20_e01_sh_upgrade_works_with_a_grep_without_gnu_options(tmp_path: Path) -> None:
    shim = tmp_path / "bin" / "tg"
    shim.parent.mkdir()
    shim.write_text(
        f'#!/usr/bin/env bash\n"{tmp_path.as_posix()}/.tensor-grep/bin/tg" "$@"\n', newline="\n"
    )
    # busybox grep rejects -D with exit 2.
    prelude = 'grep() { case "$1" in -D) return 2 ;; esac; command grep "$@"; }\n'

    proc = _run_sh_shim_loop(tmp_path, prelude)

    assert proc.returncode == 0, proc.stderr
    assert shim.read_bytes() == FRONTDOOR, proc.stderr


@pytest.mark.parametrize("flavor", ["cpu", "nvidia"])
def test_c20_e01_sh_recognises_the_front_door_it_writes_today(tmp_path: Path, flavor: str) -> None:
    content = _script("install.sh")
    start = content.index('cat > "$STAGING_INSTALL_DIR/bin/tg" << EOF')
    heredoc = content[start : content.index("\nEOF\n", start) + len("\nEOF\n")]
    (tmp_path / "bin").mkdir()
    prelude = (
        'INSTALL_DIR="$HOME/.tensor-grep"\n'
        'STAGING_INSTALL_DIR="$HOME"\n'
        'NATIVE_BINARY="$INSTALL_DIR/bin/tg-native"\n'
        f"TG_NATIVE_FRONTDOOR_REQUESTED_FLAVOR={flavor}\n"
        f"TG_NATIVE_FRONTDOOR_FLAVOR={flavor}\n"
        f"{heredoc}"
    )

    proc = _run_sh_shim_loop(tmp_path, prelude)

    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "bin" / "tg").read_bytes() == FRONTDOOR, proc.stderr


@pytest.mark.parametrize("flavor", ["cpu", "nvidia"])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_recognises_the_shims_it_writes_today(
    tmp_path: Path, shell_name: str, flavor: str
) -> None:
    template = re.search(
        r'^    \$frontdoorBashContent = @"$.*?^"@$', _script("install.ps1"), re.M | re.S
    )
    assert template
    extra = (
        "$msysInstallDir = Convert-ToMsysPath $installDir\n"
        "$wslInstallDir = Convert-ToWslPath $installDir\n"
        f"$nativeFrontdoorRequestedFlavor = '{flavor}'\n"
        f"$nativeFrontdoorFlavor = '{flavor}'\n"
        f"{template.group(0)}\n"
    )
    loop = _block(
        "install.ps1",
        "    $shimDirs = @(",
        "    # Ensure user PATH resolves managed shims before stale Python Scripts entries.",
    )

    # The second pass reinstalls over what the first one wrote.
    output = _run_ps_shim_loop(shell_name, tmp_path, extra=extra, tail=loop)

    assert "Leaving" not in output, output


OLD_UNQUOTED = [name for name in WINDOWS_GENERATIONS if name.split("-")[0] in ("10", "12", "14")]


@pytest.mark.parametrize(
    ("generation", "folder"),
    [(g, "R&D") for g in OLD_UNQUOTED] + [("00-tg.cmd-78afe8c99", "Jos\u00e9")],
)
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_old_shim_under_an_awkward_home_is_ours(
    tmp_path: Path, shell_name: str, generation: str, folder: str
) -> None:
    home = tmp_path / folder
    name, template = WINDOWS_GENERATIONS[generation]
    old = home / "bin" / name
    old.parent.mkdir(parents=True)
    # Those installers wrote tg.cmd as ASCII, so a non-ASCII home arrived as "?".
    body = template.replace("{home}", str(home)).encode("ascii", errors="replace")
    old.write_bytes(body)

    output = _run_ps_shim_loop(shell_name, home)

    assert "Leaving" not in output, output
    assert old.read_bytes() != body


# Each leaves a trace when run.
_TRACE = b'@echo off\r\necho ran>"%~dp0ran.txt"\r\n'
FOREIGN_WRAPPERS = {
    "answers-as-tg": _TRACE + b"echo tensor-grep 1.0.0\r\n",
    "forwards-with-an-option": _TRACE + b'"C:\\u\\.tensor-grep\\bin\\tg.cmd" --hidden %*\r\n',
}


@pytest.mark.parametrize("kind", list(FOREIGN_WRAPPERS))
@pytest.mark.parametrize("shell_name", SHELLS)
def test_ps1_tg_elsewhere_on_path_is_neither_run_nor_deleted(
    tmp_path: Path, shell_name: str, kind: str
) -> None:
    wrapper = tmp_path / "other" / "tg.cmd"
    wrapper.parent.mkdir()
    body = _home(FOREIGN_WRAPPERS[kind], tmp_path)
    wrapper.write_bytes(body)
    (tmp_path / "other" / "tg").mkdir()

    output = _run_ps_shim_loop(shell_name, tmp_path, tail=_ps_cleanup_tail(tmp_path))

    assert wrapper.read_bytes() == body, output
    assert not (wrapper.parent / "ran.txt").exists(), output
    flat = "".join(output.split())
    assert flat.count("other\\tg.cmdwasleftuntouched") == 1, output
    assert "other\\tgwas" not in flat, output


@pytest.mark.parametrize("folder", ["bin", ".tensor-grep\\bin"])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_ps1_our_own_folder_by_another_route_is_kept_and_not_reported(
    tmp_path: Path, shell_name: str, folder: str
) -> None:
    if not _IS_WINDOWS:
        pytest.skip("junctions are Windows-only")
    target = tmp_path / folder
    target.mkdir(parents=True)
    front = tmp_path / ".tensor-grep" / "bin"
    front.mkdir(parents=True, exist_ok=True)
    for name in ("tg.exe", "tg.cmd", "tg.ps1", "tg"):
        (front / name).write_bytes(f"the new front door {name}".encode())
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(tmp_path / "alias"), str(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
    )

    venv_scripts = tmp_path / ".tensor-grep" / ".venv" / "Scripts"
    venv_scripts.mkdir(parents=True)
    (venv_scripts / "tg.exe").write_bytes(b"the console script of this installation")
    tail = _ps_cleanup_tail(tmp_path, f"alias;{venv_scripts}")
    if (
        folder != "bin"
    ):  # one own file that cannot be read must not hide the match in another folder
        locked = tmp_path / "bin" / "tg.cmd"
        tail = f"$lock = [System.IO.File]::Open('{locked}', 'Open', 'Read', 'None')\n{tail}"
    output = _run_ps_shim_loop(shell_name, tmp_path, tail=tail)

    # The loop wrote these; the cleanup then saw them through the alias.
    assert {"tg", "tg.cmd", "tg.ps1"} <= {p.name for p in (tmp_path / "bin").iterdir()}, output
    assert {p.name for p in front.iterdir()} == {"tg.exe", "tg.cmd", "tg.ps1", "tg"}, output
    assert "leftuntouched" not in "".join(output.split()), output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_ps1_unusable_path_entries_do_not_stop_the_cleanup(tmp_path: Path, shell_name: str) -> None:
    other = tmp_path / "other" / "tg.cmd"
    other.parent.mkdir()
    other.write_bytes(ANSWERS_AS_TG)
    parts = ["QQ:\\gone", "\\\\localhost\\no-such-share\\bin", "a|b*", "~\\bin", str(other.parent)]
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + _ps_function("Remove-StalePythonPackageLauncher")
        + "\n"
        + _ps_function("Remove-StalePathLauncher")
        + f"\n$lock = [System.IO.File]::Open('{other}', 'Open', 'Read', 'None')"
        + f"\nRemove-StalePathLauncher -effectivePathParts @({', '.join(repr(p) for p in parts)})\n"
        + "Remove-StalePathLauncher -effectivePathParts $null\n"
    )

    output = _run_ps(shell_name, script.replace("\\\\", "\\"), tmp_path)

    assert "other\\tg.cmdwasleftuntouched" in "".join(output.split()), output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_ps1_pip_uninstalls_tensor_grep_only_while_its_launcher_is_still_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell_name: str
) -> None:
    """A real pip and a stand-in package named tensor-grep, in a throwaway environment."""
    if not _IS_WINDOWS:
        pytest.skip("Scripts launchers are Windows-only")
    root = tmp_path / "py"
    subprocess.run([sys.executable, "-m", "venv", root], check=True, timeout=120)
    # A normal installation keeps python.exe one level above Scripts; this copy needs help finding pip.
    shutil.copy2(root / "Scripts" / "python.exe", root / "python.exe")
    monkeypatch.setenv("PYTHONPATH", str(root / "Lib" / "site-packages"))
    info = "tensor_grep-0.0.1.dist-info"
    wheel = tmp_path / "tensor_grep-0.0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("tensor_grep/__init__.py", "def main(): pass\n")
        archive.writestr(
            f"{info}/METADATA", "Metadata-Version: 2.1\nName: tensor-grep\nVersion: 0.0.1\n"
        )
        archive.writestr(
            f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        archive.writestr(f"{info}/entry_points.txt", "[console_scripts]\ntg = tensor_grep:main\n")
        archive.writestr(f"{info}/RECORD", "")
    subprocess.run(
        [root / "Scripts" / "python.exe", "-m", "pip", "install", "-q", "--no-index", wheel],
        check=True,
        timeout=120,
    )
    launcher = root / "Scripts" / "tg.exe"
    ours = launcher.read_bytes()
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + _ps_function("Remove-StalePythonPackageLauncher")
        + f"\n\"removed: $(Remove-StalePythonPackageLauncher -candidatePath '{launcher}')\"\n"
    )

    python_ran = tmp_path / "python-ran"
    (root / "Lib" / "site-packages" / "sitecustomize.py").write_text(
        f"open({str(python_ran)!r}, 'w').close()\n", encoding="utf-8"
    )

    launcher.write_bytes(b"another program that took the name")
    output = _run_ps(shell_name, script, tmp_path)
    assert not python_ran.exists(), output
    assert launcher.read_bytes() == b"another program that took the name", output
    assert (root / "Lib" / "site-packages" / "tensor_grep").is_dir(), output

    launcher.write_bytes(ours)
    output = _run_ps(shell_name, script, tmp_path)
    assert python_ran.exists(), output
    assert not launcher.exists(), output
    assert not (root / "Lib" / "site-packages" / "tensor_grep").exists(), output


def test_ps1_can_check_and_unpack_downloads_when_started_below_powershell_7(tmp_path: Path) -> None:
    """Below PowerShell 7, Windows PowerShell looks in 7's module folder first."""
    pwsh, powershell = shutil.which("pwsh"), shutil.which("powershell")
    if not (_IS_WINDOWS and pwsh and powershell):
        pytest.skip("needs PowerShell 7 and Windows PowerShell")
    run = {"stdin": subprocess.DEVNULL, "capture_output": True, "text": True, "timeout": 60}
    home = subprocess.run([pwsh, "-NoProfile", "-Command", "$PSHOME"], check=True, **run)
    env = {k: v for k, v in _env(tmp_path).items() if k.upper() != "PSMODULEPATH"}
    env["PSModulePath"] = f"{home.stdout.strip()}\\Modules"
    archive = tmp_path / "download.zip"
    with zipfile.ZipFile(archive, "w") as content:
        content.writestr("uv.exe", "uv")
    script = _script("install.ps1")
    start = script.index("try {\n    if ([Enum]::IsDefined([Net.SecurityProtocolType]")
    body = tmp_path / "body.txt"
    body.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + script[start : script.index("function Convert-ToMsysPath")]
        + f"(Get-FileHash -LiteralPath '{archive}').Algorithm\n"
        + f"Expand-Archive -LiteralPath '{archive}' -DestinationPath '{tmp_path}\\out'\n",
        encoding="utf-8",
    )
    # As `irm ... | iex` does it, under the script policy a new Windows client has.
    command = f"[IO.File]::ReadAllText('{body}') | Invoke-Expression"
    proc = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Restricted", "-Command", command],
        env=env,
        **run,
    )

    assert proc.stdout.strip() == "SHA256", proc.stdout + proc.stderr
    assert (tmp_path / "out" / "uv.exe").read_text() == "uv", proc.stdout + proc.stderr


# The PowerShell profiles: the user's own `tg` and every byte of their file survive.
_PROFILE_NAMES = ("PowerShell", "WindowsPowerShell")
_OLD = "C:\\u\\.tensor-grep\\"
_OLD_FUNCTION = f'function tg {{ & "{_OLD}bin\\tg.ps1" @args }}'


def _new_line(home: Path) -> str:
    return f'function tg {{ & "{home}\\.tensor-grep\\bin\\tg.ps1" @args }}'


def _run_profile_block(shell_name: str, root: Path, cases: list[str], setup: str = "") -> dict:
    """Run the real profile block once per case directory, with Documents redirected there."""
    block = _block(
        "install.ps1",
        "    # 6. Add Alias to both PowerShell 7 and Windows PowerShell profiles.",
        "    # Ensure current session resolves tg",
    )
    # REFUSE to touch the real profiles: the Documents lookup must be redirected.
    lookup = '[Environment]::GetFolderPath("MyDocuments")'
    assert block.count(lookup) == 1
    block = block.replace(lookup, "$caseDocs")
    assert "[Environment]::" not in block and "$PROFILE" not in block
    names = ",".join(f"'{case}'" for case in cases)
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$frontdoorPs1Path = '{root}\\.tensor-grep\\bin\\tg.ps1'\n"
        f"{_ps_function('Update-TgProfile')}\n{setup}\n"
        f"foreach ($case in @({names})) {{\n"
        f"Write-Host \"@@$case\"\n$caseDocs = '{root}\\' + $case\n"
        "if ($case -eq 'no-documents') { $caseDocs = '' }\n"
        "if ($case -eq 'no-drive') { $caseDocs = 'QQ:\\Documents' }\n"
        f"{block}}}\n"
    )
    output = _run_ps(shell_name, script, root)
    parts = re.split(r"^@@(.+)$", output, flags=re.M)
    return {
        name: "".join(text.split()) for name, text in zip(parts[1::2], parts[2::2], strict=True)
    }


def _profiles(root: Path, case: str) -> list[Path]:
    return [root / case / name / "Microsoft.PowerShell_profile.ps1" for name in _PROFILE_NAMES]


def _profile_cases(home: Path) -> dict[str, tuple[bytes | None, bytes | None, bool]]:
    """name -> (profile before, expected after or None for untouched, warns)."""
    new = _new_line(home)
    added = f"\r\n# Tensor-Grep Function\r\n{new}\r\n"
    cases: dict[str, tuple[bytes | None, bytes | None, bool]] = {}
    user = {
        "function": "function tg { rg @args }",
        "set-alias": "Set-Alias -Name tg -Value rg",
        "positional-alias": "Set-Alias tg rg",
        "new-alias": "New-Alias -Name:tg -Value rg -Force",
        "multiline-function": "function tg {\r\n    rg @args\r\n}",
        "global-function": "function global:tg { rg @args }",
        "set-item": "Set-Item -Path Function:\\global:tg -Value { rg @args }",
        "variable": "$function:tg = { rg @args }",
        "comment-names-us": 'function tg { rg @args } # not "\\.tensor-grep\\"',
        "wraps-us-with-flags": f'function tg {{ & "{_OLD}bin\\tg.ps1" -i @args }}',
        "in-function": "function setup {\r\n    function tg { rg }\r\n}",
        "ours-in-function": f"function old {{ if (1) {{ {_OLD_FUNCTION} }} }}",
        "unparseable": f"{_OLD_FUNCTION}\r\nif (",
        "signed": f"{_OLD_FUNCTION}\r\n# SIG # Begin signature block",
    }
    for name, definition in user.items():
        cases[name] = (f"$a = 1\r\n\r\n{definition}\r\n".encode(), None, True)
    cases["named-blocks"] = (b"begin { $a = 1 }\r\nend { $b = 2 }\r\n", None, True)
    cases["utf16-without-bom"] = ("$a = 1\r\n".encode("utf-16-le"), None, True)
    cases["utf16-user"] = (f"\ufeff{user['function']}\r\n".encode("utf-16-le"), None, True)
    cases["bom-user-first-line"] = (f"\ufeff{user['function']}\r\n".encode(), None, True)

    ours = {
        "venv-alias": f'Set-Alias -Name tg -Value "{_OLD}.venv\\Scripts\\tg.exe"',
        "global-venv-alias": f'Set-Alias -Name tg -Value "{_OLD}.venv\\Scripts\\tg.exe" -Scope Global',
        "cmd-alias": f'Set-Alias -Name tg -Value "{_OLD}bin\\tg.cmd" -Scope Global',
        "old-function": _OLD_FUNCTION,
        "in-if-block": f"if ($true) {{ {_OLD_FUNCTION} }}",
    }
    for name, line in ours.items():
        body = "$a = 1\r\n\r\n{}\r\n\r\n$b = 2"
        after = f"if ($true) {{ {new} }}" if name == "in-if-block" else new
        cases[name] = (body.format(line).encode(), body.format(after).encode(), False)
    cases["ours-then-user-alias"] = (
        f"{_OLD_FUNCTION}\nSet-Alias tg rg\n".encode(),
        f"{new}\nSet-Alias tg rg\n".encode(),
        True,
    )
    cases["user-function-then-ours"] = (
        f"function tg {{\n rg\n}}\n{_OLD_FUNCTION}\n".encode(),
        f"function tg {{\n rg\n}}\n{new}\n".encode(),
        False,
    )

    encodings = {
        "utf8": ("", "utf-8"),
        "utf8-bom": ("\ufeff", "utf-8"),
        "utf16le": ("\ufeff", "utf-16-le"),
        "utf16be": ("\ufeff", "utf-16-be"),
        "ansi": ("", "cp1252"),
    }
    for name, (bom, codec) in encodings.items():
        text = bom + "$n = 'Jos\u00e9 \u00fc'\r\n\r\n"
        cases[f"append-{name}"] = (text.encode(codec), (text + added).encode(codec), False)
        cases[f"replace-{name}"] = (
            (text + _OLD_FUNCTION + "\r\n\r\n").encode(codec),
            (text + new + "\r\n\r\n").encode(codec),
            False,
        )
    cases["append-lf-no-final-newline"] = (
        b"$a = 1\n$b = 2",
        f"$a = 1\n$b = 2\n# Tensor-Grep Function\n{new}\n".encode(),
        False,
    )
    cases["append-crlf-no-final-newline"] = (b"$a = 1", b"$a = 1" + added.encode(), False)
    lookalikes = {
        "in-comment": f"# {_OLD_FUNCTION}",
        "in-block-comment": f"<#\r\n{_OLD_FUNCTION}\r\n#>",
        "in-here-string": f"$h = @'\r\n{_OLD_FUNCTION}\r\n'@",
        "in-string": "$s = 'Set-Alias tg rg'",
        "other-names": "function tg-helper { }\r\nSet-Alias t tg\r\nNew-Item tg",
    }
    for name, text in lookalikes.items():
        cases[name] = (f"{text}\r\n".encode(), f"{text}\r\n{added}".encode(), False)
    cases["new-file"] = (None, added.encode(), False)
    cases["already-there"] = (f"$a = 1\r\n{new}\r\n".encode(), None, False)
    cases["already-there-unparseable"] = (f"{new}\r\nif (".encode(), None, False)
    return cases


@pytest.fixture(scope="module", params=SHELLS)
def profile_run(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> tuple:
    root = tmp_path_factory.mktemp("profiles")
    cases = _profile_cases(root)
    for case, (before, _after, _warns) in cases.items():
        for profile in _profiles(root, case):
            profile.parent.mkdir(parents=True)
            if before is not None:
                profile.write_bytes(before)
                os.utime(profile, (1_000_000, 1_000_000))
    return root, _run_profile_block(request.param, root, list(cases))


@pytest.mark.parametrize("case", list(_profile_cases(Path("x"))))
def test_c20_e_ps1_profile(profile_run: tuple, case: str) -> None:
    root, outputs = profile_run
    before, after, warns = _profile_cases(root)[case]

    for profile in _profiles(root, case):
        assert profile.read_bytes() == (before if after is None else after), outputs[case]
        assert after is not None or profile.stat().st_mtime == 1_000_000, "file was rewritten"
        assert [p.name for p in profile.parent.iterdir()] == [profile.name]
    assert ("WARNING" in outputs[case]) == warns, outputs[case]


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e_ps1_profile_that_cannot_be_written_only_warns(
    tmp_path: Path, shell_name: str
) -> None:
    cases = ["read-only", "locked", "hard-link", "hidden", "junction"]
    paths = {case: _profiles(tmp_path, case)[0] for case in cases}
    body = f"{_OLD_FUNCTION}\r\n".encode()
    for case in cases[:-1]:
        paths[case].parent.mkdir(parents=True)
        paths[case].write_bytes(body)
    real = tmp_path / "dotfiles"
    real.mkdir()
    (real / paths["junction"].name).write_bytes(body)
    (tmp_path / "junction").mkdir()
    os.link(paths["hard-link"], tmp_path / "linked.ps1")
    setup = (
        f"Set-ItemProperty -LiteralPath '{paths['read-only']}' -Name IsReadOnly -Value $true\n"
        f"(Get-Item -LiteralPath '{paths['hidden']}').Attributes = 'Hidden'\n"
        f"$held = [System.IO.File]::Open('{paths['locked']}', 'Open', 'Read', 'None')\n"
        f"New-Item -ItemType Junction -Path '{paths['junction'].parent}' -Target '{real}' | Out-Null\n"
    )
    try:
        outputs = _run_profile_block(shell_name, tmp_path, cases, setup)
    finally:
        if paths["read-only"].exists():
            paths["read-only"].chmod(0o666)

    new = f"{_new_line(tmp_path)}\r\n".encode()
    for case in ("read-only", "locked", "hard-link"):
        assert paths[case].read_bytes() == body, outputs[case]
        assert "leftunchanged" in outputs[case], outputs[case]
        assert [p.name for p in paths[case].parent.iterdir()] == [paths[case].name]
    assert paths["hidden"].read_bytes() == new, outputs["hidden"]
    assert paths["hidden"].stat().st_file_attributes & 2, "hidden attribute lost"
    assert (real / paths["junction"].name).read_bytes() == new, outputs["junction"]
    assert os.path.realpath(paths["junction"].parent) != str(paths["junction"].parent)


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e_ps1_profile_problem_never_stops_the_install(tmp_path: Path, shell_name: str) -> None:
    if not _IS_WINDOWS:
        pytest.skip("Windows permissions and drives")
    denied = _profiles(tmp_path, "denied")[0]
    denied.parent.mkdir(parents=True)
    body = f"{_OLD_FUNCTION}\r\n".encode()
    denied.write_bytes(body)
    acl = ["icacls", str(denied.parent)]
    subprocess.run([*acl, "/deny", "*S-1-1-0:(OI)(CI)(RD,RA,REA)"], check=True, capture_output=True)
    cases = ["no-documents", "no-drive", "denied", "last"]
    try:
        outputs = _run_profile_block(shell_name, tmp_path, cases, "Set-StrictMode -Version Latest")
    finally:
        subprocess.run([*acl, "/remove:d", "*S-1-1-0"], check=True, capture_output=True)

    for case in cases[:-1]:
        assert "WARNING" in outputs[case], outputs
    assert [p.name for p in denied.parent.iterdir()] == [denied.name]
    assert denied.read_bytes() == body
    # Reached after all three, and strict mode does not matter.
    assert _new_line(tmp_path).encode() in _profiles(tmp_path, "last")[0].read_bytes(), outputs


@pytest.mark.parametrize("move_back", [True, False])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e_ps1_profile_lost_in_a_failed_swap_is_put_back_or_named(
    tmp_path: Path, shell_name: str, move_back: bool
) -> None:
    profile = _profiles(tmp_path, "lost")[0]
    profile.parent.mkdir(parents=True)
    profile.write_bytes(f"$a = 1\r\n{_OLD_FUNCTION}\r\n".encode())
    function = _ps_function("Update-TgProfile")
    swap = "[System.IO.File]::Replace($temp, $Path, [NullString]::Value)"
    assert function.count(swap) == 1
    # What a half-finished ReplaceFile leaves behind; a folder of that name blocks the way back.
    block_path = "" if move_back else "[void][System.IO.Directory]::CreateDirectory($Path); "
    function = function.replace(
        swap, f"[System.IO.File]::Delete($Path); {block_path}throw 'swap failed'"
    )

    output = _run_profile_block(shell_name, tmp_path, ["lost"], function)["lost"]

    new = f"$a = 1\r\n{_new_line(tmp_path)}\r\n".encode()
    if move_back:
        assert profile.read_bytes() == new, output
        assert [p.name for p in profile.parent.iterdir()] == [profile.name]
    else:
        (copy,) = profile.parent.glob("*.tmp")
        assert copy.read_bytes() == new, output
        assert copy.name in output and "leftunchanged" not in output, output


# The user PATH: the stored text and registry type survive (`%JAVA_HOME%\bin` is not expanded).
_FAKE_ENVIRONMENT = r"""
$fake = [pscustomobject]@{ Names = [Collections.ArrayList]::new() }
$fake | Add-Member ScriptMethod ExpandEnvironmentVariables { param($text) [Environment]::ExpandEnvironmentVariables($text) }
# As .NET does it: reading expands, writing stores plain text.
$fake | Add-Member ScriptMethod GetEnvironmentVariable { param($name, $target) $testKey.GetValue($name) }
$fake | Add-Member ScriptMethod SetEnvironmentVariable {
    param($name, $value, $target)
    if ($name -eq 'Path') { $testKey.SetValue($name, $value, 'String') } else { $null = $this.Names.Add($name) }
}
"""


@pytest.mark.parametrize("shell_name", SHELLS)
@pytest.mark.parametrize(
    ("stored", "kind", "expected_kind"),
    [
        (r"%TG_TEST_JAVA%\bin;%TG_TEST_HOME%\managed;C:\plain", "ExpandString", "ExpandString"),
        (r"C:\plain;C:\other", "String", "String"),
        (r"C:\plain;%TG_TEST_JAVA%\bin", "String", "ExpandString"),
        (None, None, "String"),
        (r"%TG_TEST_HOME%\managed\;C:\plain", "ExpandString", "ExpandString"),
    ],
    ids=["expand-sz", "reg-sz", "reg-sz-with-variable", "absent", "trailing-backslash"],
)
def test_ps1_user_path_keeps_stored_text_and_type(
    tmp_path: Path, shell_name: str, stored: str | None, kind: str | None, expected_kind: str
) -> None:
    if not _IS_WINDOWS:
        pytest.skip("install.ps1 behaviour is Windows-only")
    subkey = rf"Software\tg-test-{uuid.uuid4().hex}"
    block = _block(
        "install.ps1",
        "    # Ensure user PATH resolves managed shims",
        "    # Ensure current process PATH resolves",
    )
    # REFUSE to touch the real user environment: every route to it must be redirected.
    block = block.replace("[Environment]::", "$fake.")
    block = block.replace('CreateSubKey("Environment")', f"CreateSubKey('{subkey}')")
    for forbidden in ("[Environment]", '"Environment"', "HKCU:", "HKEY_", "setx"):
        assert forbidden not in block, f"REFUSING TO RUN: {forbidden}"
    managed = rf"{tmp_path}\managed"
    # PowerShell alone touches the key: conftest refuses registry writes from Python.
    seed = f"$testKey.SetValue('Path', '{stored}', '{kind}')\n" if stored is not None else ""
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$env:TG_TEST_HOME = '{tmp_path}'\n$env:TG_TEST_JAVA = '{tmp_path}\\java'\n"
        f"$testKey = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('{subkey}')\n"
        f"try {{\n{seed}{_FAKE_ENVIRONMENT}\n$managedPathDirs = @('{managed}')\n{block}\n"
        "$raw = $testKey.GetValue('Path', '', 'DoNotExpandEnvironmentNames')\n"
        'Write-Output "RAW=$raw"\nWrite-Output "KIND=$($testKey.GetValueKind(\'Path\'))"\n'
        'Write-Output "SCAN=$userPath"\nWrite-Output "NOTIFIED=$($fake.Names.Count)"\n'
        "} finally {\n$testKey.Close()\n"
        f"[Microsoft.Win32.Registry]::CurrentUser.DeleteSubKeyTree('{subkey}')\n}}\n"
    )
    output = _run_ps(shell_name, script, tmp_path).splitlines()

    # An old entry that names the managed directory through a variable is not listed twice.
    old = (r"%TG_TEST_HOME%\managed", "%TG_TEST_HOME%\\managed\\")
    kept = [p for p in (stored or "").split(";") if p and p not in old]
    value = ";".join([managed, *kept])
    assert f"RAW={value}" in output
    assert f"KIND={expected_kind}" in output
    assert f"SCAN={value.replace('%TG_TEST_JAVA%', str(tmp_path / 'java'))}" in output
    assert "NOTIFIED=2" in output
