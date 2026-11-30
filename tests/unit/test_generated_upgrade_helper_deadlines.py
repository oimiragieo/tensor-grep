from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import main as cli_main
from tensor_grep.cli import (
    managed_runtime_candidate,
    native_download_stream,
    process_containment,
    runtime_paths,
)
from tensor_grep.cli.main import app
from tensor_grep.cli.pip_isolation import is_config_blind_pip_command
from tests.unit.test_cli_modes_shared import (
    _allow_native_frontdoor_checksum,
    _patch_doctor_capture_probe,
)

pytestmark = pytest.mark.skipif(
    os.name != "nt",
    reason="Windows scheduled-upgrade helper requires Windows",
)


def _isolated_helper_fixture(
    tmp_path: Path,
    blocked_worker: Path,
    version: str = "9.8.7",
    *,
    identity_checks: bool = False,
) -> tuple[dict[str, str], Path, Path]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"PYTHONHOME", "PYTHONPATH"}
    }
    user_base = tmp_path / "helper-userbase"
    env["PYTHONUSERBASE"] = str(user_base)
    user_site = Path(
        subprocess.run(
            [sys._base_executable, "-P", "-c", "import site; print(site.getusersitepackages())"],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        ).stdout.strip()
    )
    source = tmp_path / "editable-source"
    cli = source / "tensor_grep" / "cli"
    cli.mkdir(parents=True)
    (source / "tensor_grep" / "__init__.py").write_text("", encoding="utf-8")
    (cli / "__init__.py").write_text("", encoding="utf-8")
    stream_path = Path(native_download_stream.__file__).resolve()
    (cli / "native_download_stream.py").write_text(
        "import importlib.util\n"
        "from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('fixture_stream', {str(stream_path)!r})\n"
        "assert spec is not None and spec.loader is not None\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        f"module._worker_path = lambda: Path({str(blocked_worker)!r})\n"
        "download_bytes = module.download_bytes\n"
        "isolated_subprocess_environment = module.isolated_subprocess_environment\n",
        encoding="utf-8",
    )
    (cli / "process_containment.py").write_text(
        Path(process_containment.__file__).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    if identity_checks:
        launcher_source = (
            "import helper_dependency\n"
            "from pathlib import Path\n"
            "def _capture_windows_write_target(path, **kwargs):\n"
            "    path = Path(path); parent = path.parent.stat(); info = path.stat() "
            "if path.exists() else None\n"
            "    return {'path': str(path), 'parent_identity': [parent.st_dev, parent.st_ino], "
            "'file_identity': [info.st_dev, info.st_ino] if info else None, "
            "'size': info.st_size if info else None}\n"
            "def _verify(target):\n"
            "    if _capture_windows_write_target(target['path']) != target: "
            "raise OSError('target changed')\n"
            "def _publish_windows_bridge_targets(*args, **kwargs):\n"
            "    raise AssertionError('unexpected bridge publication')\n"
            "def _publish_windows_native_state(*args, **kwargs):\n"
            "    raise AssertionError('unexpected native publication')\n"
            "def _publish_windows_write_target(target, data, **_kwargs):\n"
            "    _verify(target); path = Path(target['path']); path.write_bytes(data); "
            "info = path.stat(); identity = (info.st_dev, info.st_ino)\n"
            "    if _kwargs.get('refresh_authorization'): "
            "target.update(file_identity=list(identity), size=len(data))\n"
            "    return identity\n"
            "def _read_captured_windows_target(target):\n"
            "    _verify(target); return Path(target['path']).read_bytes()\n"
            "def _unlink_captured_windows_target(target):\n"
            "    _verify(target); Path(target['path']).unlink()\n"
        )
    else:
        launcher_source = (
            "import helper_dependency\n"
            "from pathlib import Path\n"
            "def _capture_windows_write_target(path, **kwargs):\n"
            "    return {'path': str(path), 'parent_identity': [1, 1], "
            "'file_identity': None, 'size': None}\n"
            "def _publish_windows_bridge_targets(*args, **kwargs):\n"
            "    raise AssertionError('unexpected bridge publication')\n"
            "def _publish_windows_native_state(*args, **kwargs):\n"
            "    raise AssertionError('unexpected native publication')\n"
            "def _publish_windows_write_target(target, data, **_kwargs):\n"
            "    path = Path(target['path']); path.parent.mkdir(parents=True, exist_ok=True)\n"
            "    path.write_bytes(data)\n"
            "    if _kwargs.get('refresh_authorization'): "
            "target.update(file_identity=[1, 1], size=len(data))\n"
            "    return (1, 1)\n"
            "def _read_captured_windows_target(target): return Path(target['path']).read_bytes()\n"
            "def _unlink_captured_windows_target(target): "
            "Path(target['path']).unlink(missing_ok=True)\n"
        )
    (cli / "windows_launcher.py").write_text(launcher_source, encoding="utf-8")
    (cli / "session_daemon_winsec.py").write_text(
        "def open_process(_pid): return None\n"
        "def wait_process(_handle, _timeout_ms): return True\n"
        "def close_handle(_handle): pass\n",
        encoding="utf-8",
    )
    (cli / "native_frontdoor.py").write_text(
        f"def _native_tg_version_from_verified_bytes(_data, _path):\n    return 'tg {version}'\n",
        encoding="utf-8",
    )
    (cli / "session_daemon.py").write_text(
        "import os\n"
        "def start_session_daemon(root):\n"
        "    return {'running': True, 'root': root, 'pid': os.getpid(), "
        "'host': '127.0.0.1', 'port': 1}\n",
        encoding="utf-8",
    )
    (source / "helper_dependency.py").write_text("VALUE = 'trusted-root'\n", encoding="utf-8")
    metadata = source / f"tensor_grep-{version}.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: tensor-grep\nVersion: {version}\n",
        encoding="utf-8",
    )
    marker = tmp_path / "user-site-pth-executed"
    user_site.mkdir(parents=True)
    (user_site / "hostile.pth").write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )
    return env, source, marker


