"""Private, bounded source snapshots for MCP scan tools."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli.mcp_path_errors import SnapshotAdmissionError

_MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES = 64 * 1024 * 1024
_MCP_RULESET_SNAPSHOT_MAX_ENTRIES = 200_000
_WINDOWS_ENUM_BUFFER_BYTES = 64 * 1024
_MCP_SNAPSHOT_ADMISSION_SLOTS = 4
_MCP_RULESET_SNAPSHOT_MAX_AGGREGATE_BYTES = 512 * 1024 * 1024
_MCP_RULESET_SNAPSHOT_MAX_BYTES = (
    _MCP_RULESET_SNAPSHOT_MAX_AGGREGATE_BYTES // _MCP_SNAPSHOT_ADMISSION_SLOTS
)
_MCP_SNAPSHOT_ADMISSION = threading.BoundedSemaphore(_MCP_SNAPSHOT_ADMISSION_SLOTS)


class _RulesetSnapshotLimitError(ValueError):
    pass


@dataclass(frozen=True)
class _WindowsSnapshotEntry:
    name: str
    file_id: int
    end_of_file: int
    creation_time: int
    last_write_time: int
    change_time: int
    file_attributes: int


@dataclass(frozen=True)
class _ConfinedMcpSnapshot:
    scan_path: Path
    path_map: dict[str, str]
    is_directory: bool


@contextmanager
def snapshot_admission() -> Iterator[Callable[[], None]]:
    """Reserve one snapshot-budget share; callers can retain it after unconfirmed cleanup."""
    if not _MCP_SNAPSHOT_ADMISSION.acquire(blocking=False):
        raise SnapshotAdmissionError()
    release_on_exit = True

    def retain_slot() -> None:
        nonlocal release_on_exit
        release_on_exit = False

    try:
        yield retain_slot
    finally:
        if release_on_exit:
            _MCP_SNAPSHOT_ADMISSION.release()


@contextmanager
def confined_mcp_snapshot(
    trusted_root: Path,
    source: Path,
    expected_source_identity: tuple[int, ...] | None = None,
    *,
    include_search_ignore_controls: bool = False,
    expected_entry: tuple[Path, tuple[int, ...]] | None = None,
) -> Iterator[_ConfinedMcpSnapshot]:
    """Yield a bounded private copy of a confined file or directory scope."""
    with snapshot_admission() as retain_slot:
        temporary = tempfile.TemporaryDirectory(prefix="tensor-grep-mcp-scan-")
        try:
            # Resolve 8.3 short paths (e.g. RUNNER~1 -> runneradmin on Windows) so
            # downstream Path.resolve() results match snapshot_root during path remapping.
            snapshot_root = Path(temporary.name).resolve()
            path_map, is_directory = _snapshot_ruleset_scope(
                trusted_root,
                source,
                snapshot_root,
                expected_source_identity,
                include_search_ignore_controls=include_search_ignore_controls,
                expected_entry=expected_entry,
            )
            scan_path = snapshot_root if is_directory else snapshot_root / Path(source).name
            yield _ConfinedMcpSnapshot(scan_path, path_map, is_directory)
        finally:
            try:
                temporary.cleanup()
            except BaseException:
                retain_slot()
                raise


def _windows_filetime_ns(value: int) -> int:
    return (value - 116_444_736_000_000_000) * 100


def _windows_volume_matches_stat_dev(handle_volume: int, stat_dev: int) -> bool:
    """Compare 64-bit FILE_ID_INFO VolumeSerialNumber with os.stat().st_dev.

    CPython < 3.12 on Windows truncates st_dev to the low 32 bits; CPython >= 3.12
    reports the full 64-bit volume serial number.
    """
    if sys.platform == "win32" and sys.version_info < (3, 12):
        return (handle_volume & 0xFFFFFFFF) == stat_dev
    return handle_volume == stat_dev


def _windows_entry_matches_stat(entry: _WindowsSnapshotEntry, info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", None)
    if attributes is None:
        return False
    is_dir = stat.S_ISDIR(info.st_mode)
    return (
        entry.file_id == info.st_ino
        # NTFS FileIdBothDirectoryInfo reports EndOfFile == 0 for directories while os.lstat()
        # reports st_size == 4096 (or index-allocation size) once a directory has an index.
        and (is_dir or entry.end_of_file == info.st_size)
        and entry.file_attributes == attributes
        and bool(entry.file_attributes & 0x10) == is_dir
        and info.st_ctime_ns
        in (
            _windows_filetime_ns(entry.creation_time),
            _windows_filetime_ns(entry.change_time),
        )
        # Windows directory enumeration may report the directory's creation/write times
        # without reflecting later child creation, while os.stat reports the updated directory
        # mtime. Directory children are identity-bound separately when recursively opened.
        and (is_dir or _windows_filetime_ns(entry.last_write_time) == info.st_mtime_ns)
    )


class _SnapshotTrieNode:
    __slots__ = ("by_first_char", "exact_children", "pub")

    def __init__(self) -> None:
        self.pub: str | None = None
        self.exact_children: dict[str, _SnapshotTrieNode] = {}
        self.by_first_char: dict[str, list[tuple[str, _SnapshotTrieNode]]] = {}


class _SnapshotRootEntry:
    __slots__ = ("pub", "root", "sep", "trie")

    def __init__(self, root: str, pub: str, sep: str) -> None:
        self.root = root
        self.pub = pub
        self.sep = sep
        self.trie = _SnapshotTrieNode()


def _normalize_snapshot_match_text(text: str, *, is_nt: bool) -> str:
    if not is_nt:
        return text.replace("\\", "/")
    lowered = text.replace("/", "\\").lower()
    if len(lowered) == len(text):
        return lowered
    # Preserve 1:1 character indexing for rare Unicode characters (e.g. U+0130)
    # whose `.lower()` changes length.
    return "".join("\\" if ch == "/" else (lo if len(lo := ch.lower()) == 1 else ch) for ch in text)


class _SnapshotPathRemapper:
    """Fast O(1)-per-string exact and embedded snapshot-path remapper."""

    def __init__(self, normalized_map: dict[str, str]) -> None:
        self._is_nt = os.name == "nt"
        self._sep = "\\" if self._is_nt else "/"
        self._raw_exact: dict[str, str] = {}
        self._norm_exact: dict[str, str] = {}
        for private, public in normalized_map.items():
            if not private:
                continue
            self._raw_exact[private] = public
            norm_key = _normalize_snapshot_match_text(private, is_nt=self._is_nt)
            self._norm_exact.setdefault(norm_key, public)
        self._roots: list[_SnapshotRootEntry] = []
        if not self._norm_exact:
            return
        minimal_keys: list[str] = []
        for norm_key in sorted(self._norm_exact, key=lambda key: (len(key), key)):
            if not any(
                norm_key.startswith(root if root.endswith(self._sep) else root + self._sep)
                for root in minimal_keys
            ):
                minimal_keys.append(norm_key)
        roots_by_key = {
            root: _SnapshotRootEntry(root, self._norm_exact[root], self._sep)
            for root in minimal_keys
        }
        roots_longest_first = sorted(minimal_keys, key=len, reverse=True)
        for norm_key, public in self._norm_exact.items():
            if norm_key in roots_by_key:
                continue
            root_key = next(
                root
                for root in roots_longest_first
                if norm_key.startswith(root if root.endswith(self._sep) else root + self._sep)
            )
            entry = roots_by_key[root_key]
            sep_prefix = root_key if root_key.endswith(self._sep) else root_key + self._sep
            rel = norm_key[len(sep_prefix) :]
            node = entry.trie
            for part in rel.split(self._sep):
                child = node.exact_children.get(part)
                if child is None:
                    child = _SnapshotTrieNode()
                    node.exact_children[part] = child
                    if part:
                        node.by_first_char.setdefault(part[0], []).append((part, child))
                node = child
            node.pub = public
        for entry in roots_by_key.values():
            self._sort_trie(entry.trie)
        self._roots = list(roots_by_key.values())

    @staticmethod
    def _sort_trie(root: _SnapshotTrieNode) -> None:
        stack = [root]
        while stack:
            node = stack.pop()
            for bucket in node.by_first_char.values():
                bucket.sort(key=lambda item: len(item[0]), reverse=True)
            stack.extend(node.exact_children.values())

    @property
    def is_empty(self) -> bool:
        return not self._roots

    def remap_exact(self, value: str) -> str | None:
        direct = self._raw_exact.get(value)
        if direct is not None:
            return direct
        if not self._roots:
            return None
        return self._norm_exact.get(_normalize_snapshot_match_text(value, is_nt=self._is_nt))

    def might_match(self, value: str) -> bool:
        if not self._roots:
            return False
        norm_text = _normalize_snapshot_match_text(value, is_nt=self._is_nt)
        return any(entry.root in norm_text for entry in self._roots)

    def _match_longest_at(
        self, norm_text: str, start: int, entry: _SnapshotRootEntry
    ) -> tuple[int, str]:
        best_end = start + len(entry.root)
        best_pub = entry.pub
        text_len = len(norm_text)
        sep = entry.sep
        cur = start + len(entry.root)
        node = entry.trie
        need_sep = not entry.root.endswith(sep)
        while cur < text_len:
            if need_sep:
                if norm_text[cur] != sep:
                    break
                seg_start = cur + 1
            else:
                seg_start = cur
                need_sep = True
            if seg_start >= text_len:
                break
            next_sep = norm_text.find(sep, seg_start)
            if next_sep != -1:
                seg = norm_text[seg_start:next_sep]
                child = node.exact_children.get(seg)
                if child is not None:
                    if child.pub is not None:
                        best_end = next_sep
                        best_pub = child.pub
                    else:
                        for name, leaf in node.by_first_char.get(norm_text[seg_start], ()):
                            if leaf.pub is not None and norm_text.startswith(name, seg_start):
                                candidate_end = seg_start + len(name)
                                if candidate_end > best_end:
                                    best_end = candidate_end
                                    best_pub = leaf.pub
                                break
                    node = child
                    cur = next_sep
                    continue
            for name, leaf in node.by_first_char.get(norm_text[seg_start], ()):
                if leaf.pub is not None and norm_text.startswith(name, seg_start):
                    candidate_end = seg_start + len(name)
                    if candidate_end > best_end:
                        best_end = candidate_end
                        best_pub = leaf.pub
                    break
            break
        return best_end, best_pub

    def remap_embedded(self, text: str) -> str:
        if not self._roots or not text:
            return text
        norm_text = _normalize_snapshot_match_text(text, is_nt=self._is_nt)
        if len(self._roots) == 1:
            single = self._roots[0]
            first = norm_text.find(single.root)
            if first == -1:
                return text
            out: list[str] = []
            pos = 0
            idx = first
            while idx != -1:
                out.append(text[pos:idx])
                best_end, best_pub = self._match_longest_at(norm_text, idx, single)
                out.append(best_pub)
                pos = best_end
                idx = norm_text.find(single.root, pos)
            out.append(text[pos:])
            return "".join(out)

        out = []
        pos = 0
        text_len = len(norm_text)
        while pos < text_len:
            earliest_idx = -1
            matching_entries: list[_SnapshotRootEntry] = []
            for entry in self._roots:
                idx = norm_text.find(entry.root, pos)
                if idx == -1:
                    continue
                if earliest_idx == -1 or idx < earliest_idx:
                    earliest_idx = idx
                    matching_entries = [entry]
                elif idx == earliest_idx:
                    matching_entries.append(entry)
            if earliest_idx == -1:
                break
            best_end = -1
            best_pub = ""
            for entry in matching_entries:
                cand_end, cand_pub = self._match_longest_at(norm_text, earliest_idx, entry)
                if cand_end > best_end:
                    best_end = cand_end
                    best_pub = cand_pub
            out.append(text[pos:earliest_idx])
            out.append(best_pub)
            pos = best_end
        if not out:
            return text
        out.append(text[pos:])
        return "".join(out)

    def remap_abs_prefix(self, value: str, abs_value: str) -> str | None:
        if not self._roots:
            return None
        norm_abs = _normalize_snapshot_match_text(abs_value, is_nt=self._is_nt)
        best_end = -1
        best_pub = ""
        for entry in self._roots:
            if norm_abs.startswith(entry.root):
                cand_end, cand_pub = self._match_longest_at(norm_abs, 0, entry)
                if cand_end > best_end:
                    best_end = cand_end
                    best_pub = cand_pub
        if best_end <= 0 or len(abs_value) <= best_end:
            return None
        suffix = abs_value[best_end:]
        if suffix[0] in ("#", ":"):
            return best_pub + suffix
        if suffix[0] in ("\\", "/") and (os.path.isabs(value) or "/" in value or "\\" in value):
            return best_pub + suffix
        return None


def _remap_snapshot_string(
    value: str, remapper: _SnapshotPathRemapper, *, cwd_in_snapshot: bool
) -> str:
    if remapper.is_empty:
        return value
    exact = remapper.remap_exact(value)
    if exact is not None:
        return exact
    if not cwd_in_snapshot and not remapper.might_match(value):
        return value
    abs_value = os.path.abspath(value)
    abs_exact = remapper.remap_exact(abs_value)
    if abs_exact is not None:
        return abs_exact
    remapped_text = remapper.remap_embedded(value)
    if remapped_text != value:
        return remapped_text
    prefix_remapped = remapper.remap_abs_prefix(value, abs_value)
    if prefix_remapped is not None:
        return prefix_remapped
    return value


def _remap_nested_snapshot_value(
    value: Any, remapper: _SnapshotPathRemapper, *, cwd_in_snapshot: bool
) -> Any:
    if isinstance(value, str):
        return _remap_snapshot_string(value, remapper, cwd_in_snapshot=cwd_in_snapshot)
    if isinstance(value, list):
        return [
            _remap_nested_snapshot_value(item, remapper, cwd_in_snapshot=cwd_in_snapshot)
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            _remap_nested_snapshot_value(item, remapper, cwd_in_snapshot=cwd_in_snapshot)
            for item in value
        )
    if isinstance(value, dict):
        return {
            key: _remap_nested_snapshot_value(item, remapper, cwd_in_snapshot=cwd_in_snapshot)
            for key, item in value.items()
        }
    return value


def _remap_embedded_snapshot_paths(text: str, normalized_map: dict[str, str]) -> str:
    return _SnapshotPathRemapper(normalized_map).remap_embedded(text)


def remap_search_result_paths(result: Any, path_map: dict[str, str]) -> Any:
    from dataclasses import replace

    from tensor_grep.cli._ast_scan_paths import normalize_source_path_map

    normalized_map = normalize_source_path_map(path_map)
    remapper = _SnapshotPathRemapper(normalized_map)
    if remapper.is_empty:
        return result
    cwd_in_snapshot = remapper.might_match(os.getcwd())
    result.matches = [
        replace(
            match,
            file=_remap_snapshot_string(match.file, remapper, cwd_in_snapshot=cwd_in_snapshot),
            range=_remap_nested_snapshot_value(
                match.range, remapper, cwd_in_snapshot=cwd_in_snapshot
            ),
            meta_variables=_remap_nested_snapshot_value(
                match.meta_variables, remapper, cwd_in_snapshot=cwd_in_snapshot
            ),
            container=_remap_nested_snapshot_value(
                match.container, remapper, cwd_in_snapshot=cwd_in_snapshot
            ),
        )
        for match in result.matches
    ]
    result.matched_file_paths = [
        _remap_snapshot_string(path, remapper, cwd_in_snapshot=cwd_in_snapshot)
        for path in result.matched_file_paths
    ]
    remapped_counts: dict[str, int] = {}
    for path, count in result.match_counts_by_file.items():
        public_path = _remap_snapshot_string(path, remapper, cwd_in_snapshot=cwd_in_snapshot)
        remapped_counts[public_path] = remapped_counts.get(public_path, 0) + count
    result.match_counts_by_file = remapped_counts
    incomplete_reason = getattr(result, "incomplete_reason", None)
    if isinstance(incomplete_reason, str):
        result.incomplete_reason = remapper.remap_embedded(incomplete_reason)
    fallback_reason = getattr(result, "fallback_reason", None)
    if isinstance(fallback_reason, str):
        result.fallback_reason = remapper.remap_embedded(fallback_reason)
    return result


def _windows_handle_metadata(handle: Any) -> tuple[int, int, int, int, int, bool]:
    """Return basic and standard metadata directly from an opened Windows handle."""
    import ctypes

    class _FileBasicInfo(ctypes.Structure):
        _fields_ = [
            ("creation_time", ctypes.c_longlong),
            ("last_access_time", ctypes.c_longlong),
            ("last_write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("file_attributes", wintypes.DWORD),
        ]

    class _FileStandardInfo(ctypes.Structure):
        _fields_ = [
            ("allocation_size", ctypes.c_longlong),
            ("end_of_file", ctypes.c_longlong),
            ("number_of_links", wintypes.DWORD),
            ("delete_pending", wintypes.BOOLEAN),
            ("directory", wintypes.BOOLEAN),
        ]

    ctypes_mod: Any = ctypes
    k32 = ctypes_mod.WinDLL("kernel32", use_last_error=True)
    get_info = k32.GetFileInformationByHandleEx
    get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    basic = _FileBasicInfo()
    standard = _FileStandardInfo()
    if not get_info(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic)):
        raise ctypes_mod.WinError(ctypes_mod.get_last_error())
    if not get_info(handle, 1, ctypes.byref(standard), ctypes.sizeof(standard)):
        raise ctypes_mod.WinError(ctypes_mod.get_last_error())
    return (
        int(basic.creation_time),
        int(basic.last_write_time),
        int(basic.change_time),
        int(basic.file_attributes),
        int(standard.end_of_file),
        bool(standard.directory),
    )


def _windows_filesystem_name(handle: Any) -> str:
    import ctypes

    ctypes_mod: Any = ctypes
    k32 = ctypes_mod.WinDLL("kernel32", use_last_error=True)
    get_volume_info = getattr(k32, "GetVolumeInformationByHandleW", None)
    if get_volume_info is None:
        raise OSError("Windows volume identity query is unavailable")
    get_volume_info.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    get_volume_info.restype = wintypes.BOOL
    volume_name = ctypes.create_unicode_buffer(260)
    filesystem_name = ctypes.create_unicode_buffer(64)
    serial = wintypes.DWORD()
    maximum_component = wintypes.DWORD()
    flags = wintypes.DWORD()
    if not get_volume_info(
        handle,
        volume_name,
        len(volume_name),
        ctypes.byref(serial),
        ctypes.byref(maximum_component),
        ctypes.byref(flags),
        filesystem_name,
        len(filesystem_name),
    ):
        raise ctypes_mod.WinError(ctypes_mod.get_last_error())
    return filesystem_name.value


def _windows_volume_is_remote(handle: Any) -> bool:
    import ctypes

    from tensor_grep.cli import session_daemon_winsec as winsec

    final_path = winsec.final_path(handle)
    if final_path is None:
        raise OSError("Windows volume path is unavailable")
    if final_path.startswith("\\\\?\\UNC\\"):
        return True
    if final_path.startswith("\\\\") and not final_path.startswith("\\\\?\\"):
        return True
    path = final_path[4:] if final_path.startswith("\\\\?\\") else final_path
    if len(path) < 3 or path[1:3] != ":\\" or not path[0].isalpha():
        raise OSError("Windows volume type is unknown")
    drive_root = path[:3]
    ctypes_mod: Any = ctypes
    k32 = ctypes_mod.WinDLL("kernel32", use_last_error=True)
    get_drive_type = k32.GetDriveTypeW
    get_drive_type.argtypes = [wintypes.LPCWSTR]
    get_drive_type.restype = wintypes.UINT
    drive_type = int(get_drive_type(drive_root))
    if drive_type == 4:  # DRIVE_REMOTE
        return True
    if drive_type != 3:  # DRIVE_FIXED; fail closed for removable/unknown volumes.
        raise OSError("Windows volume is not a known local fixed disk")
    return False


def _read_windows_snapshot_file(
    path: Path,
    expected: os.stat_result,
    limit: int,
    expected_identity: tuple[int, ...] | None = None,
    expected_entry: _WindowsSnapshotEntry | None = None,
) -> bytes:
    import msvcrt

    from tensor_grep.cli import session_daemon_winsec as winsec

    parent_handle = None
    handle = None
    descriptor: int | None = None
    try:
        if expected_identity is not None:
            if len(expected_identity) < 6:
                raise OSError("confined source identity receipt is incomplete")
            parent_handle = winsec.open_no_follow(
                str(path.parent), directory=True, share=3, raise_missing=True
            )
            if parent_handle is None:
                raise OSError("ruleset source parent is not a real no-follow directory")
            parent_identity = winsec.file_id_info(parent_handle)
            if parent_identity != expected_identity[2:4]:
                raise OSError("ruleset source parent differs from confined object")
        handle = winsec.open_no_follow(str(path), share=1, raise_missing=True)
        if handle is None:
            raise OSError("ruleset source is not a regular no-follow file")
        if expected_identity is not None:
            opened_identity = winsec.file_id_info(handle)
            if opened_identity != expected_identity[:2]:
                raise OSError("ruleset source differs from confined object")
        if expected_entry is not None:
            metadata = _windows_handle_metadata(handle)
            opened_entry_identity = winsec.file_id_info(handle)
            if (
                opened_entry_identity is None
                or not _windows_volume_matches_stat_dev(opened_entry_identity[0], expected.st_dev)
                or (opened_entry_identity[1] & ((1 << 64) - 1)) != expected_entry.file_id
            ):
                raise OSError("ruleset file ID differs from directory enumeration")
            if metadata != (
                expected_entry.creation_time,
                expected_entry.last_write_time,
                expected_entry.change_time,
                expected_entry.file_attributes,
                expected_entry.end_of_file,
                False,
            ):
                raise OSError("ruleset opened file metadata differs from enumeration")
        msvcrt_mod: Any = msvcrt
        descriptor = msvcrt_mod.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        handle = None
        opened = os.fstat(descriptor)
        st_dev_matches = opened.st_dev == expected.st_dev or (
            sys.platform == "win32" and opened.st_dev == (expected.st_dev & 0xFFFFFFFF)
        )
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or not st_dev_matches
            or (opened.st_ino, opened.st_size, opened.st_mtime_ns)
            != (expected.st_ino, expected.st_size, expected.st_mtime_ns)
            or (
                expected_entry is not None
                and not _windows_entry_matches_stat(expected_entry, opened)
            )
            or (
                expected_entry is not None
                and _windows_handle_metadata(msvcrt_mod.get_osfhandle(descriptor))
                != (
                    expected_entry.creation_time,
                    expected_entry.last_write_time,
                    expected_entry.change_time,
                    expected_entry.file_attributes,
                    expected_entry.end_of_file,
                    False,
                )
            )
        ):
            raise OSError("ruleset source changed before snapshot read")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(descriptor)
        if (
            len(raw) > limit
            or len(raw) != expected.st_size
            or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)
            or (
                expected_entry is not None
                and not _windows_entry_matches_stat(expected_entry, after)
            )
            or (
                expected_entry is not None
                and _windows_handle_metadata(msvcrt_mod.get_osfhandle(descriptor))
                != (
                    expected_entry.creation_time,
                    expected_entry.last_write_time,
                    expected_entry.change_time,
                    expected_entry.file_attributes,
                    expected_entry.end_of_file,
                    False,
                )
            )
        ):
            raise OSError("ruleset source changed during snapshot read")
        return raw
    finally:
        if descriptor is not None:
            os.close(descriptor)
        elif handle is not None:
            winsec.close_handle(handle)
        if parent_handle is not None:
            winsec.close_handle(parent_handle)


def _open_windows_snapshot_directory(
    path: Path,
    expected: os.stat_result | None,
    expected_identity: tuple[int, ...] | None = None,
    expected_entry: _WindowsSnapshotEntry | None = None,
) -> Any:
    from tensor_grep.cli import session_daemon_winsec as winsec

    handle = winsec.open_no_follow(str(path), directory=True, share=3, raise_missing=True)
    if handle is None:
        raise OSError("ruleset directory is not a real no-follow directory")
    try:
        if _windows_volume_is_remote(handle):
            raise OSError("Windows directory snapshots refuse remote volumes")
        filesystem_name = _windows_filesystem_name(handle)
    except OSError:
        winsec.close_handle(handle)
        raise
    if filesystem_name.upper() != "NTFS":
        winsec.close_handle(handle)
        raise OSError("Windows directory snapshots require NTFS file identity semantics")
    identity = winsec.file_id_info(handle)
    legacy_inode_mask = (1 << 64) - 1
    if (
        identity is None
        or (
            expected is not None
            and (
                not _windows_volume_matches_stat_dev(identity[0], expected.st_dev)
                or (identity[1] & legacy_inode_mask) != expected.st_ino
            )
        )
        or (expected_identity is not None and identity != expected_identity[:2])
    ):
        winsec.close_handle(handle)
        raise OSError("ruleset directory differs from confined object")
    if expected_entry is not None:
        try:
            metadata = _windows_handle_metadata(handle)
            expected_metadata = (
                expected_entry.creation_time,
                expected_entry.last_write_time,
                expected_entry.change_time,
                expected_entry.file_attributes,
                expected_entry.end_of_file,
                True,
            )
            actual_metadata = metadata
            is_directory_entry = bool(expected_entry.file_attributes & 0x10)
            if is_directory_entry:
                # Directory last-write/change times can lag or change as descendants are created,
                # and NTFS FileIdBothDirectoryInfo reports EndOfFile == 0 for directories while
                # FileStandardInfo on the opened handle reports the index-allocation size (e.g.
                # 4096). The opened handle still must agree on its 128-bit FILE_ID_INFO, creation
                # time, attributes, and directory flag. Child names are independently enumerated by
                # this held handle and their own identities are checked before open.
                same_metadata = (
                    metadata[0] == expected_metadata[0]
                    and metadata[3] == expected_metadata[3]
                    and metadata[5] == expected_metadata[5]
                )
            else:
                same_metadata = actual_metadata == expected_metadata
            if (identity[1] & legacy_inode_mask) != expected_entry.file_id or not same_metadata:
                raise OSError("ruleset opened directory metadata differs from enumeration")
        except BaseException:
            winsec.close_handle(handle)
            raise
    return handle


def _iter_windows_snapshot_directory(
    handle: Any, *, restart: bool = False
) -> Iterator[_WindowsSnapshotEntry]:
    """Enumerate names, IDs, and metadata through the retained directory handle.

    FILE_ID_BOTH_DIRECTORY_INFO exposes a 64-bit file ID. The snapshot also checks
    timestamps, size, attributes, and opened-handle metadata. Directory snapshots require
    NTFS because FAT can reuse file indexes; these checks are still defense in depth, not a
    universal guarantee against identifier reuse on every filesystem.
    """
    import ctypes

    class _FileIdBothDirectoryInfo(ctypes.Structure):
        _fields_ = [
            ("next_entry_offset", wintypes.DWORD),
            ("file_index", wintypes.DWORD),
            ("creation_time", ctypes.c_longlong),
            ("last_access_time", ctypes.c_longlong),
            ("last_write_time", ctypes.c_longlong),
            ("change_time", ctypes.c_longlong),
            ("end_of_file", ctypes.c_longlong),
            ("allocation_size", ctypes.c_longlong),
            ("file_attributes", wintypes.DWORD),
            ("file_name_length", wintypes.DWORD),
            ("ea_size", wintypes.DWORD),
            ("short_name_length", ctypes.c_byte),
            ("short_name", wintypes.WCHAR * 12),
            ("file_id", ctypes.c_longlong),
        ]

    ctypes_mod: Any = ctypes
    k32 = ctypes_mod.WinDLL("kernel32", use_last_error=True)
    get_info = k32.GetFileInformationByHandleEx
    get_info.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    get_info.restype = wintypes.BOOL
    info_class_file_id_both_directory = 10
    buffer = ctypes.create_string_buffer(_WINDOWS_ENUM_BUFFER_BYTES)
    header_size = ctypes.sizeof(_FileIdBothDirectoryInfo)
    first_query = True
    while True:
        if not get_info(
            handle,
            (
                info_class_file_id_both_directory + 1
                if restart and first_query
                else info_class_file_id_both_directory
            ),
            buffer,
            ctypes.sizeof(buffer),
        ):
            error = ctypes_mod.get_last_error()
            if error == 18:  # ERROR_NO_MORE_FILES
                return
            raise ctypes_mod.WinError(error)
        first_query = False
        offset = 0
        while True:
            entry = _FileIdBothDirectoryInfo.from_buffer(buffer, offset)
            name_start = offset + header_size
            name_end = name_start + int(entry.file_name_length)
            if name_end > ctypes.sizeof(buffer) or entry.file_name_length % 2:
                raise OSError("invalid Windows directory entry returned by handle query")
            name = ctypes.string_at(
                ctypes.addressof(buffer) + name_start, int(entry.file_name_length)
            ).decode("utf-16-le", errors="strict")
            if name not in {".", ".."}:
                file_id = int(entry.file_id) & ((1 << 64) - 1)
                if file_id <= 0:
                    raise OSError("Windows directory entry identity unavailable")
                yield _WindowsSnapshotEntry(
                    name=name,
                    file_id=file_id,
                    end_of_file=int(entry.end_of_file),
                    creation_time=int(entry.creation_time),
                    last_write_time=int(entry.last_write_time),
                    change_time=int(entry.change_time),
                    file_attributes=int(entry.file_attributes),
                )
            next_offset = int(entry.next_entry_offset)
            if next_offset == 0:
                break
            if next_offset < header_size or offset + next_offset > ctypes.sizeof(buffer):
                raise OSError("invalid Windows directory enumeration offset")
            offset += next_offset


def _refresh_windows_snapshot_entry(
    handle: Any, expected: _WindowsSnapshotEntry
) -> _WindowsSnapshotEntry:
    """Re-query one entry through the same retained parent handle after a metadata drift.

    A matching NTFS file ID proves the directory name still denotes the same object; refreshing
    its metadata handles delayed timestamp updates without adopting a moved-in replacement.
    """
    for current in _iter_windows_snapshot_directory(handle, restart=True):
        if current.name != expected.name:
            continue
        if current.file_id != expected.file_id:
            raise OSError("ruleset entry identity changed during metadata refresh")
        return current
    raise OSError("ruleset entry disappeared during metadata refresh")


def _snapshot_ruleset_scope(
    trusted_root: Path,
    source: Path,
    destination: Path,
    expected_source_identity: tuple[int, ...] | None = None,
    *,
    include_search_ignore_controls: bool = False,
    expected_entry: tuple[Path, tuple[int, ...]] | None = None,
) -> tuple[dict[str, str], bool]:
    """Copy a confined ruleset scope to private storage without reopening source paths."""
    from tensor_grep.io.confined import pin_confined_directory

    trusted_root = Path(os.path.abspath(trusted_root))
    source = Path(os.path.abspath(source))
    expected_entry_key: str | None = None
    expected_entry_identity: tuple[int, ...] | None = None
    expected_entry_seen = False
    if expected_entry is not None:
        expected_entry_key = os.path.normcase(os.path.abspath(expected_entry[0]))
        expected_entry_identity = expected_entry[1]
    mapping: dict[str, str] = {}
    total_bytes = 0
    entries = 0
    control_files = {".gitignore"}
    if include_search_ignore_controls:
        control_files.update({".ignore", ".rgignore"})

    def target_for(source_path: Path, relative: Path) -> Path:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        mapping[str(target)] = str(source_path)
        return target

    def copy_windows(
        directory: Path,
        relative: Path,
        expected_info: os.stat_result,
        expected_identity: tuple[int, ...] | None = None,
        expected_entry: _WindowsSnapshotEntry | None = None,
    ) -> None:
        nonlocal entries, expected_entry_seen
        from tensor_grep.cli import session_daemon_winsec as winsec

        handle = _open_windows_snapshot_directory(
            directory, expected_info, expected_identity, expected_entry
        )
        parent_handle = None
        try:
            if expected_identity is not None and directory != trusted_root:
                parent_handle = _open_windows_snapshot_directory(
                    directory.parent, None, expected_identity[2:4]
                )
            with pin_confined_directory(trusted_root, directory):
                from itertools import islice

                remaining_entries = max(_MCP_RULESET_SNAPSHOT_MAX_ENTRIES - entries, 0)
                dir_entries = list(
                    islice(_iter_windows_snapshot_directory(handle), remaining_entries + 1)
                )
                for entry in dir_entries:
                    entries += 1
                    if entries > _MCP_RULESET_SNAPSHOT_MAX_ENTRIES:
                        raise _RulesetSnapshotLimitError(
                            "MCP source snapshot exceeds the 200,000-entry limit."
                        )
                    child = directory / entry.name
                    child_relative = relative / entry.name
                    info = child.lstat()
                    if not _windows_entry_matches_stat(entry, info):
                        raise OSError("ruleset entry changed after directory enumeration")
                    is_expected_entry = (
                        expected_entry_key is not None
                        and os.path.normcase(os.path.abspath(child)) == expected_entry_key
                    )
                    if is_expected_entry:
                        if expected_entry_identity is None or len(expected_entry_identity) < 6:
                            raise OSError("confined target receipt is incomplete")
                        parent_identity = winsec.file_id_info(handle)
                        if (
                            parent_identity != expected_entry_identity[2:4]
                            or not _windows_volume_matches_stat_dev(
                                expected_entry_identity[0], info.st_dev
                            )
                            or info.st_ino != (expected_entry_identity[1] & ((1 << 64) - 1))
                            or not stat.S_ISREG(info.st_mode)
                            or stat.S_IFMT(info.st_mode) != expected_entry_identity[4]
                            or info.st_nlink != expected_entry_identity[5]
                        ):
                            raise OSError("ruleset target differs from confined object")
                        expected_entry_seen = True
                    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if entry.name.startswith("."):
                            continue
                        if not windows_scanner._should_descend_dir(source, directory, entry.name):
                            continue
                        target_for(child, child_relative).mkdir(exist_ok=True)
                        copy_windows(child, child_relative, info, expected_entry=entry)
                    elif stat.S_ISREG(info.st_mode):
                        if entry.name.startswith(".") and entry.name not in control_files:
                            continue
                        if info.st_size > _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES:
                            raise _RulesetSnapshotLimitError(
                                "MCP source snapshot file exceeds the 64 MiB per-file limit."
                            )
                        try:
                            raw = _read_windows_snapshot_file(
                                child,
                                info,
                                _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES,
                                expected_entry_identity if is_expected_entry else None,
                                expected_entry=entry,
                            )
                        except OSError:
                            refreshed_entry = _refresh_windows_snapshot_entry(handle, entry)
                            if not _windows_entry_matches_stat(refreshed_entry, info):
                                raise
                            raw = _read_windows_snapshot_file(
                                child,
                                info,
                                _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES,
                                expected_entry_identity if is_expected_entry else None,
                                expected_entry=refreshed_entry,
                            )
                        if len(raw) != info.st_size:
                            raise OSError("ruleset source changed while creating its snapshot")
                        add_bytes(raw)
                        from tensor_grep.cli._index_lock import atomic_write_bytes_anchored

                        atomic_write_bytes_anchored(
                            target_for(child, child_relative), raw, replace=False
                        )
                    else:
                        raise OSError("ruleset scope contains a non-regular entry")
        finally:
            winsec.close_handle(handle)
            if parent_handle is not None:
                winsec.close_handle(parent_handle)

    def add_bytes(raw: bytes) -> None:
        nonlocal total_bytes
        total_bytes += len(raw)
        if total_bytes > _MCP_RULESET_SNAPSHOT_MAX_BYTES:
            raise _RulesetSnapshotLimitError(
                "MCP source snapshot exceeds the 128 MiB per-scan total-byte limit."
            )

    if source == trusted_root:
        with pin_confined_directory(trusted_root, source) as source_fd:
            source_info = os.fstat(source_fd) if source_fd is not None else source.lstat()
            source_parent_info = source_info
    else:
        with pin_confined_directory(trusted_root, source.parent) as parent_fd:
            source_info = (
                os.stat(source.name, dir_fd=parent_fd, follow_symlinks=False)
                if parent_fd is not None
                else source.lstat()
            )
            source_parent_info = (
                os.fstat(parent_fd) if parent_fd is not None else source.parent.stat()
            )
    if expected_source_identity is not None and os.name == "posix":
        if (
            source_info.st_dev,
            source_info.st_ino,
            source_parent_info.st_dev,
            source_parent_info.st_ino,
            stat.S_IFMT(source_info.st_mode),
            source_info.st_nlink,
        ) != expected_source_identity:
            raise OSError("ruleset scope differs from confined object")
    elif expected_source_identity is not None:
        if len(expected_source_identity) < 6 or (
            stat.S_IFMT(source_info.st_mode),
            source_info.st_nlink,
        ) != (expected_source_identity[4], expected_source_identity[5]):
            raise OSError("ruleset scope kind or link count differs from confined object")
    if stat.S_ISDIR(source_info.st_mode):
        mapping[str(destination)] = str(source)
        destination.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            from tensor_grep.core.config import SearchConfig
            from tensor_grep.io.directory_scanner import DirectoryScanner

            windows_scanner = DirectoryScanner(SearchConfig(ast=True))
            copy_windows(source, Path("."), source_info, expected_source_identity)
        elif os.name == "posix":
            flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

            from tensor_grep.core.config import SearchConfig
            from tensor_grep.io.directory_scanner import DirectoryScanner

            scanner = DirectoryScanner(SearchConfig(ast=True))

            def copy_posix(directory_fd: int, directory: Path, relative: Path) -> None:
                nonlocal entries, expected_entry_seen
                with os.scandir(directory_fd) as directory_entries:
                    for entry in directory_entries:
                        name = entry.name
                        enumerated_inode = entry.inode()
                        if enumerated_inode <= 0:
                            raise OSError("ruleset directory entry identity unavailable")
                        entries += 1
                        if entries > _MCP_RULESET_SNAPSHOT_MAX_ENTRIES:
                            raise _RulesetSnapshotLimitError(
                                "MCP source snapshot exceeds the 200,000-entry limit."
                            )
                        info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                        if info.st_ino != enumerated_inode:
                            raise OSError("ruleset entry changed after directory enumeration")
                        child = directory / name
                        child_relative = relative / name
                        if stat.S_ISLNK(info.st_mode):
                            continue
                        is_expected_entry = (
                            expected_entry_key is not None
                            and os.path.normcase(os.path.abspath(child)) == expected_entry_key
                        )
                        if is_expected_entry:
                            parent_info = os.fstat(directory_fd)
                            if (
                                expected_entry_identity is None
                                or (
                                    info.st_dev,
                                    info.st_ino,
                                    parent_info.st_dev,
                                    parent_info.st_ino,
                                    stat.S_IFMT(info.st_mode),
                                    info.st_nlink,
                                )
                                != expected_entry_identity
                            ):
                                raise OSError("ruleset target differs from confined object")
                            if not stat.S_ISREG(info.st_mode):
                                raise OSError("confined file-importer target is not a regular file")
                            expected_entry_seen = True
                        target = target_for(child, child_relative)
                        if stat.S_ISDIR(info.st_mode):
                            if name.startswith(".") or not scanner._should_descend_dir(
                                source, directory, name
                            ):
                                mapping.pop(str(target), None)
                                continue
                            target.mkdir(exist_ok=True)
                            child_fd = os.open(name, flags, dir_fd=directory_fd)
                            try:
                                opened = os.fstat(child_fd)
                                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                    raise OSError("ruleset directory changed during snapshot")
                                copy_posix(child_fd, child, child_relative)
                            finally:
                                os.close(child_fd)
                        elif stat.S_ISREG(info.st_mode):
                            if name.startswith(".") and name not in control_files:
                                mapping.pop(str(target), None)
                                continue
                            if (
                                info.st_nlink != 1
                                or info.st_size > _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES
                            ):
                                if info.st_nlink != 1:
                                    raise OSError("ruleset source file is hardlinked")
                                raise _RulesetSnapshotLimitError(
                                    "MCP source snapshot file exceeds the 64 MiB per-file limit."
                                )
                            fd = os.open(
                                name,
                                os.O_RDONLY
                                | getattr(os, "O_NOFOLLOW", 0)
                                | getattr(os, "O_NONBLOCK", 0)
                                | getattr(os, "O_CLOEXEC", 0),
                                dir_fd=directory_fd,
                            )
                            try:
                                opened = os.fstat(fd)
                                if is_expected_entry:
                                    parent_opened = os.fstat(directory_fd)
                                    if (
                                        expected_entry_identity is None
                                        or (
                                            opened.st_dev,
                                            opened.st_ino,
                                            parent_opened.st_dev,
                                            parent_opened.st_ino,
                                            stat.S_IFMT(opened.st_mode),
                                            opened.st_nlink,
                                        )
                                        != expected_entry_identity
                                    ):
                                        raise OSError("ruleset target differs from confined object")
                                    expected_entry_seen = True
                                if (opened.st_dev, opened.st_ino, opened.st_nlink) != (
                                    info.st_dev,
                                    info.st_ino,
                                    1,
                                ):
                                    raise OSError("ruleset source changed during snapshot")
                                chunks: list[bytes] = []
                                remaining = _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES + 1
                                while remaining:
                                    chunk = os.read(fd, min(1024 * 1024, remaining))
                                    if not chunk:
                                        break
                                    chunks.append(chunk)
                                    remaining -= len(chunk)
                                raw = b"".join(chunks)
                                after = os.fstat(fd)
                                current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                                if (
                                    len(raw) > _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES
                                    or len(raw) != info.st_size
                                    or (
                                        after.st_dev,
                                        after.st_ino,
                                        after.st_size,
                                        after.st_mtime_ns,
                                        after.st_ctime_ns,
                                    )
                                    != (
                                        opened.st_dev,
                                        opened.st_ino,
                                        opened.st_size,
                                        opened.st_mtime_ns,
                                        opened.st_ctime_ns,
                                    )
                                    or (current.st_dev, current.st_ino)
                                    != (opened.st_dev, opened.st_ino)
                                ):
                                    raise OSError("ruleset source changed during snapshot")
                            finally:
                                os.close(fd)
                            add_bytes(raw)
                            from tensor_grep.cli._index_lock import atomic_write_bytes_anchored

                            atomic_write_bytes_anchored(target, raw, replace=False)
                        else:
                            raise OSError("ruleset scope contains a non-regular entry")

            with pin_confined_directory(trusted_root, source) as source_fd:
                if source_fd is None:
                    raise OSError("ruleset scope pin did not provide a directory descriptor")
                opened_root = os.fstat(source_fd)
                if (opened_root.st_dev, opened_root.st_ino) != (
                    source_info.st_dev,
                    source_info.st_ino,
                ):
                    raise OSError("ruleset scope changed before snapshot traversal")
                if expected_source_identity is not None and (
                    opened_root.st_dev,
                    opened_root.st_ino,
                    stat.S_IFMT(opened_root.st_mode),
                    opened_root.st_nlink,
                ) != (
                    expected_source_identity[0],
                    expected_source_identity[1],
                    expected_source_identity[4],
                    expected_source_identity[5],
                ):
                    raise OSError("ruleset scope differs from confined object")
                if source != trusted_root:
                    parent_info = os.stat("..", dir_fd=source_fd, follow_symlinks=False)
                    if (
                        expected_source_identity is not None
                        and (
                            parent_info.st_dev,
                            parent_info.st_ino,
                        )
                        != expected_source_identity[2:4]
                    ):
                        raise OSError("ruleset parent differs from confined object")
                copy_posix(source_fd, source, Path("."))
        else:
            raise OSError("ruleset snapshots require Windows or POSIX no-follow APIs")
        if expected_entry_key is not None and not expected_entry_seen:
            raise OSError("confined target is not present in the captured scan root")
        return mapping, True

    if not stat.S_ISREG(source_info.st_mode):
        raise OSError("ruleset scan target is not a regular file or directory")
    if source_info.st_size > _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES:
        raise _RulesetSnapshotLimitError(
            "MCP source snapshot file exceeds the 64 MiB per-file limit."
        )
    target = target_for(source, Path(source.name))
    if os.name == "nt":
        with pin_confined_directory(trusted_root, source.parent):
            raw = _read_windows_snapshot_file(
                source,
                source_info,
                _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES,
                expected_source_identity,
            )
    elif os.name == "posix":
        with pin_confined_directory(trusted_root, source.parent) as parent_fd:
            if parent_fd is None:
                raise OSError("ruleset scope pin did not provide a directory descriptor")
            fd = os.open(
                source.name,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=parent_fd,
            )
            try:
                opened = os.fstat(fd)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1
                    or (
                        opened.st_dev,
                        opened.st_ino,
                        opened.st_size,
                        opened.st_mtime_ns,
                        opened.st_ctime_ns,
                    )
                    != (
                        source_info.st_dev,
                        source_info.st_ino,
                        source_info.st_size,
                        source_info.st_mtime_ns,
                        source_info.st_ctime_ns,
                    )
                ):
                    raise OSError("ruleset source changed before snapshot read")
                chunks: list[bytes] = []
                remaining = _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES + 1
                while remaining:
                    chunk = os.read(fd, min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                raw = b"".join(chunks)
                after = os.fstat(fd)
                current = os.stat(source.name, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    len(raw) > _MCP_RULESET_SNAPSHOT_MAX_FILE_BYTES
                    or (
                        opened.st_dev,
                        opened.st_ino,
                        opened.st_size,
                        opened.st_mtime_ns,
                        opened.st_ctime_ns,
                    )
                    != (
                        after.st_dev,
                        after.st_ino,
                        after.st_size,
                        after.st_mtime_ns,
                        after.st_ctime_ns,
                    )
                    or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
                ):
                    raise OSError("ruleset source changed during snapshot")
            finally:
                os.close(fd)
    else:
        raise OSError("ruleset snapshots require Windows or POSIX no-follow APIs")
    if len(raw) != source_info.st_size:
        raise OSError("ruleset source changed while creating its snapshot")
    add_bytes(raw)
    from tensor_grep.cli._index_lock import atomic_write_bytes_anchored

    atomic_write_bytes_anchored(target, raw, replace=False)
    return mapping, False


def _ensure_ruleset_snapshot_scope_allowed(
    source: Path,
    snapshot: Path,
    *,
    glob: str | None,
    file_type: str | None,
    max_depth: int | None,
    allow_broad_generated_scan: bool,
) -> None:
    from tensor_grep.cli.scan_guardrails import (
        _BROAD_GENERATED_SCAN_DIR_NAMES,
        _BROAD_SYSTEM_SCAN_DIR_NAMES,
        BroadScanRefusal,
        BroadScanRefusedError,
        _has_scan_bound,
        _is_bounded_depth,
        ensure_scan_not_broad,
    )
    from tensor_grep.io.project_markers import path_has_project_marker

    globs = [glob] if glob else None
    file_types = [file_type] if file_type else None
    ensure_scan_not_broad(
        [str(snapshot)],
        globs=globs,
        file_types=file_types,
        max_depth=max_depth,
        allow_broad_generated_scan=allow_broad_generated_scan,
    )
    if allow_broad_generated_scan or not snapshot.is_dir():
        return
    source = Path(os.path.abspath(source))
    source_key = os.path.normcase(str(source))
    direct_temp = {
        os.path.normcase(os.path.abspath(os.environ[name]))
        for name in ("TEMP", "TMP")
        if os.environ.get(name)
    }
    system_name = source.name.lower() in _BROAD_SYSTEM_SCAN_DIR_NAMES
    system_root = source.parent == source
    user_wide = source_key in direct_temp or source_key == os.path.normcase(
        os.path.abspath(Path.home())
    )
    generated = source.name.lower() in _BROAD_GENERATED_SCAN_DIR_NAMES
    has_project_marker = path_has_project_marker(snapshot)
    if (system_name or system_root or user_wide) and not has_project_marker:
        if not _is_bounded_depth(max_depth):
            raise BroadScanRefusedError(
                BroadScanRefusal("system-root", [source.name or str(source)])
            )
    if (
        generated
        and not has_project_marker
        and not _has_scan_bound(
            globs=globs,
            file_types=file_types,
            max_depth=max_depth,
        )
    ):
        raise BroadScanRefusedError(BroadScanRefusal("generated-root", [source.name]))
