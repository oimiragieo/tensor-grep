"""Without a native tg, no launcher may name a missing one, or the Python fallback won't search.

An earlier launcher in the same shell can leave a stale value behind. A tg the user chose stays.
"""

import os
import re
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
_INSTALL_PS1 = (_SCRIPTS / "install.ps1").read_text(encoding="utf-8")
_PACKAGE = "import os; print('python', os.environ.get('TG_NATIVE_TG_BINARY', 'unset'))"


def _between(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


def _install_package(site: Path) -> None:
    package = site / "tensor_grep"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "__main__.py").write_text(_PACKAGE, encoding="utf-8")


def _run(command: list[str], tmp_path: Path, **extra_env: str) -> str:
    result = subprocess.run(
        command,
        env={**os.environ, "TG_NATIVE_TG_BINARY": str(tmp_path / "gone" / "tg.exe"), **extra_env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _own_tg(tmp_path: Path) -> dict[str, str]:
    own = tmp_path / "own-tg"
    own.touch()
    return {"TG_NATIVE_TG_BINARY": str(own)}


def test_cmd_bridge_names_no_missing_native_tg(tmp_path: Path) -> None:
    bridge = tmp_path / "tg-cmd-bridge.py"
    source = _between(_INSTALL_PS1, "$cmdArgvBridgeContent = @'\n", "\n'@")
    bridge.write_text(source, encoding="utf-8")
    _install_package(tmp_path / "site")

    output = _run([sys.executable, str(bridge)], tmp_path, PYTHONPATH=str(tmp_path / "site"))

    assert output == "python unset"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell launcher")
@pytest.mark.parametrize("own_tg", [False, True])
def test_powershell_launcher_names_no_missing_native_tg(tmp_path: Path, own_tg: bool) -> None:
    source = _between(_INSTALL_PS1, '$frontdoorPs1Content = @"\n', '\n"@')
    source = re.sub(r"(?<!`)\$nativeFrontdoor\w+", "cpu", source).replace("`$", "$")
    launcher = tmp_path / "bin" / "tg.ps1"
    launcher.parent.mkdir()
    launcher.write_text(source, encoding="utf-8")
    venv.create(tmp_path / ".venv", with_pip=False)
    _install_package(tmp_path / ".venv" / "Lib" / "site-packages")
    shell = shutil.which("pwsh") or shutil.which("powershell")
    assert shell is not None

    own = _own_tg(tmp_path) if own_tg else {}
    output = _run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(launcher)], tmp_path, **own
    )

    assert output == f"python {own.get('TG_NATIVE_TG_BINARY', 'unset')}"


def _windows_bash_launcher(root: Path) -> str:
    source = _between(_INSTALL_PS1, '$frontdoorBashContent = @"\n', '\n"@')
    source = re.sub(r"(?<!`)\$(msys|wsl)InstallDir", root.as_posix(), source)
    return re.sub(r"(?<!`)\$nativeFrontdoor\w+", "cpu", source).replace("`$", "$")


def _posix_launcher(root: Path) -> str:
    install_sh = (_SCRIPTS / "install.sh").read_text(encoding="utf-8")
    source = _between(install_sh, 'cat > "$STAGING_INSTALL_DIR/bin/tg" << EOF\n', "\nEOF")
    for name, value in (("INSTALL_DIR", f"{root}"), ("NATIVE_BINARY", f"{root}/bin/tg.exe")):
        source = re.sub(rf"(?<!\\)\${name}\b", value, source)
    return re.sub(r"(?<!\\)\$TG_NATIVE_FRONTDOOR\w+", "cpu", source).replace("\\$", "$")


@pytest.mark.skipif(sys.platform == "win32", reason="runs stand-in programs that are scripts")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    ("render", "python"),
    [
        (_windows_bash_launcher, ".venv/Scripts/python.exe"),
        (_posix_launcher, ".venv/bin/python"),
    ],
)
def test_bash_launchers_name_only_an_existing_native_tg(
    render, python: str, native: bool, tmp_path: Path
) -> None:
    launcher = tmp_path / "tg"
    launcher.write_text(render(tmp_path), encoding="utf-8")
    programs = {python: "python", **({"bin/tg.exe": "native"} if native else {})}
    for path, label in programs.items():
        program = tmp_path / path
        program.parent.mkdir(parents=True)
        script = f'#!/bin/sh\necho "{label} ${{TG_NATIVE_TG_BINARY-unset}}"\n'
        program.write_text(script, encoding="utf-8")
        program.chmod(0o755)

    own = _own_tg(tmp_path)
    kept = f"python {own['TG_NATIVE_TG_BINARY']}"
    for extra, fallback in (({}, "python unset"), (own, kept)):
        output = _run(["bash", str(launcher)], tmp_path, **extra)
        assert output == (f"native {tmp_path}/bin/tg.exe" if native else fallback)