def _run_blocked_helper(
    command: list[str], *, env: dict[str, str], cwd: Path, log_path: Path
) -> subprocess.CompletedProcess[str]:
    command[0] = sys._base_executable
    command[3] = command[3].replace("time.monotonic() + 120.0", "time.monotonic() + 2.0")
    started = time.monotonic()
    completed = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True)
    assert time.monotonic() - started < 6.0
    assert completed.returncode == 1, completed.stderr
    assert log_path.exists(), completed.stderr
    failure = log_path.read_text(encoding="utf-8").lower()
    assert "deadline" in failure or "could not be stopped" in failure
    return completed


def _capture_scheduled_self_upgrade_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, native_exists: bool
) -> tuple[list[str], Path]:
    real_run = subprocess.run
    real_popen = subprocess.Popen
    real_python = sys.executable
    fake_python = tmp_path / ".tensor-grep" / ".venv" / "Scripts" / "python.exe"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("", encoding="utf-8")
    native = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    native.parent.mkdir(parents=True)
    if native_exists:
        native.write_bytes(b"scheduled-native")
    trusted_uv = tmp_path / "tools" / "uv.exe"
    trusted_uv.parent.mkdir()
    trusted_uv.write_text("", encoding="utf-8")
    calls: list[list[str]] = []
    locked = subprocess.CalledProcessError(1, ["upgrade"], stderr="being used by another process")

    def fake_run(command: list[object], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        rendered = [str(part) for part in command]
        if Path(rendered[0]).stem == "uv" or is_config_blind_pip_command(rendered):
            raise locked
        raise AssertionError(rendered)

    class FakePopen:
        def __init__(self, command: list[object], **_kwargs: object) -> None:
            calls.append([str(part) for part in command])

    monkeypatch.setattr(
        runtime_paths,
        "resolve_executable_path",
        lambda name: str(trusted_uv) if name == "uv" else None,
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "managed_windows_install_root",
        lambda _path: None,
    )
    monkeypatch.setattr(cli_main, "_managed_native_frontdoor_path_from_env", lambda: native)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("tensor_grep.cli.process_containment.run_contained_command", fake_run)
    _patch_doctor_capture_probe(monkeypatch)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "9.8.6")
    monkeypatch.setattr(cli_main, "_latest_pypi_tensor_grep_version", lambda: "9.8.7")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    _allow_native_frontdoor_checksum(monkeypatch)

    result = CliRunner().invoke(app, ["upgrade"])

    monkeypatch.setattr(subprocess, "run", real_run)
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    monkeypatch.setattr(sys, "executable", real_python)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    command = calls[0]
    assert Path(command[9]) == native
    return command, native


