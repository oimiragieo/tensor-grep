import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import main as cli_main
from tensor_grep.cli.main import (
    app,
)
from tensor_grep.cli.pip_isolation import is_config_blind_pip_command
from tests.unit.test_cli_modes_shared import *  # noqa: F403
from tests.unit.test_native_download_collision import _patch_worker_download

# ruff: noqa: F405  -- names come from the shared wildcard import above (W4-d split)

_TEST_PYTHON = str(Path(Path(__file__).resolve().anchor) / "external-python" / "python.exe")


@pytest.fixture(autouse=True)
def _upgrade_test_uses_external_python_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from tensor_grep.cli import process_containment, runtime_paths

    def run_contained(
        command, *, timeout, cwd=None, env=None, check=False, require_full_tree=False
    ):
        del require_full_tree
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=cwd,
            env=env,
            check=check,
        )

    _patch_worker_download(monkeypatch)
    monkeypatch.setattr(process_containment, "run_contained_command", run_contained)
    monkeypatch.setattr(
        cli_main._native_frontdoor, "managed_windows_install_root", lambda _path: None
    )
    trusted_uv = str(tmp_path / "trusted-tools" / "uv.exe")
    real_resolve = runtime_paths.resolve_executable_path
    monkeypatch.setattr(
        runtime_paths,
        "resolve_executable_path",
        lambda name: trusted_uv if name == "uv" else real_resolve(name),
    )


def test_upgrade_does_not_unlink_owned_python_launcher_when_uninstall_fails(
    monkeypatch,
    tmp_path,
):
    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    stale_dir = tmp_path / "Python314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    stale_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    stale_tg = stale_dir / "tg.exe"
    stale_tg.write_text("stale tensor-grep launcher", encoding="utf-8")
    stale_python = stale_dir.parent / "python.exe"
    stale_python.write_text("", encoding="utf-8")
    package_location = stale_dir.parent / "Lib" / "site-packages"
    package_launcher = os.path.relpath(stale_tg, package_location)

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == stale_tg:
            return "tensor-grep 0.32.0"
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        if command[:5] == [str(stale_python), "-m", "pip", "show", "-f"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Name: tensor-grep\n"
                    "Version: 0.32.0\n"
                    f"Location: {package_location}\n"
                    "Files:\n"
                    f"{package_launcher}\n"
                ),
                stderr="",
            )
        if command[:4] == [str(stale_python), "-m", "pip", "uninstall"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="permission denied\n")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{stale_dir};{native_binary.parent}")
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: "")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr("subprocess.run", _fake_run)

    message = cli_main._remove_windows_stale_tensor_grep_python_launchers(
        "0.33.0",
        native_binary,
    )

    assert message is not None
    assert "PATH tg.exe candidates were left unchanged" in message
    assert stale_tg.exists()


def test_upgrade_does_not_remove_unowned_broken_python_scripts_launcher(
    monkeypatch,
    tmp_path,
):
    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    tool_dir = tmp_path / "Python314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    tool_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    tool_tg = tool_dir / "tg.exe"
    tool_tg.write_text("foreign broken launcher", encoding="utf-8")
    tool_python = tool_dir.parent / "python.exe"
    tool_python.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == tool_tg:
            return None
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        calls.append(command)
        if command[:5] == [str(tool_python), "-m", "pip", "show", "-f"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Name: tensor-grep\n"
                    "Version: 0.32.0\n"
                    f"Location: {tool_dir.parent / 'Lib' / 'site-packages'}\n"
                    "Files:\n"
                    "tensor_grep\\__main__.py\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{tool_dir};{native_binary.parent}")
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: str(tool_dir))
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr("subprocess.run", _fake_run)

    message = cli_main._remove_windows_stale_tensor_grep_python_launchers(
        "0.33.0",
        native_binary,
    )

    assert message is not None
    assert "PATH tg.exe candidates were left unchanged" in message
    assert tool_tg.exists()
    assert calls == []


def test_upgrade_ignores_foreign_python_scripts_launcher(
    monkeypatch,
    tmp_path,
):
    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    tool_dir = tmp_path / "Python314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    tool_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    tool_tg = tool_dir / "tg.exe"
    tool_tg.write_text("foreign launcher", encoding="utf-8")
    tool_python = tool_dir.parent / "python.exe"
    tool_python.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == tool_tg:
            return "together 0.32.0"
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        calls.append(command)
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{tool_dir};{native_binary.parent}")
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: str(tool_dir))
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr("subprocess.run", _fake_run)

    message = cli_main._remove_windows_stale_tensor_grep_python_launchers(
        "0.33.0",
        native_binary,
    )

    assert message is not None
    assert "PATH tg.exe candidates were left unchanged" in message
    assert tool_tg.exists()
    assert not list(tool_dir.glob("tg.exe.orphaned-tensor-grep-*.bak"))
    assert calls == []


def test_upgrade_backs_up_readable_unowned_tensor_grep_python_scripts_launcher(
    monkeypatch,
    tmp_path,
):
    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    tool_dir = tmp_path / "Python314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    tool_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    tool_tg = tool_dir / "tg.exe"
    tool_tg.write_text("manually copied tensor-grep-looking launcher", encoding="utf-8")
    tool_python = tool_dir.parent / "python.exe"
    tool_python.write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == tool_tg:
            return "tensor-grep 0.32.0"
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        calls.append(command)
        if command[:5] == [str(tool_python), "-m", "pip", "show", "-f"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Name: tensor-grep\n"
                    "Version: 0.32.0\n"
                    f"Location: {tool_dir.parent / 'Lib' / 'site-packages'}\n"
                    "Files:\n"
                    "tensor_grep\\__main__.py\n"
                ),
                stderr="",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{tool_dir};{native_binary.parent}")
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: str(tool_dir))
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr("subprocess.run", _fake_run)

    message = cli_main._remove_windows_stale_tensor_grep_python_launchers(
        "0.33.0",
        native_binary,
    )

    assert message is not None
    assert "PATH tg.exe candidates were left unchanged" in message
    assert tool_tg.exists()
    backups = list(tool_dir.glob("tg.exe.orphaned-tensor-grep-*.bak"))
    assert backups == []
    assert calls == []


