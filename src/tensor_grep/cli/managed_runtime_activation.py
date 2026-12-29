"""Windows managed-runtime activation and staging implementation.

The public/private compatibility seams remain in ``native_frontdoor``.  This module resolves that
facade at call time so tests and callers that patch those seams keep controlling the implementation.
"""

from __future__ import annotations

import ctypes
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from tensor_grep.cli.native_frontdoor import ManagedWindowsRuntimeInstall


_ACTIVATION_WORKER_PROGRAM = (
    "import sys; from pathlib import Path; "
    "from tensor_grep.cli.native_frontdoor import _activate_managed_generation_after_parent; "
    "raise SystemExit(_activate_managed_generation_after_parent("
    "int(sys.argv[1]),int(sys.argv[2]),Path(sys.argv[3]),sys.argv[4],sys.argv[5]))"
)
# Written by the staged version's worker and read by the version still running: keep it stable.
_ACTIVATION_FAILURE = re.compile(
    r"activation (?:failed|pending after selector publication attempt) "
    r"for ([0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}): (.*)"
)


def _one_line(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


def _frontdoor() -> ModuleType:
    from tensor_grep.cli import native_frontdoor

    return native_frontdoor


def _close_selector_descriptor(descriptor: int) -> None:
    os.close(descriptor)


def managed_windows_install_root(executable: str) -> Path | None:
    """Return the managed root after validating its profile, ancestry, and opened handles."""
    frontdoor = _frontdoor()
    if not sys.platform.startswith("win"):
        return None
    executable_path = Path(executable).expanduser().absolute()
    scripts = executable_path.parent
    venv = scripts.parent
    if scripts.name.casefold() != "scripts" or venv.name.casefold() != ".venv":
        return None
    if executable_path.name.casefold() != "python.exe":
        return None
    parent = venv.parent
    if parent.name.casefold() == ".tensor-grep":
        root = parent
    elif (
        re.fullmatch(r"[0-9a-f]{32}", parent.name) is not None
        and parent.parent.name.casefold() == "runtimes"
        and parent.parent.parent.name.casefold() == ".tensor-grep"
    ):
        root = parent.parent.parent
    else:
        return None
    from tensor_grep.cli import session_daemon_trust as trust
    from tensor_grep.cli.managed_runtime_candidate import _windows_profile_directory

    authority = (_windows_profile_directory() / ".tensor-grep").absolute()

    def path_key(value: Path) -> str:
        return os.path.normcase(os.path.normpath(os.fspath(value)))

    if path_key(root) != path_key(authority):
        raise RuntimeError("managed Windows runtime is outside the OS-verified user profile")
    if not trust._ancestors_trusted(authority):
        raise RuntimeError("managed Windows runtime root or ancestry is not trusted")
    with ExitStack() as held:
        frontdoor._pin_managed_directory(authority, held)
    return authority


def publish_managed_generation(
    install_root: Path,
    generation: str,
    version: str,
    held: ExitStack,
    publication_attempted: list[bool] | None = None,
) -> None:
    """Publish one verified generation under the caller's selector lock and pins."""
    from tensor_grep.io import windows_publication

    frontdoor = _frontdoor()
    selector_path = install_root / "runtime-selection.json"
    selector_bytes = frontdoor.encode_selection(
        frontdoor.ManagedRuntimeSelection(generation, version)
    )
    frontdoor._ensure_managed_generation_not_older(install_root, version)

    parent_final = frontdoor._pin_managed_directory(install_root, held)
    temporary_path = selector_path.with_name(f"{selector_path.name}.{frontdoor.uuid4().hex}.tmp")
    descriptor = None
    replacement_attempted = False
    body_error: BaseException | None = None
    try:
        from tensor_grep.cli import session_daemon_winsec as winsec

        sid = winsec.current_user_sid()
        if sid is None:
            raise RuntimeError("managed selector owner could not be determined")
        target_owner = winsec.elevated_target_owner_sid(install_root)
        descriptor = windows_publication.open_temporary(temporary_path, restrict_to_sid=sid)
        with os.fdopen(descriptor, "wb", closefd=False) as output:
            output.write(selector_bytes)
            output.flush()
            os.fsync(output.fileno())
        frontdoor._validate_managed_publication_descriptor(
            descriptor, parent_final, temporary_path.name
        )
        replacement_attempted = True
        if publication_attempted is not None:
            publication_attempted[0] = True
        windows_publication.replace_open(descriptor, selector_path)
        frontdoor._validate_managed_publication_descriptor(
            descriptor, parent_final, selector_path.name
        )
        import msvcrt

        descriptor_handle = msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
        if not winsec.normalize_elevated_handle_owner_checked(descriptor_handle, target_owner):
            raise RuntimeError("managed selector owner normalization failed")
        frontdoor._validate_managed_publication_descriptor(
            descriptor, parent_final, selector_path.name
        )
        from tensor_grep.cli.managed_runtime_selection import decode_selection

        os.lseek(descriptor, 0, os.SEEK_SET)
        exact_bytes = os.read(descriptor, 513)
        if len(exact_bytes) > 512 or decode_selection(
            exact_bytes
        ) != frontdoor.ManagedRuntimeSelection(generation, version):
            raise RuntimeError("managed selector read-back failed")
        frontdoor._validate_managed_publication_descriptor(
            descriptor, parent_final, selector_path.name
        )
        from tensor_grep.cli.managed_runtime_reader import read_managed_runtime

        resolved = read_managed_runtime(trusted_root=install_root, _selection_share=7)
        if resolved is None or resolved.selection != frontdoor.ManagedRuntimeSelection(
            generation, version
        ):
            raise RuntimeError("stable dispatcher did not resolve the activated generation")
        frontdoor._validate_managed_publication_descriptor(
            descriptor, parent_final, selector_path.name
        )
    except BaseException as exc:
        body_error = exc

    cleanup_errors: list[BaseException] = []
    if descriptor is not None:
        discard_temporary = not replacement_attempted
        if replacement_attempted and sys.platform == "win32" and os.name == "nt":
            try:
                import msvcrt

                from tensor_grep.cli import managed_runtime_reader as reader
                from tensor_grep.cli import session_daemon_winsec as winsec

                discard_temporary = reader._is_direct_child(
                    winsec.final_path(
                        msvcrt.get_osfhandle(descriptor)  # type: ignore[attr-defined]
                    ),
                    parent_final,
                    temporary_path.name,
                )
            except BaseException as exc:
                cleanup_errors.append(exc)
        if discard_temporary:
            try:
                windows_publication.discard_open(descriptor)
            except BaseException as exc:
                cleanup_errors.append(exc)
        try:
            _close_selector_descriptor(descriptor)
        except BaseException as exc:
            cleanup_errors.append(exc)

    if body_error is not None:
        if cleanup_errors:
            raise BaseExceptionGroup(
                "managed selector publication and cleanup failed",
                [body_error, *cleanup_errors],
            ) from body_error
        raise body_error.with_traceback(body_error.__traceback__)
    if len(cleanup_errors) == 1:
        raise cleanup_errors[0]
    if cleanup_errors:
        raise BaseExceptionGroup("managed selector cleanup failed", cleanup_errors)


def stable_dispatcher_matches_release(version: str, stable_path: Path) -> bool:
    """Keep a launcher only when its bytes match a checksum-listed release asset."""
    frontdoor = _frontdoor()
    with ExitStack() as held:
        try:
            frontdoor._pin_managed_executable(stable_path, held)
        except (OSError, RuntimeError):
            return False
        checksums = frontdoor._self._fetch_native_frontdoor_checksums(version)
        if checksums is None:
            return False
        return any(
            frontdoor._self._native_frontdoor_checksum_error(
                stable_path, candidate.asset_name, checksums
            )
            is None
            for candidate, _url in frontdoor._self._native_frontdoor_download_candidates(version)
        )


def normalize_generation_owner(
    generation_root: Path, stable_path: Path, target_owner: str | None
) -> None:
    from tensor_grep.cli import session_daemon_winsec as winsec

    frontdoor = _frontdoor()
    meta_path = frontdoor.native_frontdoor_metadata_path(stable_path)
    if not winsec.normalize_elevated_generation(
        generation_root, stable_path, meta_path, target_owner
    ):
        frontdoor._LOGGER.warning("elevated owner normalization incomplete for %s", generation_root)


def pin_stable_launcher_directory(install_root: Path, held: ExitStack) -> Path:
    from tensor_grep.cli import session_daemon_winsec as winsec

    frontdoor = _frontdoor()
    frontdoor._pin_managed_directory(install_root, held)
    stable_bin = install_root / "bin"
    winsec.ensure_managed_directory(stable_bin, winsec.current_user_sid())
    frontdoor._pin_managed_directory(stable_bin, held)
    winsec.normalize_elevated_owner_checked(
        stable_bin, winsec.elevated_target_owner_sid(install_root), directory=True
    )
    return stable_bin / "tg.exe"


def schedule_managed_activation(
    candidate_python: Path,
    install_root: Path,
    generation: str,
    expected_version: str,
    parent_handle: int,
    held: ExitStack,
) -> Path:
    """Start an isolated helper and return only after its pinned preflight is ready."""
    from ctypes import wintypes

    from tensor_grep.cli import session_daemon_winsec as winsec

    frontdoor = _frontdoor()
    if winsec.process_is_elevated():
        raise RuntimeError("managed activation refuses to execute from an elevated token")
    ready_handle: int | None = None
    process_handle = None
    child = None
    kernel = None
    logs_path = install_root / "logs"
    status_path = logs_path / f"activation-{generation}.log"
    stderr_path = logs_path / f"activation-{generation}.stderr.log"
    try:
        frontdoor.encode_selection(frontdoor.ManagedRuntimeSelection(generation, expected_version))
        generation_root = install_root / "runtimes" / generation
        expected_python = generation_root / ".venv" / "Scripts" / "python.exe"
        if frontdoor._canonical_windows_path(candidate_python) != frontdoor._canonical_windows_path(
            expected_python
        ):
            raise RuntimeError("activation Python does not match the selected generation")
        frontdoor._pin_managed_directory(install_root, held)
        frontdoor._pin_managed_directory(install_root / "runtimes", held)
        frontdoor._pin_managed_generation_executables(generation_root, held)
        sid = winsec.current_user_sid()
        if sid is None:
            raise RuntimeError("activation stderr owner identity unavailable")
        target_owner = winsec.elevated_target_owner_sid(install_root)
        winsec.ensure_managed_directory(logs_path, sid, target_owner=target_owner)
        frontdoor._pin_managed_directory(logs_path, held)

        ready_handle = frontdoor._create_activation_ready_event()
        startup = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
        startup.lpAttributeList = {"handle_list": [parent_handle, ready_handle]}
        flag_candidates = winsec.detached_windows_creationflag_candidates()
        with winsec.open_confined_log_file(stderr_path, sid, target_owner=target_owner) as err_log:
            for index, flags in enumerate(flag_candidates):
                try:
                    # fmt: off
                    child = frontdoor._self.subprocess.Popen(
                        [
                            str(expected_python), "-I", "-c", _ACTIVATION_WORKER_PROGRAM,
                            str(parent_handle), str(ready_handle), str(install_root),
                            generation, expected_version,
                        ],
                        stdin=frontdoor._self.subprocess.DEVNULL,
                        stdout=frontdoor._self.subprocess.DEVNULL,
                        stderr=err_log, close_fds=True, startupinfo=startup, creationflags=flags,
                    )
                    # fmt: on
                    break
                except OSError as exc:
                    if index + 1 < len(flag_candidates) and getattr(exc, "winerror", None) == 5:
                        continue
                    raise
        assert child is not None
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel.SetHandleInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        kernel.SetHandleInformation.restype = wintypes.BOOL
        for inherited in (parent_handle, ready_handle):
            if not kernel.SetHandleInformation(inherited, 1, 0):
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        process_handle = winsec.open_process(child.pid)
        if process_handle is None:
            raise RuntimeError("cannot open activation helper process for readiness wait")
        handles = (wintypes.HANDLE * 2)(ready_handle, process_handle)
        kernel.WaitForMultipleObjects.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel.WaitForMultipleObjects.restype = wintypes.DWORD
        waited = frontdoor._wait_for_managed_activation_ready(kernel, handles)
        if waited == 1:
            raise RuntimeError("activation helper exited before candidate preflight was ready")
        if waited == 258:
            raise TimeoutError("activation helper did not become ready within 90 seconds")
        if waited != 0:
            raise RuntimeError("activation helper readiness wait failed")
        return status_path
    except BaseException as exc:
        settled = child is None
        cleanup_interruption: BaseException | None = None
        try:
            if child is not None and process_handle is not None:
                winsec.terminate_process(process_handle)
                settled = winsec.wait_process(process_handle, 5_000)
            elif child is not None:
                child.terminate()
                child.wait(timeout=5)
                settled = True
        except BaseException as cleanup_exc:
            cleanup_interruption = cleanup_exc
            try:
                if process_handle is not None:
                    settled = winsec.wait_process(process_handle, 5_000)
                elif child is not None:
                    child.wait(timeout=5)
                    settled = True
            except BaseException as retry_exc:
                if not isinstance(retry_exc, Exception):
                    setattr(
                        retry_exc,
                        frontdoor._MANAGED_ACTIVATION_WORKER_MAY_LIVE,
                        True,
                    )
                    raise retry_exc from exc
                settled = child is not None and child.poll() is not None
        if not settled:
            if cleanup_interruption is not None and not isinstance(cleanup_interruption, Exception):
                setattr(
                    cleanup_interruption,
                    frontdoor._MANAGED_ACTIVATION_WORKER_MAY_LIVE,
                    True,
                )
                raise cleanup_interruption from exc
            setattr(exc, frontdoor._MANAGED_ACTIVATION_WORKER_MAY_LIVE, True)
            if isinstance(exc, Exception):
                raise frontdoor._ManagedActivationUnsettledError(
                    "activation helper may still be running; staged generation retained"
                ) from exc
        elif cleanup_interruption is not None and not isinstance(cleanup_interruption, Exception):
            raise cleanup_interruption from exc
        raise
    finally:
        winsec.close_handle(parent_handle)
        if ready_handle is not None:
            winsec.close_handle(ready_handle)
        if process_handle is not None:
            winsec.close_handle(process_handle)


def activate_managed_generation_after_parent(
    parent_handle: int,
    ready_handle: int,
    install_root: Path,
    generation: str,
    version: str,
) -> int:
    """Wait for the old launcher, repair its stable dispatcher, then publish selection."""
    from tensor_grep.cli import session_daemon_winsec as winsec
    from tensor_grep.cli.managed_runtime_candidate import (
        _verify_managed_candidate_python,
        _windows_profile_directory,
    )

    frontdoor = _frontdoor()
    with ExitStack() as resources:
        resources.callback(winsec.close_handle, parent_handle)
        resources.callback(winsec.close_handle, ready_handle)
        status_path: Path | None = None
        target_owner: str | None = None
        selector_attempted = [False]
        with ExitStack() as held:
            try:
                expected_root = (_windows_profile_directory() / ".tensor-grep").absolute()
                if winsec.process_is_elevated():
                    raise RuntimeError(
                        "managed activation refuses to execute from an elevated token"
                    )
                if frontdoor._canonical_windows_path(
                    install_root
                ) != frontdoor._canonical_windows_path(expected_root):
                    raise RuntimeError(
                        "activation root does not match the OS-verified user profile"
                    )
                if re.fullmatch(r"[0-9a-f]{32}", generation) is None:
                    raise RuntimeError("activation generation is not a valid UUID")
                version_pattern = (
                    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\."
                    r"(?:0|[1-9][0-9]*)"
                )
                if re.fullmatch(version_pattern, version) is None:
                    raise RuntimeError("activation version is not a stable x.y.z version")

                install_root = expected_root
                frontdoor._pin_managed_directory(install_root, held)
                target_owner = winsec.elevated_target_owner_sid(install_root)
                logs_path = install_root / "logs"
                winsec.ensure_managed_directory(
                    logs_path, winsec.current_user_sid(), target_owner=target_owner
                )
                frontdoor._pin_managed_directory(logs_path, held)
                status_path = logs_path / f"activation-{generation}.log"

                runtimes = install_root / "runtimes"
                frontdoor._pin_managed_directory(runtimes, held)
                generation_root = runtimes / generation
                frontdoor._pin_managed_directory(generation_root, held)
                frontdoor._pin_managed_generation_executables(generation_root, held)
                candidate_python = generation_root / ".venv" / "Scripts" / "python.exe"
                _verify_managed_candidate_python(candidate_python, version)
                frontdoor._signal_activation_ready(ready_handle)
                if not winsec.wait_process(parent_handle, 900_000):
                    raise RuntimeError(
                        "native launcher did not exit before the activation deadline"
                    )

                stable_path = frontdoor._pin_stable_launcher_directory(install_root, held)
                from tensor_grep.cli._index_lock import index_lock

                with index_lock(install_root / "runtime-selection.json"):
                    frontdoor._ensure_managed_generation_not_older(install_root, version)
                    if not frontdoor._stable_dispatcher_matches_release(version, stable_path):
                        frontdoor._install_release_native_frontdoor(
                            version,
                            stable_path,
                            verify_destination=False,
                            _managed_source=True,
                        )
                    frontdoor._normalize_generation_owner(
                        generation_root, stable_path, target_owner
                    )
                    frontdoor._publish_managed_generation(
                        install_root, generation, version, held, selector_attempted
                    )
                frontdoor.atomic_write_bytes_anchored(
                    status_path,
                    f"activated {version} generation {generation}\n".encode(),
                )
                winsec.normalize_elevated_owner_checked(status_path, target_owner)
                return 0
            except Exception as exc:
                state = (
                    "pending after selector publication attempt"
                    if selector_attempted[0]
                    else "failed"
                )
                summary = _one_line(
                    f"activation {state} for {version}: {type(exc).__name__}: {str(exc)[:300]}"
                )
                if status_path is not None:
                    try:
                        frontdoor.atomic_write_bytes_anchored(status_path, f"{summary}\n".encode())
                        winsec.normalize_elevated_owner_checked(status_path, target_owner)
                    except OSError as log_exc:
                        if sys.stderr is not None:
                            print(
                                f"{summary}; failed to write activation status log "
                                f"{status_path}: {type(log_exc).__name__}: {log_exc}",
                                file=sys.stderr,
                                flush=True,
                            )
                elif sys.stderr is not None:
                    print(summary, file=sys.stderr, flush=True)
                return 1


def failed_activation_warning(running_version: str) -> str | None:
    """Warn when the newest activation log says a version newer than this one did not activate."""
    frontdoor = _frontdoor()
    try:
        root = frontdoor.managed_windows_install_root(sys.executable)
        if root is None:
            return None
        logs = [
            (path.lstat(), path)
            for path in (root / "logs").glob("activation-*.log")
            if not path.name.endswith(".stderr.log")
        ]
        if not logs:
            return None
        info, newest = max(logs, key=lambda entry: entry[0].st_mtime)
        if not stat.S_ISREG(info.st_mode):
            return None
        # A Python environment younger than the log was installed after the failure.
        environment = Path(sys.prefix) / "pyvenv.cfg"
        if environment.is_file() and environment.stat().st_mtime > info.st_mtime:
            return None
        with newest.open("rb") as stream:
            first_line = stream.read(4096).decode("utf-8", "replace").split("\n", 1)[0]
    except (OSError, RuntimeError, ValueError):
        return None
    found = _ACTIVATION_FAILURE.match(first_line)
    if found is None or not frontdoor._is_version_newer(found[1], running_version):
        return None
    return _one_line(
        f"`tg update` could not activate tensor-grep {found[1]}, so this install is still "
        f"{running_version}. Reason: {found[2][:400]} -- run `tg update` again. Log: {newest}"
    )


def stage_managed_windows_runtime(
    executable: str,
    package_spec: str,
    expected_version: str,
    *,
    expected_source_version: str | None = None,
) -> ManagedWindowsRuntimeInstall:
    """Install a verified generation beside the active runtime, then select it."""
    from tensor_grep.cli import managed_runtime_candidate as candidate
    from tensor_grep.cli import session_daemon_winsec as winsec
    from tensor_grep.cli._index_lock import index_lock

    frontdoor = _frontdoor()
    install_root = frontdoor.managed_windows_install_root(executable)
    if install_root is None:
        raise RuntimeError("executable is not a Windows managed tensor-grep Python runtime")
    if winsec.process_is_elevated():
        raise RuntimeError("managed runtime staging refuses an elevated token")
    generation = frontdoor.uuid4().hex
    frontdoor.encode_selection(frontdoor.ManagedRuntimeSelection(generation, expected_version))
    generation_root = install_root / "runtimes" / generation
    candidate_python = generation_root / ".venv" / "Scripts" / "python.exe"
    native_path = generation_root / "bin" / "tg.exe"
    selector_path = install_root / "runtime-selection.json"
    held = frontdoor.ExitStack()
    selector_attempted = [False]
    try:
        frontdoor._pin_managed_directory(install_root, held)
        source_python = Path(executable).absolute()
        frontdoor._pin_managed_executable(source_python, held)
        source_profile = candidate._managed_candidate_profile(source_python)
        if (
            expected_source_version is not None
            and source_profile.version != expected_source_version
        ):
            raise RuntimeError("managed source runtime changed during recovery")
        normalized_spec = candidate._managed_candidate_package_spec(
            package_spec, detected_extras=source_profile.extras
        )
        runtimes_root = install_root / "runtimes"
        sid = winsec.current_user_sid()
        if sid is None or not winsec.create_directory_restricted(str(runtimes_root), sid):
            raise RuntimeError("managed runtimes directory cannot be created")
        frontdoor._pin_managed_directory(runtimes_root, held)
        target_owner = winsec.elevated_target_owner_sid(install_root)
        winsec.normalize_elevated_owner_checked(runtimes_root, target_owner, directory=True)
        winsec.preflight_managed_activation_targets(
            install_root,
            sid,
            held,
            frontdoor._pin_managed_directory,
            create_missing=False,
        )
        # Failed generations stay unselected; recursive path cleanup races Windows swaps.
        if not winsec.create_directory_restricted(str(generation_root), sid, exist_ok=False):
            raise RuntimeError("generation already exists or cannot be created")
        frontdoor._pin_managed_directory(generation_root, held)

        candidate._create_managed_candidate_venv(source_python, candidate_python.parent.parent)

        source_cuda = source_profile.cuda if "gpu-win" in normalized_spec else None
        source_torch_auxiliaries = (
            source_profile.torch_auxiliaries if "gpu-win" in normalized_spec else ()
        )
        expected_cuda = (source_cuda or "cpu") if "gpu-win" in normalized_spec else None
        install_method = candidate._run_managed_candidate_install(
            candidate_python,
            normalized_spec,
            source_cuda=source_cuda,
            source_torch_auxiliaries=source_torch_auxiliaries,
            source_extras=source_profile.extras,
        )
        candidate._verify_managed_candidate_python(
            candidate_python,
            expected_version,
            expected_cuda=expected_cuda,
            expected_torch_auxiliaries=source_torch_auxiliaries,
        )
        if not winsec.create_directory_restricted(str(native_path.parent), sid, exist_ok=False):
            raise RuntimeError("managed native directory already exists or cannot be created")
        frontdoor._pin_managed_directory(native_path.parent, held)
        native_result = frontdoor._install_release_native_frontdoor(
            expected_version,
            native_path,
            verify_destination=False,
            _managed_source=True,
            _fresh_destination=True,
            _managed_held=held,
        )
        frontdoor._pin_managed_generation_executables(generation_root, held)
        stable_path = frontdoor._pin_stable_launcher_directory(install_root, held)
        frontdoor._normalize_generation_owner(generation_root, stable_path, target_owner)
        winsec.preflight_managed_activation_targets(
            install_root,
            sid,
            held,
            frontdoor._pin_managed_directory,
            create_missing=True,
        )
        parent_handle = frontdoor._open_native_parent_handle(stable_path)
        if parent_handle is not None:
            status_path = frontdoor._schedule_managed_activation(
                candidate_python,
                install_root,
                generation,
                expected_version,
                parent_handle,
                held,
            )
            return cast(
                "ManagedWindowsRuntimeInstall",
                frontdoor.ManagedWindowsRuntimeInstall(
                    generation,
                    expected_version,
                    install_method,
                    native_result.flavor,
                    activation_pending=True,
                    activation_log=status_path,
                ),
            )

        with index_lock(selector_path):
            frontdoor._ensure_managed_generation_not_older(install_root, expected_version)
            if not frontdoor._stable_dispatcher_matches_release(expected_version, stable_path):
                frontdoor._install_release_native_frontdoor(
                    expected_version,
                    stable_path,
                    verify_destination=False,
                    _managed_source=True,
                )
            frontdoor._normalize_generation_owner(generation_root, stable_path, target_owner)
            frontdoor._publish_managed_generation(
                install_root,
                generation,
                expected_version,
                held,
                selector_attempted,
            )
        return cast(
            "ManagedWindowsRuntimeInstall",
            frontdoor.ManagedWindowsRuntimeInstall(
                generation, expected_version, install_method, native_result.flavor
            ),
        )
    except BaseException as exc:
        if isinstance(exc, RuntimeError) or not isinstance(exc, Exception):
            raise
        raise RuntimeError(f"managed runtime staging failed: {exc}") from exc
    finally:
        try:
            held.close()
        except Exception as exc:
            frontdoor._LOGGER.warning(
                "managed runtime staging cleanup failed (%s)", type(exc).__name__
            )
