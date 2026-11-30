"""Windows handle-based file trust primitives (ctypes, no dependencies).

Windows API failures return ``None`` / ``False`` by default. Opted-in missing-leaf reporting
raises ``FileNotFoundError``; invalid read limits raise ``ValueError``. Nothing follows links: the file or directory is opened
with ``FILE_FLAG_OPEN_REPARSE_POINT`` and refused if the OPENED handle is itself a reparse point
(symlink / junction), and ownership + DACL are read from that same handle (``GetSecurityInfo``),
so there is no path-spelling TOCTOU between the check and the read.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

_GENERIC_READ = 0x80000000
_READ_CONTROL = 0x00020000
_WRITE_OWNER = 0x00080000
_FILE_SHARE_READ = 0x1  # deny write/delete while open: the object cannot be swapped under us
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_OWNER_AND_DACL = 0x1 | 0x4
_ACCESS_ALLOWED_ACE_TYPE = 0
_DENY_ACE_TYPES = frozenset({1, 6, 10, 12})  # a deny ACE only restricts; it never grants
_INHERIT_ONLY_ACE = 0x08
_MAX_READ_BYTES = 8192
_ADMIN_SID = "S-1-5-32-544"
_SYSTEM_SID = "S-1-5-18"
_TRUSTED_SYSTEM_OWNERS = frozenset({
    _SYSTEM_SID,
    _ADMIN_SID,
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
})


def open_no_follow(
    path: str,
    *,
    directory: bool = False,
    share: int = _FILE_SHARE_READ,
    raise_missing: bool = False,
    access: int = _GENERIC_READ | _READ_CONTROL,
) -> Any | None:
    """Open without following reparse points; optionally raise for a missing leaf only."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _FileInfo(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(_FileInfo)]
    k32.GetFileInformationByHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    flags = _FILE_FLAG_OPEN_REPARSE_POINT | (_FILE_FLAG_BACKUP_SEMANTICS if directory else 0)
    handle = k32.CreateFileW(
        path,
        access,
        share,
        None,
        _OPEN_EXISTING,
        flags,
        None,
    )
    if handle is None or handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if raise_missing and error == 2:
            raise ctypes.WinError(error)
        return None
    info = _FileInfo()
    if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        k32.CloseHandle(handle)
        return None
    attrs = info.dwFileAttributes
    is_dir = bool(attrs & _FILE_ATTRIBUTE_DIRECTORY)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT or is_dir != directory:
        k32.CloseHandle(handle)
        return None
    return handle


def link_count(handle: Any) -> int | None:
    """``nNumberOfLinks`` of the file behind the OPEN ``handle`` (``None`` on failure)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _Info(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.POINTER(_Info)]
    k32.GetFileInformationByHandle.restype = wintypes.BOOL
    info = _Info()
    if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        return None
    return int(info.nNumberOfLinks)


def file_id_info(handle: Any) -> tuple[int, int] | None:
    """Return Windows ``FILE_ID_INFO`` as ``(volume_serial, little_endian_file_id)``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _FileIdInfo(ctypes.Structure):
        _fields_ = [
            ("volume_serial", ctypes.c_ulonglong),
            ("file_id", ctypes.c_ubyte * 16),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileInformationByHandleEx.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    info = _FileIdInfo()
    if not k32.GetFileInformationByHandleEx(
        handle,
        18,  # FileIdInfo
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        return None
    return int(info.volume_serial), int.from_bytes(bytes(info.file_id), "little")


def final_path(handle: Any) -> str | None:
    """``GetFinalPathNameByHandleW`` of the OPEN ``handle`` (normalized DOS name), or ``None``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFinalPathNameByHandleW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(32768)
    length = k32.GetFinalPathNameByHandleW(handle, buf, 32768, 0)
    if length == 0 or length >= 32768:
        return None
    return str(buf.value)


def close_handle(handle: Any) -> None:
    if sys.platform != "win32":
        return
    import ctypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle(handle)


def read_all(handle: Any, *, limit: int = _MAX_READ_BYTES) -> bytes | None:
    """Read through the same handle, at most limit + 1 bytes; refuse errors or oversize."""
    if type(limit) is not int or limit <= 0 or limit > _MAX_READ_BYTES:
        raise ValueError("read limit must be a positive integer no greater than 8192 bytes")
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    out = b""
    while len(out) <= limit:
        request = min(4096, limit + 1 - len(out))
        buf = ctypes.create_string_buffer(request)
        got = wintypes.DWORD(0)
        if not k32.ReadFile(handle, buf, request, ctypes.byref(got), None):
            return None
        if got.value == 0:
            return out
        out += buf.raw[: got.value]
    return None


def _sid_string(sid_ptr: Any) -> str | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    adv.ConvertSidToStringSidW.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    out = wintypes.LPWSTR()
    if not adv.ConvertSidToStringSidW(sid_ptr, ctypes.byref(out)):
        return None
    try:
        return str(out.value)
    finally:
        k32.LocalFree(ctypes.cast(out, ctypes.c_void_p))


def current_user_sid() -> str | None:
    """The SID string of the current PROCESS TOKEN's user, or ``None`` on any failure."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    adv.OpenProcessToken.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    token = ctypes.c_void_p()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        needed = wintypes.DWORD(0)
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))  # 1 = TokenUser
        if needed.value == 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(token, 1, buf, needed.value, ctypes.byref(needed)):
            return None
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        return _sid_string(sid_ptr)
    finally:
        k32.CloseHandle(token)


