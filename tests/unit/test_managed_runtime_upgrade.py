import subprocess
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import main as cli_main
from tensor_grep.cli import managed_runtime_upgrade as upgrade
from tensor_grep.cli import session_daemon
from tensor_grep.cli.pip_isolation import config_blind_pip_command


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX elevated installers fail closed")
def test_run_upgrade_bounds_hung_installer_and_kills_descendant(monkeypatch, tmp_path) -> None:
    marker = tmp_path / "installer-descendant-survived"
    descendant = (
        "import time; from pathlib import Path; time.sleep(1.0); "
        f"Path({str(marker)!r}).write_text('survived')"
    )
    parent = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable,'-I','-c',{descendant!r}]); "
        "time.sleep(10)"
    )
    monkeypatch.setattr(upgrade, "_UPGRADE_DEADLINE_SECONDS", 0.5)
    started = time.monotonic()

    with pytest.raises(RuntimeError, match="deadline"):
        upgrade.run_upgrade([("hung", [sys.executable, "-I", "-c", parent])])

    assert time.monotonic() - started < 8  # the installer sleeps for 10
    time.sleep(1.1)
    assert not marker.exists()


def test_run_upgrade_refuses_posix_without_durable_tree_containment(monkeypatch) -> None:
    monkeypatch.setattr(upgrade.process_containment.sys, "platform", "linux")

    with pytest.raises(RuntimeError, match="externally supervised environment") as caught:
        upgrade.run_upgrade([
            ("pip", config_blind_pip_command(sys.executable, ["install", "fixture"]))
        ])

    assert "pip configuration files are disabled" in str(caught.value)
    assert "https://pypi.org/simple" in str(caught.value)


def test_run_upgrade_drops_caller_installer_and_network_authority(monkeypatch) -> None:
    blocked = {
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_CONFIG_FILE",
        "UV_INDEX_URL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "OPENSSL_CONF",
        "OPENSSL_ENGINES",
        "OPENSSL_MODULES",
    }
    for name in blocked:
        monkeypatch.setenv(name, "hostile")
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(command, 0, "installed", "")

    monkeypatch.setattr(upgrade.process_containment, "run_contained_command", run)
    command = config_blind_pip_command(sys.executable, ["install", "fixture"])

    result, method = upgrade.run_upgrade([("pip", command)])

    assert result.returncode == 0 and method == "pip"
    assert blocked.isdisjoint(captured["env"])
    assert captured["require_full_tree"] is True


def _patch_managed_upgrade(monkeypatch, tmp_path, previous_version, latest_version) -> Path:
    executable = tmp_path / ".tensor-grep" / ".venv" / "python.exe"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr("importlib.metadata.version", lambda _name: previous_version)
    monkeypatch.setattr(cli_main, "_upgrade_running_session_daemon_snapshot", lambda: {})
    monkeypatch.setattr(cli_main, "_latest_pypi_tensor_grep_version", lambda: latest_version)
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "managed_windows_install_root",
        lambda _executable: tmp_path / ".tensor-grep",
    )
    monkeypatch.setattr(
        cli_main,
        "_run_upgrade",
        lambda _attempts: (_ for _ in ()).throw(
            AssertionError("managed Windows upgrades must not replace the live environment")
        ),
    )
    return executable


