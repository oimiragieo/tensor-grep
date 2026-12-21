"""CodeNib-style unified cache manifest with Merkle root and HMAC-SHA256 provenance.

Tracks generation Merkle root (from sorted relative paths + mtime_ns + size),
source-address contract, and cross-view freshness across ``symbols_v1``,
``graph_v1``, ``hybrid_v1``, and ``index_v1`` under ``.tg_cache/manifest_v1.json``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import sys
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root
from tensor_grep.cli.symbols_cache_auth import load_machine_key
from tensor_grep.cli.symbols_cache_io import (
    cache_lock,
    prepare_directory,
    publish_confined,
    read_confined,
)
from tensor_grep.io.confined import (
    _confined_relative_parts,
    pin_confined_directory,
)

MANIFEST_REL_PATH = Path(".tg_cache") / "manifest_v1.json"
MANIFEST_SCHEMA_VERSION = 1
MANIFEST_MAX_BYTES = 16 * 1024 * 1024
SOURCE_ADDRESS_SCHEME = "relpath-mtime-size-v1"
CACHE_VIEWS: tuple[str, ...] = ("symbols_v1", "graph_v1", "hybrid_v1", "index_v1")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_VIEW_DEFAULT_PATHS: dict[str, str] = {
    "symbols_v1": ".tg_cache/symbols_v1/metadata.sqlite3",
    "graph_v1": ".tg_cache/graph_v1/incremental_edges.sqlite3",
    "hybrid_v1": ".tg_cache/hybrid_v1/index.sqlite3",
    "index_v1": ".tg_cache/index_v1",
    "prepare_v1": ".tg_cache/prepare_v1/repo_map_cache.json",
    "orient_v1": ".tg_cache/orient_v1/repo_map_cache.json",
}


@dataclass(frozen=True)
class ViewFreshnessRecord:
    """Freshness and provenance state for a single `.tg_cache` view."""

    name: str
    merkle_root: str
    artifact_path: str
    schema_version: int = 1
    updated_at: float = 0.0
    ready: bool = True
    artifact_fingerprint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "merkle_root": self.merkle_root,
            "artifact_path": self.artifact_path,
            "schema_version": self.schema_version,
            "updated_at": self.updated_at,
            "ready": self.ready,
        }
        if self.artifact_fingerprint is not None:
            payload["artifact_fingerprint"] = self.artifact_fingerprint
        return payload


@dataclass(frozen=True)
class UnifiedCacheManifest:
    """Typed projection of ``.tg_cache/manifest_v1.json``."""

    schema_version: int
    merkle_root: str
    source_address: dict[str, Any]
    views: dict[str, dict[str, Any]] = field(default_factory=dict)


def _sign_manifest(secret: bytes, payload_json: str) -> str:
    return hmac.new(
        secret,
        b"tg-unified-manifest-v1\0" + payload_json.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


_WIN_FILE_BASIC_INFO_READER: Any = None


def _windows_change_time_ns_from_handle(os_handle: int) -> int | None:
    if os.name != "nt" or sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    global _WIN_FILE_BASIC_INFO_READER
    if _WIN_FILE_BASIC_INFO_READER is None:

        class _FileBasicInfo(ctypes.Structure):
            _fields_ = [
                ("CreationTime", ctypes.c_int64),
                ("LastAccessTime", ctypes.c_int64),
                ("LastWriteTime", ctypes.c_int64),
                ("ChangeTime", ctypes.c_int64),
                ("FileAttributes", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_info = kernel32.GetFileInformationByHandleEx
        get_info.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        _WIN_FILE_BASIC_INFO_READER = (_FileBasicInfo, get_info, create_file, close_handle)

    info_cls, get_info, _create_file, _close_handle = _WIN_FILE_BASIC_INFO_READER
    info = info_cls()
    if not get_info(os_handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
        return None
    if info.FileAttributes & _REPARSE_ATTR or info.ChangeTime <= 0:
        return None
    return int((info.ChangeTime - 116444736000000000) * 100)


def _windows_change_time_ns_for_path(path: Path) -> int | None:
    if os.name != "nt" or sys.platform != "win32":
        return None
    import ctypes

    _windows_change_time_ns_from_handle(0)
    info_cls, get_info, create_file, close_handle = _WIN_FILE_BASIC_INFO_READER
    handle = create_file(str(path), 0x80, 7, None, 3, 0x02200000, None)
    if handle == ctypes.c_void_p(-1).value:
        return None
    try:
        info = info_cls()
        if not get_info(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
            return None
        if info.FileAttributes & _REPARSE_ATTR or info.ChangeTime <= 0:
            return None
        return int((info.ChangeTime - 116444736000000000) * 100)
    finally:
        close_handle(handle)


def _validate_stat_regular(
    st: os.stat_result,
    *,
    max_bytes: int | None = None,
    require_single_link: bool = False,
) -> None:
    if (
        not stat.S_ISREG(st.st_mode)
        or (getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)
        or (require_single_link and st.st_nlink != 1)
        or (max_bytes is not None and st.st_size > max_bytes)
    ):
        raise OSError("confined path is not an eligible regular file")


def _consume_opened_regular_fd(
    fd: int,
    initial: os.stat_result,
    *,
    mode: Literal["stat", "read", "hash"],
    max_bytes: int | None = None,
    require_single_link: bool = False,
) -> tuple[Any, os.stat_result]:
    try:
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        opened = os.fstat(handle.fileno())
        _validate_stat_regular(opened, max_bytes=max_bytes, require_single_link=require_single_link)
        if (opened.st_dev, opened.st_ino) != (initial.st_dev, initial.st_ino):
            raise OSError("confined opened object identity mismatch")
        result: Any
        if mode == "stat":
            change_token: int | str
            if os.name == "nt" and sys.platform == "win32":
                import msvcrt

                win_change_ns = _windows_change_time_ns_from_handle(
                    msvcrt.get_osfhandle(handle.fileno())
                )
                if win_change_ns is not None:
                    change_token = win_change_ns
                else:
                    # Fail closed when NTFS ChangeTime is unavailable: never trust st_ctime_ns;
                    # bind the leaf token to the opened file's actual SHA-256 bytes instead.
                    limit = max_bytes if max_bytes is not None else _MAX_ARTIFACT_HASH_BYTES
                    hasher = hashlib.sha256()
                    total = 0
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            raise OSError("confined source exceeds byte limit")
                        hasher.update(chunk)
                    change_token = f"sha256:{hasher.hexdigest()}"
            else:
                change_token = int(opened.st_ctime_ns)
            result = (int(opened.st_mtime_ns), change_token, int(opened.st_size))
        elif mode == "read":
            limit = max_bytes if max_bytes is not None else MANIFEST_MAX_BYTES
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = handle.read(min(64 * 1024, limit + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise OSError("confined read exceeds byte limit")
                chunks.append(chunk)
            result = b"".join(chunks)
        else:
            limit = max_bytes if max_bytes is not None else _MAX_ARTIFACT_HASH_BYTES
            hasher = hashlib.sha256()
            total = 0
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise OSError("confined artifact exceeds byte limit")
                hasher.update(chunk)
            result = hasher.hexdigest()
        after = os.fstat(handle.fileno())
    _validate_stat_regular(after, max_bytes=max_bytes, require_single_link=require_single_link)
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
        opened.st_dev,
        opened.st_ino,
        opened.st_size,
        opened.st_mtime_ns,
        opened.st_ctime_ns,
    ):
        raise OSError("confined source changed during read")
    return result, opened


def _confined_regular_at_posix_dir(
    parent_fd: int,
    name: str,
    *,
    mode: Literal["stat", "read", "hash"],
    max_bytes: int | None = None,
    require_single_link: bool = False,
) -> Any:
    initial = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    _validate_stat_regular(initial, max_bytes=max_bytes, require_single_link=require_single_link)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(name, flags, dir_fd=parent_fd)
    try:
        result, opened = _consume_opened_regular_fd(
            fd,
            initial,
            mode=mode,
            max_bytes=max_bytes,
            require_single_link=require_single_link,
        )
    except BaseException:
        # os.fdopen takes ownership once called; if os.open succeeded and fdopen wasn't reached,
        # no exception can happen before os.fdopen except MemoryError, where close is safe to skip.
        raise
    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    _validate_stat_regular(current, max_bytes=max_bytes, require_single_link=require_single_link)
    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
        raise OSError("confined source replaced during read")
    return result


def _confined_regular_op(
    root: Path,
    path: Path,
    *,
    mode: Literal["stat", "read", "hash"],
    max_bytes: int | None = None,
    require_single_link: bool = False,
) -> Any:
    from tensor_grep.io.root_probe import open_regular_nontraversing_fd

    _confined_relative_parts(root, path)
    with pin_confined_directory(root, path.parent) as parent_fd:
        if parent_fd is not None:
            return _confined_regular_at_posix_dir(
                parent_fd,
                path.name,
                mode=mode,
                max_bytes=max_bytes,
                require_single_link=require_single_link,
            )
        initial = path.lstat()
        _validate_stat_regular(
            initial, max_bytes=max_bytes, require_single_link=require_single_link
        )
        fd = open_regular_nontraversing_fd(path)
        if fd is None:
            raise OSError("confined path cannot be opened non-traversing")
        result, opened = _consume_opened_regular_fd(
            fd,
            initial,
            mode=mode,
            max_bytes=max_bytes,
            require_single_link=require_single_link,
        )
        current = path.lstat()
        _validate_stat_regular(
            current, max_bytes=max_bytes, require_single_link=require_single_link
        )
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise OSError("confined source replaced during read")
        return result


def _collect_source_address_entries_with_change(
    repo_root: Path,
    files: Iterable[str | Path],
    *,
    strict: bool = False,
    deadline_monotonic: float | None = None,
) -> list[tuple[str, int, int | str, int]]:
    """Collect sorted ``(rel_posix_path, mtime_ns, change_token, size)`` entries for regular files."""
    input_root = Path(repo_root).expanduser().resolve()
    resolved_root = resolve_canonical_cache_root(input_root)
    entries_by_rel: dict[str, tuple[int, int | str, int]] = {}
    for raw in files:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            if strict:
                raise OSError("source address collection deadline exceeded")
            break
        fp = Path(raw)
        if ".." in fp.parts:
            if strict:
                raise ValueError(f"parent traversal not allowed in canonical source path: {raw}")
            continue
        if fp.is_absolute():
            abs_fp = fp
        else:
            candidate_root = resolved_root / fp
            abs_fp = (
                candidate_root
                if os.path.lexists(candidate_root) or input_root == resolved_root
                else input_root / fp
            )
        try:
            rel_parts = _confined_relative_parts(resolved_root, abs_fp)
        except (OSError, ValueError):
            if strict:
                raise
            continue
        rel_posix = "/".join(rel_parts)
        try:
            stat_tuple = _confined_regular_op(resolved_root, abs_fp, mode="stat")
        except OSError:
            if strict:
                raise
            continue
        entries_by_rel[rel_posix] = stat_tuple
    return [
        (rel, mtime_ns, change_ns, size)
        for rel, (mtime_ns, change_ns, size) in sorted(entries_by_rel.items())
    ]


def collect_source_address_entries(
    repo_root: Path,
    files: Iterable[str | Path],
    *,
    strict: bool = False,
    deadline_monotonic: float | None = None,
) -> list[tuple[str, int, int]]:
    """Collect sorted ``(rel_posix_path, mtime_ns, size)`` entries for regular files."""
    return [
        (rel, mtime_ns, size)
        for rel, mtime_ns, _change_ns, size in _collect_source_address_entries_with_change(
            repo_root,
            files,
            strict=strict,
            deadline_monotonic=deadline_monotonic,
        )
    ]


def compute_generation_merkle_root(
    repo_root: Path,
    files: Iterable[str | Path],
) -> str:
    """Compute a deterministic SHA-256 Merkle root from sorted relpaths, mtime_ns, change_ns, and size."""
    entries = _collect_source_address_entries_with_change(repo_root, files)
    if not entries:
        return hashlib.sha256(b"tg-merkle-empty-v1\0").hexdigest()
    level: list[bytes] = [
        hashlib.sha256(f"leaf\0{rel}\0{mtime_ns}\0{change_ns}\0{size}".encode()).digest()
        for rel, mtime_ns, change_ns, size in entries
    ]
    while len(level) > 1:
        if len(level) % 2 == 1:
            level.append(level[-1])
        next_level: list[bytes] = []
        for idx in range(0, len(level), 2):
            next_level.append(hashlib.sha256(b"node\0" + level[idx] + level[idx + 1]).digest())
        level = next_level
    return level[0].hex()


def build_source_address_contract(
    repo_root: Path,
    files: Iterable[str | Path],
    *,
    strict: bool = False,
    deadline_monotonic: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build generation Merkle root and source-address contract dictionary."""
    scope_root = Path(repo_root).resolve()
    resolved_root = resolve_canonical_cache_root(scope_root)
    entries = _collect_source_address_entries_with_change(
        scope_root,
        files,
        strict=strict,
        deadline_monotonic=deadline_monotonic,
    )
    if not entries:
        merkle_root = hashlib.sha256(b"tg-merkle-empty-v1\0").hexdigest()
    else:
        level: list[bytes] = [
            hashlib.sha256(f"leaf\0{rel}\0{mtime_ns}\0{change_ns}\0{size}".encode()).digest()
            for rel, mtime_ns, change_ns, size in entries
        ]
        while len(level) > 1:
            if len(level) % 2 == 1:
                level.append(level[-1])
            level = [
                hashlib.sha256(b"node\0" + level[i] + level[i + 1]).digest()
                for i in range(0, len(level), 2)
            ]
        merkle_root = level[0].hex()
    contract = {
        "scheme": SOURCE_ADDRESS_SCHEME,
        "root": str(resolved_root),
        "file_count": len(entries),
        "merkle_root": merkle_root,
    }
    return merkle_root, contract