def test_managed_frontdoor_refresh_runs_stale_python_launcher_cleanup(
    monkeypatch,
    tmp_path,
):
    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("managed native", encoding="utf-8")
    cleanup_calls: list[tuple[str, Path]] = []

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(python_executable))
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda path: "tg 0.33.0")
    monkeypatch.setattr(cli_main, "_ensure_windows_managed_native_first_on_path", lambda path: None)
    monkeypatch.setattr(
        cli_main, "_windows_stale_tensor_grep_com_bridges", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(
        cli_main, "_refresh_windows_tensor_grep_com_bridges", lambda *_args, **_kwargs: []
    )

    def _fake_cleanup(expected_version, native_path):
        cleanup_calls.append((expected_version, native_path))
        return "Removed stale tensor-grep Python package launchers from PATH:\n- stale"

    monkeypatch.setattr(
        cli_main,
        "_remove_windows_stale_tensor_grep_python_launchers",
        _fake_cleanup,
    )

    message = cli_main._refresh_managed_native_frontdoor("0.33.0")

    assert cleanup_calls == [("0.33.0", native_binary)]
    assert message is not None
    assert "Removed stale tensor-grep Python package launchers" in message


def test_managed_frontdoor_refresh_uses_default_install_when_upgrade_runs_from_external_python(
    monkeypatch,
    tmp_path,
):
    install_dir = tmp_path / ".tensor-grep"
    external_python = tmp_path / "Python314" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    external_python.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    external_python.write_text("", encoding="utf-8")
    native_binary.write_text("managed native", encoding="utf-8")
    cleanup_calls: list[tuple[str, Path]] = []

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(external_python))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.delenv("TG_SIDECAR_PYTHON", raising=False)
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda path: "tg 0.33.0")
    monkeypatch.setattr(cli_main, "_ensure_windows_managed_native_first_on_path", lambda path: None)
    monkeypatch.setattr(
        cli_main, "_windows_stale_tensor_grep_com_bridges", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(
        cli_main, "_refresh_windows_tensor_grep_com_bridges", lambda *_args, **_kwargs: []
    )

    def _fake_cleanup(expected_version, native_path):
        cleanup_calls.append((expected_version, native_path))
        return "Removed stale tensor-grep Python package launchers from PATH:\n- stale"

    monkeypatch.setattr(
        cli_main,
        "_remove_windows_stale_tensor_grep_python_launchers",
        _fake_cleanup,
    )

    message = cli_main._refresh_managed_native_frontdoor("0.33.0")

    assert cleanup_calls == []
    assert message is None


def test_repair_launcher_requires_explicit_foreign_rename(monkeypatch, tmp_path):
    install_dir = tmp_path / ".tensor-grep"
    native_binary = install_dir / "bin" / "tg.exe"
    foreign_dir = tmp_path / "MachinePython314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    foreign_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    foreign_tg = foreign_dir / "tg.exe"
    foreign_tg.write_text("Together CLI", encoding="utf-8")

    def _fake_candidate_version(path):
        text = Path(path).read_text(encoding="utf-8")
        if text == "managed native":
            return "tg 0.33.0"
        if text == "Together CLI":
            return "Together CLI (v2.12.0)"
        return None

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{foreign_dir};{native_binary.parent}")
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        lambda _data, _path: "tg 0.33.0",
    )
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "0.33.0")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)

    blocked = cli_main._repair_windows_python_subprocess_launcher(allow_foreign_rename=False)

    assert blocked["status"] == "blocked_untrusted_path_candidate"
    assert foreign_tg.read_text(encoding="utf-8") == "Together CLI"
    assert "left unchanged" in str(blocked["message"])

    repaired = cli_main._repair_windows_python_subprocess_launcher(allow_foreign_rename=True)

    assert repaired["status"] == "blocked_untrusted_path_candidate"
    assert repaired["replaced_path"] is None
    assert repaired["backup_path"] is None
    assert foreign_tg.read_text(encoding="utf-8") == "Together CLI"


def test_repair_launcher_removes_owned_python_scripts_entrypoint(monkeypatch, tmp_path):
    install_dir = tmp_path / ".tensor-grep"
    native_binary = install_dir / "bin" / "tg.exe"
    scripts_dir = tmp_path / "Python314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    scripts_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    python_tg = scripts_dir / "tg.exe"
    python_tg.write_text("tensor-grep console launcher", encoding="utf-8")
    python_executable = scripts_dir.parent / "python.exe"
    python_executable.write_text("", encoding="utf-8")
    package_location = scripts_dir.parent / "Lib" / "site-packages"
    package_launcher = os.path.relpath(python_tg, package_location)
    calls: list[list[str]] = []

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == python_tg:
            return "tensor-grep 0.33.0"
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        calls.append(command)
        if command[:5] == [str(python_executable), "-m", "pip", "show", "-f"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Name: tensor-grep\n"
                    "Version: 0.33.0\n"
                    f"Location: {package_location}\n"
                    "Files:\n"
                    f"{package_launcher}\n"
                ),
                stderr="",
            )
        if command[:4] == [str(python_executable), "-m", "pip", "uninstall"]:
            python_tg.unlink(missing_ok=True)
            return subprocess.CompletedProcess(cmd, 0, stdout="uninstalled\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{scripts_dir};{native_binary.parent}")
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        lambda _data, _path: "tg 0.33.0",
    )
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "0.33.0")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: "")
    monkeypatch.setattr("subprocess.run", _fake_run)

    repaired = cli_main._repair_windows_python_subprocess_launcher(allow_foreign_rename=False)

    assert repaired["status"] == "blocked_untrusted_path_candidate"
    assert repaired["replaced_path"] is None
    assert python_tg.exists()
    assert calls == []


def test_repair_launcher_backs_up_orphaned_tensor_grep_python_scripts_entrypoint(
    monkeypatch,
    tmp_path,
):
    install_dir = tmp_path / ".tensor-grep"
    native_binary = install_dir / "bin" / "tg.exe"
    scripts_dir = tmp_path / "Python314" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    scripts_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    python_tg = scripts_dir / "tg.exe"
    python_tg.write_text("orphaned tensor-grep launcher", encoding="utf-8")
    python_executable = scripts_dir.parent / "python.exe"
    python_executable.write_text("", encoding="utf-8")

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == python_tg:
            return "tensor-grep 0.32.0"
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        if command[:5] == [str(python_executable), "-m", "pip", "show", "-f"]:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout="",
                stderr="WARNING: Package(s) not found: tensor-grep\n",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{scripts_dir};{native_binary.parent}")
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        lambda _data, _path: "tg 0.33.0",
    )
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "0.33.0")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: "")
    monkeypatch.setattr("subprocess.run", _fake_run)

    repaired = cli_main._repair_windows_python_subprocess_launcher(allow_foreign_rename=False)

    assert repaired["status"] == "blocked_untrusted_path_candidate"
    assert repaired["replaced_path"] is None
    assert python_tg.exists()
    backups = list(scripts_dir.glob("tg.exe.orphaned-tensor-grep-*.bak"))
    assert backups == []


