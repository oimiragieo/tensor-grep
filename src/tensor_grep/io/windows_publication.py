"""Windows temporary publication and cleanup bound to the originally opened object."""

from __future__ import annotations

import ctypes
import errno
import os
import re
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from ctypes import wintypes
from pathlib import Path
from typing import Any
from uuid import uuid4

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_GROUP_SECURITY_INFORMATION = 0x2
_DACL_SECURITY_INFORMATION = 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_UNPROTECTED_DACL_SECURITY_INFORMATION = 0x20000000
_SE_DACL_PROTECTED = 0x1000


def _kernel() -> Any:
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    return ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]


def open_temporary(path: Path, *, restrict_to_sid: str | None = None) -> int:
    """Claim a new leaf and deny other handles write/delete access through publication."""
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    import msvcrt

    kernel = _kernel()
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    security_descriptor = ctypes.c_void_p()
    attributes_pointer = None
    try:
        if restrict_to_sid is not None:
            if (
                type(restrict_to_sid) is not str
                or len(restrict_to_sid) > 184
                or re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+){1,15}", restrict_to_sid) is None
            ):
                raise ValueError("invalid Windows SID")
            components = restrict_to_sid.split("-")[2:]
            limits = (2**48, *([2**32] * (len(components) - 1)))
            if any(
                str(int(part)) != part or int(part) >= limit
                for part, limit in zip(components, limits, strict=True)
            ):
                raise ValueError("invalid Windows SID")

            class SecurityAttributes(ctypes.Structure):
                _fields_ = [
                    ("nLength", wintypes.DWORD),
                    ("lpSecurityDescriptor", ctypes.c_void_p),
                    ("bInheritHandle", wintypes.BOOL),
                ]

            adv = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
            convert = adv.ConvertStringSecurityDescriptorToSecurityDescriptorW
            convert.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                ctypes.POINTER(ctypes.c_void_p),
                ctypes.c_void_p,
            ]
            convert.restype = wintypes.BOOL
            if not convert(
                f"D:P(A;;FA;;;{restrict_to_sid})", 1, ctypes.byref(security_descriptor), None
            ):
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            attributes = SecurityAttributes(
                ctypes.sizeof(SecurityAttributes), security_descriptor, False
            )
            attributes_pointer = ctypes.byref(attributes)
        # GENERIC_READ | GENERIC_WRITE | DELETE | READ_CONTROL | WRITE_DAC | WRITE_OWNER.
        # Descriptor writes are required to preserve metadata when replacing an existing leaf.
        handle = create(str(path), 0xC00F0000, 1, attributes_pointer, 1, 0x00200080, None)
        create_error = ctypes.get_last_error()  # type: ignore[attr-defined]
    finally:
        if security_descriptor.value:
            kernel.LocalFree.argtypes = [ctypes.c_void_p]
            kernel.LocalFree(security_descriptor)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(create_error)  # type: ignore[attr-defined]
    try:
        descriptor: int = msvcrt.open_osfhandle(  # type: ignore[attr-defined]
            handle, os.O_RDWR | getattr(os, "O_BINARY", 0)
        )
        return descriptor
    except BaseException:
        try:
            _discard_handle(handle)
        finally:
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
        raise


def _security_descriptor_sddl(handle: Any) -> str:
    """Return owner, group, DACL, and DACL-protection state for an open file handle."""
    adv = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    kernel = _kernel()
    pointer = ctypes.POINTER(ctypes.c_void_p)
    adv.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        pointer,
        pointer,
        pointer,
        pointer,
        pointer,
    ]
    adv.GetSecurityInfo.restype = wintypes.DWORD
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    result = adv.GetSecurityInfo(
        handle,
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION | _GROUP_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        None,
        None,
        None,
        None,
        ctypes.byref(descriptor),
    )
    if result != 0 or not descriptor.value:
        raise OSError(f"GetSecurityInfo failed with Windows error {result}")
    rendered = ctypes.c_wchar_p()
    try:
        if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor,
            1,
            _OWNER_SECURITY_INFORMATION | _GROUP_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(rendered),
            None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        return rendered.value or ""
    finally:
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        if rendered:
            kernel.LocalFree(rendered)
        kernel.LocalFree(descriptor)