def _capture_scheduled_native_refresh_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[str], dict[str, object], object]:
    real_popen = subprocess.Popen
    native = tmp_path / "tg.exe"
    native.write_bytes(b"old")
    calls: list[tuple[list[str], dict[str, object]]] = []

    class FakePopen:
        def __init__(self, command: list[object], **kwargs: object) -> None:
            calls.append(([str(part) for part in command], kwargs))

    candidate = cli_main._NativeFrontdoorAssetCandidate(flavor="cpu", asset_name="tg.exe")
    monkeypatch.setattr(cli_main, "_fetch_native_frontdoor_checksums", lambda _version: "fixture")
    monkeypatch.setattr(
        cli_main,
        "_native_frontdoor_download_candidates",
        lambda _version: [(candidate, "unused")],
    )
    monkeypatch.setattr(cli_main, "_expected_asset_sha256", lambda *_args: "0" * 64)
    monkeypatch.setattr(cli_main.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "hostile-env"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "hostile-env"))

    cli_main._schedule_windows_native_frontdoor_refresh(native, "9.8.7")

    assert len(calls) == 1
    command, kwargs = calls[0]
    return command, kwargs, real_popen


def test_native_refresh_generated_helper_bounds_blocked_open_and_uses_editable_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command, kwargs, real_popen = _capture_scheduled_native_refresh_command(tmp_path, monkeypatch)
    assert command[1:3] == ["-I", "-c"]
    assert "PYTHONPATH" not in kwargs["env"]
    assert "PYTHONHOME" not in kwargs["env"]
    assert "PYTHONUSERBASE" not in kwargs["env"]
    assert set(kwargs["env"]) <= {"PATH", "SystemRoot", "WINDIR"}
    blocked_worker = tmp_path / "blocked-worker.py"
    blocked_worker.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    run_env, trusted_root, marker = _isolated_helper_fixture(tmp_path, blocked_worker)
    command[4] = str(trusted_root)
    hostile = tmp_path / "hostile-cwd"
    (hostile / "tensor_grep").mkdir(parents=True)
    (hostile / "tensor_grep" / "__init__.py").write_text(
        "raise RuntimeError('cwd shadow imported')\n", encoding="utf-8"
    )
    (hostile / "powershell.exe").write_bytes(b"repo-planted-shell")
    run_env["PATH"] = str(hostile)
    assert "powershell" not in command[3].lower()
    log_path = tmp_path / "native-helper.log"
    command[5:12] = [
        "99999999",
        str(log_path),
        str(tmp_path / "scheduled-native.exe"),
        "9.8.7",
        json.dumps([{"url": "unused", "flavor": "cpu", "sha256": "0" * 64}]),
        "[]",
        json.dumps({
            "native": {"path": str(tmp_path / "scheduled-native.exe")},
            "metadata": {"path": str(tmp_path / "metadata.json")},
            "staging": {"path": str(tmp_path / "staging.exe")},
            "log": {"path": str(log_path)},
        }),
    ]
    _run_blocked_helper(command, env=run_env, cwd=hostile, log_path=log_path)
    assert not marker.exists()