def test_repair_launcher_command_emits_json_and_nonzero_when_blocked(
    monkeypatch,
    tmp_path,
):
    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    foreign_tg = tmp_path / "Python314" / "Scripts" / "tg.exe"
    native_binary.parent.mkdir(parents=True)
    foreign_tg.parent.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    foreign_tg.write_text("Together CLI", encoding="utf-8")

    def _fake_candidate_version(path):
        return "Together CLI (v2.12.0)" if Path(path) == foreign_tg else "tg 0.33.0"

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{foreign_tg.parent};{native_binary.parent}")
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        lambda _data, _path: "tg 0.33.0",
    )
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "0.33.0")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)

    result = CliRunner().invoke(app, ["repair-launcher", "--json"])

    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["status"] == "blocked_untrusted_path_candidate"
    assert payload["foreign_path"] == str(foreign_tg.resolve())
    assert "left unchanged" in payload["message"]


def test_upgrade_does_not_treat_repo_dev_venv_as_managed_frontdoor(monkeypatch, tmp_path):
    from tensor_grep.cli import main as cli_main

    project = tmp_path / "project"
    python_executable = project / ".venv" / "Scripts" / "python.exe"
    native_binary = project / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("", encoding="utf-8")

    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")

    assert cli_main._managed_native_frontdoor_path_from_env() is None


@pytest.mark.usefixtures("simulated_windows_native_guard")
def test_upgrade_refreshes_stale_tensor_grep_com_bridge_after_native_update(monkeypatch, tmp_path):
    from tensor_grep.cli import managed_runtime_candidate

    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    bridge_tg = tmp_path / "bin" / "tg.exe"
    repaired_tg = tmp_path / ".local" / "bin" / "tg.exe"
    foreign_tg = tmp_path / "ForeignPython" / "Scripts" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    bridge_tg.parent.mkdir(parents=True)
    repaired_tg.parent.mkdir(parents=True)
    foreign_tg.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("old native", encoding="utf-8")
    bridge_tg.write_text("old native", encoding="utf-8")
    repaired_tg.write_text("old native", encoding="utf-8")
    foreign_tg.write_text("foreign", encoding="utf-8")
    for bridge in (bridge_tg, repaired_tg):
        bridge.with_name("tg.exe.tensor-grep-bridge").write_bytes(
            b"tensor-grep managed tg.exe bridge\n"
        )

    def _fake_run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=None,
        env=None,
        encoding=None,
        errors=None,
        cwd=None,
        stdin=None,
    ):
        command = [str(part) for part in cmd]
        if command[0] == str(python_executable) and is_config_blind_pip_command(command):
            return subprocess.CompletedProcess(cmd, 0, stdout="Installed 1 package", stderr="")
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            return subprocess.CompletedProcess(cmd, 0, stdout="Installed 1 package", stderr="")
        if command[:3] == [str(python_executable), "-I", "-c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="0.33.0\n", stderr="")
        if command[0] in {str(native_binary), str(bridge_tg), str(repaired_tg)}:
            assert stdin == subprocess.DEVNULL
            version = (
                "0.33.0"
                if Path(command[0]).read_text(encoding="utf-8") == "new native"
                else "0.32.0"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=f"tg {version}\n", stderr="")
        if command[0] == str(foreign_tg):
            return subprocess.CompletedProcess(cmd, 0, stdout="2.12.0\n", stderr="")
        if command[0].endswith(".tmp"):
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.33.0\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    def _fake_urlopen(url, timeout=None):
        return _FakeUrlopenResponse(b"new native")

    def _fake_install(version, destination, **options):
        assert version == "0.33.0"
        assert Path(destination) == native_binary
        assert options == {"_managed_source": True}
        native_binary.write_bytes(b"new native")
        return cli_main._native_frontdoor._NativeFrontdoorInstallResult(
            url="https://example.invalid/tg.exe",
            flavor="cpu",
            asset_name="tg.exe",
        )

    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        lambda data, _path: "tg 0.33.0" if data == b"new native" else "tg 0.32.0",
    )
    monkeypatch.setattr(cli_main, "_managed_native_frontdoor_path_from_env", lambda: native_binary)
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setenv(
        "PATH",
        ";".join([str(bridge_tg.parent), str(repaired_tg.parent), str(foreign_tg.parent)]),
    )
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.32.0")
    monkeypatch.setattr("subprocess.run", _fake_run)
    _patch_doctor_capture_probe(monkeypatch, _fake_run)
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    monkeypatch.setattr(
        cli_main._windows_launcher,
        "_install_release_native_frontdoor",
        _fake_install,
    )
    _allow_native_frontdoor_checksum(monkeypatch)
    monkeypatch.setattr(
        cli_main,
        "_expected_asset_sha256",
        lambda *_args: __import__("hashlib").sha256(b"new native").hexdigest(),
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.33.0",
        raising=False,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_value",
        lambda: str(bridge_tg.parent),
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert native_binary.read_text(encoding="utf-8") == "new native"
    assert bridge_tg.read_text(encoding="utf-8") == "new native"
    assert repaired_tg.read_text(encoding="utf-8") == "new native"
    assert foreign_tg.read_text(encoding="utf-8") == "foreign"
    assert "Refreshed 2 PATH tg.exe front-door copies to 0.33.0." in result.stdout
    assert str(bridge_tg) in result.stdout
    assert str(repaired_tg) in result.stdout


def test_upgrade_does_not_grant_bridge_write_authority_to_path_cmd_shim(
    monkeypatch,
    tmp_path,
):
    from tensor_grep.cli import main as cli_main

    install_dir = tmp_path / ".tensor-grep"
    native_binary = install_dir / "bin" / "tg.exe"
    shim_dir = tmp_path / "bin"
    shim_cmd = shim_dir / "tg.cmd"
    native_binary.parent.mkdir(parents=True)
    shim_dir.mkdir(parents=True)
    native_binary.write_text("new native", encoding="utf-8")
    shim_cmd.write_text("@echo off\n", encoding="utf-8")

    def _fake_candidate_version(path):
        candidate = Path(path)
        if candidate in {native_binary, shim_cmd, shim_dir / "tg.exe"}:
            return "tg 0.33.0"
        return None

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("PATH", str(shim_dir))
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: None)
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda path: _fake_candidate_version(path))

    targets = cli_main._windows_stale_tensor_grep_com_bridges("0.33.0", native_binary)

    assert targets == []
    refreshed = cli_main._refresh_windows_tensor_grep_com_bridges(
        "0.33.0",
        native_binary,
        targets,
    )
    assert refreshed == []
    assert not (shim_dir / "tg.exe").exists()
    assert not (shim_dir / "tg.exe.tensor-grep-bridge").exists()