@pytest.mark.parametrize(
    ("staged", "expected_restart_count", "expected_message"),
    [
        (
            cli_main._native_frontdoor.ManagedWindowsRuntimeInstall("a" * 32, "1.1.0", "uv", "cpu"),
            1,
            "Successfully upgraded tensor-grep to 1.1.0 via managed staging.",
        ),
        (
            cli_main._native_frontdoor.ManagedWindowsRuntimeInstall(
                "b" * 32,
                "1.1.0",
                "uv",
                "cpu",
                activation_pending=True,
                activation_log=Path("activation.log"),
            ),
            0,
            "If the version stays unchanged, `tg doctor` lists a logged activation failure.",
        ),
    ],
    ids=["activated", "activation-pending"],
)
def test_upgrade_WhenManagedWindowsRuntimeExists_StagesWithoutReplacingLiveEnvironment(
    monkeypatch, tmp_path, staged, expected_restart_count, expected_message
):
    restarts: list[tuple[object, ...]] = []
    staged_versions: list[tuple[str, str]] = []
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.0.0", "1.1.0")

    def stage_runtime(_executable, package_spec, version):
        staged_versions.append((package_spec, version))
        return staged

    monkeypatch.setattr(cli_main._native_frontdoor, "stage_managed_windows_runtime", stage_runtime)
    monkeypatch.setattr(
        upgrade, "_restart_managed_session_daemon", lambda *args: restarts.append(args)
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0
    assert staged_versions == [("tensor-grep==1.1.0", "1.1.0")]
    assert len(restarts) == expected_restart_count
    assert expected_message in result.output


def test_upgrade_WhenManagedRuntimeAlreadyCurrent_DoesNotRestartHealthyDaemon(
    monkeypatch, tmp_path
):
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: "1.1.0",
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_stable_dispatcher_matches_release",
        lambda _version, _path: True,
    )
    monkeypatch.setattr(
        cli_main, "_upgrade_running_session_daemon_snapshot", lambda: {"root": "repo"}
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("an up-to-date managed runtime should not be restaged")
        ),
    )
    monkeypatch.setattr(
        upgrade,
        "_restart_managed_session_daemon",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("an up-to-date no-op must not interrupt a healthy daemon")
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0
    assert "already at the latest PyPI version (1.1.0)" in result.output


@pytest.mark.parametrize(
    ("selected_version", "launcher_matches"),
    [(None, False), ("1.1.0", False)],
    ids=["legacy-runtime", "stale-stable-launcher"],
)
def test_upgrade_WhenAlreadyCurrentLegacyRuntimeOrLauncherNeedsRepair_StagesGeneration(
    monkeypatch, tmp_path, selected_version, launcher_matches
):
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: selected_version,
    )
    launcher_checks = []

    def launcher_matches_release(version, path):
        launcher_checks.append((version, path))
        return launcher_matches

    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_stable_dispatcher_matches_release",
        launcher_matches_release,
    )
    staged = cli_main._native_frontdoor.ManagedWindowsRuntimeInstall("c" * 32, "1.1.0", "uv", "cpu")
    staged_versions = []

    def stage_runtime(_executable, package_spec, version):
        staged_versions.append((package_spec, version))
        return staged

    monkeypatch.setattr(cli_main._native_frontdoor, "stage_managed_windows_runtime", stage_runtime)

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0
    assert staged_versions == [("tensor-grep==1.1.0", "1.1.0")]
    assert "Successfully upgraded tensor-grep to 1.1.0 via managed staging." in result.output
    assert len(launcher_checks) == (0 if selected_version is None else 1)


