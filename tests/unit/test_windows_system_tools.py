"""tg runs ``icacls``, ``cmd`` and ``taskkill`` from the Windows system directory only.

The stand-in programs only append to a marker file inside ``tmp_path``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import session_daemon
from tensor_grep.io import executable_paths

_SRC = Path(__file__).resolve().parents[2] / "src"
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows system programs")

_STUB_CS = """
class P {
    static int Main() {
        var marker = System.Environment.GetEnvironmentVariable("TG_TEST_MARKER");
        System.IO.File.AppendAllText(marker, "ran");
        return 1;
    }
}
"""


def _system32() -> Path:
    return Path(os.environ["SystemRoot"]) / "System32"


@pytest.fixture(scope="module")
def planted(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A directory holding stand-in ``icacls.exe``, ``cmd.exe`` and ``taskkill.exe``."""
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        pytest.skip("no C# compiler to build stand-in programs")
    build = tmp_path_factory.mktemp("planted")
    (build / "stub.cs").write_text(_STUB_CS, encoding="utf-8")
    subprocess.run(
        [str(compiler), "/nologo", "/out:icacls.exe", "stub.cs"],
        cwd=build,
        check=True,
        capture_output=True,
        timeout=60,
    )
    for name in ("cmd.exe", "taskkill.exe"):
        shutil.copy(build / "icacls.exe", build / name)
    return build


def _run_in(cwd: Path, code: str, *args: str, path: str, marker: Path) -> str:
    """Run ``code`` in a fresh interpreter whose cwd and PATH the program search consults."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() not in {"NODEFAULTCURRENTDIRECTORYINEXEPATH", "PATH"}
    }
    env.update(PATH=path, PYTHONPATH=str(_SRC), TG_TEST_MARKER=str(marker))
    completed = subprocess.run(
        [sys.executable, "-c", code, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


_WRITE_METADATA = """
import pathlib, sys
from tensor_grep.cli import session_daemon

root = pathlib.Path(sys.argv[1]).resolve()
session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})
print(session_daemon._daemon_metadata_path(root))
"""


@windows_only
@pytest.mark.parametrize("cwd_kind", ["planted", "system32"])
def test_daemon_token_is_locked_down_whatever_path_and_cwd_hold(
    tmp_path: Path, planted: Path, cwd_kind: str
) -> None:
    marker = tmp_path / "marker"
    cwd = planted if cwd_kind == "planted" else _system32()

    output = _run_in(cwd, _WRITE_METADATA, str(tmp_path), path=str(planted), marker=marker)

    assert not marker.exists()
    metadata = output.splitlines()[-1]
    acl = subprocess.run(
        [str(_system32() / "icacls.exe"), metadata], capture_output=True, text=True, check=True
    ).stdout
    entries = [line for line in acl.replace(metadata, "").splitlines() if ":(" in line]
    assert len(entries) == 1 and "(I)" not in entries[0], acl
    assert os.environ["USERNAME"].lower() in entries[0].lower(), acl


_RUN_SHIM = """
import subprocess, sys
from tensor_grep.cli.lsp_provider_setup import wrap_windows_batch_command

print(subprocess.run(wrap_windows_batch_command([sys.argv[1]]), capture_output=True, text=True).stdout)
"""


@windows_only
def test_batch_shim_runs_under_the_system_cmd(tmp_path: Path, planted: Path) -> None:
    shim = tmp_path / "shim.cmd"
    shim.write_text("@echo shim-ran\n", encoding="utf-8")
    marker = tmp_path / "marker"

    output = _run_in(planted, _RUN_SHIM, str(shim), path=str(planted), marker=marker)

    assert "shim-ran" in output
    assert not marker.exists()


# psutil is hidden so that the ``taskkill`` fallback is the code that runs.
_TERMINATE = """
import subprocess, sys
sys.modules["psutil"] = None
from tensor_grep.cli import dogfood

sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
dogfood._terminate_process_tree(sleeper.pid)
print("exited", sleeper.wait(timeout=20))
"""


@windows_only
def test_process_tree_is_ended_by_the_system_taskkill(tmp_path: Path, planted: Path) -> None:
    marker = tmp_path / "marker"

    output = _run_in(planted, _TERMINATE, path=str(planted), marker=marker)

    assert "exited" in output
    assert not marker.exists()


@windows_only
def test_system_executable_ignores_environment_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = executable_paths.system_executable("icacls.exe")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("windir", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    assert Path(expected).is_absolute() and Path(expected).is_file()
    assert executable_paths.system_executable("icacls.exe") == expected
    with pytest.raises(FileNotFoundError):
        executable_paths.system_executable("tg-no-such-program.exe")


@windows_only
def test_missing_icacls_fails_the_metadata_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(name: str) -> str:
        raise FileNotFoundError(f"system program not found: {name}")

    monkeypatch.setattr(session_daemon, "system_executable", missing)
    root = tmp_path.resolve()

    with pytest.raises(FileNotFoundError, match="icacls"):
        session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})

    metadata = session_daemon._daemon_metadata_path(root)
    assert not metadata.exists() and list(metadata.parent.glob("*.tmp")) == []


@windows_only
def test_failed_icacls_warns_and_still_writes_the_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[list[str]] = []

    def failing(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 5, b"", b"")

    monkeypatch.setattr(session_daemon.subprocess, "run", failing)
    root = tmp_path.resolve()

    with caplog.at_level(logging.WARNING):
        session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})

    assert calls and os.path.normcase(calls[0][0]) == os.path.normcase(_system32() / "icacls.exe")
    written = session_daemon._daemon_metadata_path(root).read_text(encoding="utf-8")
    assert json.loads(written)["token"] == "t"
    assert "could not restrict access" in caplog.text