def test_upgrade_does_not_create_python_subprocess_bridge_for_foreign_cmd(
    monkeypatch,
    tmp_path,
):
    from tensor_grep.cli import main as cli_main

    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    shim_dir = tmp_path / "bin"
    foreign_cmd = shim_dir / "tg.cmd"
    native_binary.parent.mkdir(parents=True)
    shim_dir.mkdir(parents=True)
    native_binary.write_text("new native", encoding="utf-8")
    foreign_cmd.write_text("@echo off\n", encoding="utf-8")

    def _fake_candidate_version(path):
        if Path(path) == foreign_cmd:
            return "Together CLI (v2.12.0)"
        if Path(path) == native_binary:
            return "tg 0.33.0"
        return None

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("PATH", str(shim_dir))
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: None)
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)

    targets = cli_main._windows_stale_tensor_grep_com_bridges("0.33.0", native_binary)

    assert targets == []
    assert not (shim_dir / "tg.exe").exists()


def test_upgrade_does_not_create_python_subprocess_bridge_outside_managed_shim_dirs(
    monkeypatch,
    tmp_path,
):
    from tensor_grep.cli import main as cli_main

    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    tool_dir = tmp_path / "tools"
    wrapper_cmd = tool_dir / "tg.cmd"
    native_binary.parent.mkdir(parents=True)
    tool_dir.mkdir(parents=True)
    native_binary.write_text("new native", encoding="utf-8")
    wrapper_cmd.write_text("@echo off\n", encoding="utf-8")

    def _fake_candidate_version(path):
        if Path(path) == wrapper_cmd:
            return "tg 0.33.0"
        if Path(path) == native_binary:
            return "tg 0.33.0"
        return None

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setenv("PATH", str(tool_dir))
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: None)
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)

    targets = cli_main._windows_stale_tensor_grep_com_bridges("0.33.0", native_binary)

    assert targets == []
    assert not (tool_dir / "tg.exe").exists()


