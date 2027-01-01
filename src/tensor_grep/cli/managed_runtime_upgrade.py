"""Safe Windows managed-runtime upgrade routing and daemon handoff."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import typer

from tensor_grep.cli import native_frontdoor as _native_frontdoor
from tensor_grep.cli import process_containment
from tensor_grep.cli._main_binding import _self as _self
from tensor_grep.cli.native_download_stream import isolated_subprocess_environment


class ManagedWindowsUpgradeError(RuntimeError):
    """A verified managed-runtime update failed and must not fall back in place."""


_UPGRADE_DEADLINE_SECONDS = 120.0


def run_upgrade(
    attempts: list[tuple[str, list[str]]],
) -> tuple[subprocess.CompletedProcess[str], str]:
    from tensor_grep.cli.pip_isolation import is_config_blind_pip_command

    errors: list[str] = []
    cwd = str(Path(sys.executable).parent)
    deadline = time.monotonic() + _UPGRADE_DEADLINE_SECONDS

    def run_bounded(command: list[str]) -> subprocess.CompletedProcess[str]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("managed runtime upgrade exceeded its 120s deadline")
        return process_containment.run_contained_command(
            command,
            check=True,
            cwd=cwd,
            env=isolated_subprocess_environment(command[0]),
            timeout=remaining,
            require_full_tree=True,
        )

    for label, cmd in attempts:
        try:
            if not Path(cmd[0]).is_absolute():
                raise RuntimeError("managed runtime upgrade refuses PATH-resolved executables")
            if label == "pip" and (
                not is_config_blind_pip_command(cmd)
                or Path(cmd[0]).resolve() != Path(sys.executable).resolve()
            ):
                raise RuntimeError(
                    "managed runtime upgrade refused a pip command that could load external "
                    "configuration"
                )
            result = run_bounded(cmd)
            return result, label
        except process_containment.ContainmentUnavailableError as exc:
            raise RuntimeError(
                "automatic tg upgrade is unavailable because this host cannot contain the "
                "complete installer process tree; use an externally supervised environment "
                "whose pip configuration files are disabled and whose only package index is "
                "https://pypi.org/simple"
            ) from exc
        except FileNotFoundError as exc:
            errors.append(f"{label}: {exc}")
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            combined = stderr or stdout or str(exc)
            errors.append(f"{label}: {combined}")
            if label == "pip" and "No module named pip" in combined:
                try:
                    run_bounded([sys.executable, "-I", "-m", "ensurepip", "--upgrade"])
                    result = run_bounded(cmd)
                    return result, "pip+ensurepip"
                except process_containment.ContainmentUnavailableError as exc:
                    raise RuntimeError(
                        "automatic tg upgrade is unavailable because this host cannot contain "
                        "the complete installer process tree; use an externally supervised "
                        "environment whose pip configuration files are disabled and whose only "
                        "package index is https://pypi.org/simple"
                    ) from exc
                except FileNotFoundError as ensurepip_error:
                    errors.append(f"ensurepip: {ensurepip_error}")
                except subprocess.CalledProcessError as ensurepip_error:
                    stderr = (ensurepip_error.stderr or "").strip()
                    stdout = (ensurepip_error.stdout or "").strip()
                    errors.append(f"ensurepip: {stderr or stdout or str(ensurepip_error)}")
                except (subprocess.TimeoutExpired, TimeoutError):
                    errors.append("ensurepip: managed runtime upgrade exceeded its 120s deadline")
                    break
        except (subprocess.TimeoutExpired, TimeoutError):
            errors.append(f"{label}: managed runtime upgrade exceeded its 120s deadline")
            break
    raise RuntimeError("; ".join(errors))


def try_managed_windows_upgrade(
    executable: str,
    previous_version: str | None,
    latest_version: str | None,
    package_spec: str,
    daemon_snapshot: dict[str, Any] | None,
) -> str | None:
    if not sys.platform.startswith("win"):
        return None
    try:
        install_root = _native_frontdoor.managed_windows_install_root(executable)
    except RuntimeError as exc:
        raise ManagedWindowsUpgradeError(str(exc)) from exc
    if install_root is None:
        return None
    if latest_version is None:
        raise ManagedWindowsUpgradeError(
            "cannot safely upgrade the managed Windows runtime because the latest "
            "PyPI version could not be verified"
        )
    if previous_version == latest_version:
        try:
            selected_version = _native_frontdoor.selected_managed_windows_version(install_root)
            runtime_is_current = selected_version == latest_version or (
                selected_version is None
                and direct_managed_windows_venv_trusted(install_root, executable)
            )
            launcher_is_current = (
                runtime_is_current
                and _native_frontdoor._stable_dispatcher_matches_release(
                    latest_version, install_root / "bin" / "tg.exe"
                )
            )
        except (OSError, RuntimeError) as exc:
            raise ManagedWindowsUpgradeError(
                f"cannot safely inspect the current managed runtime: {exc}"
            ) from exc
        if launcher_is_current:
            return f"tensor-grep is already at the latest PyPI version ({latest_version})."
    if previous_version is not None and _native_frontdoor._is_version_newer(
        previous_version, latest_version
    ):
        return (
            f"tensor-grep {previous_version} is installed; PyPI metadata reported "
            f"{latest_version}, so no downgrade was attempted."
        )
    try:
        staged = _native_frontdoor.stage_managed_windows_runtime(
            executable, package_spec, latest_version
        )
    except Exception as exc:
        raise ManagedWindowsUpgradeError(f"managed runtime staging failed: {exc}") from exc
    if staged.activation_pending:
        messages = [
            f"Verified tensor-grep {latest_version} staged; activation will follow after this command exits.",
            "Run `tg --version` in about a minute; a busy computer can need longer.",
            "If the version stays unchanged, `tg doctor` lists a logged activation failure.",
        ]
        root = str((daemon_snapshot or {}).get("root") or "").strip()
        if root:
            launcher = str(install_root / "bin" / "tg.exe")
            messages.extend([
                "After activation, restart the pre-existing session daemon with:",
                f"  {_powershell_command([launcher, 'session', 'daemon', 'stop', root])}",
                f"  {_powershell_command([launcher, 'session', 'daemon', 'start', root])}",
            ])
        if staged.activation_log is not None:
            messages.append(f"Activation log: {staged.activation_log}")
        return "\n".join(messages)

    messages = [
        f"Successfully upgraded tensor-grep to {latest_version} via managed staging.",
        f"Native asset flavor: {staged.native_flavor}.",
    ]
    daemon_message = _restart_managed_session_daemon(
        daemon_snapshot, install_root / "bin" / "tg.exe", latest_version
    )
    if daemon_message:
        messages.append(daemon_message)
    return "\n".join(messages)


def handle_managed_windows_upgrade(
    executable: str,
    previous_version: str | None,
    latest_version: str | None,
    package_spec: str,
    daemon_snapshot: dict[str, Any] | None,
) -> bool:
    message = try_managed_windows_upgrade(
        executable, previous_version, latest_version, package_spec, daemon_snapshot
    )
    if message is None:
        return False
    typer.echo(message)
    return True


def exit_managed_upgrade_error(error: ManagedWindowsUpgradeError) -> None:
    typer.echo("Error occurred while staging the managed Windows runtime upgrade.", err=True)
    typer.echo(str(error), err=True)
    sys.exit(1)


def _powershell_command(arguments: list[str]) -> str:
    return "& " + " ".join("'" + argument.replace("'", "''") + "'" for argument in arguments)


def _restart_managed_session_daemon(
    snapshot: dict[str, Any] | None, native_path: Path, expected_version: str
) -> str | None:
    if not snapshot:
        return None
    root = str(snapshot.get("root") or "").strip()
    if not root:
        return None
    try:
        from tensor_grep.cli._index_lock import index_lock
        from tensor_grep.cli.session_daemon import stop_session_daemon

        with ExitStack() as held:
            _native_frontdoor._pin_managed_executable(native_path, held)
            install_root = native_path.parent.parent
            with index_lock(install_root / "runtime-selection.json"):
                selected_version = _native_frontdoor.selected_managed_windows_version(install_root)
                if selected_version != expected_version:
                    return (
                        f"WARNING: managed upgrade activated, but the selected runtime was "
                        f"{selected_version or 'unknown'} instead of {expected_version}; "
                        "the session daemon was left untouched."
                    )
                installed_version = _self._native_tg_version(native_path)
                if not _self._native_tg_version_matches(expected_version, installed_version):
                    return (
                        f"WARNING: managed upgrade activated, but the pinned launcher did not "
                        f"report {expected_version}; the session daemon was left untouched."
                    )
                stopped = stop_session_daemon(root)
                if stopped.get("stopped") is not True:
                    return f"WARNING: managed upgrade could not confirm session daemon shutdown for {root}."
                started = _self.subprocess.run(
                    [str(native_path), "session", "daemon", "start", root, "--json"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=60,
                    check=False,
                )
                payload = json.loads(started.stdout)
                if (
                    started.returncode == 0
                    and isinstance(payload, dict)
                    and payload.get("running") is True
                    and _native_frontdoor.selected_managed_windows_version(install_root)
                    == expected_version
                ):
                    # The native start path only reports running after _probe_daemon accepts its
                    # package_version, and the selector lock prevents a concurrent generation swap.
                    return f"Session daemon restarted after managed upgrade for {root}."
                return (
                    f"WARNING: managed upgrade stopped the session daemon but did not confirm a "
                    f"{expected_version} daemon restart for {root} (exit code {started.returncode})."
                )
    except Exception as exc:
        return f"WARNING: managed upgrade could not restart the session daemon for {root}: {exc}"


def direct_managed_windows_venv_trusted(install_root: Path, executable: str) -> bool:
    """Verify ``executable`` is the pinned direct ``install.ps1`` managed venv Python."""
    if not sys.platform.startswith("win"):
        return False
    if not executable or "\x00" in executable:
        return False
    executable_path = Path(executable)
    if not executable_path.is_absolute():
        return False

    from tensor_grep.cli import managed_runtime_reader as reader
    from tensor_grep.cli import session_daemon_trust as trust
    from tensor_grep.cli import session_daemon_winsec as winsec

    venv_dir = install_root / ".venv"
    scripts_dir = venv_dir / "Scripts"
    expected_python = scripts_dir / "python.exe"
    try:
        with ExitStack() as held:
            _native_frontdoor._pin_managed_directory(install_root, held)
            _native_frontdoor._pin_managed_directory(venv_dir, held)
            scripts_final = _native_frontdoor._pin_managed_directory(scripts_dir, held)
            expected_handle = winsec.open_no_follow(str(expected_python), share=1)
            if expected_handle is None:
                return False
            held.callback(winsec.close_handle, expected_handle)
            if not trust._windows_integrity_handle_trusted(expected_handle):
                return False
            if winsec.link_count(expected_handle) != 1:
                return False
            expected_final = winsec.final_path(expected_handle)
            if not reader._is_direct_child(expected_final, scripts_final, "python.exe"):
                return False
            executable_handle = winsec.open_no_follow(str(executable_path), share=1)
            if executable_handle is None:
                return False
            held.callback(winsec.close_handle, executable_handle)
            if not trust._windows_integrity_handle_trusted(executable_handle):
                return False
            if winsec.link_count(executable_handle) != 1:
                return False
            executable_final = winsec.final_path(executable_handle)
            expected_key = reader._final_key(expected_final)
            executable_key = reader._final_key(executable_final)
            expected_id = winsec.file_id_info(expected_handle)
            executable_id = winsec.file_id_info(executable_handle)
            return (
                expected_key is not None
                and executable_key is not None
                and executable_key == expected_key
                and expected_id is not None
                and executable_id == expected_id
            )
    except (OSError, RuntimeError):
        return False
