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
        "    # Remove unmanaged tensor-grep launchers from effective PATH entries",
        "    # 6. Add Alias to both PowerShell 7 and Windows PowerShell profiles.",
    )
    # REFUSE to run with the real Machine PATH: this block deletes what it finds there.
    machine_read = '[Environment]::GetEnvironmentVariable("Path", "Machine")'
    assert cleanup.count(machine_read) == 1
    cleanup = cleanup.replace(machine_read, "''")
    assert "[Environment]::" not in cleanup
    call = "Remove-StalePathLauncher `"
    assert cleanup.count(call) == 1
    fence = (
        "    foreach ($p in $effectivePathParts) {\n"
        f"        if (!$p.StartsWith('{tmp_path}', 'OrdinalIgnoreCase')) {{ throw \"REFUSING: $p\" }}\n"
        "    }\n"
    )
    stubs = (
        f"$frontdoorCmdPath = '{tmp_path}\\.tensor-grep\\bin\\tg.cmd'\n"
        f"$frontdoorPs1Path = '{tmp_path}\\.tensor-grep\\bin\\tg.ps1'\n"
        f"$frontdoorBashPath = '{tmp_path}\\.tensor-grep\\bin\\tg'\n"
        # A different case and a trailing separator must still match the skipped directory.
        f"$originalProcessPath = '{tmp_path}\\BIN\\;{tmp_path}\\{extra_path};{tmp_path}\\other'\n"
        f"$userPath = '{tmp_path}\\.local\\bin;{tmp_path}\\bin'\n"
    )
    functions = "\n".join(
        _ps_function(name)
        for name in (
            "Resolve-LinkedDirectory",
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
    control = tmp_path / "other" / "tg.cmd"
    control.parent.mkdir()
    control.write_bytes(ANSWERS_AS_TG)

    output = _run_ps_shim_loop(shell_name, tmp_path, tail=_ps_cleanup_tail(tmp_path))

    assert {p.name: p.read_bytes() for p in shim_dir.iterdir()} == before, output
    # Positive control: the cleanup really ran and still removes a launcher elsewhere on PATH.
    assert not control.exists(), output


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


def _volume_path(path: Path) -> str:
    import ctypes

    buffer = ctypes.create_unicode_buffer(64)
    assert ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(path.anchor, buffer, 64)
    return buffer.value + str(path)[len(path.anchor) :]


@pytest.mark.parametrize("layout", ["junction-on-path", "shim-dir-is-junction", "volume-junction"])
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_cleanup_sees_through_junctions(
    tmp_path: Path, shell_name: str, layout: str
) -> None:
    if not _IS_WINDOWS:
        pytest.skip("junctions are Windows-only")
    shim_dir = tmp_path / "bin"
    if layout != "shim-dir-is-junction":
        link, target, extra = tmp_path / "alias", shim_dir, "alias"
    else:
        link, target, extra = shim_dir, tmp_path / "realbin", "realbin"
    target.mkdir()
    destination = str(target)
    if layout == "volume-junction":
        # PowerShell reports this target as Volume{GUID}\..., without the \\?\ prefix.
        destination = _volume_path(target)
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), destination],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
    )
    (shim_dir / "tg.cmd").write_bytes(ANSWERS_AS_TG)

    output = _run_ps_shim_loop(shell_name, tmp_path, tail=_ps_cleanup_tail(tmp_path, extra))

    assert (shim_dir / "tg.cmd").read_bytes() == ANSWERS_AS_TG, output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_skipped_dir_on_a_network_path(tmp_path: Path, shell_name: str) -> None:
    if not _IS_WINDOWS:
        pytest.skip("UNC paths are Windows-only")
    home = Path(f"\\\\localhost\\{tmp_path.drive[0]}$" + str(tmp_path)[len(tmp_path.drive) :])
    if not home.is_dir():
        pytest.skip(f"admin share is unreachable, UNC home not exercised: {home}")
    wrapper = home / "bin" / "tg.cmd"
    wrapper.parent.mkdir()
    wrapper.write_bytes(ANSWERS_AS_TG)
    (home / "other").mkdir()

    # _run_ps asserts exit code 0: an exception here aborts the installer half way.
    output = _run_ps_shim_loop(shell_name, home, tail=_ps_cleanup_tail(home))

    assert wrapper.read_bytes() == ANSWERS_AS_TG, output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_link_resolution_stops_at_a_share_root(tmp_path: Path, shell_name: str) -> None:
    # No admin share needed: walking the components of a missing UNC path never opens it.
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + _ps_function("Resolve-LinkedDirectory")
        + "\nResolve-LinkedDirectory -Path '\\\\localhost\\no-such-share\\bin'\n"
    )

    output = _run_ps(shell_name, script, tmp_path)

    assert "\\\\localhost\\no-such-share\\bin" in output, output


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


MOUNTVOL_FAILURES = {
    "throws": "function mountvol { throw \"Program 'mountvol.exe' failed to run: x\" }\n",
    "not-found": "function mountvol { & 'mountvol-is-not-installed' }\n",
    "prints-nothing": "function mountvol { }\n",
}


@pytest.mark.parametrize("failure", list(MOUNTVOL_FAILURES))
@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_failing_mountvol_neither_aborts_nor_deletes(
    tmp_path: Path, shell_name: str, failure: str
) -> None:
    if not _IS_WINDOWS:
        pytest.skip("junctions are Windows-only")
    shim_dir = tmp_path / "bin"
    target = tmp_path / "realbin"
    target.mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(shim_dir), _volume_path(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
    )
    (shim_dir / "tg.cmd").write_bytes(ANSWERS_AS_TG)

    # A second route to the same directory, which cannot be matched without mountvol.
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(tmp_path / "alias"), str(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
    )

    output = _run_ps_shim_loop(
        shell_name,
        tmp_path,
        extra=MOUNTVOL_FAILURES[failure],
        tail=_ps_cleanup_tail(tmp_path, "alias"),
    )

    assert (shim_dir / "tg.cmd").read_bytes() == ANSWERS_AS_TG, output
    assert "Skippingstale-launchercleanup" in "".join(output.split()), output


@pytest.mark.parametrize("shell_name", SHELLS)
def test_c20_e01_ps1_silent_mountvol_leaves_the_link_unresolved(
    tmp_path: Path, shell_name: str
) -> None:
    if not _IS_WINDOWS:
        pytest.skip("junctions are Windows-only")
    link, target = tmp_path / "bin", tmp_path / "realbin"
    target.mkdir()
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), _volume_path(target)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=30,
    )
    script = (
        "$ErrorActionPreference = 'Stop'\n"
        + _ps_function("Resolve-LinkedDirectory")
        + "\n"
        + MOUNTVOL_FAILURES["prints-nothing"]
        + f"Resolve-LinkedDirectory -Path '{link}'\n"
    )

    output = _run_ps(shell_name, script, tmp_path)

    assert "Volume{" in output, output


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
