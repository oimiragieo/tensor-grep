"""The Python fallback of an installed launcher imports the installed tg, not the current folder."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
# The options between the interpreter and `-m tensor_grep` on a launcher's fallback line.
_FALLBACK = re.compile(
    r'^(?:exec|\s*&) \S*(?:[Pp]ython|PYTHON|tgPythonExe)"?((?: \S+)*?) -m tensor_grep '
)


# The options between the interpreter and the bridge script in the cmd launchers.
_BRIDGE = re.compile(
    r'"%TG_SIDECAR_PYTHON%"((?: \S+)*?) "%TG_CMD_BRIDGE%"|\$pythonExe`"((?: \S+)*?) `"\$bridgePath'
)


def _fallback_options() -> list[tuple[str, list[str]]]:
    return [
        (f"{name}:{number}", match.group(1).split())
        for name in ("install.ps1", "install.sh")
        for number, line in enumerate(
            (_SCRIPTS / name).read_text(encoding="utf-8").splitlines(), start=1
        )
        if (match := _FALLBACK.match(line))
    ]


def test_every_launcher_fallback_is_found() -> None:
    names = [where.split(":")[0] for where, _ in _fallback_options()]
    assert names == ["install.ps1", "install.ps1", "install.sh"]


def _bridge_options() -> list[list[str]]:
    # CI tests the launcher that the second script writes, so it must match the shipped ones.
    return [
        (match.group(1) or match.group(2) or "").split()
        for name in ("install.ps1", "stage_windows_ci_launchers.ps1")
        for match in _BRIDGE.finditer((_SCRIPTS / name).read_text(encoding="utf-8"))
    ]


def test_every_bridge_launcher_is_found() -> None:
    assert len(_bridge_options()) == 3


def _run_beside_a_local_copy(
    arguments: list[str], folder: Path, pythonpath: str | None, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    package = folder / "tensor_grep"
    package.mkdir()
    (package / "__init__.py").write_text("raise SystemExit('local copy')\n", encoding="utf-8")
    env = {**os.environ, **extra_env}
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=folder,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )


# An empty PYTHONPATH entry means the current folder.
_PYTHONPATHS = [None, os.pathsep + "missing-folder"]


@pytest.mark.parametrize("pythonpath", _PYTHONPATHS)
@pytest.mark.parametrize(("where", "options"), _fallback_options())
def test_launcher_fallback_ignores_modules_in_the_current_folder(
    where: str, options: list[str], pythonpath: str | None, tmp_path: Path
) -> None:
    result = _run_beside_a_local_copy(
        [*options, "-m", "tensor_grep", "--version"], tmp_path, pythonpath
    )

    assert result.returncode == 0, f"{where}: {result.stderr}"
    assert "local copy" not in result.stderr


@pytest.mark.parametrize("pythonpath", _PYTHONPATHS)
@pytest.mark.parametrize("options", _bridge_options())
def test_cmd_bridge_ignores_modules_in_the_current_folder(
    options: list[str], pythonpath: str | None, tmp_path: Path
) -> None:
    installer = (_SCRIPTS / "install.ps1").read_text(encoding="utf-8")
    source = installer.split("$cmdArgvBridgeContent = @'\n", 1)[1].split("\n'@", 1)[0]
    bridge = tmp_path / "bin" / "tg-cmd-bridge.py"
    bridge.parent.mkdir()
    bridge.write_text(source, encoding="utf-8")
    folder = tmp_path / "repo"
    folder.mkdir()

    result = _run_beside_a_local_copy(
        [*options, str(bridge)],
        folder,
        pythonpath,
        TG_NATIVE_TG_BINARY="",
        TG_CMD_SHIM_ARGC="1",
        TG_CMD_SHIM_ARG_1="--version",
    )

    assert result.returncode == 0, result.stderr
    assert "local copy" not in result.stderr
