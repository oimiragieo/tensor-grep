"""Machine-private authentication for untrusted checkout-provided AST cache entries."""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
from pathlib import Path


def _os_account_state_root() -> Path:
    """Use OS account locations; checkout/environment overrides cannot select the key."""
    if sys.platform == "win32":
        import ctypes
        import uuid
        from ctypes import wintypes

        identifier = (ctypes.c_ubyte * 16).from_buffer_copy(
            uuid.UUID("f1b32785-6fba-4fcf-9d55-7b8e7f157091").bytes_le
        )
        shell = ctypes.WinDLL("shell32")
        get_folder = shell.SHGetKnownFolderPath
        get_folder.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.c_void_p]
        get_folder.restype = ctypes.c_long
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        open_token = ctypes.WinDLL("advapi32").OpenProcessToken
        open_token.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        # Without the user's token Windows expands USERPROFILE from this process's environment.
        token, access = wintypes.HANDLE(), 0x4 | 0x8  # TOKEN_IMPERSONATE | TOKEN_QUERY
        if not open_token(kernel.GetCurrentProcess(), access, ctypes.byref(token)):
            raise OSError("machine key account directory unavailable")
        allocated = ctypes.c_void_p()
        try:
            failed = get_folder(ctypes.byref(identifier), 0, token, ctypes.byref(allocated)) != 0
        finally:
            kernel.CloseHandle(token)
        if failed:
            raise OSError("machine key account directory unavailable")
        try:
            return Path(ctypes.wstring_at(allocated))
        finally:
            free = ctypes.WinDLL("ole32").CoTaskMemFree
            free.argtypes = [ctypes.c_void_p]
            free(allocated)
    import pwd

    try:
        account = pwd.getpwuid(os.geteuid())
    except KeyError as exc:  # a user id with no passwd entry, as `docker run --user 1000`
        raise OSError("machine key account directory unavailable") from exc
    return Path(account.pw_dir) / ".local" / "state"


def _machine_key_path() -> Path:
    """Use OS account locations; checkout/environment overrides cannot select the key."""
    return _os_account_state_root() / "tensor-grep-symbol-cache" / "signing-key.json"


def key_folder_hint() -> str:
    """Why the key has no usable folder and what to do about it; empty when it has one."""
    from tensor_grep.cli import session_daemon_trust as trust

    try:
        folder = _machine_key_path().parent
        if not folder.is_dir():
            return f"tg has no usable folder for its signing key ({folder}); correct that and then "
        why = trust._ancestors_refusal(folder)
    except (OSError, RuntimeError):
        return ""
    if why is None:
        return ""
    remedy = "run `chmod go-w` on it" if "writable_by_others" in why else "correct that"
    return f"tg does not trust the folder of its signing key ({why}); {remedy} and then "


def _rust_machine_key_path() -> Path:
    """Location of Rust's raw 32-byte machine HMAC master secret (`rust_core/src/machine_key.rs`)."""
    return _os_account_state_root() / "tensor-grep" / "machine_mac_v1.key"


def load_rust_domain_mac_key(checkout: Path, domain: bytes) -> bytes | None:
    """Load an existing Rust machine secret and derive a domain-separated 32-byte MAC key.

    Mirrors `rust_core/src/machine_key.rs::derive_existing_domain_mac_key`: refuses keys
    inside `checkout` or with untrusted ownership/permissions/symlinks, and never creates
    or mutates the Rust master secret file from Python.
    """
    from tensor_grep.cli import session_daemon_trust as trust

    try:
        resolved_checkout = checkout.resolve(strict=False)
        key_path = _rust_machine_key_path()
        if key_path.is_relative_to(resolved_checkout) or key_path.resolve(
            strict=False
        ).is_relative_to(resolved_checkout):
            return None
        raw_secret = trust._read_secret_bytes(key_path)
        if raw_secret is None or len(raw_secret) != 32:
            return None
        return hashlib.sha256(domain + b"\0" + raw_secret).digest()
    except (OSError, ValueError, RuntimeError):
        return None


def load_machine_key(checkout: Path) -> bytes | None:
    """Create exclusively with existing handle-verified private-secret primitives.

    No key is read from or copied into the selected checkout. An unavailable,
    linked, foreign-owned, or broadly accessible key disables persistent reuse.
    """
    from tensor_grep.cli import session_daemon_trust as trust
    from tensor_grep.cli import session_daemon_winsec as winsec

    pinned = None
    try:
        path = _machine_key_path()
        if path.is_relative_to(checkout) or path.resolve(strict=False).is_relative_to(checkout):
            return None
        existing = trust._read_user_secret(path)
        if existing is not None:
            return existing
        if os.path.lexists(path) or not trust._ensure_secret_dir(path.parent):
            return None
        if sys.platform == "win32":
            pinned = winsec.open_no_follow(str(path.parent), directory=True, share=0x3)
            if pinned is None:
                return None
        if not trust._parent_trusted(path.parent) or not trust._ancestors_trusted(path.parent):
            return None
        try:
            payload = {"secret": secrets.token_hex(32)}
            if sys.platform == "win32":
                trust._write_secret_windows(path, payload)
            else:
                trust._write_secret_posix(path, payload)
        except FileExistsError:
            pass  # a concurrent first use won exclusive publication; verify its actual handle
        return trust._read_user_secret(path)
    except (OSError, ValueError, RuntimeError):
        return None
    finally:
        if pinned is not None:
            winsec.close_handle(pinned)
