"""Windows launcher repair: stale `tg.exe` COM bridges, Python-Scripts shadows, user PATH.

The tail half of the `cli/native_frontdoor.py` split (2026-08-20,
`src/tensor_grep/cli/_main_binding.py`). Everything that keeps a Windows install
resolving `tg` to the managed native front door rather than to a stale
`...\\Python\\Scripts\\tg.exe`: the COM-bridge marker files, the Scripts-launcher scan and
removal, the user-PATH reordering, the subprocess-resolution blocker probe, and the scheduled
background refresh. Nothing in `native_frontdoor.py` calls back into this module.

`_self` is `cli/main.py`'s module object, imported from `cli/_main_binding` -- notably
`_self.subprocess`, which the test suite patches on `main`. Read that module's docstring before
adding a bare cross-module reference.
"""

import json
import ntpath
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from tensor_grep.cli._index_lock import atomic_write_bytes_confined
from tensor_grep.cli._main_binding import _self as _self
from tensor_grep.cli.doctor_launcher_probe import (
    _WINDOWS_EXE_BRIDGE_MARKER as _WINDOWS_EXE_BRIDGE_MARKER,
)
from tensor_grep.cli.doctor_launcher_probe import (
    _WINDOWS_EXE_BRIDGE_MARKER_CONTENT as _WINDOWS_EXE_BRIDGE_MARKER_CONTENT,
)
from tensor_grep.cli.native_frontdoor import (
    _install_release_native_frontdoor as _install_release_native_frontdoor,
)
from tensor_grep.cli.native_frontdoor import (
    _managed_native_frontdoor_path as _managed_native_frontdoor_path,
)
from tensor_grep.cli.native_frontdoor import (
    _requested_native_frontdoor_flavor as _requested_native_frontdoor_flavor,
)
from tensor_grep.cli.native_frontdoor import (
    _windows_managed_native_bin_dir as _windows_managed_native_bin_dir,
)

# Cross-module reads back into the head half of the split. These are NOT patched on
# `main`, so a direct import is correct -- anything the test suite patches is reached
# through `_self` instead.
from tensor_grep.cli.native_frontdoor import (
    _WindowsStalePythonLauncher as _WindowsStalePythonLauncher,
)
from tensor_grep.cli.native_frontdoor import (
    _WindowsUnownedPythonLauncher as _WindowsUnownedPythonLauncher,
)
from tensor_grep.io import confined
from tensor_grep.io.confined import read_confined

_MAX_NATIVE_BYTES = 512 * 1024 * 1024


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _windows_exe_bridge_marker_path(path: Path) -> Path:
    return path.with_name(_WINDOWS_EXE_BRIDGE_MARKER)


def _windows_write_path(path: Path) -> tuple[Path, Path]:
    target = Path(os.path.abspath(path))
    if not target.anchor:
        raise OSError(f"Windows publication path has no filesystem anchor: {path}")
    return Path(target.anchor), target


def _capture_windows_write_target(path: Path, *, create_parents: bool = False) -> dict[str, object]:
    root, target = _windows_write_path(path)
    if create_parents:
        confined.prepare_directory(root, target.parent)
    parent_identity = confined.confined_parent_identity(root, target)
    file_identity: list[int] | None = None
    size: int | None = None
    if os.path.lexists(target):
        info = target.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1
        ):
            raise OSError(f"Windows publication refuses linked target: {target}")
        file_identity = [info.st_dev, info.st_ino]
        size = info.st_size
    if confined.confined_parent_identity(root, target) != parent_identity:
        raise OSError(f"Windows publication parent changed during authorization: {target.parent}")
    return {
        "path": str(target),
        "parent_identity": list(parent_identity),
        "file_identity": file_identity,
        "size": size,
    }


def _capture_windows_bridge_target(path: Path) -> dict[str, object]:
    target = _capture_windows_write_target(path)
    if path.name.lower() == "tg.exe":
        target["marker"] = _capture_windows_write_target(_windows_exe_bridge_marker_path(path))
    return target


def _capture_new_windows_write_target(
    path: Path, *, create_parents: bool = False
) -> dict[str, object]:
    _root, target = _windows_write_path(path)
    captured = _capture_windows_write_target(target, create_parents=create_parents)
    if captured["file_identity"] is not None:
        raise FileExistsError(f"Windows publication target already exists: {target}")
    return captured


def _target_identity(target: dict[str, object], name: str) -> tuple[int, int] | None:
    value = target.get(name)
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise OSError(f"invalid Windows publication {name}")
    first, second = value
    if (
        not isinstance(first, int)
        or isinstance(first, bool)
        or not isinstance(second, int)
        or isinstance(second, bool)
    ):
        raise OSError(f"invalid Windows publication {name}")
    return first, second


def _verify_windows_write_target(target: dict[str, object]) -> None:
    path_value = target.get("path")
    if type(path_value) is not str:
        raise OSError("invalid Windows publication path")
    current = _capture_windows_write_target(Path(path_value))
    if (
        current["path"] != path_value
        or current["parent_identity"] != target.get("parent_identity")
        or current["file_identity"] != target.get("file_identity")
    ):
        raise OSError(f"Windows publication target changed after authorization: {path_value}")


def _read_captured_windows_target(
    target: dict[str, object], *, max_bytes: int = _MAX_NATIVE_BYTES
) -> bytes:
    size = target.get("size")
    if type(size) is not int or size > max_bytes:
        raise OSError(f"Windows publication source exceeds {max_bytes} bytes")
    _verify_windows_write_target(target)
    root, path = _windows_write_path(Path(str(target["path"])))
    data = read_confined(root, path, size, require_single_link=True)
    _verify_windows_write_target(target)
    return data