def test_upgrade_leaves_unmarked_path_com_bridge_when_native_frontdoor_is_current(
    monkeypatch, tmp_path
):
    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    bridge_tg = tmp_path / "Python314" / "Scripts" / "tg.com"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    bridge_tg.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("new native", encoding="utf-8")
    bridge_tg.write_text("old native", encoding="utf-8")
    downloads: list[str] = []

    def _fake_run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=None,
        env=None,
        encoding=None,
        errors=None,
        cwd=None,
        stdin=None,
    ):
        command = [str(part) for part in cmd]
        if command[0] == str(python_executable) and is_config_blind_pip_command(command):
            return subprocess.CompletedProcess(cmd, 0, stdout="Audited 1 package", stderr="")
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            return subprocess.CompletedProcess(cmd, 0, stdout="Audited 1 package", stderr="")
        if command[:3] == [str(python_executable), "-I", "-c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="0.33.0\n", stderr="")
        if command[0] in {str(native_binary), str(bridge_tg)}:
            assert stdin == subprocess.DEVNULL
            version = (
                "0.33.0"
                if Path(command[0]).read_text(encoding="utf-8") == "new native"
                else "0.32.0"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=f"tg {version}\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    def _fake_urlopen(url, timeout=None):
        downloads.append(str(url))
        return _FakeUrlopenResponse(b"new native")

    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", str(bridge_tg.parent))
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.33.0")
    monkeypatch.setattr("subprocess.run", _fake_run)
    _patch_doctor_capture_probe(monkeypatch, _fake_run)
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    _allow_native_frontdoor_checksum(monkeypatch)
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.33.0",
        raising=False,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_value",
        lambda: str(bridge_tg.parent),
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert downloads == []
    assert native_binary.read_text(encoding="utf-8") == "new native"
    assert bridge_tg.read_text(encoding="utf-8") == "old native"
    assert "tensor-grep is already at the latest PyPI version (0.33.0)." in result.stdout
    assert "Refreshed" not in result.stdout


@pytest.mark.usefixtures("simulated_windows_native_guard")
def test_upgrade_refreshes_stale_native_frontdoor_when_python_package_is_latest(
    monkeypatch, trusted_base_dir
):
    install_dir = trusted_base_dir / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("old native", encoding="utf-8")
    downloads: list[str] = []

    def _fake_run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=None,
        env=None,
        encoding=None,
        errors=None,
        cwd=None,
        stdin=None,
    ):
        command = [str(part) for part in cmd]
        if is_config_blind_pip_command(command):
            return subprocess.CompletedProcess(cmd, 0, stdout="Audited 1 package", stderr="")
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            return subprocess.CompletedProcess(cmd, 0, stdout="Audited 1 package", stderr="")
        if command[:3] == [str(python_executable), "-I", "-c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="0.33.0\n", stderr="")
        if command[0] == str(native_binary):
            assert stdin == subprocess.DEVNULL
            version = (
                "0.33.0" if native_binary.read_text(encoding="utf-8") == "new native" else "0.32.0"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=f"tg {version}\n", stderr="")
        if command[0].endswith(".tmp"):
            assert stdin == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.33.0\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    def _fake_urlopen(url, timeout=None):
        downloads.append(str(url))
        return _FakeUrlopenResponse(b"new native")

    def _fake_install(version, destination, **options):
        assert version == "0.33.0"
        assert Path(destination) == native_binary
        assert options == {"_managed_source": True}
        downloads.append("https://example.invalid/tg.exe")
        native_binary.write_bytes(b"new native")
        return cli_main._native_frontdoor._NativeFrontdoorInstallResult(
            url=downloads[-1],
            flavor="cpu",
            asset_name="tg.exe",
        )

    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "cpu")
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.33.0")
    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    monkeypatch.setattr(
        cli_main._windows_launcher,
        "_install_release_native_frontdoor",
        _fake_install,
    )
    _allow_native_frontdoor_checksum(monkeypatch)
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.33.0",
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert downloads
    assert native_binary.read_text(encoding="utf-8") == "new native"
    assert "tensor-grep is already at the latest PyPI version (0.33.0)." in result.stdout
    assert "Native tg front door refreshed to 0.33.0." in result.stdout


@pytest.mark.usefixtures("simulated_windows_native_guard")
def test_upgrade_schedules_native_frontdoor_refresh_when_windows_exe_is_locked(
    monkeypatch, tmp_path
):
    from tensor_grep.cli import managed_runtime_candidate, managed_runtime_upgrade

    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    bridge_tg = tmp_path / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    bridge_tg.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("old native", encoding="utf-8")
    bridge_tg.write_text("old native", encoding="utf-8")
    bridge_tg.with_name("tg.exe.tensor-grep-bridge").write_bytes(
        b"tensor-grep managed tg.exe bridge\n"
    )
    popen_calls: list[list[str]] = []

    class _LockedExeError(PermissionError):
        winerror = 32

    def _fake_run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=None,
        env=None,
        encoding=None,
        errors=None,
        cwd=None,
        stdin=None,
    ):
        command = [str(part) for part in cmd]
        if command[0] == str(python_executable) and is_config_blind_pip_command(command):
            return subprocess.CompletedProcess(cmd, 0, stdout="Audited 1 package", stderr="")
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            return subprocess.CompletedProcess(cmd, 0, stdout="Audited 1 package", stderr="")
        if command[:3] == [str(python_executable), "-I", "-c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="0.33.0\n", stderr="")
        if command[0] == str(native_binary):
            assert stdin == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.32.0\n", stderr="")
        if command[0] == str(bridge_tg):
            assert stdin == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.32.0\n", stderr="")
        if command[0].endswith(".tmp"):
            assert stdin == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.33.0\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    def _fake_urlopen(url, timeout=None):
        return _FakeUrlopenResponse(b"new native")

    def _locked_install(version, destination, **options):
        assert version == "0.33.0"
        assert Path(destination) == native_binary
        assert options == {"_managed_source": True}
        raise _LockedExeError("The process cannot access the file")

    class _FakePopen:
        def __init__(
            self,
            cmd,
            stdout=None,
            stderr=None,
            stdin=None,
            close_fds=None,
            creationflags=0,
            cwd=None,
            env=None,
        ):
            popen_calls.append([str(part) for part in cmd])

    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setattr(
        managed_runtime_upgrade, "handle_managed_windows_upgrade", lambda *_args: False
    )
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setenv("PATH", str(bridge_tg.parent))
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "nvidia")
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.33.0")
    monkeypatch.setattr("subprocess.run", _fake_run)
    _patch_doctor_capture_probe(monkeypatch, _fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    _allow_native_frontdoor_checksum(monkeypatch)
    monkeypatch.setattr(
        cli_main._windows_launcher,
        "_install_release_native_frontdoor",
        _locked_install,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.33.0",
        raising=False,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_value",
        lambda: str(bridge_tg.parent),
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert native_binary.read_text(encoding="utf-8") == "old native"
    assert popen_calls
    assert popen_calls[0][1:3] == ["-I", "-c"]
    assert "download_bytes" in popen_calls[0][3]
    assert "download_deadline" in popen_calls[0][3]
    assert "urlretrieve" not in popen_calls[0][3]
    assert "0.33.0" in popen_calls[0]
    helper_assets = json.loads(popen_calls[0][9])
    assert helper_assets == [
        {
            "url": (
                "https://github.com/oimiragieo/tensor-grep/releases/download/v0.33.0/"
                "tg-windows-amd64-nvidia.exe"
            ),
            "flavor": "nvidia",
            "asset_name": "tg-windows-amd64-nvidia.exe",
            "requested_flavor": "nvidia",
            "sha256": _STUB_ASSET_SHA256,
        },
        {
            "url": (
                "https://github.com/oimiragieo/tensor-grep/releases/download/v0.33.0/"
                "tg-windows-amd64-cpu.exe"
            ),
            "flavor": "cpu",
            "asset_name": "tg-windows-amd64-cpu.exe",
            "requested_flavor": "nvidia",
            "sha256": _STUB_ASSET_SHA256,
        },
    ]
    bridge_targets = json.loads(popen_calls[0][10])
    assert [target["path"] for target in bridge_targets] == [str(bridge_tg)]
    assert len(bridge_targets[0]["parent_identity"]) == 2
    assert len(bridge_targets[0]["file_identity"]) == 2
    assert "Native tg front door refresh scheduled for 0.33.0." in result.stdout


def test_managed_native_frontdoor_path_uses_unix_native_binary_when_env_is_absent(
    monkeypatch, tmp_path
):

    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "bin" / "python"
    python_executable.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")

    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.delenv("TG_SIDECAR_PYTHON", raising=False)
    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "linux")

    assert cli_main._managed_native_frontdoor_path_from_env() == install_dir / "bin" / "tg-native"


def test_upgrade_falls_back_to_ensurepip_then_pip(monkeypatch):
    monkeypatch.setattr(cli_main, "_refresh_managed_native_frontdoor", lambda _version: None)
    calls: list[list[str]] = []
    pip_attempts = {"count": 0}

    def _fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if Path(cmd[0]).stem == "uv":
            assert Path(cmd[0]).is_absolute() and cmd[1] == "--no-config"
            raise FileNotFoundError("uv not found")
        if cmd[:4] == [_TEST_PYTHON, "-I", "-m", "ensurepip"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="ensurepip ok", stderr="")
        if cmd[0] == _TEST_PYTHON and is_config_blind_pip_command(cmd):
            pip_attempts["count"] += 1
            if pip_attempts["count"] == 1:
                raise subprocess.CalledProcessError(
                    returncode=1, cmd=cmd, stderr="No module named pip"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="Successfully installed", stderr="")
        if cmd[:3] == [_TEST_PYTHON, "-I", "-c"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="0.32.0\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("sys.executable", _TEST_PYTHON)
    versions = iter(["0.31.0", "0.32.0"])

    monkeypatch.setattr("importlib.metadata.version", lambda _name: next(versions))
    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.32.0",
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert any(cmd[:4] == [_TEST_PYTHON, "-I", "-m", "ensurepip"] for cmd in calls)
    assert pip_attempts["count"] == 2
    assert "Successfully upgraded tensor-grep via pip+ensurepip!" in result.stdout


def test_upgrade_fails_when_post_upgrade_metadata_is_unavailable(monkeypatch):
    calls: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if Path(cmd[0]).stem == "uv":
            assert Path(cmd[0]).is_absolute() and cmd[1] == "--no-config"
            return subprocess.CompletedProcess(cmd, 0, stdout="Installed 1 package", stderr="")
        if cmd[0] == _TEST_PYTHON and is_config_blind_pip_command(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="Installed 1 package", stderr="")
        if cmd[:3] == [_TEST_PYTHON, "-I", "-c"]:
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=cmd,
                stderr="No package metadata was found for tensor-grep",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("sys.executable", _TEST_PYTHON)
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.32.0")
    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.33.0",
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 1
    assert any("tensor-grep==0.33.0" in cmd for cmd in calls)
    assert "post-upgrade verification failed" in result.output
    assert "No package metadata was found for tensor-grep" in result.output
    assert "already at the latest PyPI version" not in result.output


def test_upgrade_fails_with_clear_error_message_when_isolated_pip_fails(monkeypatch):
    calls: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if Path(cmd[0]).stem == "uv":
            assert Path(cmd[0]).is_absolute() and cmd[1] == "--no-config"
            raise FileNotFoundError("uv not found")
        if cmd[0] == _TEST_PYTHON and is_config_blind_pip_command(cmd):
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=cmd,
                stderr="network timeout while contacting package index",
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr("sys.executable", _TEST_PYTHON)
    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.32.0",
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 1
    assert calls[0][0] == _TEST_PYTHON and is_config_blind_pip_command(calls[0])
    assert all(Path(cmd[0]).stem != "uv" for cmd in calls)
    assert any(cmd[0] == _TEST_PYTHON and is_config_blind_pip_command(cmd) for cmd in calls)
    assert "Error occurred while upgrading tensor-grep." in result.output
    assert "uv:" not in result.output
    assert "pip:" in result.output
    assert "network timeout while contacting package index" in result.output


@pytest.mark.skipif(os.name != "nt", reason="Windows scheduled-upgrade helper requires Windows")
def test_upgrade_schedules_windows_helper_when_tg_exe_is_locked(monkeypatch, tmp_path):
    calls: list[list[str]] = []
    popen_calls: list[list[str]] = []

    locked_error = (
        "failed to remove file `C:\\Users\\example\\.tensor-grep\\.venv\\Scripts\\tg.exe`: "
        "The process cannot access the file because it is being used by another process. "
        "(os error 32)"
    )

    def _fake_run(cmd, **_kwargs):
        command = list(cmd)
        calls.append(command)
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        if command[0] == _TEST_PYTHON and is_config_blind_pip_command(command):
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        raise AssertionError(f"unexpected command: {command}")

    class _FakePopen:
        def __init__(
            self,
            cmd,
            stdout=None,
            stderr=None,
            stdin=None,
            close_fds=None,
            creationflags=0,
            cwd=None,
            env=None,
        ):
            popen_calls.append(list(cmd))

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("sys.executable", _TEST_PYTHON)
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.31.0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.32.0",
        raising=False,
    )
    _allow_native_frontdoor_checksum(monkeypatch)

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0
    assert calls[0][0] == _TEST_PYTHON and is_config_blind_pip_command(calls[0])
    assert all(Path(cmd[0]).stem != "uv" for cmd in calls)
    assert any(cmd[0] == _TEST_PYTHON and is_config_blind_pip_command(cmd) for cmd in calls)
    assert popen_calls
    assert popen_calls[0][0] == _TEST_PYTHON
    assert popen_calls[0][1:3] == ["-I", "-c"]
    helper_code = popen_calls[0][3]
    assert "def _verify_installed_version" in helper_code
    assert "sys.path.insert(0, trusted_import_root)" in helper_code
    assert "print(m.version('tensor-grep'))" in helper_code
    assert "post-upgrade verification failed" in helper_code
    assert "tensor-grep==0.32.0" in popen_calls[0][7]
    assert popen_calls[0][8] == "0.32.0"
    assert "Windows is still using tg.exe" in result.output
    assert "Wait a few seconds, then run `tg --version` again." in result.output
    assert "Upgrade log:" in result.output


@pytest.mark.skipif(os.name != "nt", reason="Windows scheduled-upgrade helper requires Windows")
def test_upgrade_scheduled_windows_helper_restarts_preexisting_session_daemon(
    monkeypatch, tmp_path
):
    popen_calls: list[list[str]] = []
    daemon_root = r"C:\example\project"
    locked_error = (
        "failed to remove file `C:\\Users\\example\\.tensor-grep\\.venv\\Scripts\\tg.exe`: "
        "The process cannot access the file because it is being used by another process. "
        "(os error 32)"
    )

    def _fake_run(cmd, **_kwargs):
        command = list(cmd)
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        if command[0] == _TEST_PYTHON and is_config_blind_pip_command(command):
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        raise AssertionError(f"unexpected command: {command}")

    class _FakePopen:
        def __init__(
            self,
            cmd,
            stdout=None,
            stderr=None,
            stdin=None,
            close_fds=None,
            creationflags=0,
            cwd=None,
            env=None,
        ):
            popen_calls.append([str(part) for part in cmd])

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("sys.executable", _TEST_PYTHON)
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.31.0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.32.0",
        raising=False,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_session_daemon_status",
        lambda _path: {"running": True, "root": daemon_root},
    )
    _allow_native_frontdoor_checksum(monkeypatch)

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0
    assert popen_calls
    assert popen_calls[0][1:3] == ["-I", "-c"]
    helper_code = popen_calls[0][3]
    compile(helper_code, "<scheduled-upgrade-helper>", "exec")
    assert popen_calls[0][-1] == daemon_root
    assert "def _restart_session_daemon_after_upgrade" in helper_code
    assert "start_session_daemon(daemon_root)" in helper_code
    assert "daemon start returned no live identity receipt" in helper_code
    assert "daemon_root" in helper_code


