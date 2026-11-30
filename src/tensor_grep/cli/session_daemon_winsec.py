"""Compatibility import for Windows primitives and managed activation policy."""

import sys
from pathlib import Path
from typing import Any

from tensor_grep.io import winsec
from tensor_grep.io.winsec import close_handle as close_handle
from tensor_grep.io.winsec import create_directory_restricted as create_directory_restricted
from tensor_grep.io.winsec import create_inheritable_event as create_inheritable_event
from tensor_grep.io.winsec import create_new_restricted as create_new_restricted
from tensor_grep.io.winsec import current_user_sid as current_user_sid
from tensor_grep.io.winsec import (
    detached_windows_creationflag_candidates as detached_windows_creationflag_candidates,
)
from tensor_grep.io.winsec import elevated_target_owner_sid as elevated_target_owner_sid
from tensor_grep.io.winsec import file_id_info as file_id_info
from tensor_grep.io.winsec import final_path as final_path
from tensor_grep.io.winsec import link_count as link_count
from tensor_grep.io.winsec import normalize_elevated_generation as normalize_elevated_generation
from tensor_grep.io.winsec import (
    normalize_elevated_handle_owner_checked as normalize_elevated_handle_owner_checked,
)
from tensor_grep.io.winsec import normalize_elevated_owner as normalize_elevated_owner
from tensor_grep.io.winsec import (
    normalize_elevated_owner_checked as normalize_elevated_owner_checked,
)
from tensor_grep.io.winsec import open_confined_log_file as open_confined_log_file
from tensor_grep.io.winsec import open_no_follow as open_no_follow
from tensor_grep.io.winsec import open_process as open_process
from tensor_grep.io.winsec import owner_and_dacl_entries as owner_and_dacl_entries
from tensor_grep.io.winsec import owner_and_dacl_sids as owner_and_dacl_sids
from tensor_grep.io.winsec import process_create_time as process_create_time
from tensor_grep.io.winsec import process_is_elevated as process_is_elevated
from tensor_grep.io.winsec import read_all as read_all
from tensor_grep.io.winsec import (
    report_owner_normalization_failure as report_owner_normalization_failure,
)
from tensor_grep.io.winsec import set_handle_owner as set_handle_owner
from tensor_grep.io.winsec import signal_event as signal_event
from tensor_grep.io.winsec import terminate_process as terminate_process
from tensor_grep.io.winsec import token_owner_sid as token_owner_sid
from tensor_grep.io.winsec import verify_directory_writable as verify_directory_writable
from tensor_grep.io.winsec import wait_process as wait_process
from tensor_grep.io.winsec import write_all as write_all


def ensure_managed_directory(
    path: Path, sid: str | None, *, target_owner: str | None = None
) -> None:
    """Create ``path`` with a user-restricted DACL on Windows and normalize elevated ownership."""
    if sys.platform == "win32":
        if sid is None:
            raise RuntimeError(
                "cannot resolve current Windows user SID for managed directory creation"
            )
        if not (path.exists() or path.is_symlink()):
            if not winsec.create_directory_restricted(str(path), sid):
                raise RuntimeError(f"managed directory cannot be created: {path}")
        from tensor_grep.cli import session_daemon_trust as trust

        access = (
            winsec._GENERIC_READ
            | winsec._READ_CONTROL
            | (winsec._WRITE_OWNER if target_owner is not None else 0)
        )
        handle = winsec.open_no_follow(str(path), directory=True, share=7, access=access)
        if handle is None:
            raise RuntimeError(f"managed directory is not trusted: {path}")
        try:
            if not trust._parent_handle_ok(handle):
                raise RuntimeError(f"managed directory is not trusted: {path}")
            if target_owner is not None:
                details = winsec.owner_and_dacl_entries(handle)
                normalized = details is not None and (
                    details[0] == target_owner
                    or (
                        details[0] == winsec._ADMIN_SID
                        and winsec.set_handle_owner(handle, target_owner)
                    )
                )
                if not normalized:
                    winsec.report_owner_normalization_failure(path, target_owner)
        finally:
            winsec.close_handle(handle)
        return
    path.mkdir(exist_ok=True)
    winsec.normalize_elevated_owner_checked(path, target_owner, directory=True)


def preflight_managed_activation_targets(
    install_root: Path,
    sid: str | None,
    held: Any,
    pin_directory: Any,
    *,
    create_missing: bool,
) -> None:
    """Verify ownership, ACL, and writability for activation target directories."""
    target_owner = winsec.elevated_target_owner_sid(install_root)
    pin_directory(install_root, held)
    winsec.verify_directory_writable(install_root)
    logs_path = install_root / "logs"
    if create_missing:
        vars(winsec)["ensure_managed_directory"](logs_path, sid, target_owner=target_owner)
    for subdir in (install_root / "bin", logs_path):
        if subdir.exists() or subdir.is_symlink():
            pin_directory(subdir, held)
            winsec.verify_directory_writable(subdir)


# Keep legacy monkeypatches visible to both layers.
vars(winsec)["ensure_managed_directory"] = ensure_managed_directory
vars(winsec)["preflight_managed_activation_targets"] = preflight_managed_activation_targets
sys.modules[__name__] = winsec