def _publish_windows_write_target(
    target: dict[str, object],
    data: bytes,
    *,
    refresh_authorization: bool = False,
    publication_receipt: dict[str, bool] | None = None,
) -> tuple[int, int]:
    _verify_windows_write_target(target)
    path = Path(str(target["path"]))
    root, path = _windows_write_path(path)
    parent_identity = _target_identity(target, "parent_identity")
    assert parent_identity is not None
    file_identity = _target_identity(target, "file_identity")

    def _verify_single_link() -> None:
        if file_identity is not None and path.lstat().st_nlink != 1:
            raise OSError(f"Windows publication refuses multiply linked target: {path}")

    published_identity: tuple[int, int] | None = None

    def _capture_published_identity(descriptor: int, _temporary: Path) -> None:
        nonlocal published_identity
        info = os.fstat(descriptor)
        published_identity = (info.st_dev, info.st_ino)

    def _refresh_authorization() -> None:
        assert published_identity is not None
        target["file_identity"] = list(published_identity)
        target["size"] = len(data)
        if publication_receipt is not None:
            publication_receipt["published"] = True

    try:
        return atomic_write_bytes_confined(
            root,
            path,
            data,
            replace=file_identity is not None,
            expected_parent_identity=parent_identity,
            expected_file_identity=file_identity,
            before_publish=_verify_single_link,
            temp_ready=_capture_published_identity if refresh_authorization else None,
            after_publish=_refresh_authorization if refresh_authorization else None,
        )
    except BaseException:
        # A Windows rename can succeed and then surface an interrupt before after_publish.
        # Reconcile the temp-ready identity so the enclosing transaction can roll it back.
        if refresh_authorization and published_identity is not None:
            try:
                current = path.lstat()
                current_identity = (current.st_dev, current.st_ino)
                parent_unchanged = confined.confined_parent_identity(root, path) == parent_identity
            except OSError:
                pass
            else:
                if (
                    parent_unchanged
                    and stat.S_ISREG(current.st_mode)
                    and not getattr(current, "st_file_attributes", 0) & 0x400
                    and current.st_nlink == 1
                    and current_identity == published_identity
                ):
                    _refresh_authorization()
        raise


def _windows_write_snapshot(target: dict[str, object]) -> bytes | None:
    return (
        _read_captured_windows_target(target) if target.get("file_identity") is not None else None
    )


def _verify_published_bridge_bytes(target: dict[str, object], data: bytes) -> None:
    if _read_captured_windows_target(target) != data:
        raise OSError(f"Windows bridge bytes changed after publication: {target['path']}")
    marker = target.get("marker")
    if isinstance(marker, dict) and _read_captured_windows_target(marker) != (
        _WINDOWS_EXE_BRIDGE_MARKER_CONTENT.encode("ascii")
    ):
        raise OSError(f"Windows bridge marker changed after publication: {marker['path']}")


def _windows_bridge_snapshot(
    target: dict[str, object],
) -> tuple[bytes | None, bytes | None]:
    marker = target.get("marker")
    if marker is not None and not isinstance(marker, dict):
        raise OSError("invalid Windows bridge marker authorization")
    bridge_bytes = _windows_write_snapshot(target)
    marker_bytes = _windows_write_snapshot(marker) if isinstance(marker, dict) else None
    return bridge_bytes, marker_bytes


def _restore_windows_write_target(target: dict[str, object], data: bytes | None) -> None:
    if data is None:
        if target.get("file_identity") is not None:
            _unlink_captured_windows_target(target)
        target["file_identity"] = None
        target["size"] = None
        return
    _publish_windows_write_target(target, data, refresh_authorization=True)


def _restore_windows_bridge_target(
    target: dict[str, object],
    snapshot: tuple[bytes | None, bytes | None],
    *,
    restore_bridge: bool = True,
    restore_marker: bool = True,
) -> None:
    bridge_bytes, marker_bytes = snapshot
    marker = target.get("marker")
    rollback_errors: list[BaseException] = []
    if restore_marker and isinstance(marker, dict):
        try:
            _restore_windows_write_target(marker, marker_bytes)
        except BaseException as rollback_error:
            rollback_errors.append(rollback_error)
    if restore_bridge:
        try:
            _restore_windows_write_target(target, bridge_bytes)
        except BaseException as rollback_error:
            rollback_errors.append(rollback_error)
    if rollback_errors:
        raise BaseExceptionGroup("Windows bridge member rollback failed", rollback_errors)


def _publish_windows_bridge_target(
    target: dict[str, object],
    data: bytes,
    *,
    publication_receipts: dict[str, dict[str, bool]] | None = None,
    rollback_on_failure: bool = True,
) -> Path:
    marker = target.get("marker")
    receipts = publication_receipts or {
        "bridge": {"published": False},
        "marker": {"published": False},
    }
    snapshot = _windows_bridge_snapshot(target) if rollback_on_failure else None
    try:
        _publish_windows_write_target(
            target,
            data,
            refresh_authorization=True,
            publication_receipt=receipts["bridge"],
        )
        if isinstance(marker, dict):
            marker_data = _WINDOWS_EXE_BRIDGE_MARKER_CONTENT.encode("ascii")
            _publish_windows_write_target(
                marker,
                marker_data,
                refresh_authorization=True,
                publication_receipt=receipts["marker"],
            )
    except BaseException as publication_error:
        if rollback_on_failure and snapshot is not None:
            try:
                _restore_windows_bridge_target(
                    target,
                    snapshot,
                    restore_bridge=receipts["bridge"]["published"],
                    restore_marker=receipts["marker"]["published"],
                )
            except BaseException as rollback_error:
                raise BaseExceptionGroup(
                    "Windows bridge publication and rollback both failed", [rollback_error]
                ) from publication_error
        raise
    return Path(str(target["path"]))