def test_upgrade_WhenCurrentLauncherChecksumReadFails_RefusesWithoutTraceback(
    monkeypatch, tmp_path
):
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: "1.1.0",
    )

    def refuse_checksum(_version, _path):
        raise PermissionError("launcher read refused")

    monkeypatch.setattr(
        cli_main._native_frontdoor, "_stable_dispatcher_matches_release", refuse_checksum
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda *_args: pytest.fail("untrusted launcher verification must stop before staging"),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 1
    assert "cannot safely inspect the current managed runtime" in result.output
    assert "Traceback" not in result.output


def test_upgrade_WhenManagedRuntimeVersionIsUnknown_FailsWithoutInPlaceMutation(
    monkeypatch, tmp_path
):
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.0.0", None)

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 1
    assert "latest PyPI version could not be verified" in result.output


def test_upgrade_WhenManagedStageFailsWithFileLock_DoesNotScheduleLegacyUpdater(
    monkeypatch, tmp_path
):
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.0.0", "1.1.0")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda *_args: (_ for _ in ()).throw(
            RuntimeError("[WinError 32] file is being used by another process")
        ),
    )
    monkeypatch.setattr(
        cli_main.subprocess,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("managed staging failure must not schedule in-place replacement")
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 1
    assert "Error occurred while staging the managed Windows runtime upgrade." in result.output


def test_upgrade_WhenActivationIsPending_PrintsPowerShellSafeDaemonCommands(monkeypatch, tmp_path):
    executable = _patch_managed_upgrade(monkeypatch, tmp_path, "1.0.0", "1.1.0")
    monkeypatch.setattr(
        cli_main,
        "_upgrade_running_session_daemon_snapshot",
        lambda: {"root": "C:\\Users\\O'Neil\\repo with spaces"},
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda *_args: cli_main._native_frontdoor.ManagedWindowsRuntimeInstall(
            "c" * 32,
            "1.1.0",
            "uv",
            "cpu",
            activation_pending=True,
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    launcher = str(executable.parent.parent / "bin" / "tg.exe")
    assert result.exit_code == 0
    assert (
        f"& '{launcher}' 'session' 'daemon' 'stop' 'C:\\Users\\O''Neil\\repo with spaces'"
        in result.output
    )
    assert (
        f"& '{launcher}' 'session' 'daemon' 'start' 'C:\\Users\\O''Neil\\repo with spaces'"
        in result.output
    )


def test_managedUpgrade_WhenDaemonWasRunning_UsesPinnedVerifiedLauncher(
    monkeypatch, tmp_path
) -> None:
    events: list[str] = []
    launches: list[list[str]] = []
    pinned: list[Path] = []
    native_path = tmp_path / "bin" / "tg.exe"

    def stop(root: str) -> dict[str, object]:
        events.append(f"stop:{root}")
        return {"stopped": True}

    def launch(command, **_kwargs):
        launches.append([str(part) for part in command])
        events.append(f"launch:{command[4]}")
        return subprocess.CompletedProcess(command, 0, stdout='{"running":true}', stderr="")

    monkeypatch.setattr(session_daemon, "stop_session_daemon", stop)
    monkeypatch.setattr(
        upgrade._native_frontdoor,
        "_pin_managed_executable",
        lambda path, _held: pinned.append(path),
    )
    monkeypatch.setattr(
        upgrade._native_frontdoor, "selected_managed_windows_version", lambda _root: "1.1.0"
    )
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: "1.1.0")
    monkeypatch.setattr(cli_main, "_native_tg_version_matches", lambda *_args: True)
    monkeypatch.setattr(upgrade._self.subprocess, "run", launch)

    result = upgrade._restart_managed_session_daemon({"root": "repo"}, native_path, "1.1.0")

    assert pinned == [native_path]
    assert events == ["stop:repo", "launch:repo"]
    assert launches == [[str(native_path), "session", "daemon", "start", "repo", "--json"]]
    assert result == "Session daemon restarted after managed upgrade for repo."


@pytest.mark.parametrize(
    ("selected_version", "launcher_version", "expected_message"),
    [("1.1.0", "1.0.0", "did not report 1.1.0"), ("1.0.0", "1.1.0", "selected runtime was")],
)
def test_managedUpgrade_WhenSelectedOrLauncherVersionDiffers_LeavesDaemonUntouched(
    monkeypatch, tmp_path, selected_version, launcher_version, expected_message
) -> None:
    monkeypatch.setattr(upgrade._native_frontdoor, "_pin_managed_executable", lambda *_args: None)
    monkeypatch.setattr(
        upgrade._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: selected_version,
    )
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: launcher_version)
    monkeypatch.setattr(
        cli_main,
        "_native_tg_version_matches",
        lambda expected, actual: expected == actual,
    )
    monkeypatch.setattr(
        session_daemon,
        "stop_session_daemon",
        lambda *_args: (_ for _ in ()).throw(
            AssertionError("version mismatch must not stop the daemon")
        ),
    )

    native_path = tmp_path / "bin" / "tg.exe"
    result = upgrade._restart_managed_session_daemon({"root": "repo"}, native_path, "1.1.0")

    assert expected_message in result


def test_managedUpgrade_WhenDaemonShutdownIsUnconfirmed_DoesNotStartReplacement(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        upgrade._native_frontdoor,
        "_pin_managed_executable",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        upgrade._native_frontdoor, "selected_managed_windows_version", lambda _root: "1.1.0"
    )
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: "1.1.0")
    monkeypatch.setattr(cli_main, "_native_tg_version_matches", lambda *_args: True)
    monkeypatch.setattr(
        session_daemon,
        "stop_session_daemon",
        lambda _root: {"stopped": False, "unconfirmed_reason": "still_running"},
    )
    monkeypatch.setattr(
        upgrade._self.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("do not start while the old daemon may still live")
        ),
    )

    native_path = tmp_path / "bin" / "tg.exe"
    result = upgrade._restart_managed_session_daemon({"root": "repo"}, native_path, "1.1.0")

    assert "could not confirm session daemon shutdown" in result


def test_managedUpgrade_WhenDaemonPinFails_ReturnsVisibleWarning(monkeypatch, tmp_path):
    def fail_pin(_path, _held):
        raise OSError("launcher pin refused")

    monkeypatch.setattr(upgrade._native_frontdoor, "_pin_managed_executable", fail_pin)

    result = upgrade._restart_managed_session_daemon({"root": "repo"}, tmp_path / "tg.exe", "1.1.0")

    assert result == (
        "WARNING: managed upgrade could not restart the session daemon for repo: "
        "launcher pin refused"
    )