def token_owner_sid() -> str | None:
    """The SID string of the process token's DEFAULT OWNER (``TokenOwner``): the owner given to
    objects this process creates (the user for a normal token, Administrators when elevated)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    adv.OpenProcessToken.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    token = ctypes.c_void_p()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x8, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        needed = wintypes.DWORD(0)
        adv.GetTokenInformation(token, 4, None, 0, ctypes.byref(needed))  # 4 = TokenOwner
        if needed.value == 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not adv.GetTokenInformation(token, 4, buf, needed.value, ctypes.byref(needed)):
            return None
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        return _sid_string(sid_ptr)
    finally:
        k32.CloseHandle(token)


def owner_and_dacl_entries(handle: Any) -> tuple[str, list[tuple[str, int]]] | None:
    """``(owner SID, [(SID, access mask)] granted by the DACL)`` read from the OPENED handle.

    ``None`` when anything cannot be established. A NULL DACL (everyone full access) or any
    allow-type ACE this code does not parse is reported as a sentinel entry so the caller's
    allow-list rejects it.
    """
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _AclSizeInfo(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    pp = ctypes.POINTER(ctypes.c_void_p)
    adv.GetSecurityInfo.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        pp,
        pp,
        pp,
        pp,
        pp,
    ]
    adv.GetSecurityInfo.restype = wintypes.DWORD
    adv.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    adv.GetAclInformation.restype = wintypes.BOOL
    adv.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, pp]
    adv.GetAce.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    rc = adv.GetSecurityInfo(
        handle,
        _SE_FILE_OBJECT,
        _OWNER_AND_DACL,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(sd),
    )
    if rc != 0:
        return None
    try:
        if not owner.value:
            return None
        owner_sid = _sid_string(owner)
        if owner_sid is None:
            return None
        if not dacl.value:
            return owner_sid, [("NULL-DACL", 0xFFFFFFFF)]
        info = _AclSizeInfo()
        if not adv.GetAclInformation(dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
            return None
        granted: list[tuple[str, int]] = []
        for index in range(info.AceCount):
            ace = ctypes.c_void_p()
            if not adv.GetAce(dacl, index, ctypes.byref(ace)) or not ace.value:
                return None
            header = ctypes.string_at(ace.value, 8)
            ace_type, ace_flags = header[0], header[1]
            mask = int.from_bytes(header[4:8], "little")
            if ace_type in _DENY_ACE_TYPES or ace_flags & _INHERIT_ONLY_ACE:
                continue
            if ace_type != _ACCESS_ALLOWED_ACE_TYPE:
                granted.append((f"UNPARSED-ACE-TYPE-{ace_type}", 0xFFFFFFFF))
                continue
            sid = _sid_string(ace.value + 8)
            if sid is None:
                return None
            granted.append((sid, mask))
        return owner_sid, granted
    finally:
        k32.LocalFree(sd)


def owner_and_dacl_sids(handle: Any) -> tuple[str, list[str]] | None:
    """``(owner SID, SIDs granted any access)``: the SID-only view of the entries above."""
    queried = owner_and_dacl_entries(handle)
    if queried is None:
        return None
    return queried[0], [sid for sid, _mask in queried[1]]


def create_new_restricted(
    path: str,
    sid: str,
    *,
    share: int = 0,
    access: int = 0x40000000 | _READ_CONTROL,
) -> Any | None:
    """Create ``path`` (``CREATE_NEW``) whose DACL is ``D:P(A;;FA;;;<sid>)``
    FROM THE FIRST INSTANT: a protected descriptor passed in ``SECURITY_ATTRIBUTES`` at creation, so
    the file is never broader than the current user, not even briefly and not by inheritance.
    Tightening a DACL afterwards does not revoke handles opened against the broad one.
    Returns the open write handle, or ``None`` on any failure (fail closed)."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    descriptor = ctypes.c_void_p()
    # SDDL_REVISION_1 = 1. Owner defaults to the creating token; "P" blocks DACL inheritance.
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"D:P(A;;FA;;;{sid})", 1, ctypes.byref(descriptor), None
    ):
        return None
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        handle = k32.CreateFileW(
            path,
            access,
            share,
            ctypes.byref(attrs),
            1,  # CREATE_NEW
            0x80 | _FILE_FLAG_OPEN_REPARSE_POINT,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
    finally:
        k32.LocalFree(descriptor)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        return None
    return handle


def create_directory_restricted(path: str, sid: str, *, exist_ok: bool = True) -> bool:
    """``CreateDirectoryW`` with a PROTECTED descriptor ``D:P(A;OICI;FA;;;<sid>)``: the directory (and
    what it will contain) is user-only from the first instant, with no grants inherited from the
    parent (which on a multi-account machine may hand other accounts Modify / delete rights).
    True if created, or if it exists and exist_ok is set; False on failure."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    k32.CreateDirectoryW.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"D:P(A;OICI;FA;;;{sid})", 1, ctypes.byref(descriptor), None
    ):
        return False
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        if k32.CreateDirectoryW(path, ctypes.byref(attrs)):
            return True
        return exist_ok and int(ctypes.get_last_error()) == 183  # ERROR_ALREADY_EXISTS
    finally:
        k32.LocalFree(descriptor)


def write_all(handle: Any, data: bytes) -> bool:
    """Write ``data`` through ``handle`` and flush it to disk; ``False`` on any failure."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    k32.FlushFileBuffers.argtypes = [ctypes.c_void_p]
    k32.FlushFileBuffers.restype = wintypes.BOOL
    view = memoryview(data)
    offset = 0
    while offset < len(data):
        chunk = bytes(view[offset : offset + 65536])
        written = wintypes.DWORD(0)
        if not k32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), None) or (
            written.value == 0
        ):
            return False
        offset += written.value
    return bool(k32.FlushFileBuffers(handle))