def copy_security_descriptor(
    source_path: Path,
    destination_descriptor: int,
    expected_identity: tuple[int, int],
) -> None:
    """Copy and verify owner, group, and DACL from the exact existing leaf to held temp."""
    if sys.platform != "win32":
        raise OSError("Windows security descriptor copying is unavailable")
    import msvcrt

    from tensor_grep.io import winsec

    source = winsec.open_no_follow(str(source_path), share=1)
    if source is None:
        raise OSError(f"replacement source security descriptor is unavailable: {source_path}")
    try:
        opened_identity = winsec.file_id_info(source)
        if opened_identity is None or opened_identity[1] != expected_identity[1]:
            raise OSError(f"replacement source identity changed: {source_path}")
        source_sddl = _security_descriptor_sddl(source)

        adv = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
        pointer = ctypes.POINTER(ctypes.c_void_p)
        adv.GetSecurityInfo.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            pointer,
            pointer,
            pointer,
            pointer,
            pointer,
        ]
        adv.GetSecurityInfo.restype = wintypes.DWORD
        adv.GetSecurityDescriptorControl.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.WORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        adv.GetSecurityDescriptorControl.restype = wintypes.BOOL
        adv.SetSecurityInfo.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        adv.SetSecurityInfo.restype = wintypes.DWORD
        owner = ctypes.c_void_p()
        group = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        descriptor = ctypes.c_void_p()
        security_info = (
            _OWNER_SECURITY_INFORMATION | _GROUP_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION
        )
        result = adv.GetSecurityInfo(
            source,
            _SE_FILE_OBJECT,
            security_info,
            ctypes.byref(owner),
            ctypes.byref(group),
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        if result != 0 or not descriptor.value:
            raise OSError(f"GetSecurityInfo failed with Windows error {result}")
        kernel = _kernel()
        try:
            control = wintypes.WORD()
            revision = wintypes.DWORD()
            if not adv.GetSecurityDescriptorControl(
                descriptor, ctypes.byref(control), ctypes.byref(revision)
            ):
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            security_info |= (
                _PROTECTED_DACL_SECURITY_INFORMATION
                if control.value & _SE_DACL_PROTECTED
                else _UNPROTECTED_DACL_SECURITY_INFORMATION
            )
            destination_handle = msvcrt.get_osfhandle(destination_descriptor)
            result = adv.SetSecurityInfo(
                destination_handle,
                _SE_FILE_OBJECT,
                security_info,
                owner,
                group,
                dacl,
                None,
            )
            if result != 0:
                raise OSError(f"SetSecurityInfo failed with Windows error {result}")
        finally:
            kernel.LocalFree.argtypes = [ctypes.c_void_p]
            kernel.LocalFree(descriptor)
        destination_sddl = _security_descriptor_sddl(msvcrt.get_osfhandle(destination_descriptor))
        normalized_source = source_sddl.replace("D:PAI", "D:P").replace("D:AI", "D:")
        normalized_destination = destination_sddl.replace("D:PAI", "D:P").replace("D:AI", "D:")
        if normalized_destination != normalized_source:
            raise OSError(
                "replacement security descriptor verification failed: "
                f"{source_sddl!r} != {destination_sddl!r}"
            )
    finally:
        winsec.close_handle(source)


def _set_handle_information(handle: int, kind: int, buffer: Any, size: int) -> None:
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    kernel = _kernel()
    set_information = kernel.SetFileInformationByHandle
    set_information.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    set_information.restype = wintypes.BOOL
    if not set_information(handle, kind, buffer, size):
        code = ctypes.get_last_error()  # type: ignore[attr-defined]
        if code in (80, 183):
            raise FileExistsError(errno.EEXIST, "confined destination appeared before publication")
        raise ctypes.WinError(code)  # type: ignore[attr-defined]


def _set_information(descriptor: int, kind: int, buffer: Any, size: int) -> None:
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    import msvcrt

    _set_handle_information(msvcrt.get_osfhandle(descriptor), kind, buffer, size)


def _rename_open(descriptor: int, path: Path, *, flags: int, kind: int) -> None:
    """Rename THIS HANDLE, without resolving any source filename after bytes were written."""

    class RenameInformation(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    encoded = str(path.absolute()).encode("utf-16-le")
    offset = RenameInformation.FileName.offset
    # SetFileInformationByHandle's DOS-path conversion also consumes a terminating WCHAR.
    size = offset + len(encoded) + ctypes.sizeof(wintypes.WCHAR)
    buffer = ctypes.create_string_buffer(max(size, ctypes.sizeof(RenameInformation)))
    information = RenameInformation.from_buffer(buffer)
    information.Flags = flags
    information.RootDirectory = None
    information.FileNameLength = len(encoded)
    ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
    _set_information(descriptor, kind, buffer, size)


def discard_open(descriptor: int) -> None:
    """Mark ONLY the held temporary object for deletion when its last handle closes."""
    delete = wintypes.BOOLEAN(1)
    _set_information(
        descriptor, 4, ctypes.byref(delete), ctypes.sizeof(delete)
    )  # FileDispositionInfo


def close_discarded(descriptor: int) -> None:
    """Mark a held temporary descriptor for deletion and always close it."""
    try:
        discard_open(descriptor)
    finally:
        os.close(descriptor)


def reopen_read_only_pinned(descriptor: int) -> int:
    """Transition a writable descriptor to a read-only handle denying write/delete.

    Always consumes and closes ``descriptor`` (discarding it if reopening fails before the
    writable handle is closed), and closes every intermediate handle on any error path.
    """
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    import msvcrt

    invalid = ctypes.c_void_p(-1).value
    kernel: Any = None
    bridge: int | None = None
    descriptor_open = True
    try:
        kernel = _kernel()
        reopen = kernel.ReOpenFile
        reopen.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        reopen.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        # Open a read-only bridge on the exact same kernel file object while descriptor still holds
        # GENERIC_WRITE | DELETE with FILE_SHARE_READ (denying other processes write/delete).
        bridge_handle = reopen(msvcrt.get_osfhandle(descriptor), 0x80000000, 7, 0)
        bridge_error = ctypes.get_last_error()  # type: ignore[attr-defined]
        if bridge_handle == invalid:
            raise ctypes.WinError(bridge_error)  # type: ignore[attr-defined]
        bridge = bridge_handle
        # Drop the writable handle so CreateProcessW will not hit ERROR_SHARING_VIOLATION, then
        # tighten sharing to FILE_SHARE_READ (1) on the same kernel file object.
        os.close(descriptor)
        descriptor_open = False
        pinned = reopen(bridge, 0x80000000, 1, 0)
        pinned_error = ctypes.get_last_error()  # type: ignore[attr-defined]
        if pinned == invalid:
            raise ctypes.WinError(pinned_error)  # type: ignore[attr-defined]
    except BaseException:
        try:
            if bridge is not None and kernel is not None:
                kernel.CloseHandle(bridge)
        finally:
            if descriptor_open:
                close_discarded(descriptor)
        raise
    try:
        kernel.CloseHandle(bridge)
    except BaseException:
        kernel.CloseHandle(pinned)
        raise
    try:
        pinned_descriptor: int = msvcrt.open_osfhandle(  # type: ignore[attr-defined]
            pinned, os.O_RDONLY | getattr(os, "O_BINARY", 0)
        )
        return pinned_descriptor
    except BaseException:
        kernel.CloseHandle(pinned)
        raise


def verify_pinned_read_only_file(
    candidate: Path,
    pinned_descriptor: int,
    expected_sha256: bytes,
) -> bool:
    """Verify ``candidate`` resolves to ``pinned_descriptor``'s exact kernel object and digest."""
    if sys.platform != "win32":
        return False
    import hashlib
    import msvcrt

    from tensor_grep.io import winsec

    pinned_handle = msvcrt.get_osfhandle(pinned_descriptor)  # type: ignore[attr-defined]
    pinned_id = winsec.file_id_info(pinned_handle)
    if pinned_id is None:
        return False
    check_handle = winsec.open_no_follow(str(candidate), directory=False, share=1)
    if check_handle is None:
        return False
    try:
        candidate_id = winsec.file_id_info(check_handle)
    finally:
        winsec.close_handle(check_handle)
    if candidate_id is None or candidate_id != pinned_id:
        return False
    os.lseek(pinned_descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while True:
        chunk = os.read(pinned_descriptor, 65536)
        if not chunk:
            break
        digest.update(chunk)
    return digest.digest() == expected_sha256


@contextmanager
def pinned_probe_file(candidate: Path, data: bytes, *, restrict_to_sid: str) -> Iterator[bool]:
    """Write ``data`` to a private temp file, transition to read-only share=1, and verify it."""
    import hashlib

    descriptor: int | None = None
    pinned_ro: int | None = None
    try:
        descriptor = open_temporary(candidate, restrict_to_sid=restrict_to_sid)
        with os.fdopen(descriptor, "wb", closefd=False) as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        writable, descriptor = descriptor, None
        pinned_ro = reopen_read_only_pinned(writable)
        yield verify_pinned_read_only_file(candidate, pinned_ro, hashlib.sha256(data).digest())
    finally:
        try:
            if pinned_ro is not None:
                os.close(pinned_ro)
        finally:
            if descriptor is not None:
                close_discarded(descriptor)


def _discard_handle(handle: int) -> None:
    delete = wintypes.BOOLEAN(1)
    _set_handle_information(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete))


def rename_open(descriptor: int, path: Path, *, replace: bool) -> None:
    """Preserve legacy rename semantics for existing confined-publication callers."""
    _rename_open(descriptor, path, flags=int(replace), kind=3)  # FileRenameInfo


def replace_open(descriptor: int, path: Path) -> None:
    """Replace by held source handle, retaining old readers; caller confines destination."""
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    # FileRenameInfoEx: REPLACE_IF_EXISTS | POSIX_SEMANTICS, with no legacy fallback.
    _rename_open(descriptor, path, flags=3, kind=22)


def _rename_when_free(source: Path, target: Path, *, timeout_s: float = 10.0) -> None:
    """Rename without overwriting; wait for a scanner that briefly holds the file."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            os.rename(source, target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def replace_running(descriptor: int, path: Path, expected_identity: tuple[int, int]) -> None:
    """Replace a program that may be running: Windows lets its file be renamed, not replaced.

    The old file stays beside the new one until ``remove_replaced`` finds it unused.
    """
    aside = path.with_name(f"{path.name}.{uuid4().hex}.old")
    try:
        _rename_when_free(path, aside)
        info = aside.lstat()
        if (info.st_dev, info.st_ino) != expected_identity:
            raise OSError(f"program changed before replacement: {path}")
        rename_open(descriptor, path, replace=False)
    finally:
        # Decided by what is on disk, so that Ctrl-C at any point is covered too.
        if os.path.lexists(aside) and not os.path.lexists(path):
            _rename_when_free(aside, path)


def remove_replaced(path: Path) -> None:
    """Delete what ``replace_running`` left beside ``path``, except files still in use.

    Never raises ``OSError``: the installation it follows has already succeeded.
    """
    name = re.compile(re.escape(path.name) + r"\.[0-9a-f]{32}\.old")
    with suppress(OSError):
        for old in path.parent.iterdir():
            if name.fullmatch(old.name):
                with suppress(OSError):
                    old.unlink()


def unlink_open(
    path: Path, expected_identity: tuple[int, int], *, allow_reparse: bool = False
) -> None:
    """Delete only the verified regular file or reparse point held by this handle."""
    import msvcrt

    kernel = _kernel()
    create = kernel.CreateFileW
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create.restype = wintypes.HANDLE
    handle = create(str(path), 0x00010080, 3, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        descriptor: int = msvcrt.open_osfhandle(  # type: ignore[attr-defined]
            handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
        )
    except BaseException:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        raise
    try:
        info = os.fstat(descriptor)
        is_reparse = stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & 0x400
        )
        if (
            (not stat.S_ISREG(info.st_mode) and not (allow_reparse and is_reparse))
            or (is_reparse and not allow_reparse)
            or (info.st_dev, info.st_ino) != expected_identity
        ):
            raise OSError(f"confined leaf identity changed: {path}")
        discard_open(descriptor)
    finally:
        os.close(descriptor)


def write_private_bytes_atomic(
    path: Path,
    data: bytes,
    *,
    restrict_to_sid: str,
    replace: bool = False,
    verify_handle: Any = None,
) -> None:
    """Write and atomically publish owner-only bytes by still-open verified Windows handle."""
    if sys.platform != "win32":
        raise OSError("Windows handle publication is unavailable on this platform")
    import msvcrt

    from tensor_grep.io import winsec

    from tensor_grep.io.confined import sibling_name

    tmp = path.with_name(sibling_name(path.name, f".{uuid4().hex}.tmp"))
    fd: int | None = None
    try:
        fd = open_temporary(tmp, restrict_to_sid=restrict_to_sid)
        handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
        if verify_handle is not None:
            verify_handle(handle)
        if not winsec.write_all(handle, data):
            raise OSError("short write while writing private file")
        os.fsync(fd)
        rename_open(fd, path, replace=replace)
    except BaseException:
        if fd is not None:
            discard_fd = fd
            fd = None
            close_discarded(discard_fd)
        raise
    finally:
        if fd is not None:
            os.close(fd)