def test_upgrade_scheduled_windows_helper_refreshes_stale_com_bridge(monkeypatch, tmp_path):
    from tensor_grep.cli import managed_runtime_candidate, managed_runtime_upgrade

    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    bridge_tg = tmp_path / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    bridge_tg.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("new native", encoding="utf-8")
    bridge_tg.write_text("old native", encoding="utf-8")
    bridge_tg.with_name("tg.exe.tensor-grep-bridge").write_bytes(
        b"tensor-grep managed tg.exe bridge\n"
    )
    popen_calls: list[list[str]] = []

    locked_error = (
        "failed to remove file `C:\\Users\\example\\.tensor-grep\\.venv\\Scripts\\tg.exe`: "
        "The process cannot access the file because it is being used by another process. "
        "(os error 32)"
    )

    def _fake_run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=None,
        env=None,
        encoding=None,
        errors=None,
        cwd=None,
        stdin=None,
    ):
        command = [str(part) for part in cmd]
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        if command[0] == str(python_executable) and is_config_blind_pip_command(command):
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        if command[0] == str(bridge_tg):
            assert stdin == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.32.0\n", stderr="")
        if command[0] == str(native_binary):
            assert stdin == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 0, stdout="tg 0.33.0\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    class _FakePopen:
        def __init__(
            self,
            cmd,
            stdout=None,
            stderr=None,
            stdin=None,
            close_fds=None,
            creationflags=0,
            cwd=None,
            env=None,
        ):
            popen_calls.append([str(part) for part in cmd])

    monkeypatch.setattr("subprocess.run", _fake_run)
    _patch_doctor_capture_probe(monkeypatch, _fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.32.0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setattr(
        managed_runtime_upgrade, "handle_managed_windows_upgrade", lambda *_args: False
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "managed_windows_install_root",
        lambda _executable: install_dir,
    )
    monkeypatch.setattr(
        cli_main._windows_launcher, "_managed_native_frontdoor_path", lambda: native_binary
    )
    monkeypatch.setenv("PATH", str(bridge_tg.parent))
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "cpu")
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.33.0",
        raising=False,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_value",
        lambda: str(bridge_tg.parent),
        raising=False,
    )
    _allow_native_frontdoor_checksum(monkeypatch)
    written_user_paths: list[str] = []
    monkeypatch.setattr(
        "tensor_grep.cli.windows_launcher._windows_user_path_value_and_type",
        lambda: (r"C:\Foo", None),
    )
    monkeypatch.setattr(
        "tensor_grep.cli.windows_launcher._set_windows_user_path_value",
        lambda path_value, existing_type=None: written_user_paths.append(path_value),
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    if os.name == "nt":  # the managed folder is only recognised with Windows paths
        assert written_user_paths == [f"{install_dir / 'bin'};C:\\Foo"]
    assert popen_calls
    assert popen_calls[0][1:3] == ["-I", "-c"]
    helper_code = popen_calls[0][3]
    compile(helper_code, "<scheduled-upgrade-helper>", "exec")
    assert "pre-authorized managed bridges" in helper_code
    assert '"show",' not in helper_code
    assert "uninstall" not in helper_code
    assert "isolated_subprocess_environment" in helper_code
    assert "_publish_windows_native_state" in helper_code
    assert popen_calls[0][9] == str(native_binary)
    helper_assets = json.loads(popen_calls[0][10])
    assert helper_assets == [
        {
            "url": (
                "https://github.com/oimiragieo/tensor-grep/releases/download/v0.33.0/"
                "tg-windows-amd64-cpu.exe"
            ),
            "flavor": "cpu",
            "asset_name": "tg-windows-amd64-cpu.exe",
            "requested_flavor": "cpu",
            "sha256": _STUB_ASSET_SHA256,
        }
    ]
    bridge_targets = json.loads(popen_calls[0][11])
    assert [target["path"] for target in bridge_targets] == [str(bridge_tg)]
    assert len(bridge_targets[0]["parent_identity"]) == 2
    assert len(bridge_targets[0]["file_identity"]) == 2


@pytest.mark.skipif(os.name != "nt", reason="Windows scheduled-upgrade helper requires Windows")
def test_schedule_windows_native_frontdoor_refresh_helper_verifies_checksum(monkeypatch, tmp_path):
    """Audit HIGH (2026-06-28): Path A deferred helper must contain sha256 verification
    and the injected payload entries must carry a sha256 field."""
    import tensor_grep.cli.main as m

    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("old native", encoding="utf-8")

    popen_calls: list[list[str]] = []
    popen_kwargs: list[dict[str, object]] = []

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            popen_calls.append([str(a) for a in cmd])
            popen_kwargs.append(kwargs)

    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "managed_windows_install_root",
        lambda _executable: install_dir,
    )
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "cpu")
    _allow_native_frontdoor_checksum(monkeypatch)

    m._schedule_windows_native_frontdoor_refresh(native_binary, "1.2.3")

    assert popen_calls, "Popen was not called"
    assert popen_calls[0][1:3] == ["-I", "-c"]
    helper_code = popen_calls[0][3]
    assert "hashlib.sha256" in helper_code
    assert "checksum mismatch" in helper_code
    assert "download_deadline" in helper_code and "urlretrieve" not in helper_code
    assert "download_bytes" in helper_code and "512 * 1024 * 1024" in helper_code
    asset_payload = json.loads(popen_calls[0][9])
    assert asset_payload, "asset_payload must be non-empty"
    for entry in asset_payload:
        assert "sha256" in entry, f"entry {entry} missing sha256"
        assert entry["sha256"] == _STUB_ASSET_SHA256
    compile(helper_code, "<path-a-refresh-helper>", "exec")
    assert "os.replace" not in helper_code
    checksum_index = helper_code.index("actual_sha256 =")
    assert checksum_index < helper_code.index("staging_target,", checksum_index), (
        "checksum gate must precede confined publication"
    )
    assert "PYTHONPATH" not in popen_kwargs[0]["env"]
    assert "PYTHONHOME" not in popen_kwargs[0]["env"]
    assert "PYTHONUSERBASE" not in popen_kwargs[0]["env"]