def open_process(pid: int) -> Any | None:
    """``OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE)``.

    While the returned handle is open the pid cannot be recycled for another process, so anything
    verified and done through it concerns exactly this process. ``None`` on any failure."""
    if sys.platform != "win32" or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x0001 | 0x1000 | 0x00100000, False, pid)
    return handle if handle else None


def process_create_time(handle: Any) -> float | None:
    """Creation time (seconds since the Unix epoch) of the process behind ``handle``
    (``GetProcessTimes``), directly comparable with ``psutil``'s ``create_time()``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.GetProcessTimes.restype = wintypes.BOOL
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not k32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        return None
    ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
    return ticks / 10_000_000 - 11644473600


def terminate_process(handle: Any, exit_code: int = 1) -> bool:
    """``TerminateProcess(handle, exit_code)``: terminates exactly the process behind ``handle``."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.TerminateProcess.argtypes = [ctypes.c_void_p, wintypes.UINT]
    k32.TerminateProcess.restype = wintypes.BOOL
    return bool(k32.TerminateProcess(handle, exit_code))


def wait_process(handle: Any, timeout_ms: int) -> bool:
    """``WaitForSingleObject`` bounded by ``timeout_ms``; True once the process has exited."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    return int(k32.WaitForSingleObject(handle, max(0, int(timeout_ms)))) == 0


def set_handle_owner(handle: Any, owner_sid: str) -> bool:
    """Set the owner SID on an open handle (requires WRITE_OWNER on the handle)."""
    if sys.platform != "win32" or not owner_sid:
        return False
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    adv.ConvertStringSidToSidW.restype = wintypes.BOOL
    adv.SetSecurityInfo.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    adv.SetSecurityInfo.restype = wintypes.DWORD
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    sid_ptr = ctypes.c_void_p()
    if not adv.ConvertStringSidToSidW(owner_sid, ctypes.byref(sid_ptr)):
        return False
    try:
        rc = adv.SetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION,
            sid_ptr,
            None,
            None,
            None,
        )
        return int(rc) == 0
    finally:
        k32.LocalFree(sid_ptr)


def process_is_elevated() -> bool:
    """Return Win32 ``TokenElevation``; API failure raises instead of granting authority."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    class _TokenElevation(ctypes.Structure):
        _fields_ = [("TokenIsElevated", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    adv.OpenProcessToken.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    adv.OpenProcessToken.restype = wintypes.BOOL
    adv.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    adv.GetTokenInformation.restype = wintypes.BOOL
    token = ctypes.c_void_p()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        elevation = _TokenElevation()
        returned = wintypes.DWORD()
        if not adv.GetTokenInformation(
            token,
            20,  # TokenElevation
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(returned),
        ):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        return bool(elevation.TokenIsElevated)
    finally:
        k32.CloseHandle(token)


def elevated_target_owner_sid(install_root: Path) -> str | None:
    """When elevated (``TokenOwner == S-1-5-32-544``), choose the non-Admin owner to preserve."""
    if sys.platform != "win32" or token_owner_sid() != _ADMIN_SID:
        return None
    user_sid = current_user_sid()
    if user_sid is None:
        return None
    root_handle = open_no_follow(str(install_root), directory=True, share=3)
    if root_handle is not None:
        try:
            details = owner_and_dacl_entries(root_handle)
        finally:
            close_handle(root_handle)
        if details is not None and details[0] not in _TRUSTED_SYSTEM_OWNERS:
            return details[0]
    return user_sid if user_sid not in _TRUSTED_SYSTEM_OWNERS else None


def normalize_elevated_owner(path: Path, target_owner_sid: str, *, directory: bool = False) -> bool:
    """Normalize an ``S-1-5-32-544``-owned non-reparse object to ``target_owner_sid``."""
    if sys.platform != "win32" or not target_owner_sid:
        return False
    handle = open_no_follow(
        str(path),
        directory=directory,
        share=7 if directory else 3,
        access=_GENERIC_READ | _READ_CONTROL | _WRITE_OWNER,
    )
    if handle is None:
        return False
    try:
        details = owner_and_dacl_entries(handle)
        if details is None:
            return False
        if details[0] == target_owner_sid:
            return True
        if details[0] != _ADMIN_SID:
            return False
        return set_handle_owner(handle, target_owner_sid)
    finally:
        close_handle(handle)


def report_owner_normalization_failure(path: Path, target_owner_sid: str | None) -> None:
    """Emit an explicit stderr diagnostic when elevated owner normalization fails."""
    if sys.stderr is not None:
        print(
            f"warning: failed to normalize elevated owner on {path} to {target_owner_sid}; "
            "read-only trust still requires verified parent handle and safe DACL",
            file=sys.stderr,
            flush=True,
        )


def normalize_elevated_owner_checked(
    path: Path, target_owner_sid: str | None, *, directory: bool = False
) -> bool:
    """Normalize elevated ownership when requested and diagnose any failure to ``sys.stderr``."""
    if target_owner_sid is None:
        return True
    if normalize_elevated_owner(path, target_owner_sid, directory=directory):
        return True
    report_owner_normalization_failure(path, target_owner_sid)
    return False


def normalize_elevated_handle_owner_checked(handle: int, target_owner_sid: str | None) -> bool:
    """Normalize and verify the owner on an already-open, identity-pinned object."""
    if target_owner_sid is None:
        return True
    details = owner_and_dacl_entries(handle)
    if details is None:
        return False
    if details[0] == target_owner_sid:
        return True
    if details[0] != _ADMIN_SID or not set_handle_owner(handle, target_owner_sid):
        return False
    verified = owner_and_dacl_entries(handle)
    return verified is not None and verified[0] == target_owner_sid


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
            if not create_directory_restricted(str(path), sid):
                raise RuntimeError(f"managed directory cannot be created: {path}")
        from tensor_grep.cli import session_daemon_trust as trust

        access = _GENERIC_READ | _READ_CONTROL | (_WRITE_OWNER if target_owner is not None else 0)
        handle = open_no_follow(str(path), directory=True, share=7, access=access)
        if handle is None:
            raise RuntimeError(f"managed directory is not trusted: {path}")
        try:
            if not trust._parent_handle_ok(handle):
                raise RuntimeError(f"managed directory is not trusted: {path}")
            if target_owner is not None:
                details = owner_and_dacl_entries(handle)
                normalized = details is not None and (
                    details[0] == target_owner
                    or (details[0] == _ADMIN_SID and set_handle_owner(handle, target_owner))
                )
                if not normalized:
                    report_owner_normalization_failure(path, target_owner)
        finally:
            close_handle(handle)
        return
    path.mkdir(exist_ok=True)
    normalize_elevated_owner_checked(path, target_owner, directory=True)


def open_confined_log_file(path: Path, sid: str, *, target_owner: str | None = None) -> IO[bytes]:
    """Create a non-reparse, user-restricted log file and return a writable binary stream."""
    if sys.platform != "win32":
        raise OSError("confined Windows log creation is unavailable on this platform")
    import msvcrt
    import os

    access = 0x40000000 | _READ_CONTROL | (_WRITE_OWNER if target_owner is not None else 0)
    handle = create_new_restricted(str(path), sid, share=_FILE_SHARE_READ, access=access)
    if handle is None:
        raise OSError(f"cannot create confined log file: {path}")
    fd: int | None = None
    try:
        if target_owner is not None:
            details = owner_and_dacl_entries(handle)
            normalized = details is not None and (
                details[0] == target_owner
                or (details[0] == _ADMIN_SID and set_handle_owner(handle, target_owner))
            )
            if not normalized:
                report_owner_normalization_failure(path, target_owner)
        fd = int(
            msvcrt.open_osfhandle(  # type: ignore[attr-defined]
                handle, os.O_WRONLY | getattr(os, "O_BINARY", 0)
            )
        )
        return os.fdopen(fd, "wb")
    except BaseException:
        if fd is not None:
            os.close(fd)
        else:
            close_handle(handle)
        raise


def verify_directory_writable(directory: Path) -> None:
    """Confirm the active token can create and discard a restricted temp file in ``directory``."""
    if sys.platform != "win32":
        return
    import os

    from tensor_grep.io import windows_publication

    sid = current_user_sid()
    if sid is None:
        raise RuntimeError(f"managed directory owner identity unavailable: {directory}")
    probe = directory / f".write-check-{uuid4().hex}.tmp"
    try:
        descriptor = windows_publication.open_temporary(probe, restrict_to_sid=sid)
    except OSError as exc:
        raise RuntimeError(f"managed directory is not writable ({directory}): {exc}") from exc
    try:
        windows_publication.discard_open(descriptor)
    finally:
        os.close(descriptor)


def preflight_managed_activation_targets(
    install_root: Path,
    sid: str | None,
    held: Any,
    pin_directory: Any,
    *,
    create_missing: bool,
) -> None:
    """Verify ownership, ACL, and writability for activation target directories."""
    target_owner = elevated_target_owner_sid(install_root)
    pin_directory(install_root, held)
    verify_directory_writable(install_root)
    logs_path = install_root / "logs"
    if create_missing:
        ensure_managed_directory(logs_path, sid, target_owner=target_owner)
    for subdir in (install_root / "bin", logs_path):
        if subdir.exists() or subdir.is_symlink():
            pin_directory(subdir, held)
            verify_directory_writable(subdir)


def normalize_elevated_generation(
    generation_root: Path,
    stable_path: Path,
    metadata_path: Path,
    target_owner: str | None,
) -> bool:
    """Normalize elevated ``S-1-5-32-544`` ownership on managed targets.

    Returns ``False`` (and logs to ``sys.stderr``) if any target could not be normalized; read-only
    trust for remaining ``S-1-5-32-544`` artifacts still requires a verified non-reparse parent
    handle and a safe DACL.
    """
    if target_owner is None:
        return True
    all_ok = True
    for directory in (
        generation_root,
        generation_root / ".venv",
        generation_root / ".venv" / "Scripts",
        generation_root / "bin",
        stable_path.parent,
    ):
        if directory.is_dir() and not normalize_elevated_owner_checked(
            directory, target_owner, directory=True
        ):
            all_ok = False
    for file_path in (
        generation_root / ".venv" / "Scripts" / "python.exe",
        generation_root / "bin" / "tg.exe",
        stable_path,
        metadata_path,
    ):
        if file_path.is_file() and not normalize_elevated_owner_checked(file_path, target_owner):
            all_ok = False
    return all_ok


def create_inheritable_event() -> int:
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), None, True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.CreateEventW.argtypes = [
        ctypes.POINTER(SecurityAttributes),
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel.CreateEventW.restype = wintypes.HANDLE
    handle = kernel.CreateEventW(ctypes.byref(attributes), True, False, None)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    return int(handle)


def signal_event(ready_handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    kernel.SetEvent.restype = wintypes.BOOL
    if not kernel.SetEvent(ready_handle):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]


def detached_windows_creationflag_candidates() -> list[int]:
    """Return Windows creationflags preferring CREATE_BREAKAWAY_FROM_JOB when allowed."""
    import subprocess

    base_flags = 0
    for flag in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        base_flags |= int(getattr(subprocess, flag, 0))
    breakaway_flag = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
    allow_breakaway = bool(breakaway_flag) and os.environ.get("TG_WIN_JOB_NO_BREAKAWAY") != "1"
    return [base_flags | breakaway_flag, base_flags] if allow_breakaway else [base_flags]