def test_native_refresh_generated_helper_cleans_staging_when_private_probe_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command, _kwargs, real_popen = _capture_scheduled_native_refresh_command(tmp_path, monkeypatch)
    worker = tmp_path / "payload-worker.py"
    payload = b"checksum-valid-native"
    worker.write_text(
        f"import sys\nsys.stdout.buffer.write({payload!r})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    run_env, trusted_root, marker = _isolated_helper_fixture(tmp_path, worker)
    (trusted_root / "tensor_grep" / "cli" / "native_frontdoor.py").write_text(
        "def _native_tg_version_from_verified_bytes(_data, _path):\n"
        "    raise TimeoutError('native refresh exceeded its deadline')\n",
        encoding="utf-8",
    )
    command[4] = str(trusted_root)
    log_path = tmp_path / "hung-version.log"
    native_path = tmp_path / "hung-version-native.exe"
    staging_path = tmp_path / "hung-version-staging.exe"
    command[5:12] = [
        "99999999",
        str(log_path),
        str(native_path),
        "9.8.7",
        json.dumps([
            {
                "url": "unused",
                "flavor": "cpu",
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        ]),
        "[]",
        json.dumps({
            "native": {"path": str(native_path)},
            "metadata": {"path": str(tmp_path / "hung-version-metadata.json")},
            "staging": {"path": str(staging_path)},
            "log": {"path": str(log_path)},
        }),
    ]
    command[0] = sys._base_executable
    command[3] = command[3].replace("time.monotonic() + 120.0", "time.monotonic() + 2.0")

    started = time.monotonic()
    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert time.monotonic() - started < 6.0
    assert completed.returncode == 1, completed.stderr
    assert "deadline" in log_path.read_text(encoding="utf-8").lower()
    assert not staging_path.exists()
    assert not native_path.exists()
    assert not marker.exists()


def test_self_upgrade_generated_helper_bounds_blocked_open_and_uses_editable_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run = subprocess.run
    real_popen = subprocess.Popen
    fake_python = tmp_path / "venv" / "Scripts" / "python.exe"
    fake_python.parent.mkdir(parents=True)
    fake_python.write_text("", encoding="utf-8")
    trusted_uv = tmp_path / "tools" / "uv.exe"
    trusted_uv.parent.mkdir()
    trusted_uv.write_text("", encoding="utf-8")
    calls: list[tuple[list[str], dict[str, object]]] = []
    locked = subprocess.CalledProcessError(1, ["upgrade"], stderr="being used by another process")

    def fake_run(command: list[object], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        rendered = [str(part) for part in command]
        if Path(rendered[0]).stem == "uv" or is_config_blind_pip_command(rendered):
            raise locked
        raise AssertionError(rendered)

    class FakePopen:
        def __init__(self, command: list[object], **kwargs: object) -> None:
            calls.append(([str(part) for part in command], kwargs))

    monkeypatch.setattr(
        runtime_paths,
        "resolve_executable_path",
        lambda name: str(trusted_uv) if name == "uv" else None,
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "managed_windows_install_root",
        lambda _path: None,
    )
    monkeypatch.setattr(
        cli_main,
        "_managed_native_frontdoor_path_from_env",
        lambda: tmp_path / "scheduled-native.exe",
    )
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("tensor_grep.cli.process_containment.run_contained_command", fake_run)
    _patch_doctor_capture_probe(monkeypatch)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(sys, "executable", str(fake_python))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "9.8.6")
    monkeypatch.setattr(cli_main, "_latest_pypi_tensor_grep_version", lambda: "9.8.7")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "hostile-env"))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "hostile-env"))
    _allow_native_frontdoor_checksum(monkeypatch)

    result = CliRunner().invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    command, kwargs = calls[0]
    assert command[1:3] == ["-I", "-c"]
    assert "PYTHONPATH" not in kwargs["env"]
    assert "PYTHONHOME" not in kwargs["env"]
    assert "PYTHONUSERBASE" not in kwargs["env"]
    assert set(kwargs["env"]) <= {"PATH", "SystemRoot", "WINDIR"}
    blocked_worker = tmp_path / "blocked-self-worker.py"
    blocked_worker.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", real_run)
    monkeypatch.setattr(subprocess, "Popen", real_popen)
    run_env, trusted_root, marker = _isolated_helper_fixture(tmp_path, blocked_worker)
    command[4] = str(trusted_root)
    hostile = tmp_path / "hostile-self-cwd"
    (hostile / "tensor_grep").mkdir(parents=True)
    (hostile / "tensor_grep" / "__init__.py").write_text(
        "raise RuntimeError('cwd shadow imported')\n", encoding="utf-8"
    )
    (hostile / "powershell.exe").write_bytes(b"repo-planted-shell")
    run_env["PATH"] = str(hostile)
    assert "powershell" not in command[3].lower()
    log_path = tmp_path / "self-helper.log"
    native_path = tmp_path / "scheduled-native.exe"
    command[5:14] = [
        "99999999",
        str(log_path),
        json.dumps([["fixture", [sys._base_executable, "-I", "-c", "pass"]]]),
        "9.8.7",
        str(native_path),
        json.dumps([{"url": "unused", "flavor": "cpu", "sha256": "0" * 64}]),
        "[]",
        json.dumps({
            "native": {
                "path": str(native_path),
                "parent_identity": [1, 1],
                "file_identity": None,
                "size": None,
            },
            "metadata": {
                "path": str(tmp_path / "self-metadata.json"),
                "parent_identity": [1, 1],
                "file_identity": None,
                "size": None,
            },
            "staging": {
                "path": str(tmp_path / "self-staging.exe"),
                "parent_identity": [1, 1],
                "file_identity": None,
                "size": None,
            },
            "log": {"path": str(log_path)},
        }),
        "",
    ]
    _run_blocked_helper(command, env=run_env, cwd=hostile, log_path=log_path)
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows detached daemon lifecycle")
def test_self_upgrade_helper_hands_off_live_daemon_after_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    from ctypes import wintypes

    command, _native = _capture_scheduled_self_upgrade_command(
        tmp_path, monkeypatch, native_exists=False
    )
    worker = tmp_path / "unused-worker.py"
    worker.write_text("raise AssertionError('download should not run')\n", encoding="utf-8")
    run_env, trusted_root, marker = _isolated_helper_fixture(tmp_path, worker)
    pid_receipt = tmp_path / "daemon.pid"
    daemon_root = tmp_path / "repo"
    daemon_root.mkdir()
    (trusted_root / "tensor_grep" / "cli" / "session_daemon.py").write_text(
        "import subprocess,sys\n"
        "from pathlib import Path\n"
        "def start_session_daemon(root):\n"
        "    flags=getattr(subprocess,'DETACHED_PROCESS',0)|"
        "getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)\n"
        "    child=subprocess.Popen([sys.executable,'-I','-c','import time;time.sleep(30)'],"
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
        "close_fds=True,creationflags=flags)\n"
        f"    Path({str(pid_receipt)!r}).write_text(str(child.pid))\n"
        "    return {'running':True,'root':root,'pid':child.pid,'host':'127.0.0.1','port':1}\n",
        encoding="utf-8",
    )
    log_path = tmp_path / "daemon-handoff.log"
    command[0] = sys._base_executable
    command[4] = str(trusted_root)
    command[5:14] = [
        "99999999",
        str(log_path),
        json.dumps([["pip", [sys._base_executable, "-I", "-c", "pass"]]]),
        "9.8.7",
        "",
        "[]",
        "[]",
        json.dumps({
            "log": {
                "path": str(log_path),
                "parent_identity": [1, 1],
                "file_identity": None,
                "size": None,
            }
        }),
        str(daemon_root),
    ]

    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert completed.returncode == 0, completed.stderr
    assert not marker.exists()
    assert "Session daemon restarted" in log_path.read_text(encoding="utf-8")
    pid = int(pid_receipt.read_text(encoding="utf-8"))
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x00100001, False, pid)  # SYNCHRONIZE | PROCESS_TERMINATE
    assert handle
    try:
        assert kernel.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: still alive
        assert kernel.TerminateProcess(handle, 1)
        assert kernel.WaitForSingleObject(handle, 5000) == 0
    finally:
        kernel.CloseHandle(handle)