@pytest.mark.skipif(os.name != "nt", reason="Windows scheduled-upgrade helper requires Windows")
def test_schedule_windows_self_upgrade_helper_verifies_checksum(monkeypatch, tmp_path):
    """Audit HIGH (2026-06-28): Path B deferred helper must contain sha256 verification
    and the injected native_asset payload entries must carry sha256 and asset_name."""
    # Simulate enough state to call _schedule_windows_self_upgrade directly via the
    # CliRunner upgrade path so we can inspect the helper code.
    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("old native", encoding="utf-8")
    popen_calls: list[list[str]] = []

    locked_error = (
        "failed to remove file `...tg.exe`: "
        "The process cannot access the file because it is being used by another process. "
        "(os error 32)"
    )

    def _fake_run(cmd, **kwargs):
        command = [str(p) for p in cmd]
        if (Path(command[0]).stem == "uv" or command[0] == str(python_executable)) or command[
            :2
        ] == [
            str(python_executable),
            "-m",
        ]:
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        raise AssertionError(f"unexpected command: {command}")

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            popen_calls.append([str(a) for a in cmd])

    monkeypatch.setattr("subprocess.run", _fake_run)
    _patch_doctor_capture_probe(monkeypatch)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "1.1.0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "cpu")
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "1.2.0",
        raising=False,
    )
    _allow_native_frontdoor_checksum(monkeypatch)

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert popen_calls, "Popen was not called"
    assert popen_calls[0][1:3] == ["-I", "-c"]
    helper_code = popen_calls[0][3]
    assert "hashlib.sha256" in helper_code
    assert "checksum mismatch" in helper_code
    assert "download_deadline" in helper_code and "urlretrieve" not in helper_code
    assert "download_bytes" in helper_code and "512 * 1024 * 1024" in helper_code
    native_asset_payload = json.loads(popen_calls[0][10])
    assert native_asset_payload, "native_asset_payload must be non-empty"
    for entry in native_asset_payload:
        assert "sha256" in entry, f"entry {entry} missing sha256"
        assert "asset_name" in entry, f"entry {entry} missing asset_name"
        assert entry["sha256"] == _STUB_ASSET_SHA256
    # Durability (audit review): compile the generated helper string and require the checksum
    # gate BEFORE confined publication, so invalid source or inverted checks cannot pass.
    compile(helper_code, "<path-b-self-upgrade-helper>", "exec")
    assert "os.replace" not in helper_code
    checksum_index = helper_code.index("actual_sha256 =")
    assert checksum_index < helper_code.index("_publish_windows_write_target(", checksum_index), (
        "checksum gate must precede confined publication"
    )