def _publish_windows_bridge_targets(
    targets: list[dict[str, object]],
    data: bytes,
    verify: Callable[[Path], None],
) -> list[Path]:
    snapshots = [_windows_bridge_snapshot(target) for target in targets]
    receipts = [
        {"bridge": {"published": False}, "marker": {"published": False}} for _target in targets
    ]
    try:
        published: list[Path] = []
        for target, receipt in zip(targets, receipts, strict=True):
            path = _publish_windows_bridge_target(
                target,
                data,
                publication_receipts=receipt,
                rollback_on_failure=False,
            )
            _verify_published_bridge_bytes(target, data)
            verify(path)
            _verify_published_bridge_bytes(target, data)
            published.append(path)
        return published
    except BaseException as publication_error:
        rollback_errors: list[BaseException] = []
        members = zip(targets, snapshots, receipts, strict=True)
        for target, snapshot, receipt in reversed(list(members)):
            restore_bridge = receipt["bridge"]["published"]
            restore_marker = receipt["marker"]["published"]
            if not restore_bridge and not restore_marker:
                continue
            try:
                _restore_windows_bridge_target(
                    target,
                    snapshot,
                    restore_bridge=restore_bridge,
                    restore_marker=restore_marker,
                )
            except BaseException as rollback_error:
                rollback_errors.append(rollback_error)
        if rollback_errors:
            raise BaseExceptionGroup(
                "Windows bridge batch publication rollback failed", rollback_errors
            ) from publication_error
        raise


def _publish_windows_native_state(
    native_target: dict[str, object],
    native_bytes: bytes,
    bridge_targets: list[dict[str, object]],
    verify_native: Callable[[Path], None],
    verify_bridge: Callable[[Path], None],
    *,
    metadata_target: dict[str, object] | None = None,
    metadata_bytes: bytes | None = None,
) -> list[Path]:
    if (metadata_target is None) != (metadata_bytes is None):
        raise ValueError("metadata target and bytes must be provided together")
    native_snapshot = _windows_write_snapshot(native_target)
    metadata_snapshot = (
        _windows_write_snapshot(metadata_target) if metadata_target is not None else None
    )
    bridge_snapshots = [_windows_bridge_snapshot(target) for target in bridge_targets]
    native_receipt = {"published": False}
    metadata_receipt = {"published": False}
    bridge_receipts = [
        {"bridge": {"published": False}, "marker": {"published": False}}
        for _target in bridge_targets
    ]
    try:
        _publish_windows_write_target(
            native_target,
            native_bytes,
            refresh_authorization=True,
            publication_receipt=native_receipt,
        )
        if _read_captured_windows_target(native_target) != native_bytes:
            raise OSError("Windows native bytes changed after publication")
        verify_native(Path(str(native_target["path"])))
        if _read_captured_windows_target(native_target) != native_bytes:
            raise OSError("Windows native bytes changed during verification")
        if metadata_target is not None and metadata_bytes is not None:
            _publish_windows_write_target(
                metadata_target,
                metadata_bytes,
                refresh_authorization=True,
                publication_receipt=metadata_receipt,
            )
            if _read_captured_windows_target(metadata_target) != metadata_bytes:
                raise OSError("Windows native metadata changed after publication")
        published_bridges: list[Path] = []
        for target, receipt in zip(bridge_targets, bridge_receipts, strict=True):
            path = _publish_windows_bridge_target(
                target,
                native_bytes,
                publication_receipts=receipt,
                rollback_on_failure=False,
            )
            _verify_published_bridge_bytes(target, native_bytes)
            verify_bridge(path)
            _verify_published_bridge_bytes(target, native_bytes)
            published_bridges.append(path)
        return published_bridges
    except BaseException as publication_error:
        rollback_errors: list[BaseException] = []
        members = zip(bridge_targets, bridge_snapshots, bridge_receipts, strict=True)
        for target, snapshot, receipt in reversed(list(members)):
            restore_bridge = receipt["bridge"]["published"]
            restore_marker = receipt["marker"]["published"]
            if not restore_bridge and not restore_marker:
                continue
            try:
                _restore_windows_bridge_target(
                    target,
                    snapshot,
                    restore_bridge=restore_bridge,
                    restore_marker=restore_marker,
                )
            except BaseException as rollback_error:
                rollback_errors.append(rollback_error)
        if metadata_target is not None and metadata_receipt["published"]:
            try:
                _restore_windows_write_target(metadata_target, metadata_snapshot)
            except BaseException as rollback_error:
                rollback_errors.append(rollback_error)
        if native_receipt["published"]:
            try:
                _restore_windows_write_target(native_target, native_snapshot)
            except BaseException as rollback_error:
                rollback_errors.append(rollback_error)
        if rollback_errors:
            raise BaseExceptionGroup(
                "Windows native publication rollback failed", rollback_errors
            ) from publication_error
        raise


def _write_windows_exe_bridge_marker(
    path: Path, marker_target: dict[str, object] | None = None
) -> None:
    if path.name.lower() == "tg.exe":
        _publish_windows_write_target(
            marker_target or _capture_windows_write_target(_windows_exe_bridge_marker_path(path)),
            _WINDOWS_EXE_BRIDGE_MARKER_CONTENT.encode("ascii"),
        )


def _windows_managed_compat_shim_dirs() -> set[str]:
    if not sys.platform.startswith("win"):
        return set()
    from tensor_grep.cli.managed_runtime_candidate import _windows_profile_directory

    try:
        profile = _windows_profile_directory()
    except (AttributeError, OSError, RuntimeError):
        return set()
    return {
        _windows_path_part_key(str(profile / "bin")),
        _windows_path_part_key(str(profile / ".local" / "bin")),
    }


def _windows_report_only_path_tg_candidates(native_path: Path) -> list[Path]:
    if not sys.platform.startswith("win"):
        return []
    native_key = os.path.normcase(os.path.abspath(native_path))
    candidates: list[Path] = []
    seen: set[str] = set()
    for entry in _windows_path_parts(os.environ.get("PATH")):
        directory = _windows_local_absolute_path_entry(entry)
        if directory is None:
            continue
        for name in ("tg.exe", "tg.com"):
            candidate = Path(os.path.abspath(directory / name))
            key = os.path.normcase(str(candidate))
            if key == native_key or key in seen:
                continue
            seen.add(key)
            candidates.append(candidate)
    return candidates