def test_upgrade_WhenDirectInstallPs1VenvIsCurrent_ShortCircuitsWithoutStaging(
    monkeypatch, tmp_path
) -> None:
    install_root = tmp_path / ".tensor-grep"
    executable = install_root / ".venv" / "Scripts" / "python.exe"
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: None,
    )
    checked: list[tuple[Path, str]] = []
    monkeypatch.setattr(
        upgrade,
        "direct_managed_windows_venv_trusted",
        lambda root, exe: checked.append((root, exe)) or True,
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_stable_dispatcher_matches_release",
        lambda version, path: version == "1.1.0" and path == install_root / "bin" / "tg.exe",
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda *_args: pytest.fail("direct install.ps1 current runtime must not restage"),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0
    assert checked == [(install_root, str(executable))]
    assert "already at the latest PyPI version (1.1.0)" in result.output


def test_upgrade_WhenDirectInstallPs1DispatcherMismatches_StagesGeneration(
    monkeypatch, tmp_path
) -> None:
    install_root = tmp_path / ".tensor-grep"
    executable = install_root / ".venv" / "Scripts" / "python.exe"
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: None,
    )
    monkeypatch.setattr(upgrade, "direct_managed_windows_venv_trusted", lambda _root, _exe: True)
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_stable_dispatcher_matches_release",
        lambda _version, _path: False,
    )
    staged_versions: list[tuple[str, str]] = []
    staged = cli_main._native_frontdoor.ManagedWindowsRuntimeInstall("d" * 32, "1.1.0", "uv", "cpu")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda _exe, package_spec, version: (
            staged_versions.append((package_spec, version)) or staged
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0
    assert staged_versions == [("tensor-grep==1.1.0", "1.1.0")]
    assert "Successfully upgraded tensor-grep to 1.1.0 via managed staging." in result.output


def test_upgrade_WhenDirectVenvExecutableIsForeign_DoesNotShortCircuit(
    monkeypatch, tmp_path
) -> None:
    foreign_executable = tmp_path / "other" / "python.exe"
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(sys, "executable", str(foreign_executable))
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        lambda _root: None,
    )
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "_stable_dispatcher_matches_release",
        lambda _version, _path: pytest.fail(
            "untrusted/foreign executable must fail before dispatcher check"
        ),
    )
    staged_versions: list[tuple[str, str]] = []
    staged = cli_main._native_frontdoor.ManagedWindowsRuntimeInstall("e" * 32, "1.1.0", "uv", "cpu")
    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "stage_managed_windows_runtime",
        lambda _exe, package_spec, version: (
            staged_versions.append((package_spec, version)) or staged
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0
    assert staged_versions == [("tensor-grep==1.1.0", "1.1.0")]


def test_upgrade_WhenRuntimeSelectionIsCorrupt_StillRaisesManagedWindowsUpgradeError(
    monkeypatch, tmp_path
) -> None:
    install_root = tmp_path / ".tensor-grep"
    executable = install_root / ".venv" / "Scripts" / "python.exe"
    _patch_managed_upgrade(monkeypatch, tmp_path, "1.1.0", "1.1.0")
    monkeypatch.setattr(sys, "executable", str(executable))

    def fail_selection(_root: Path) -> str | None:
        raise RuntimeError("managed runtime selector cannot be trusted: corrupt json")

    monkeypatch.setattr(
        cli_main._native_frontdoor,
        "selected_managed_windows_version",
        fail_selection,
    )
    monkeypatch.setattr(
        upgrade,
        "direct_managed_windows_venv_trusted",
        lambda _root, _exe: pytest.fail("corrupt selector must not fall back to direct venv check"),
    )

    with pytest.raises(upgrade.ManagedWindowsUpgradeError, match="corrupt json"):
        upgrade.try_managed_windows_upgrade(
            str(executable), "1.1.0", "1.1.0", "tensor-grep==1.1.0", None
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows handle and ACL pinning test")
def test_direct_managed_windows_venv_trusted_VerifiesRealPinnedHandles(
    trusted_base_dir: Path, tmp_path: Path
) -> None:
    install_root = trusted_base_dir / f"direct-venv-{tmp_path.name}"
    scripts_dir = install_root / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    managed_python = scripts_dir / "python.exe"
    managed_python.write_bytes(b"MZ-stub")
    foreign_python = trusted_base_dir / f"foreign-{tmp_path.name}.exe"
    foreign_python.write_bytes(b"MZ-stub")

    assert upgrade.direct_managed_windows_venv_trusted(install_root, str(managed_python)) is True
    assert upgrade.direct_managed_windows_venv_trusted(install_root, str(foreign_python)) is False
    assert upgrade.direct_managed_windows_venv_trusted(install_root, "python.exe") is False
    assert upgrade.direct_managed_windows_venv_trusted(install_root, "") is False