def build_source_address_contract_from_meta(
    repo_root: Path,
    file_meta: Mapping[str, Mapping[str, Any]],
) -> tuple[str, dict[str, Any]] | None:
    """Build canonical ``(merkle_root, source_address)`` from pre-stat'd ``file_meta`` entries."""
    scope_root = Path(repo_root).resolve()
    resolved_root = resolve_canonical_cache_root(scope_root)
    entries_by_rel: dict[str, tuple[int, int, int]] = {}
    for raw_path, meta in file_meta.items():
        if not isinstance(meta, Mapping):
            return None
        mtime_ns = meta.get("mtime_ns")
        ctime_ns = meta.get("ctime_ns")
        size = meta.get("size")
        if (
            isinstance(mtime_ns, bool)
            or not isinstance(mtime_ns, int)
            or isinstance(ctime_ns, bool)
            or not isinstance(ctime_ns, int)
            or isinstance(size, bool)
            or not isinstance(size, int)
        ):
            return None
        fp = Path(raw_path)
        if not fp.is_absolute() or ".." in fp.parts:
            return None
        try:
            rel_parts = _confined_relative_parts(resolved_root, fp)
        except (OSError, ValueError):
            return None
        entries_by_rel["/".join(rel_parts)] = (mtime_ns, ctime_ns, size)
    entries = [
        (rel, mtime_ns, change_ns, size)
        for rel, (mtime_ns, change_ns, size) in sorted(entries_by_rel.items())
    ]
    if not entries:
        merkle_root = hashlib.sha256(b"tg-merkle-empty-v1\0").hexdigest()
    else:
        level: list[bytes] = [
            hashlib.sha256(f"leaf\0{rel}\0{mtime_ns}\0{change_ns}\0{size}".encode()).digest()
            for rel, mtime_ns, change_ns, size in entries
        ]
        while len(level) > 1:
            if len(level) % 2 == 1:
                level.append(level[-1])
            level = [
                hashlib.sha256(b"node\0" + level[i] + level[i + 1]).digest()
                for i in range(0, len(level), 2)
            ]
        merkle_root = level[0].hex()
    contract = {
        "scheme": SOURCE_ADDRESS_SCHEME,
        "root": str(resolved_root),
        "file_count": len(entries),
        "merkle_root": merkle_root,
    }
    return merkle_root, contract