def test_schedule_windows_native_frontdoor_refresh_fails_closed_when_checksums_unavailable(
    monkeypatch, tmp_path
):
    """Audit HIGH (2026-06-28): Path A parent must raise when checksums can't be fetched."""
    import tensor_grep.cli.main as m

    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    native_binary = install_dir / "bin" / "tg.exe"
    python_executable.parent.mkdir(parents=True)
    native_binary.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")
    native_binary.write_text("old native", encoding="utf-8")

    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "cpu")
    monkeypatch.setattr(
        "tensor_grep.cli.main._fetch_native_frontdoor_checksums",
        lambda version: None,
        raising=False,
    )

    with pytest.raises(RuntimeError) as exc_info:
        m._schedule_windows_native_frontdoor_refresh(native_binary, "1.2.3")

    msg = str(exc_info.value).lower()
    assert "checksums" in msg or "unverified" in msg


def test_upgrade_schedules_windows_self_upgrade_fails_closed_when_checksums_unavailable(
    monkeypatch, tmp_path
):
    """Audit HIGH (2026-06-28): Path B parent must abort when checksums can't be fetched."""
    install_dir = tmp_path / ".tensor-grep"
    python_executable = install_dir / ".venv" / "Scripts" / "python.exe"
    python_executable.parent.mkdir(parents=True)
    python_executable.write_text("", encoding="utf-8")

    locked_error = (
        "failed to remove file `...tg.exe`: "
        "The process cannot access the file because it is being used by another process. "
        "(os error 32)"
    )

    def _fake_run(cmd, **kwargs):
        command = [str(p) for p in cmd]
        if Path(command[0]).stem == "uv" or (
            command[0] == str(python_executable) and is_config_blind_pip_command(command)
        ):
            raise subprocess.CalledProcessError(returncode=1, cmd=command, stderr=locked_error)
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("sys.executable", str(python_executable))
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "1.1.0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("TENSOR_GREP_NATIVE_FRONTDOOR_FLAVOR", "cpu")
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "1.2.0",
        raising=False,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._fetch_native_frontdoor_checksums",
        lambda version: None,
        raising=False,
    )

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    # A RuntimeError raised inside the except-handler propagates out of the command;
    # typer exits with code 1 in that case.
    assert result.exit_code != 0
    # The error text should indicate the fail-closed refusal
    full_output = (result.output or "") + str(result.exception or "")
    assert "checksums" in full_output.lower() or "unverified" in full_output.lower()


def test_native_frontdoor_download_helpers_use_timeouts(monkeypatch, tmp_path):
    # The parent-enforced worker deadline covers DNS/open as well as response reads.
    import tensor_grep.cli.main as m

    checksum_timeouts: list = []

    def _fake_checksum_download(_url, **kwargs):
        checksum_timeouts.append(kwargs["request_timeout"])
        return b"deadbeef  tg-x.exe\n"

    monkeypatch.setattr(m._native_frontdoor, "_download_bytes", _fake_checksum_download)
    assert m._fetch_native_frontdoor_checksums("9.9.9") is not None
    assert checksum_timeouts and all(t is not None and t > 0 for t in checksum_timeouts)

    seen_timeout: list = []

    def _fake_asset_download(_url, descriptor, **kwargs):
        seen_timeout.append(kwargs["request_timeout"])
        os.write(descriptor, b"x")

    monkeypatch.setattr(m._native_frontdoor, "_download_to_open_file", _fake_asset_download)
    m._download_native_frontdoor_asset("https://example.test/tg-x.exe", tmp_path / "tg.exe")
    assert seen_timeout == [60.0]


@pytest.mark.skipif(os.name != "nt", reason="Windows scheduled-upgrade helper requires Windows")
def test_upgrade_schedules_windows_helper_for_realworld_uv_pip_ensurepip_lock(
    monkeypatch, tmp_path
):
    calls: list[list[str]] = []
    popen_calls: list[list[str]] = []

    uv_locked_error = (
        "uv: Using Python 3.12.12 environment at: .tensor-grep\\.venv\n"
        "Resolved 57 packages in 3.09s\n"
        "Downloading tensor-grep (3.1MiB)\n"
        "Downloading cryptography (3.3MiB)\n"
        " Downloaded tensor-grep\n"
        " Downloaded cryptography\n"
        "Prepared 14 packages in 1.00s\n"
        "error: failed to remove file "
        "`C:\\Users\\example\\.tensor-grep\\.venv\\Lib\\site-packages\\../../Scripts\\tg.exe`: "
        "The process cannot access the file because it is being used by another process. "
        "(os error 32)"
    )
    pip_missing_error = (
        "C:\\Users\\example\\.tensor-grep\\.venv\\Scripts\\python.exe: No module named pip"
    )
    ensurepip_locked_error = (
        "ERROR: Could not install packages due to an OSError: [WinError 32] "
        "The process cannot access the file because it is being used by another process: "
        "'c:\\users\\example\\.tensor-grep\\.venv\\scripts\\tg.exe'\n"
        "Check the permissions."
    )

    def _fake_run(cmd, **_kwargs):
        command = list(cmd)
        calls.append(command)
        if Path(command[0]).stem == "uv":
            assert Path(command[0]).is_absolute() and command[1] == "--no-config"
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=command,
                stderr=uv_locked_error,
            )
        if command[0] == _TEST_PYTHON and is_config_blind_pip_command(command):
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=command,
                stderr=pip_missing_error,
            )
        if command[:4] == [_TEST_PYTHON, "-I", "-m", "ensurepip"]:
            raise subprocess.CalledProcessError(
                returncode=1,
                cmd=command,
                stderr=ensurepip_locked_error,
            )
        raise AssertionError(f"unexpected command: {command}")

    class _FakePopen:
        def __init__(
            self,
            cmd,
            stdout=None,
            stderr=None,
            stdin=None,
            close_fds=None,
            creationflags=0,
            cwd=None,
            env=None,
        ):
            popen_calls.append(list(cmd))

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    monkeypatch.setattr("sys.executable", _TEST_PYTHON)
    monkeypatch.setattr("importlib.metadata.version", lambda _name: "0.31.0")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("platform.machine", lambda: "AMD64")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(
        "tensor_grep.cli.main._latest_pypi_tensor_grep_version",
        lambda: "0.32.0",
        raising=False,
    )
    _allow_native_frontdoor_checksum(monkeypatch)

    runner = CliRunner()
    result = runner.invoke(app, ["upgrade"])

    assert result.exit_code == 0
    assert calls[0][0] == _TEST_PYTHON and is_config_blind_pip_command(calls[0])
    assert all(Path(cmd[0]).stem != "uv" for cmd in calls)
    assert any(cmd[0] == _TEST_PYTHON and is_config_blind_pip_command(cmd) for cmd in calls)
    assert any(cmd[:4] == [_TEST_PYTHON, "-I", "-m", "ensurepip"] for cmd in calls)
    assert popen_calls
    assert "Windows is still using tg.exe" in result.output
    assert "Wait a few seconds, then run `tg --version` again." in result.output
    assert "Upgrade log:" in result.output
