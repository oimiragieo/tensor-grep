"""Zero-subprocess rustup proxy and active-toolchain component inspection."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

_RUSTUP_PROXY_CHUNK_BYTES = 64 * 1024
_RUSTUP_PROXY_MAX_BYTES = 64 * 1024 * 1024
_RUSTUP_TOOLCHAIN_FILE_MAX_BYTES = 4096
_RUSTUP_SETTINGS_FILE_MAX_BYTES = 64 * 1024
_WINDOWS_REPARSE_ATTR = 0x400
_MAX_TOOLCHAINS_SCAN_ENTRIES = 256
_SETTINGS_TOML_CACHE: tuple[int, int, int, int, dict[str, Any]] | None = None
_ALTERNATE_RUST_ANALYZER_CACHE: dict[tuple[str, str, str, str], tuple[float, str | None]] = {}
_PRIMARY_RUST_ANALYZER_CACHE: dict[tuple[str, str, str, str], tuple[float, str | None]] = {}
_PATH_HAS_RELATIVE_CACHE: dict[tuple[str, bool], bool] = {}
_RUST_PATH_STATE_CACHE: dict[
    tuple[str, str, str, str, str, str, str],
    tuple[
        float,
        str | None,
        bool,
        str | None,
        tuple[tuple[str, bool, tuple[int, int, int, int] | None], ...],
    ],
] = {}
_ALTERNATE_CACHE_MAX_ENTRIES = 16
_ALTERNATE_NEGATIVE_TTL_SECONDS = 2.0
_WIN_FIND_API: tuple[Any, Any, Any, Any, int] | None = None
_WIN_ATTR_API: tuple[Any, Any] | None = None


def clear_rustup_proxy_caches() -> None:
    """Clear bounded rustup settings and PATH lookup caches."""
    global _SETTINGS_TOML_CACHE
    _SETTINGS_TOML_CACHE = None
    _ALTERNATE_RUST_ANALYZER_CACHE.clear()
    _PRIMARY_RUST_ANALYZER_CACHE.clear()
    _RUST_PATH_STATE_CACHE.clear()
    _PATH_HAS_RELATIVE_CACHE.clear()


def _is_win() -> bool:
    return sys.platform.startswith("win")


def _cargo_bin_dir() -> Path:
    cargo_home = os.environ.get("CARGO_HOME")
    return (Path(cargo_home) if cargo_home else (Path.home() / ".cargo")) / "bin"


def _rustup_home_dir() -> Path:
    rustup_home = os.environ.get("RUSTUP_HOME")
    return Path(rustup_home) if rustup_home else (Path.home() / ".rustup")


def _open_regular_file(path: Path) -> tuple[int, os.stat_result]:
    if sys.platform == "win32":
        import msvcrt

        from tensor_grep.io import winsec

        handle = winsec.open_no_follow(str(path), share=7, raise_missing=True)
        if handle is None:
            os.lstat(path)  # propagate FileNotFoundError / NotADirectoryError for missing parents
            raise OSError("not a regular non-reparse file")
        try:
            msvcrt_mod: Any = msvcrt
            fd = msvcrt_mod.open_osfhandle(int(handle), os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except BaseException:
            winsec.close_handle(handle)
            raise
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or (getattr(st, "st_file_attributes", 0) & _WINDOWS_REPARSE_ATTR) != 0
            ):
                raise OSError("not a regular non-reparse file")
            return fd, st
        except BaseException:
            os.close(fd)
            raise
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or (getattr(st, "st_file_attributes", 0) & _WINDOWS_REPARSE_ATTR) != 0
        ):
            raise OSError("not a regular non-reparse file")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def _read_bounded_utf8_from_fd(fd: int, st: os.stat_result, max_bytes: int) -> str | None:
    if st.st_size > max_bytes:
        return None
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 65536))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    raw = b"".join(chunks)
    if len(raw) > max_bytes:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _read_bounded_utf8_file_status(path: Path, max_bytes: int) -> tuple[bool, str | None]:
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except OSError:
        pass
    try:
        fd, st = _open_regular_file(path)
    except (FileNotFoundError, NotADirectoryError):
        return False, None
    except OSError:
        return True, None
    try:
        return True, _read_bounded_utf8_from_fd(fd, st, max_bytes)
    except OSError:
        return True, None
    finally:
        os.close(fd)


def _fd_sha256(fd: int) -> str:
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, _RUSTUP_PROXY_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def _is_rustup_proxy_binary(candidate: Path) -> bool:
    """Return True iff *candidate* is a rustup proxy inside CARGO_HOME/bin."""
    cand_fd = -1
    rustup_fd = -1
    try:
        cargo_bin = _cargo_bin_dir()
        cand_parent_norm = os.path.normcase(os.path.abspath(str(candidate.parent)))
        cargo_bin_norm = os.path.normcase(os.path.abspath(str(cargo_bin)))
        if cand_parent_norm != cargo_bin_norm:
            if os.path.normcase(str(candidate.parent.resolve())) != os.path.normcase(
                str(cargo_bin.resolve())
            ):
                return False
        rustup_path = cargo_bin / ("rustup.exe" if _is_win() else "rustup")
        try:
            link_target: str | None = os.readlink(candidate)
        except OSError:
            link_target = None
        if link_target is not None:
            cleaned_target = (
                link_target[4:] if _is_win() and link_target.startswith("\\\\?\\") else link_target
            )
            resolved_target = os.path.normcase(
                os.path.normpath(os.path.join(cand_parent_norm, cleaned_target))
            )
            rustup_norm = os.path.normcase(os.path.abspath(str(rustup_path)))
            if resolved_target != rustup_norm:
                return False
            rustup_fd, _ = _open_regular_file(rustup_path)
            return True
        cand_fd, cand_st = _open_regular_file(candidate)
        rustup_fd, rustup_st = _open_regular_file(rustup_path)
        if os.path.samestat(cand_st, rustup_st):
            return True
        size = cand_st.st_size
        if size <= 0 or size != rustup_st.st_size or size > _RUSTUP_PROXY_MAX_BYTES:
            return False
        return _fd_sha256(cand_fd) == _fd_sha256(rustup_fd)
    except OSError:
        return False
    finally:
        if cand_fd >= 0:
            try:
                os.close(cand_fd)
            except OSError:
                pass
        if rustup_fd >= 0:
            try:
                os.close(rustup_fd)
            except OSError:
                pass


def _load_rustup_settings(settings_path: Path) -> dict[str, Any] | None:
    global _SETTINGS_TOML_CACHE
    try:
        fd, st = _open_regular_file(settings_path)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError:
        return None
    try:
        if st.st_size > _RUSTUP_SETTINGS_FILE_MAX_BYTES:
            return None
        key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        cached = _SETTINGS_TOML_CACHE
        if cached is not None and cached[:4] == key:
            return cached[4]
        settings_text = _read_bounded_utf8_from_fd(fd, st, _RUSTUP_SETTINGS_FILE_MAX_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)
    if settings_text is None:
        return None
    try:
        parsed = tomllib.loads(settings_text)
    except (tomllib.TOMLDecodeError, RecursionError):
        return None
    _SETTINGS_TOML_CACHE = (*key, parsed)
    return parsed


def _resolve_rustup_active_toolchain(workspace_root: Path | None = None) -> str | None:
    """Resolve active rustup toolchain following rustup precedence without subprocesses."""
    env_toolchain = (os.environ.get("RUSTUP_TOOLCHAIN") or "").strip()
    if env_toolchain:
        return env_toolchain

    try:
        target_str = os.path.abspath(str(workspace_root)) if workspace_root else os.getcwd()
    except OSError:
        return None

    settings = _load_rustup_settings(_rustup_home_dir() / "settings.toml")
    if settings is None:
        return None

    overrides_map: dict[str, str] = {}
    raw_overrides = settings.get("overrides")
    if isinstance(raw_overrides, dict):
        for raw_prefix, raw_tc in raw_overrides.items():
            if not isinstance(raw_prefix, str) or not isinstance(raw_tc, str):
                continue
            tc_name = raw_tc.strip()
            if not tc_name:
                continue
            try:
                override_norm = os.path.normcase(str(Path(raw_prefix).resolve()))
            except OSError:
                return None
            overrides_map[override_norm] = tc_name

    try:
        current_path = Path(target_str).resolve()
    except OSError:
        return None

    for _ in range(32):
        current_norm = os.path.normcase(str(current_path))
        if current_norm in overrides_map:
            return overrides_map[current_norm]

        toml_exists, toml_text = _read_bounded_utf8_file_status(
            current_path / "rust-toolchain.toml", _RUSTUP_TOOLCHAIN_FILE_MAX_BYTES
        )
        if toml_exists:
            if toml_text is None:
                return None
            try:
                parsed = tomllib.loads(toml_text)
            except (tomllib.TOMLDecodeError, RecursionError):
                return None
            toolchain_section = parsed.get("toolchain")
            if isinstance(toolchain_section, dict):
                channel = toolchain_section.get("channel")
                if isinstance(channel, str) and channel.strip():
                    return channel.strip()
            return None

        legacy_exists, legacy_text = _read_bounded_utf8_file_status(
            current_path / "rust-toolchain", _RUSTUP_TOOLCHAIN_FILE_MAX_BYTES
        )
        if legacy_exists:
            if legacy_text is None:
                return None
            for line in legacy_text.splitlines():
                stripped = line.strip()
                if stripped:
                    return stripped
            return None

        parent_path = current_path.parent
        if parent_path == current_path:
            break
        current_path = parent_path

    default_tc = settings.get("default_toolchain")
    if isinstance(default_tc, str) and default_tc.strip():
        return default_tc.strip()
    return None


def _rustup_proxy_has_component(
    candidate: Path, *, workspace_root: Path | None = None
) -> bool | None:
    """Return True/False when toolchain rust-analyzer presence is known, else None (fail-open)."""
    if not _is_rustup_proxy_binary(candidate):
        return None
    try:
        active = _resolve_rustup_active_toolchain(workspace_root=workspace_root)
        if (
            not active
            or os.path.isabs(active)
            or "/" in active
            or "\\" in active
            or ":" in active
            or bool(os.path.splitdrive(active)[0])
            or os.path.basename(active) != active
            or active in {".", ".."}
        ):
            return None
        toolchains_dir = os.path.abspath(os.path.join(str(_rustup_home_dir()), "toolchains"))
        toolchains_norm = os.path.normcase(toolchains_dir)
        tc_dir: str | None = None
        exact = os.path.abspath(os.path.join(toolchains_dir, active))
        exact_norm = os.path.normcase(exact)
        if (
            os.path.commonpath([toolchains_norm, exact_norm]) != toolchains_norm
            or exact_norm == toolchains_norm
        ):
            return None
        if os.path.isdir(exact):
            tc_dir = exact
        elif os.path.isdir(toolchains_dir):
            prefix = f"{active}-"
            matches: list[str] = []
            with os.scandir(toolchains_dir) as entries:
                for count, entry in enumerate(entries, start=1):
                    if count > _MAX_TOOLCHAINS_SCAN_ENTRIES:
                        return None
                    if entry.name.startswith(prefix) and entry.is_dir():
                        cand_tc = os.path.abspath(os.path.join(toolchains_dir, entry.name))
                        cand_norm = os.path.normcase(cand_tc)
                        if (
                            os.path.commonpath([toolchains_norm, cand_norm]) != toolchains_norm
                            or cand_norm == toolchains_norm
                        ):
                            return None
                        matches.append(cand_tc)
                        if len(matches) > 1:
                            return None
            if len(matches) == 1:
                tc_dir = matches[0]
        if tc_dir is None:
            return None
        binary_name = "rust-analyzer.exe" if _is_win() else "rust-analyzer"
        bin_path = os.path.join(tc_dir, "bin", binary_name)
        try:
            st = os.stat(bin_path)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return None
        return stat.S_ISREG(st.st_mode)
    except OSError:
        return None


def _get_win_find_api() -> tuple[Any, Any, Any, Any, int]:
    global _WIN_FIND_API
    if _WIN_FIND_API is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        find_first = kernel32.FindFirstFileW
        find_first.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
        find_first.restype = wintypes.HANDLE
        find_next = kernel32.FindNextFileW
        find_next.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
        find_next.restype = wintypes.BOOL
        find_close = kernel32.FindClose
        find_close.argtypes = [wintypes.HANDLE]
        find_close.restype = wintypes.BOOL
        invalid_handle = int(wintypes.HANDLE(-1).value or -1)
        _WIN_FIND_API = (
            find_first,
            find_next,
            find_close,
            wintypes.WIN32_FIND_DATAW,
            invalid_handle,
        )
    return _WIN_FIND_API


def _win_find_matching_names(directory: str, stem: str) -> dict[str, str]:
    if not directory or "\x00" in directory or "\x00" in stem:
        return {}
    import ctypes

    find_first, find_next, find_close, find_data_cls, invalid_handle = _get_win_find_api()
    data = find_data_cls()
    handle = find_first(os.path.join(directory, f"{stem}.*"), ctypes.byref(data))
    if handle == invalid_handle:
        return {}
    matches: dict[str, str] = {}
    try:
        while True:
            if (data.dwFileAttributes & 0x10) == 0:
                name = str(data.cFileName)
                matches[name.lower()] = name
            if not find_next(handle, ctypes.byref(data)):
                break
    finally:
        find_close(handle)
    return matches


def _which_in_dir(directory: str, stem: str) -> str | None:
    """Resolve *stem* inside a single *directory* honoring Windows PATHEXT when applicable."""
    if _is_win():
        pathext_raw = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
        extensions = [ext for ext in pathext_raw.split(os.pathsep) if ext]
        if any(stem.lower().endswith(ext.lower()) for ext in extensions):
            cand = os.path.join(directory, stem)
            if os.path.isfile(cand) and os.access(cand, os.F_OK | os.X_OK):
                return cand
            return None
        if sys.platform == "win32":
            matches = _win_find_matching_names(directory, stem)
            if not matches:
                return None
            for ext in extensions:
                actual_name = matches.get((stem + ext).lower())
                if actual_name is None:
                    continue
                cand = os.path.join(directory, actual_name)
                if os.path.isfile(cand) and os.access(cand, os.F_OK | os.X_OK):
                    return cand
            return None
        if not os.path.isdir(directory):
            return None
        for ext in extensions:
            cand = os.path.join(directory, stem + ext)
            if os.path.isfile(cand) and os.access(cand, os.F_OK | os.X_OK):
                return cand
        return None
    cand = os.path.join(directory, stem)
    if os.path.isfile(cand) and os.access(cand, os.F_OK | os.X_OK):
        return cand
    return None


def _safe_getcwd_norm() -> str:
    try:
        return os.path.normcase(os.getcwd())
    except OSError:
        return ""


def _path_has_relative_entry(raw_path: str, *, win: bool) -> bool:
    cache_key = (raw_path, win)
    cached = _PATH_HAS_RELATIVE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    has_rel = False
    for raw_entry in raw_path.split(os.pathsep):
        if not raw_entry:
            continue
        cleaned = raw_entry.strip('"') if win else raw_entry
        if not cleaned:
            continue
        if win:
            if not os.path.isabs(cleaned) or not os.path.splitdrive(cleaned)[0]:
                has_rel = True
                break
        elif not os.path.isabs(cleaned):
            has_rel = True
            break
    _cache_put(_PATH_HAS_RELATIVE_CACHE, cache_key, has_rel)
    return has_rel


def _compute_cwd_key(raw_path: str, *, win: bool, cwd_norm: str | None = None) -> str:
    if _path_has_relative_entry(raw_path, win=win):
        return _safe_getcwd_norm() if cwd_norm is None else cwd_norm
    return ""


def _parse_path_entries(
    raw_path: str,
    *,
    win: bool,
    excluded_dirs: set[str] | None = None,
) -> list[str]:
    entries: list[str] = []
    seen: set[str] = set() if excluded_dirs is None else set(excluded_dirs)
    for raw_entry in raw_path.split(os.pathsep):
        if not raw_entry:
            continue
        cleaned = raw_entry.strip('"') if win else raw_entry
        if not cleaned:
            continue
        norm_entry = os.path.normcase(os.path.abspath(cleaned))
        if norm_entry in seen:
            continue
        seen.add(norm_entry)
        entries.append(cleaned)
    return entries


def _cache_put(cache: dict[Any, Any], key: Any, value: Any) -> None:
    if key not in cache and len(cache) >= _ALTERNATE_CACHE_MAX_ENTRIES:
        cache.pop(next(iter(cache)))
    cache[key] = value


def _get_win_attr_api() -> tuple[Any, Any]:
    global _WIN_ATTR_API
    if _WIN_ATTR_API is None:
        import ctypes
        from ctypes import wintypes

        class _FileAttrData(ctypes.Structure):
            _fields_ = [
                ("dwFileAttributes", wintypes.DWORD),
                ("ftCreationTime", wintypes.FILETIME),
                ("ftLastAccessTime", wintypes.FILETIME),
                ("ftLastWriteTime", wintypes.FILETIME),
                ("nFileSizeHigh", wintypes.DWORD),
                ("nFileSizeLow", wintypes.DWORD),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_attr_ex = kernel32.GetFileAttributesExW
        get_attr_ex.argtypes = [
            wintypes.LPCWSTR,
            ctypes.c_int,
            ctypes.POINTER(_FileAttrData),
        ]
        get_attr_ex.restype = wintypes.BOOL
        _WIN_ATTR_API = (get_attr_ex, _FileAttrData)
    return _WIN_ATTR_API


def _stat_sig(path: str, *, follow_symlinks: bool = False) -> tuple[int, int, int, int] | None:
    if sys.platform == "win32" and not follow_symlinks:
        import ctypes

        get_attr_ex, data_cls = _get_win_attr_api()
        info = data_cls()
        if not get_attr_ex(path, 0, ctypes.byref(info)):
            return None
        mtime = (int(info.ftLastWriteTime.dwHighDateTime) << 32) | int(
            info.ftLastWriteTime.dwLowDateTime
        )
        size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
        return (0, int(info.dwFileAttributes), mtime, size)
    try:
        st = os.stat(path) if follow_symlinks else os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _find_primary_rust_analyzer() -> str | None:
    """Resolve the first rust-analyzer binary on PATH (or CARGO_HOME/bin) without subprocesses."""
    win = _is_win()
    raw_path = os.environ.get("PATH", "")
    raw_pathext = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD") if win else ""
    cargo_home_raw = os.environ.get("CARGO_HOME", "")
    cwd_key = _compute_cwd_key(raw_path, win=win)
    cache_key = (raw_path, raw_pathext, cargo_home_raw, cwd_key)

    cached = _PRIMARY_RUST_ANALYZER_CACHE.get(cache_key)
    if cached is not None:
        cached_ts, cached_val = cached
        if cached_val is not None:
            if os.path.isfile(cached_val):
                return cached_val
            _PRIMARY_RUST_ANALYZER_CACHE.pop(cache_key, None)
        elif time.monotonic() - cached_ts < _ALTERNATE_NEGATIVE_TTL_SECONDS:
            return None
        else:
            _PRIMARY_RUST_ANALYZER_CACHE.pop(cache_key, None)

    for entry in _parse_path_entries(raw_path, win=win):
        direct = _which_in_dir(entry, "rust-analyzer")
        if direct:
            direct_abs = os.path.abspath(direct)
            _cache_put(_PRIMARY_RUST_ANALYZER_CACHE, cache_key, (time.monotonic(), direct_abs))
            return direct_abs

    exe_name = "rust-analyzer.exe" if win else "rust-analyzer"
    cargo_bin = _cargo_bin_dir() / exe_name
    if cargo_bin.is_file():
        cargo_abs = os.path.abspath(str(cargo_bin))
        _cache_put(_PRIMARY_RUST_ANALYZER_CACHE, cache_key, (time.monotonic(), cargo_abs))
        return cargo_abs

    _cache_put(_PRIMARY_RUST_ANALYZER_CACHE, cache_key, (time.monotonic(), None))
    return None


def _find_alternate_path_rust_analyzer(excluded: Path) -> str | None:
    """Scan PATH skipping *excluded.parent* for another non-proxy rust-analyzer binary."""
    win = _is_win()
    raw_path = os.environ.get("PATH", "")
    raw_pathext = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD") if win else ""
    excluded_dir_norm = os.path.normcase(os.path.abspath(str(excluded.parent)))
    cwd_key = _compute_cwd_key(raw_path, win=win)
    cache_key = (raw_path, raw_pathext, excluded_dir_norm, cwd_key)

    cached = _ALTERNATE_RUST_ANALYZER_CACHE.get(cache_key)
    if cached is not None:
        cached_ts, cached_val = cached
        if cached_val is not None:
            if os.path.isfile(cached_val) and not _is_rustup_proxy_binary(Path(cached_val)):
                return cached_val
            _ALTERNATE_RUST_ANALYZER_CACHE.pop(cache_key, None)
        elif time.monotonic() - cached_ts < _ALTERNATE_NEGATIVE_TTL_SECONDS:
            return None
        else:
            _ALTERNATE_RUST_ANALYZER_CACHE.pop(cache_key, None)

    remaining = _parse_path_entries(raw_path, win=win, excluded_dirs={excluded_dir_norm})
    for entry in remaining:
        direct = _which_in_dir(entry, "rust-analyzer")
        if not direct:
            continue
        direct_abs = os.path.abspath(direct)
        if not _is_rustup_proxy_binary(Path(direct_abs)):
            _cache_put(_ALTERNATE_RUST_ANALYZER_CACHE, cache_key, (time.monotonic(), direct_abs))
            return direct_abs
    _cache_put(_ALTERNATE_RUST_ANALYZER_CACHE, cache_key, (time.monotonic(), None))
    return None


def _collect_rustup_watch_paths(
    resolved: str,
    workspace_root: Path | None,
    *,
    active_toolchain: str | None = None,
) -> tuple[tuple[str, bool, tuple[int, int, int, int] | None], ...]:
    win = _is_win()
    rustup_name = "rustup.exe" if win else "rustup"
    cargo_rustup = str(_cargo_bin_dir() / rustup_name)
    watched: list[tuple[str, bool, tuple[int, int, int, int] | None]] = [
        (resolved, False, _stat_sig(resolved)),
        (cargo_rustup, False, _stat_sig(cargo_rustup)),
    ]
    rustup_home = _rustup_home_dir()
    toolchains_dir = os.path.abspath(os.path.join(str(rustup_home), "toolchains"))
    env_toolchain = (os.environ.get("RUSTUP_TOOLCHAIN") or "").strip()
    if not env_toolchain:
        settings_path = str(rustup_home / "settings.toml")
        settings_sig = _stat_sig(settings_path)
        watched.append((settings_path, False, settings_sig))
        if settings_sig is None:
            watched.append((str(rustup_home), False, _stat_sig(str(rustup_home))))
        try:
            target_str = os.path.abspath(str(workspace_root)) if workspace_root else os.getcwd()
            current_path = Path(target_str).resolve()
        except OSError:
            current_path = None
        if current_path is not None:
            for _ in range(32):
                dir_str = str(current_path)
                watched.append((dir_str, False, _stat_sig(dir_str)))
                toml_str = os.path.join(dir_str, "rust-toolchain.toml")
                toml_sig = _stat_sig(toml_str)
                if toml_sig is not None:
                    watched.append((toml_str, False, toml_sig))
                    break
                legacy_str = os.path.join(dir_str, "rust-toolchain")
                legacy_sig = _stat_sig(legacy_str)
                if legacy_sig is not None:
                    watched.append((legacy_str, False, legacy_sig))
                    break
                parent_path = current_path.parent
                if parent_path == current_path:
                    break
                current_path = parent_path
    active = (
        active_toolchain
        if active_toolchain is not None
        else _resolve_rustup_active_toolchain(workspace_root=workspace_root)
    )
    if (
        active
        and not os.path.isabs(active)
        and "/" not in active
        and "\\" not in active
        and ":" not in active
        and not os.path.splitdrive(active)[0]
        and os.path.basename(active) == active
        and active not in {".", ".."}
    ):
        binary_name = "rust-analyzer.exe" if win else "rust-analyzer"
        exact = os.path.abspath(os.path.join(toolchains_dir, active))
        if os.path.isdir(exact):
            tc_bin = os.path.join(exact, "bin", binary_name)
            tc_follow = sys.platform != "win32" or os.path.islink(tc_bin)
            watched.append((tc_bin, tc_follow, _stat_sig(tc_bin, follow_symlinks=tc_follow)))
        else:
            watched.append((toolchains_dir, False, _stat_sig(toolchains_dir)))
    else:
        watched.append((toolchains_dir, False, _stat_sig(toolchains_dir)))
    return tuple(watched)


def _watched_paths_valid(
    watched: tuple[tuple[str, bool, tuple[int, int, int, int] | None], ...],
) -> bool:
    if sys.platform == "win32":
        import ctypes

        get_attr_ex, data_cls = _get_win_attr_api()
        info = data_cls()
        buf = ctypes.byref(info)
        for path, follow, expected in watched:
            if not follow:
                if not get_attr_ex(path, 0, buf):
                    if expected is not None:
                        return False
                else:
                    mtime = (int(info.ftLastWriteTime.dwHighDateTime) << 32) | int(
                        info.ftLastWriteTime.dwLowDateTime
                    )
                    size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
                    if (0, int(info.dwFileAttributes), mtime, size) != expected:
                        return False
            elif _stat_sig(path, follow_symlinks=True) != expected:
                return False
        return True
    for path, follow, expected in watched:
        if _stat_sig(path, follow_symlinks=follow) != expected:
            return False
    return True


def _resolve_rust_analyzer_path_state(
    workspace_root: Path | None = None,
) -> tuple[str | None, bool]:
    """Resolve PATH/CARGO_HOME rust-analyzer and broken-proxy state with coherent caching."""
    win = _is_win()
    raw_path = os.environ.get("PATH", "")
    raw_pathext = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD") if win else ""
    cargo_home_raw = os.environ.get("CARGO_HOME", "")
    rustup_home_raw = os.environ.get("RUSTUP_HOME", "")
    rustup_toolchain_raw = os.environ.get("RUSTUP_TOOLCHAIN", "")
    if workspace_root is None:
        ws_key = _safe_getcwd_norm()
        cwd_key = _compute_cwd_key(raw_path, win=win, cwd_norm=ws_key)
    else:
        ws_key = os.path.normcase(os.path.abspath(str(workspace_root)))
        cwd_key = _compute_cwd_key(raw_path, win=win)
    cache_key = (
        raw_path,
        raw_pathext,
        cargo_home_raw,
        rustup_home_raw,
        rustup_toolchain_raw,
        ws_key,
        cwd_key,
    )

    cached = _RUST_PATH_STATE_CACHE.get(cache_key)
    if cached is not None:
        cached_ts, cached_primary, cached_broken_proxy, cached_alt, watched = cached
        if cached_primary is None:
            if time.monotonic() - cached_ts < _ALTERNATE_NEGATIVE_TTL_SECONDS:
                return None, False
            _RUST_PATH_STATE_CACHE.pop(cache_key, None)
        elif _watched_paths_valid(watched):
            if not cached_broken_proxy:
                return cached_primary, False
            if cached_alt is not None:
                if os.path.isfile(cached_alt) and not _is_rustup_proxy_binary(Path(cached_alt)):
                    return cached_alt, False
                _RUST_PATH_STATE_CACHE.pop(cache_key, None)
            elif time.monotonic() - cached_ts < _ALTERNATE_NEGATIVE_TTL_SECONDS:
                return None, True
            else:
                _RUST_PATH_STATE_CACHE.pop(cache_key, None)
        else:
            _RUST_PATH_STATE_CACHE.pop(cache_key, None)

    resolved = _find_primary_rust_analyzer()
    if resolved is None:
        _cache_put(_RUST_PATH_STATE_CACHE, cache_key, (time.monotonic(), None, False, None, ()))
        return None, False

    has_comp = _rustup_proxy_has_component(Path(resolved), workspace_root=workspace_root)
    broken_proxy = has_comp is False
    watched = _collect_rustup_watch_paths(resolved, workspace_root)
    alternate: str | None = None
    if broken_proxy:
        alternate = _find_alternate_path_rust_analyzer(Path(resolved))
    _cache_put(
        _RUST_PATH_STATE_CACHE,
        cache_key,
        (time.monotonic(), resolved, broken_proxy, alternate, watched),
    )
    if broken_proxy:
        if alternate is not None:
            return alternate, False
        return None, True
    return resolved, False