def test_self_upgrade_generated_helper_bounds_hung_installer_and_logs_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command, native = _capture_scheduled_self_upgrade_command(
        tmp_path,
        monkeypatch,
        native_exists=False,
    )
    command[0] = sys._base_executable
    command[3] = command[3].replace("time.monotonic() + 120.0", "time.monotonic() + 2.0")
    command[5] = "99999999"
    command[7] = json.dumps([
        [
            "hung-installer",
            [sys._base_executable, "-I", "-c", "import time; time.sleep(10)"],
        ]
    ])
    log_path = Path(command[6])
    helper_env, trusted_root, marker = _isolated_helper_fixture(
        tmp_path, tmp_path / "unused-worker.py"
    )
    command[4] = str(trusted_root)

    started = time.monotonic()
    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env=helper_env,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert time.monotonic() - started < 6.0
    assert completed.returncode == 1, completed.stderr
    assert "deadline" in log_path.read_text(encoding="utf-8").lower()
    assert not native.exists()
    assert not marker.exists()


@pytest.mark.parametrize("race_kind", ["absent", "appeared", "replaced"])
def test_generated_self_upgrade_refuses_changed_scheduled_native_before_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race_kind: str,
) -> None:
    command, native = _capture_scheduled_self_upgrade_command(
        tmp_path,
        monkeypatch,
        native_exists=race_kind != "appeared",
    )
    raced_bytes = b"attacker-owned-native"
    if race_kind == "absent":
        native.unlink()
    elif race_kind == "appeared":
        native.write_bytes(raced_bytes)
    else:
        native.unlink()
        native.write_bytes(raced_bytes)

    command[0] = sys._base_executable
    command[5] = "99999999"
    command[7] = json.dumps([["fixture", [sys._base_executable, "-I", "-c", "pass"]]])
    log_path = Path(command[6])
    helper_env, trusted_root, marker = _isolated_helper_fixture(
        tmp_path,
        tmp_path / "unused-worker.py",
        identity_checks=True,
    )
    command[4] = str(trusted_root)
    completed = subprocess.run(
        command,
        cwd=tmp_path,
        env=helper_env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 1, completed.stderr
    assert log_path.exists(), completed.stderr
    assert "scheduled native publication target changed" in log_path.read_text(encoding="utf-8")
    if race_kind == "absent":
        assert not native.exists()
    else:
        assert native.read_bytes() == raced_bytes
    assert not marker.exists()