def _windows_stale_tensor_grep_com_bridges(
    expected_version: str,
    native_path: Path,
    *,
    bridge_targets: list[dict[str, object]] | None = None,
) -> list[Path]:
    if not sys.platform.startswith("win"):
        return []
    trusted_native = _managed_native_frontdoor_path()
    if trusted_native is None or not _same_path(native_path, trusted_native):
        return []
    managed_compat_dirs = _windows_managed_compat_shim_dirs()
    if not managed_compat_dirs:
        return []
    bridges: list[Path] = []
    for candidate_path in _windows_report_only_path_tg_candidates(native_path):
        if (
            candidate_path.name.lower() != "tg.exe"
            or _windows_path_part_key(str(candidate_path.parent)) not in managed_compat_dirs
        ):
            continue
        if not os.path.lexists(candidate_path.parent):
            continue
        try:
            target = _capture_windows_bridge_target(candidate_path)
        except FileNotFoundError:
            continue
        marker = target.get("marker")
        if not isinstance(marker, dict) or marker.get("file_identity") is None:
            continue
        if _read_captured_windows_target(marker) != _WINDOWS_EXE_BRIDGE_MARKER_CONTENT.encode(
            "ascii"
        ):
            continue
        bridges.append(candidate_path)
        if bridge_targets is not None:
            bridge_targets.append(target)
    return bridges


def _windows_python_install_scripts_executable(candidate: Path) -> Path | None:
    # PATH layout is not authority to select and execute an adjacent interpreter.
    return None


def _windows_python_scripts_tensor_grep_package_version(
    python_executable: Path,
    launcher_path: Path,
) -> str | None:
    # A PATH-selected Python may be attacker-controlled; ownership stays unknown.
    return None


def _windows_tensor_grep_python_launcher_scan(
    expected_version: str,
    native_path: Path,
) -> tuple[list[_WindowsStalePythonLauncher], list[_WindowsUnownedPythonLauncher]]:
    candidates = _windows_report_only_path_tg_candidates(native_path)
    return [], [
        _WindowsUnownedPythonLauncher(path=path, version=None)
        for path in candidates
        if path.name.lower() == "tg.exe"
    ]


def _unlink_captured_windows_target(target: dict[str, object]) -> None:
    path = Path(str(target["path"]))
    root, path = _windows_write_path(path)
    parent_identity = _target_identity(target, "parent_identity")
    file_identity = _target_identity(target, "file_identity")
    assert parent_identity is not None and file_identity is not None
    if os.path.lexists(path):
        confined.unlink_confined(
            root,
            path,
            expected_parent_identity=parent_identity,
            expected_file_identity=file_identity,
        )
    elif confined.confined_parent_identity(root, path) != parent_identity:
        raise OSError(f"Windows launcher parent changed after authorization: {path.parent}")


def _remove_windows_stale_tensor_grep_python_launchers(
    expected_version: str,
    native_path: Path,
) -> str | None:
    candidates = [
        path
        for path in _windows_report_only_path_tg_candidates(native_path)
        if path.name.lower() == "tg.exe"
    ]
    if not candidates:
        return None
    rendered = "\n".join(f"- {path}" for path in candidates)
    return (
        "WARNING: PATH tg.exe candidates were left unchanged. PATH discovery does not grant "
        "tensor-grep authority to execute, uninstall, rename, or overwrite them. Reorder or "
        f"remove candidates manually if you own them (target version: {expected_version}):\n"
        f"{rendered}"
    )


def _refresh_windows_tensor_grep_com_bridges(
    expected_version: str,
    native_path: Path,
    bridge_paths: list[Path] | None = None,
    *,
    bridge_targets: list[dict[str, object]] | None = None,
) -> list[Path]:
    if not sys.platform.startswith("win"):
        return []
    paths = bridge_paths
    targets = bridge_targets
    if paths is None:
        targets = []
        paths = _self._windows_stale_tensor_grep_com_bridges(
            expected_version,
            native_path,
            bridge_targets=targets,
        )
    elif targets is None:
        targets = [_capture_windows_bridge_target(path) for path in paths]
    if [os.path.normcase(os.path.abspath(path)) for path in paths] != [
        os.path.normcase(str(target.get("path", ""))) for target in targets
    ]:
        raise OSError("Windows bridge paths do not match their captured authorizations")

    native_bytes = _read_captured_windows_target(_capture_windows_write_target(native_path))

    def _verify_bridge(bridge_path: Path) -> None:
        from tensor_grep.cli.native_frontdoor import _native_tg_version_from_verified_bytes

        installed_version = _native_tg_version_from_verified_bytes(native_bytes, bridge_path)
        if not _self._native_tg_version_matches(expected_version, installed_version):
            raise RuntimeError(
                "refreshed PATH tg.com bridge reported "
                f"{installed_version or 'no version'} instead of {expected_version}: "
                f"{bridge_path}"
            )

    return _publish_windows_bridge_targets(targets, native_bytes, _verify_bridge)


def _refreshed_com_bridge_message(expected_version: str, paths: list[Path]) -> str | None:
    if not paths:
        return None
    names = {path.name.lower() for path in paths}
    if names == {"tg.com"}:
        subject = f"PATH tg.com {'bridge' if len(paths) == 1 else 'bridges'}"
    elif names == {"tg.exe"}:
        subject = f"PATH tg.exe front-door {'copy' if len(paths) == 1 else 'copies'}"
    else:
        subject = f"PATH tensor-grep front-door {'copy' if len(paths) == 1 else 'copies'}"
    rendered_paths = "\n".join(f"- {path}" for path in paths)
    return f"Refreshed {len(paths)} {subject} to {expected_version}.\n{rendered_paths}"


def _windows_path_parts(path_value: str | None) -> list[str]:
    if not path_value:
        return []
    return [part.strip() for part in path_value.split(";") if part.strip()]


