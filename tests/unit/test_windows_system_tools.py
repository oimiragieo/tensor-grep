"""tg runs ``cmd`` and ``taskkill`` from the Windows system directory only, and restricts the
daemon token file itself, without running a program.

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
from tensor_grep.cli.routers import state
from tensor_grep.io import executable_paths, windows_publication, winsec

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


def _fail_lockdown(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(path: Path, *, restrict_to_sid: str) -> int:
        raise OSError("access is denied")

    monkeypatch.setattr(windows_publication, "open_temporary", denied)


@windows_only
def test_failed_lockdown_warns_and_still_writes_the_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _fail_lockdown(monkeypatch)
    root = tmp_path.resolve()

    with caplog.at_level(logging.WARNING):
        session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})

    written = json.loads(session_daemon._daemon_metadata_path(root).read_text(encoding="utf-8"))
    assert written["token"] == "t" and "access is denied" in written["acl_warning"]
    assert "could not restrict access" in caplog.text


@windows_only
def test_unidentified_user_creates_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(winsec, "current_user_sid", lambda: None)

    made = session_daemon._create_private_file(tmp_path / "token.tmp")

    assert made == (None, "the current user could not be identified")
    assert list(tmp_path.iterdir()) == []


def _unreadable_access_list(_handle: int) -> None:
    raise OSError("the access list could not be read")


@windows_only
@pytest.mark.parametrize(
    "read_back",
    [
        # What a file system without access lists answers: creation succeeds, nothing is kept.
        lambda _handle: ("S-1-1-0", [("NULL-DACL", 0xFFFFFFFF)]),
        _unreadable_access_list,
    ],
    ids=["none kept", "unreadable"],
)
def test_access_list_that_did_not_take_effect_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    read_back: object,
) -> None:
    monkeypatch.setattr(winsec, "owner_and_dacl_entries", read_back)
    root = tmp_path.resolve()

    with caplog.at_level(logging.WARNING):
        session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})

    written = json.loads(session_daemon._daemon_metadata_path(root).read_text(encoding="utf-8"))
    assert written["token"] == "t" and "did not take effect" in written["acl_warning"]
    assert "could not restrict access" in caplog.text


@windows_only
def test_failed_lockdown_is_reported_by_daemon_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fail_lockdown(monkeypatch)
    root = tmp_path.resolve()
    # What the daemon process writes is all the ``start`` process gets to see of it.
    session_daemon._write_daemon_metadata(
        root, {"token": "t", "port": 1, "pid": 2, "started_at": "now"}
    )
    written = session_daemon._daemon_metadata_path(root).read_text(encoding="utf-8")
    monkeypatch.setattr(session_daemon, "_probe_daemon", lambda _root: json.loads(written))

    result = session_daemon.start_session_daemon(str(root))

    assert "could not restrict access" in result["warning"]
    assert "access is denied" in result["warning"]
    state.session_daemon_start(str(root), json_output=False)
    assert f"warning: {result['warning']}" in capsys.readouterr().err


def _entries(path: Path) -> list[str]:
    handle = winsec.open_no_follow(str(path), share=7)
    try:
        details = winsec.owner_and_dacl_entries(handle)
    finally:
        winsec.close_handle(handle)
    assert details is not None
    return [sid for sid, _mask in details[1]]


def _grant(target: Path, entry: str) -> None:
    icacls = str(_system32() / "icacls.exe")
    subprocess.run([icacls, str(target), "/grant", entry], capture_output=True, check=True)


def _folder_everyone_can_read(root: Path) -> Path:
    metadata = session_daemon._daemon_metadata_path(root)
    metadata.parent.mkdir(parents=True, exist_ok=True)
    _grant(metadata.parent, "*S-1-1-0:(OI)(CI)R")
    return metadata


@windows_only
def test_token_file_is_private_from_the_moment_it_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Windows checks access when a file is opened, so the list has to be there at creation.
    root = tmp_path.resolve()
    _folder_everyone_can_read(root)
    at_creation: list[list[str]] = []

    def watching(create):
        def created(path, *args, **kwargs):
            result = create(path, *args, **kwargs)
            if Path(path).name.startswith(".daemon.json.") and str(path).endswith(".tmp"):
                at_creation.append(_entries(Path(path)))
            return result

        return created

    # Both ways of creating it pass through to the real call.
    monkeypatch.setattr(os, "open", watching(os.open))
    monkeypatch.setattr(
        windows_publication, "open_temporary", watching(windows_publication.open_temporary)
    )

    session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})

    assert at_creation == [[winsec.current_user_sid()]]


@windows_only
def test_published_token_file_has_one_entry_when_it_replaces_a_readable_one(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    metadata = _folder_everyone_can_read(root)
    metadata.write_text("{}", encoding="utf-8")
    _grant(metadata, "*S-1-1-0:R")

    session_daemon._write_daemon_metadata(root, {"token": "t", "version": 1})

    assert _entries(metadata) == [winsec.current_user_sid()]