def collect_canonical_repo_files(
    repo_root: Path,
    *,
    deadline_monotonic: float | None = None,
) -> tuple[Path, list[Path], list[Path], bool]:
    """Collect canonical ``(cache_root, code_files, context_files, incomplete)``."""
    from tensor_grep.cli import lang_registry, repo_map

    cache_root = resolve_canonical_cache_root(repo_root)
    cap = repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT
    deadline_flag = repo_map._DeadlineBreakFlag()
    unreadable_flag = repo_map._UnreadablePathFlag()
    walked_all = repo_map._iter_repo_files(
        cache_root,
        max_files=cap + 1,
        deadline_monotonic=deadline_monotonic,
        deadline_hit=deadline_flag,
        unreadable_hit=unreadable_flag,
    )
    truncated = len(walked_all) > cap
    incomplete = truncated or deadline_flag.hit or unreadable_flag.hit
    walked = walked_all[:cap]
    context_files = [p for p in walked if repo_map._is_repo_context_file(p, cache_root)]
    code_files = [p for p in context_files if lang_registry.spec_for_path(p) is not None]
    return cache_root, code_files, context_files, incomplete


def compute_canonical_merkle_contract(
    repo_root: Path,
    *,
    files: Iterable[str | Path] | None = None,
    deadline_monotonic: float | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Compute canonical ``(merkle_root, source_address)`` over repo context files."""
    try:
        cache_root = resolve_canonical_cache_root(repo_root)
        if files is None:
            cache_root, _code_files, context_files, incomplete = collect_canonical_repo_files(
                cache_root, deadline_monotonic=deadline_monotonic
            )
            if incomplete:
                return None
            target_files: Iterable[str | Path] = context_files
        else:
            target_files = files
        return build_source_address_contract(
            cache_root,
            target_files,
            strict=True,
            deadline_monotonic=deadline_monotonic,
        )
    except (OSError, ValueError):
        return None


_MAX_ARTIFACT_HASH_BYTES = 512 * 1024 * 1024


def _hash_confined_regular_artifact(repo_root: Path, path: Path) -> str | None:
    try:
        return str(
            _confined_regular_op(
                repo_root,
                path,
                mode="hash",
                max_bytes=_MAX_ARTIFACT_HASH_BYTES,
                require_single_link=True,
            )
        )
    except OSError:
        return None


def compute_view_artifact_fingerprint(repo_root: Path, view_name: str) -> str | None:
    """Return a confined regular-file SHA-256 content digest for cached view artifacts, else None."""
    resolved_root = resolve_canonical_cache_root(repo_root)
    rel_map = {
        "hybrid_v1": Path(".tg_cache") / "hybrid_v1" / "index.sqlite3",
        "symbols_v1": Path(".tg_cache") / "symbols_v1" / "metadata.sqlite3",
        "graph_v1": Path(".tg_cache") / "graph_v1" / "incremental_edges.sqlite3",
        "prepare_v1": Path(".tg_cache") / "prepare_v1" / "repo_map_cache.json",
        "orient_v1": Path(".tg_cache") / "orient_v1" / "repo_map_cache.json",
    }
    if view_name in rel_map:
        return _hash_confined_regular_artifact(resolved_root, resolved_root / rel_map[view_name])
    if view_name == "index_v1":
        index_dir = resolved_root / ".tg_cache" / "index_v1"
        digest = hashlib.sha256()
        try:
            with pin_confined_directory(resolved_root, index_dir) as dir_fd:
                if dir_fd is None:
                    names = []
                    with os.scandir(index_dir) as scan_entries:
                        for entry in scan_entries:
                            if not entry.name.endswith(".tg_index"):
                                continue
                            entry_st = entry.stat(follow_symlinks=False)
                            _validate_stat_regular(
                                entry_st,
                                max_bytes=_MAX_ARTIFACT_HASH_BYTES,
                                require_single_link=False,
                            )
                            names.append(entry.name)
                    names.sort()
                    if not names:
                        return None
                    for name in names:
                        file_hash = _hash_confined_regular_artifact(resolved_root, index_dir / name)
                        if file_hash is None:
                            return None
                        digest.update(f"{name}:{file_hash}\0".encode())
                    return digest.hexdigest()
                names = sorted(name for name in os.listdir(dir_fd) if name.endswith(".tg_index"))
                if not names:
                    return None
                for name in names:
                    file_hash = str(
                        _confined_regular_at_posix_dir(
                            dir_fd,
                            name,
                            mode="hash",
                            max_bytes=_MAX_ARTIFACT_HASH_BYTES,
                            require_single_link=True,
                        )
                    )
                    digest.update(f"{name}:{file_hash}\0".encode())
                return digest.hexdigest()
        except OSError:
            return None
    return None


def load_unified_manifest(
    repo_root: Path,
    *,
    deadline_monotonic: float | None = None,
) -> dict[str, Any] | None:
    """Load and HMAC-verify ``.tg_cache/manifest_v1.json``; fail closed on tamper/unsigned."""
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return None
    resolved_root = resolve_canonical_cache_root(repo_root)
    signing_key = load_machine_key(resolved_root)
    if signing_key is None:
        return None
    manifest_path = resolved_root / MANIFEST_REL_PATH
    try:
        raw_bytes = _confined_regular_op(
            resolved_root,
            manifest_path,
            mode="read",
            max_bytes=MANIFEST_MAX_BYTES,
            require_single_link=True,
        )
        envelope = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(envelope, dict):
            return None
        payload_json = envelope.get("payload")
        mac = envelope.get("mac")
        if not isinstance(payload_json, str) or not isinstance(mac, str):
            return None
        if not hmac.compare_digest(_sign_manifest(signing_key, payload_json), mac):
            return None
        data = json.loads(payload_json)
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != MANIFEST_SCHEMA_VERSION
        or not isinstance(data.get("merkle_root"), str)
        or not isinstance(data.get("source_address"), dict)
        or not isinstance(data.get("views"), dict)
    ):
        return None
    if data["source_address"].get("root") != str(resolved_root):
        return None
    return data


def symbols_view_matches_snapshot(
    repo_root: Path,
    *,
    file_meta: Mapping[str, Mapping[str, Any]] | None = None,
    allow_empty_seed: bool = True,
    deadline_monotonic: float | None = None,
) -> bool:
    """Return False when ``symbols_v1/metadata.sqlite3`` lags the current source snapshot."""
    import sqlite3

    from tensor_grep.cli import repo_map, symbols_cache

    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return False
    resolved_root = Path(repo_root).expanduser().resolve()
    cache_root = resolve_canonical_cache_root(resolved_root)
    cache_path = cache_root / ".tg_cache" / "symbols_v1" / "metadata.sqlite3"
    if not cache_path.is_file():
        return False
    try:
        connection = symbols_cache._database(cache_root, cache_path)
    except (OSError, ValueError, sqlite3.Error):
        return False
    try:
        deadline = time.monotonic() + 0.25
        if deadline_monotonic is not None:
            deadline = min(deadline, deadline_monotonic)
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        generation = connection.execute(
            "SELECT id, complete, scope FROM generations "
            "WHERE scope IN (?, ?) ORDER BY id DESC LIMIT 1",
            (str(resolved_root), str(cache_root)),
        ).fetchone()
        if generation is None:
            return allow_empty_seed
        if int(generation[1]) != 1:
            return False
        gen_id = int(generation[0])
        gen_scope = str(generation[2])
        rows = connection.execute(
            "SELECT path, content FROM files WHERE scope=? AND generation=? LIMIT 8193",
            (gen_scope, gen_id),
        ).fetchall()
        if len(rows) > 8192:
            return False
        stored: dict[str, str] = {str(Path(str(p)).resolve()): str(d) for p, d in rows}
    except (OSError, ValueError, sqlite3.Error):
        return False
    finally:
        connection.close()

    if file_meta is not None:
        expected = {
            str(Path(p).resolve()): str(m["sha256"])
            for p, m in file_meta.items()
            if isinstance(m, Mapping) and isinstance(m.get("sha256"), str)
        }
        return all(stored.get(p) == digest for p, digest in expected.items()) and all(
            p in expected for p in stored
        )

    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return False
    _walk_root, _code_files, context_files, incomplete = collect_canonical_repo_files(
        cache_root, deadline_monotonic=deadline_monotonic
    )
    if incomplete:
        return False
    current_context_paths = {str(p.resolve()) for p in context_files}
    if current_context_paths != set(stored):
        return False

    max_bytes = repo_map._max_parse_bytes()
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return False
    for path_str, stored_digest in stored.items():
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return False
        try:
            content = _confined_regular_op(
                cache_root, Path(path_str), mode="read", max_bytes=max_bytes
            )
        except (OSError, ValueError):
            return False
        if hashlib.sha256(content).hexdigest() != stored_digest:
            return False
    return True


def check_view_freshness(
    manifest: Mapping[str, Any] | None,
    current_merkle_root: str,
    views: Iterable[str] = CACHE_VIEWS,
    *,
    repo_root: Path | None = None,
    deadline_monotonic: float | None = None,
) -> dict[str, bool]:
    """Return per-view freshness booleans against ``current_merkle_root``."""
    requested = tuple(views)
    if not isinstance(manifest, Mapping) or manifest.get("merkle_root") != current_merkle_root:
        return dict.fromkeys(requested, False)
    view_map = manifest.get("views")
    if not isinstance(view_map, Mapping):
        return dict.fromkeys(requested, False)
    resolved_root: Path | None = None
    if repo_root is not None:
        resolved_root = Path(repo_root).resolve()
    else:
        source_addr = manifest.get("source_address")
        raw_root = source_addr.get("root") if isinstance(source_addr, Mapping) else None
        if isinstance(raw_root, str) and raw_root:
            resolved_root = Path(raw_root).resolve()
    result: dict[str, bool] = {}
    for view_name in requested:
        entry = view_map.get(view_name)
        is_fresh = (
            isinstance(entry, Mapping)
            and entry.get("merkle_root") == current_merkle_root
            and entry.get("ready") is True
        )
        if is_fresh and view_name in (
            "hybrid_v1",
            "index_v1",
            "symbols_v1",
            "graph_v1",
            "prepare_v1",
            "orient_v1",
        ):
            if resolved_root is None:
                is_fresh = False
            else:
                fp = compute_view_artifact_fingerprint(resolved_root, view_name)
                recorded_fp = (
                    entry.get("artifact_fingerprint") if isinstance(entry, Mapping) else None
                )
                if fp is None or not isinstance(recorded_fp, str) or recorded_fp != fp:
                    is_fresh = False
                elif view_name == "symbols_v1" and not symbols_view_matches_snapshot(
                    resolved_root,
                    allow_empty_seed=True,
                    deadline_monotonic=deadline_monotonic,
                ):
                    is_fresh = False
        result[view_name] = is_fresh
    return result


def is_manifest_fresh(
    manifest: Mapping[str, Any] | None,
    current_merkle_root: str,
    required_views: Iterable[str] = (),
) -> bool:
    """Return True iff the manifest and all ``required_views`` match ``current_merkle_root``."""
    if not isinstance(manifest, Mapping) or manifest.get("merkle_root") != current_merkle_root:
        return False
    required = tuple(required_views)
    if not required:
        return True
    freshness = check_view_freshness(manifest, current_merkle_root, required)
    return all(freshness.values())


def save_unified_manifest(
    repo_root: Path,
    merkle_root: str,
    *,
    source_address: Mapping[str, Any] | None = None,
    views: Mapping[str, Mapping[str, Any]] | None = None,
    deadline_monotonic: float | None = None,
) -> bool:
    """Sign and atomically publish ``.tg_cache/manifest_v1.json`` via confined I/O."""
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        return False
    resolved_root = resolve_canonical_cache_root(repo_root)
    signing_key = load_machine_key(resolved_root)
    if signing_key is None:
        return False
    manifest_path = resolved_root / MANIFEST_REL_PATH
    try:
        prepare_directory(resolved_root, manifest_path.parent)
        gitignore_path = manifest_path.parent / ".gitignore"
        try:
            publish_confined(resolved_root, gitignore_path, b"*\n", only_if_missing=True)
        except FileExistsError:
            read_confined(resolved_root, gitignore_path, 65536)

        with cache_lock(resolved_root, manifest_path, deadline_monotonic):
            existing = load_unified_manifest(resolved_root, deadline_monotonic=deadline_monotonic)
            merged_views: dict[str, dict[str, Any]] = {}
            if existing is not None and existing.get("merkle_root") == merkle_root:
                for k, v in existing.get("views", {}).items():
                    if isinstance(v, Mapping):
                        merged_views[str(k)] = dict(v)
            if views is not None:
                for view_name, view_data in views.items():
                    merged_views[str(view_name)] = dict(view_data)
            for view_name, entry in merged_views.items():
                if view_name in (
                    "hybrid_v1",
                    "index_v1",
                    "symbols_v1",
                    "graph_v1",
                    "prepare_v1",
                    "orient_v1",
                ):
                    fp = compute_view_artifact_fingerprint(resolved_root, view_name)
                    recorded_fp = entry.get("artifact_fingerprint")
                    if fp is None or not isinstance(recorded_fp, str) or recorded_fp != fp:
                        entry["ready"] = False

            resolved_source_address = (
                dict(source_address)
                if source_address is not None
                else {
                    "scheme": SOURCE_ADDRESS_SCHEME,
                    "root": str(resolved_root),
                    "merkle_root": merkle_root,
                }
            )
            payload_obj = {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "merkle_root": merkle_root,
                "source_address": resolved_source_address,
                "views": merged_views,
            }
            payload_json = json.dumps(
                payload_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            )
            envelope = json.dumps(
                {"payload": payload_json, "mac": _sign_manifest(signing_key, payload_json)},
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
            if len(envelope) > MANIFEST_MAX_BYTES:
                return False
            publish_confined(resolved_root, manifest_path, envelope)
        return True
    except (OSError, ValueError):
        return False


def update_view_states(
    repo_root: Path,
    merkle_root: str,
    view_updates: Mapping[str, tuple[bool, int]],
    *,
    source_address: Mapping[str, Any] | None = None,
    deadline_monotonic: float | None = None,
    artifact_fingerprints: Mapping[str, str | None] | None = None,
) -> bool:
    """Update one or more view freshness entries in ``manifest_v1.json``."""
    now = time.time()
    views_payload: dict[str, dict[str, Any]] = {}
    for view_name, (ready, schema_ver) in view_updates.items():
        if artifact_fingerprints is not None and view_name in artifact_fingerprints:
            fp = artifact_fingerprints[view_name]
        elif ready:
            fp = compute_view_artifact_fingerprint(repo_root, view_name)
        else:
            fp = None
        views_payload[view_name] = ViewFreshnessRecord(
            name=view_name,
            merkle_root=merkle_root,
            artifact_path=_VIEW_DEFAULT_PATHS.get(view_name, f".tg_cache/{view_name}"),
            schema_version=schema_ver,
            updated_at=now,
            ready=ready,
            artifact_fingerprint=fp,
        ).to_dict()
    return save_unified_manifest(
        repo_root,
        merkle_root,
        source_address=source_address,
        views=views_payload,
        deadline_monotonic=deadline_monotonic,
    )


def resolve_prepare_merkle_contract(
    repo_root: Path,
    repo_files: Iterable[str | Path] | None = None,
    *,
    deadline_monotonic: float | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Resolve canonical ``(merkle_root, source_address)`` for ``tg prepare``."""
    del repo_files
    resolved_root = Path(repo_root).expanduser().resolve()
    return compute_canonical_merkle_contract(resolved_root, deadline_monotonic=deadline_monotonic)


def sync_prepare_core_views(
    repo_root: Path,
    merkle_root: str,
    source_address: Mapping[str, Any],
    manifest: Mapping[str, Any] | None,
    *,
    symbols_ready: bool,
    graph_ready: bool,
    graph_view_ready: bool,
    deadline_monotonic: float | None = None,
) -> dict[str, Any] | None:
    """Sync ``symbols_v1`` and ``graph_v1`` while preserving healthy ``hybrid_v1``/``index_v1``."""
    if symbols_ready and not symbols_view_matches_snapshot(
        repo_root, allow_empty_seed=False, deadline_monotonic=deadline_monotonic
    ):
        symbols_ready = False
    view_updates: dict[str, tuple[bool, int]] = {
        "symbols_v1": (symbols_ready, 1),
        "graph_v1": (graph_ready, 1),
    }
    other_view_fresh = check_view_freshness(
        manifest,
        merkle_root,
        ("hybrid_v1", "index_v1"),
        deadline_monotonic=deadline_monotonic,
    )
    loaded_views = (
        manifest.get("views")
        if isinstance(manifest, Mapping)
        and manifest.get("merkle_root") == merkle_root
        and isinstance(manifest.get("views"), Mapping)
        else None
    )
    artifact_fingerprints: dict[str, str | None] = {}
    for vname in ("hybrid_v1", "index_v1"):
        fp = compute_view_artifact_fingerprint(repo_root, vname)
        prev_entry = loaded_views.get(vname) if loaded_views is not None else None
        prev_fp = (
            prev_entry.get("artifact_fingerprint") if isinstance(prev_entry, Mapping) else None
        )
        if bool(other_view_fresh.get(vname)) and fp is not None and prev_fp == fp:
            continue
        artifact_fingerprints[vname] = fp
        raw_schema = prev_entry.get("schema_version") if isinstance(prev_entry, Mapping) else None
        prev_schema = (
            int(raw_schema)
            if isinstance(raw_schema, int) and not isinstance(raw_schema, bool)
            else 1
        )
        view_updates[vname] = (False, prev_schema)

    views_changed = loaded_views is None or any(
        not (
            isinstance(loaded_views.get(vname), Mapping)
            and loaded_views[vname].get("merkle_root") == merkle_root
            and loaded_views[vname].get("ready") is vready
            and loaded_views[vname].get("schema_version") == vschema
            and (
                vname not in artifact_fingerprints
                or loaded_views[vname].get("artifact_fingerprint") == artifact_fingerprints[vname]
            )
        )
        for vname, (vready, vschema) in view_updates.items()
    )
    if not graph_view_ready or not graph_ready or not symbols_ready or views_changed:
        update_view_states(
            repo_root,
            merkle_root,
            view_updates,
            source_address=source_address,
            deadline_monotonic=deadline_monotonic,
            artifact_fingerprints=artifact_fingerprints,
        )
        return load_unified_manifest(repo_root, deadline_monotonic=deadline_monotonic)
    return dict(manifest) if isinstance(manifest, Mapping) else None


def sync_prepare_post_commit_views(
    repo_root: Path,
    rm: Mapping[str, Any],
    manifest: Mapping[str, Any] | None,
    merkle_root: str | None,
    source_address: Mapping[str, Any] | None,
    *,
    prepare_schema_version: int,
    has_primary_target: bool,
    rm_truncated: bool,
    deadline_monotonic: float | None = None,
) -> None:
    """Record ``prepare_v1`` (and ``symbols_v1`` when no graph target ran) after cache commit."""
    if merkle_root is None or source_address is None:
        contract = resolve_prepare_merkle_contract(repo_root, deadline_monotonic=deadline_monotonic)
        if contract is None:
            return
        merkle_root, source_address = contract
        manifest = load_unified_manifest(repo_root, deadline_monotonic=deadline_monotonic)
    prepare_fp = compute_view_artifact_fingerprint(repo_root, "prepare_v1")
    prepare_ready = (
        not bool(rm.get("partial"))
        and not bool(rm.get("unreadable_paths"))
        and not rm_truncated
        and prepare_fp is not None
    )
    post_updates: dict[str, tuple[bool, int]] = {}
    post_fps: dict[str, str | None] = {}
    prepare_fresh = (
        check_view_freshness(
            manifest,
            merkle_root,
            ("prepare_v1",),
            repo_root=repo_root,
            deadline_monotonic=deadline_monotonic,
        ).get("prepare_v1")
        if prepare_ready
        else False
    )
    loaded_prepare = (
        manifest.get("views", {}).get("prepare_v1")
        if isinstance(manifest, Mapping)
        and manifest.get("merkle_root") == merkle_root
        and isinstance(manifest.get("views"), Mapping)
        else None
    )
    if (
        not isinstance(loaded_prepare, Mapping)
        or loaded_prepare.get("ready") is not prepare_ready
        or loaded_prepare.get("artifact_fingerprint") != prepare_fp
        or (prepare_ready and not prepare_fresh)
    ):
        post_updates["prepare_v1"] = (prepare_ready, prepare_schema_version)
        post_fps["prepare_v1"] = prepare_fp
    if not has_primary_target:
        sym_ready = (
            not bool(rm.get("partial"))
            and not bool(rm.get("lazy_larger"))
            and not bool(rm.get("unreadable_paths"))
            and not rm_truncated
        )
        post_updates["symbols_v1"] = (sym_ready, 1)
    if post_updates:
        update_view_states(
            repo_root,
            merkle_root,
            post_updates,
            source_address=source_address,
            deadline_monotonic=deadline_monotonic,
            artifact_fingerprints=post_fps or None,
        )


def _sync_hybrid_view_manifest_from_cli(resolved_root: Path, schema_version: int) -> None:
    contract = compute_canonical_merkle_contract(resolved_root)
    if contract is None:
        return
    merkle_root, source_address = contract
    update_view_states(
        resolved_root,
        merkle_root,
        {"hybrid_v1": (True, schema_version)},
        source_address=source_address,
    )


def register_reranker_manifest_hook() -> None:
    from tensor_grep.core.reranker import register_hybrid_view_manifest_sync

    register_hybrid_view_manifest_sync(_sync_hybrid_view_manifest_from_cli)


register_reranker_manifest_hook()