def _windows_local_absolute_path_entry(path_value: str) -> Path | None:
    """Return a local absolute PATH directory without touching UNC/device/relative names."""
    expanded = os.path.expandvars(path_value.strip().strip('"'))
    if not expanded:
        return None
    windows_text = expanded.replace("/", "\\")
    if windows_text.startswith("\\\\"):
        return None
    drive, _tail = ntpath.splitdrive(expanded)
    if drive:
        if len(drive) != 2 or drive[1] != ":" or not ntpath.isabs(expanded):
            return None
        return Path(os.path.abspath(expanded))
    # POSIX-shaped paths are accepted only by non-Windows test hosts. A real Windows
    # process requires an explicit local drive and therefore never reaches this branch.
    if os.name != "nt" and Path(expanded).is_absolute():
        return Path(os.path.abspath(expanded))
    return None


def _windows_trusted_log_path(prefix: str) -> Path:
    """Choose a detached-helper log below the OS Known Folder on a fixed local drive."""
    if not sys.platform.startswith("win"):
        raise OSError("Windows detached-helper logs require Windows profile authority")
    from tensor_grep.cli.managed_runtime_candidate import _windows_profile_directory

    raw_profile = _windows_profile_directory()
    if _windows_local_absolute_path_entry(str(raw_profile)) is None:
        raise OSError("Windows profile authority is not a local absolute path")
    profile = Path(os.path.abspath(raw_profile))
    if os.name == "nt":
        import ctypes

        drive_root = f"{profile.drive}\\"
        if ctypes.windll.kernel32.GetDriveTypeW(drive_root) != 3:  # type: ignore[attr-defined]
            raise OSError("Windows profile authority is not on a fixed local drive")
    return profile / ".tensor-grep" / "logs" / f"{prefix}-{uuid4().hex}.log"


def _windows_path_part_key(path_value: str) -> str:
    normalized = os.path.expandvars(path_value.strip())
    normalized = os.path.normpath(normalized)
    return os.path.normcase(normalized).rstrip("\\/")


def _windows_prepend_path_part(path_value: str | None, preferred_dir: Path) -> tuple[str, bool]:
    preferred_text = str(preferred_dir)
    preferred_key = _windows_path_part_key(preferred_text)
    parts = _windows_path_parts(path_value)
    reordered = [preferred_text]
    reordered.extend(part for part in parts if _windows_path_part_key(part) != preferred_key)
    rendered = ";".join(reordered)
    return rendered, rendered != (path_value or "")


def _windows_user_path_value_and_type() -> tuple[str, int | None] | None:
    """The persistent User PATH and its registry type from ONE read.

    ``("", None)``: the value is genuinely absent (nothing to preserve). ``None``: not Windows, no
    winreg, or the value is not text (never overwrite it). Any other ``OSError`` PROPAGATES: an
    unreadable PATH is not an empty one, and writing over it would destroy the user's PATH."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, value_type = winreg.QueryValueEx(key, "Path")
    except FileNotFoundError:
        return "", None
    return (value, value_type) if isinstance(value, str) else None


def _windows_user_path_value() -> str | None:
    result = _windows_user_path_value_and_type()
    return None if result is None else result[0]


def _set_windows_user_path_value(path_value: str, existing_type: int | None = None) -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import winreg  # type: ignore[import-not-found]
    except ImportError as exc:
        raise OSError("winreg is unavailable") from exc
    # The type comes from the caller's ONE successful read: a second (failing) read here must not
    # silently downgrade REG_EXPAND_SZ to REG_SZ.
    value_type = (
        winreg.REG_EXPAND_SZ
        if existing_type == winreg.REG_EXPAND_SZ or "%" in path_value
        else winreg.REG_SZ
    )
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "Path", 0, value_type, path_value)


def _windows_python_subprocess_resolution_blocker(
    *, managed_dir: Path, path_value: str | None
) -> str | None:
    if not sys.platform.startswith("win") or not path_value:
        return None
    foreign_path = None
    for entry in _windows_path_parts(path_value):
        directory = _windows_local_absolute_path_entry(entry)
        if directory is None:
            continue
        candidate = Path(os.path.abspath(directory / "tg.exe"))
        if _windows_path_part_key(str(directory)) != _windows_path_part_key(
            str(managed_dir)
        ) and _windows_fixed_dir_lacks_tg_exe(directory, candidate):
            continue
        foreign_path = candidate
        break
    if foreign_path is None or _windows_path_part_key(str(foreign_path.parent)) == (
        _windows_path_part_key(str(managed_dir))
    ):
        return None
    foreign_dir = foreign_path.parent
    return (
        "Windows PATH repair could not put managed native tg.exe ahead of the first "
        "Python subprocess tg.exe in fresh shells. Windows appends User PATH after "
        "Machine PATH, so a Machine PATH foreign tg.exe can still win "
        'subprocess.run(["tg", ...]) even when shell PATHEXT resolves tg.com.\n'
        f"- managed native dir: {managed_dir}\n"
        f"- first Python subprocess tg.exe: {foreign_path} (not executed)\n"
        f"Remediation: move {managed_dir} earlier in Machine PATH than {foreign_dir}. "
        "Tensor-grep does not execute or modify PATH-discovered launchers."
    )


def _windows_fixed_dir_lacks_tg_exe(directory: Path, candidate: Path) -> bool:
    """Return True only when a non-reparse fixed local directory has no tg.exe entry.

    Mapped drives and reparse-point directories stay unprobed (fail-closed) so PATH
    diagnostics never traverse network shares or junctions pointing at UNC paths.
    """
    if os.name == "nt":
        import ctypes

        if not directory.drive:
            return False
        if ctypes.windll.kernel32.GetDriveTypeW(f"{directory.drive}\\") != 3:  # type: ignore[attr-defined]
            return False
    elif ":\\" in str(directory) or ":/" in str(directory):
        # Non-Windows host with a simulated Windows drive-letter path (e.g. Z:\mapped-bin):
        # drive type cannot be verified via GetDriveTypeW, so stay fail-closed.
        return False
    # Check every ancestor component with lstat so a parent junction/reparse point is never traversed.
    parts = directory.parts
    if not parts:
        return False
    current = Path(parts[0])
    for part in parts[1:]:
        current = current / part
        try:
            dir_info = os.lstat(current)
        except (FileNotFoundError, NotADirectoryError):
            return True
        except OSError:
            return False
        if not stat.S_ISDIR(dir_info.st_mode) or (
            getattr(dir_info, "st_file_attributes", 0) & 0x400
        ):
            return False
    try:
        os.lstat(candidate)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _repair_windows_python_subprocess_launcher(*, allow_foreign_rename: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "status": "not_windows",
        "platform": sys.platform,
        "message": "Python subprocess launcher repair is only needed on Windows.",
        "managed_native": None,
        "foreign_path": None,
        "backup_path": None,
        "replaced_path": None,
        "pre_repair_version": None,
        "post_repair_version": None,
        "cleanup_message": None,
    }
    if not sys.platform.startswith("win"):
        return payload

    expected_version = _self._doctor_installed_version()
    native_tg_binary = _managed_native_frontdoor_path()
    payload["expected_version"] = expected_version
    payload["managed_native"] = str(native_tg_binary) if native_tg_binary else None
    if native_tg_binary is None or not native_tg_binary.is_file():
        payload.update({
            "status": "blocked_missing_managed_native",
            "message": (
                "No verified managed native tg.exe is bound to the running tensor-grep "
                "installation. Run repair from that managed installation."
            ),
        })
        return payload

    from tensor_grep.cli.native_frontdoor import _native_tg_version_from_verified_bytes

    native_target = _capture_windows_write_target(native_tg_binary)
    native_bytes = _read_captured_windows_target(native_target)
    native_version = _native_tg_version_from_verified_bytes(native_bytes, native_tg_binary)
    payload["managed_native_version"] = native_version
    if not _self._native_tg_version_matches(expected_version, native_version):
        payload.update({
            "status": "blocked_managed_native_version_mismatch",
            "message": (
                "Managed native tg.exe is not verified for this tensor-grep version: "
                f"{native_tg_binary} reports {native_version or 'no version'}, "
                f"expected {expected_version}."
            ),
        })
        return payload

    candidate_path = None
    for entry in _windows_path_parts(os.environ.get("PATH")):
        directory = _windows_local_absolute_path_entry(entry)
        if directory is None:
            continue
        candidate = Path(os.path.abspath(directory / "tg.exe"))
        if _windows_fixed_dir_lacks_tg_exe(directory, candidate):
            continue
        candidate_path = candidate
        break
    if candidate_path is None:
        payload.update({
            "status": "blocked_no_python_subprocess_tg",
            "message": "No tg.exe candidate was found on PATH for Python subprocess resolution.",
        })
        return payload

    if _windows_path_part_key(str(candidate_path)) == _windows_path_part_key(str(native_tg_binary)):
        payload.update({
            "status": "already_ok",
            "message": "Python subprocess resolution already finds the managed native tg.exe.",
            "post_repair_version": native_version,
        })
        return payload

    payload.update({
        "status": "blocked_untrusted_path_candidate",
        "foreign_path": str(candidate_path),
        "pre_repair_launcher_kind": "untrusted-path-candidate",
        "message": (
            "Python subprocess resolution is blocked by a PATH tg.exe that tensor-grep left "
            "unchanged. PATH discovery does not authorize executing, uninstalling, renaming, "
            "backing up, or overwriting that file"
            + (
                "; --allow-foreign-rename is ignored at this trust boundary"
                if allow_foreign_rename
                else ""
            )
            + f". Reorder or rename it manually if you own it: {candidate_path}"
        ),
    })
    return payload


def _ensure_windows_managed_native_first_on_path(native_path: Path) -> str | None:
    if not sys.platform.startswith("win"):
        return None

    managed_dir = native_path.parent
    expected_managed_dir = _windows_managed_native_bin_dir()
    if expected_managed_dir is None or _windows_path_part_key(str(managed_dir)) != (
        _windows_path_part_key(str(expected_managed_dir))
    ):
        return None

    messages: list[str] = []
    try:
        user_read = _windows_user_path_value_and_type()
        if user_read is not None:
            user_path, user_path_type = user_read
            reordered_user_path, user_changed = _windows_prepend_path_part(user_path, managed_dir)
            if user_changed:
                _set_windows_user_path_value(reordered_user_path, existing_type=user_path_type)
                messages.append("persistent User PATH")
    except OSError as exc:
        messages.append(f"User PATH repair warning: {exc}")

    current_path = os.environ.get("PATH", "")
    reordered_current_path, current_changed = _windows_prepend_path_part(current_path, managed_dir)
    if current_changed:
        os.environ["PATH"] = reordered_current_path
        messages.append("current process PATH")

    fresh_shell_blocker = _windows_python_subprocess_resolution_blocker(
        managed_dir=managed_dir,
        path_value=_self._doctor_fresh_shell_path_value(),
    )

    if not messages and not fresh_shell_blocker:
        return None
    if fresh_shell_blocker:
        update_line = (
            f"Updated: {', '.join(messages)}." if messages else "Updated: no PATH entries."
        )
        return f"{fresh_shell_blocker}\n{update_line}"
    return (
        "Windows PATH now prefers managed native tg.exe for Python subprocesses.\n"
        f"- {managed_dir}\n"
        f"Updated: {', '.join(messages)}."
    )


def _looks_like_windows_file_lock_error(message: str) -> bool:
    lowered = message.lower()
    return (
        "winerror 32" in lowered
        or "os error 32" in lowered
        or "being used by another process" in lowered
        or "access is denied" in lowered
        or "permission denied" in lowered
    )


def _schedule_windows_native_frontdoor_refresh(
    native_path: Path,
    expected_version: str,
    bridge_paths: list[Path] | None = None,
    *,
    bridge_targets: list[dict[str, object]] | None = None,
) -> Path:
    import textwrap

    # Audit HIGH (2026-06-28): fetch checksums on the parent side and embed the
    # expected sha256 into each payload entry so the detached helper can verify
    # each download WITHOUT importing main.py.  Fail-closed: skip any candidate
    # whose sha256 can't be resolved; refuse to schedule if none remain.
    checksums_text = _self._fetch_native_frontdoor_checksums(expected_version)
    if checksums_text is None:
        raise RuntimeError(
            "release-native front-door asset refresh refused: could not fetch "
            f"CHECKSUMS.txt for v{expected_version}; refusing to schedule an unverified native binary refresh"
        )
    verifiable_entries: list[dict[str, str]] = []
    for candidate, url in _self._native_frontdoor_download_candidates(expected_version):
        sha256 = _self._expected_asset_sha256(checksums_text, candidate.asset_name)
        if sha256 is None:
            continue
        verifiable_entries.append({
            "url": url,
            "flavor": candidate.flavor,
            "asset_name": candidate.asset_name,
            "requested_flavor": _requested_native_frontdoor_flavor(),
            "sha256": sha256,
        })
    if not verifiable_entries:
        raise RuntimeError("no release-native front-door asset is available for this platform")
    asset_payload = json.dumps(verifiable_entries)
    targets = bridge_targets or [
        _capture_windows_bridge_target(path) for path in bridge_paths or []
    ]
    bridge_payload = json.dumps(targets)

    helper_code = textwrap.dedent(
        """
        import sys

        trusted_import_root = sys.argv.pop(1)
        sys.path.insert(0, trusted_import_root)

        import hashlib
        import json
        import time
        from pathlib import Path

        from tensor_grep.cli import session_daemon_winsec as winsec
        from tensor_grep.cli.native_download_stream import download_bytes
        from tensor_grep.cli.native_frontdoor import _native_tg_version_from_verified_bytes
        from tensor_grep.cli.windows_launcher import (
            _publish_windows_native_state,
            _publish_windows_write_target,
            _unlink_captured_windows_target,
        )

        parent_pid = int(sys.argv[1])
        log_path = Path(sys.argv[2])
        native_path = Path(sys.argv[3])
        expected_version = sys.argv[4]
        asset_candidates = json.loads(sys.argv[5])
        bridge_targets = json.loads(sys.argv[6])
        publication_targets = json.loads(sys.argv[7])
        native_target = publication_targets["native"]
        metadata_target = publication_targets["metadata"]
        staging_target = publication_targets["staging"]
        log_target = publication_targets["log"]
        if str(native_path) != native_target["path"] or str(log_path) != log_target["path"]:
            raise RuntimeError("scheduled native publication paths changed")

        helper_deadline = time.monotonic() + 120.0

        def _remaining_timeout(max_seconds=None):
            remaining = helper_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("native refresh exceeded its 120s deadline")
            return min(max_seconds, remaining) if max_seconds is not None else remaining

        def _write_log(message: str) -> None:
            _publish_windows_write_target(log_target, message.encode("utf-8"))

        parent_handle = winsec.open_process(parent_pid)
        if parent_handle is not None:
            try:
                parent_wait_deadline = min(helper_deadline, time.monotonic() + 30.0)
                while time.monotonic() < parent_wait_deadline:
                    remaining_ms = max(1, int((parent_wait_deadline - time.monotonic()) * 1000))
                    if winsec.wait_process(parent_handle, min(100, remaining_ms)):
                        break
            finally:
                winsec.close_handle(parent_handle)

        if not asset_candidates:
            _write_log("Native tg front-door refresh failed.\\nNo verified asset candidates.")
            raise SystemExit(1)

        def _version_bytes(data: bytes, path: Path) -> str:
            _remaining_timeout()
            return _native_tg_version_from_verified_bytes(data, path) or ""

        errors: list[str] = []
        download_deadline = helper_deadline
        for attempt in range(120):
            if time.monotonic() >= download_deadline:
                errors.append("native asset download exceeded its 120s deadline")
                break
            for asset_candidate in asset_candidates:
                url = asset_candidate.get("url", "")
                flavor = asset_candidate.get("flavor", "unknown")
                asset_name = asset_candidate.get("asset_name", "")
                requested_flavor = asset_candidate.get("requested_flavor", "cpu")
                try:
                    try:
                        native_bytes = download_bytes(
                            url,
                            max_bytes=512 * 1024 * 1024,
                            deadline=download_deadline,
                            label="Native asset",
                            request_timeout=30.0,
                        )
                    except Exception as exc:
                        errors.append(f"{flavor} asset unavailable: {exc}")
                        continue
                    sha256 = asset_candidate.get("sha256", "")
                    if not sha256:
                        errors.append(
                            f"{flavor} asset has no published checksum; "
                            "refusing to install unverified binary"
                        )
                        continue
                    actual_sha256 = hashlib.sha256(native_bytes).hexdigest().lower()
                    if actual_sha256 != sha256.lower():
                        errors.append(
                            f"{flavor} asset checksum mismatch "
                            f"(expected {sha256}, got {actual_sha256})"
                        )
                        continue
                    _publish_windows_write_target(
                        staging_target,
                        native_bytes,
                        refresh_authorization=True,
                    )
                    staging_path = Path(staging_target["path"])
                    temp_version = _version_bytes(native_bytes, staging_path)
                    if expected_version not in temp_version:
                        raise RuntimeError(
                            "downloaded native tg front door reported "
                            + (temp_version or "no version")
                        )
                    metadata_bytes = (
                        json.dumps(
                            {
                                "artifact": "tensor_grep_native_frontdoor_metadata",
                                "asset_flavor": flavor,
                                "asset_name": asset_name,
                                "requested_asset_flavor": requested_flavor,
                                "version": expected_version,
                            },
                            indent=2,
                            sort_keys=True,
                        )
                        + "\\n"
                    ).encode("utf-8")
                    installed_version = [""]
                    def _verify_native(path: Path) -> None:
                        installed_version[0] = _version_bytes(native_bytes, path)
                        if expected_version not in installed_version[0]:
                            raise RuntimeError(
                                "installed native tg front door reported "
                                + (installed_version[0] or "no version")
                            )
                    def _verify_bridge(bridge_path: Path) -> None:
                        bridge_version = _version_bytes(native_bytes, bridge_path)
                        if expected_version not in bridge_version:
                            raise RuntimeError(
                                "refreshed PATH tensor-grep front-door copy reported "
                                + (bridge_version or "no version")
                                + " for "
                                + str(bridge_path)
                            )
                    refreshed_bridges = [
                        str(path)
                        for path in _publish_windows_native_state(
                            native_target,
                            native_bytes,
                            bridge_targets,
                            _verify_native,
                            _verify_bridge,
                            metadata_target=metadata_target,
                            metadata_bytes=metadata_bytes,
                        )
                    ]
                    bridge_text = ""
                    if refreshed_bridges:
                        bridge_text = (
                            "\\nRefreshed PATH tensor-grep front-door copies:\\n"
                            + "\\n".join(refreshed_bridges)
                        )
                    _write_log(
                        "Native tg front-door refresh completed.\\n"
                        + "Verified "
                        + installed_version[0]
                        + ".\\nNative asset flavor: "
                        + flavor
                        + ".\\n"
                        + url
                        + bridge_text
                    )
                    raise SystemExit(0)
                except Exception as exc:
                    errors.append(str(exc))
                finally:
                    if staging_target.get("file_identity") is not None:
                        _unlink_captured_windows_target(staging_target)
                        staging_target["file_identity"] = None
                        staging_target["size"] = None
            remaining = download_deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))

        _write_log(
            "Native tg front-door refresh failed.\\n" + "\\n".join(errors[-10:])
        )
        raise SystemExit(1)
        """
    ).strip()

    from tensor_grep.cli import session_daemon_winsec as winsec

    log_path = _windows_trusted_log_path("native-upgrade")
    native_target = _capture_windows_write_target(native_path)
    publication_payload = json.dumps({
        "native": native_target,
        "metadata": _capture_windows_write_target(native_path.with_name("tg-native-metadata.json")),
        "staging": _capture_new_windows_write_target(
            native_path.with_name(f"{native_path.name}.download-{uuid4().hex}")
        ),
        "log": _capture_new_windows_write_target(log_path, create_parents=True),
    })
    from tensor_grep.cli.native_download_stream import isolated_subprocess_environment

    clean_env = isolated_subprocess_environment(sys.executable)
    trusted_import_root = str(Path(__file__).resolve().parents[2])
    flag_candidates = winsec.detached_windows_creationflag_candidates()
    for index, creationflags in enumerate(flag_candidates):
        try:
            _self.subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    helper_code,
                    trusted_import_root,
                    str(os.getpid()),
                    str(log_path),
                    str(native_path),
                    expected_version,
                    asset_payload,
                    bridge_payload,
                    publication_payload,
                ],
                stdout=_self.subprocess.DEVNULL,
                stderr=_self.subprocess.DEVNULL,
                stdin=_self.subprocess.DEVNULL,
                close_fds=True,
                creationflags=creationflags,
                env=clean_env,
            )
            break
        except OSError as exc:
            if index + 1 < len(flag_candidates) and getattr(exc, "winerror", None) == 5:
                continue
            raise
    return log_path


def _refresh_managed_native_frontdoor(expected_version: str) -> str | None:
    native_path = _managed_native_frontdoor_path()
    if native_path is None:
        return None

    messages: list[str] = []
    path_order_message = _self._ensure_windows_managed_native_first_on_path(native_path)
    if path_order_message:
        messages.append(path_order_message)
    stale_python_launcher_message = _self._remove_windows_stale_tensor_grep_python_launchers(
        expected_version,
        native_path,
    )
    if stale_python_launcher_message:
        messages.append(stale_python_launcher_message)
    stale_bridge_targets: list[dict[str, object]] = []
    stale_com_bridges = _self._windows_stale_tensor_grep_com_bridges(
        expected_version,
        native_path,
        bridge_targets=stale_bridge_targets,
    )
    if native_path.is_file():
        native_target = _capture_windows_write_target(native_path)
        current_bytes = _read_captured_windows_target(native_target)
        from tensor_grep.cli.native_frontdoor import _native_tg_version_from_verified_bytes

        current_version = _native_tg_version_from_verified_bytes(current_bytes, native_path)
    else:
        current_version = None
    if not _self._native_tg_version_matches(expected_version, current_version):
        try:
            install_result = _install_release_native_frontdoor(
                expected_version, native_path, _managed_source=True
            )
        except OSError as exc:
            if sys.platform.startswith("win") and (
                getattr(exc, "winerror", None) == 32
                or _looks_like_windows_file_lock_error(str(exc))
            ):
                log_path = _schedule_windows_native_frontdoor_refresh(
                    native_path,
                    expected_version,
                    stale_com_bridges,
                    bridge_targets=stale_bridge_targets,
                )
                scheduled_message = (
                    f"Native tg front door refresh scheduled for {expected_version}."
                    f"\nUpgrade log: {log_path}"
                )
                return "\n".join([scheduled_message, *messages])
            raise RuntimeError(f"native front-door refresh failed: {exc}") from exc
        except RuntimeError as exc:
            raise RuntimeError(f"native front-door refresh failed: {exc}") from exc
        messages.append(
            f"Native tg front door refreshed to {expected_version}. "
            f"Native asset flavor: {install_result.flavor}."
        )

    try:
        refreshed_bridges = _self._refresh_windows_tensor_grep_com_bridges(
            expected_version,
            native_path,
            stale_com_bridges,
            bridge_targets=stale_bridge_targets,
        )
    except OSError as exc:
        raise RuntimeError(f"PATH tensor-grep front-door copy refresh failed: {exc}") from exc
    bridge_message = _refreshed_com_bridge_message(expected_version, refreshed_bridges)
    if bridge_message:
        messages.append(bridge_message)

    return "\n".join(messages) if messages else None
