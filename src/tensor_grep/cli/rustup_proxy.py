"""Zero-subprocess rustup proxy and active-toolchain component inspection."""

from __future__ import annotations

import ctypes
import hashlib
import os
import stat
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tensor_grep.io.executable_paths import is_file_or_warn
from tensor_grep.io.project_path import join_project_path

_RUSTUP_PROXY_CHUNK_BYTES = 64 * 1024
_RUSTUP_PROXY_MAX_BYTES = 64 * 1024 * 1024
_RUSTUP_TOOLCHAIN_FILE_MAX_BYTES = 4096
_RUSTUP_SETTINGS_FILE_MAX_BYTES = 64 * 1024
_WINDOWS_REPARSE_ATTR = 0x400
_MAX_TOOLCHAINS_SCAN_ENTRIES = 256
_MAX_CRATE_FOLDERS = 256
_MAX_WIN_FIND_MATCHES = 256
_ERROR_NO_MORE_FILES = 18
_FileSig = tuple[int, int, int, int, int, int]
_DirSig = tuple[int, int]
_CACHE_LOCK = threading.RLock()
_SETTINGS_TOML_CACHE: tuple[int, int, int, int, dict[str, Any]] | None = None
_RUST_PATH_STATE_CACHE: dict[
    tuple[str, str, str, str, str, str, str, str],
    tuple[
        float,
        str | None,
        bool,
        str | None,
        tuple[tuple[str, _FileSig | None], ...],
        tuple[tuple[str, _DirSig | None], ...],
    ],
] = {}
_ALTERNATE_CACHE_MAX_ENTRIES = 16
_POSITIVE_CACHE_TTL_SECONDS = 2.0
_NEGATIVE_CACHE_TTL_SECONDS = 2.0
_ALTERNATE_NEGATIVE_TTL_SECONDS = _NEGATIVE_CACHE_TTL_SECONDS
_WIN_FIND_API: tuple[Any, Any, Any, Any, int] | None = None
_WIN_ATTR_API: tuple[Any, Any] | None = None


def clear_rustup_proxy_caches() -> None:
    """Clear bounded rustup settings and PATH lookup caches."""
    global _SETTINGS_TOML_CACHE
    with _CACHE_LOCK:
        _SETTINGS_TOML_CACHE = None
        _RUST_PATH_STATE_CACHE.clear()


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
        with _CACHE_LOCK:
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
    except (ValueError, RecursionError):  # ValueError: also a number too long to convert
        return None
    with _CACHE_LOCK:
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
            except (ValueError, RecursionError):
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


def _refused_toolchain_file(
    directory: Path, workspace_root: Path | None
) -> tuple[Path, str] | None:
    """``(toolchain file, why)`` when a file in this one folder is refused."""
    for name in ("rust-toolchain", "rust-toolchain.toml"):
        file = directory / name
        if not os.path.isfile(file):  # follows links; rustup cannot read a folder either
            continue
        try:
            with open(file, "rb") as handle:
                data = handle.read(_RUSTUP_SETTINGS_FILE_MAX_BYTES + 1)
            if len(data) > _RUSTUP_SETTINGS_FILE_MAX_BYTES:
                return file, "it is too large to check"
            text = data.decode("utf-8").lstrip("\ufeff")  # rustup accepts a byte-order mark
        except (OSError, UnicodeDecodeError):
            return file, "it cannot be read"
        path: object = None
        # As rustup: one line in ``rust-toolchain`` is a name or a path, all else is TOML.
        if name == "rust-toolchain" and "\n" not in text.removesuffix("\n"):
            line = text.strip()
            path = line if "/" in line or "\\" in line else None
        else:
            try:
                table = tomllib.loads(text).get("toolchain")
            except (ValueError, RecursionError):
                # rustup's TOML is newer than Python's, so it may accept what this cannot.
                return file, "it cannot be parsed"
            if isinstance(table, dict):
                path = table.get("path")
        if isinstance(path, str):
            binary_name = "rust-analyzer.exe" if _is_win() else "rust-analyzer"
            # Refused before it is probed.
            if join_project_path(Path(directory), path) is None:
                return file, f"{path} is on another drive or host"
            binary = os.path.abspath(os.path.join(directory, path, "bin", binary_name))
            if not _program_filter(workspace_root)(binary):
                folder = os.path.dirname(binary)
                # A share is never probed just to word the message.
                if not folder.startswith("\\\\") and not os.path.exists(folder):
                    return file, f"{folder} does not exist"
                return file, f"{binary} is not outside the repository"
    return None


def _crate_folders(root: Path) -> list[Path]:
    """The folders rust-analyzer loads when ``root`` has no manifest, up to one past the limit."""
    folders: list[Path] = []
    if os.path.isfile(root / "Cargo.toml"):
        return folders
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if os.path.isfile(os.path.join(entry.path, "Cargo.toml")):
                    folders.append(Path(entry.path))
                    if len(folders) > _MAX_CRATE_FOLDERS:
                        break
    except OSError:
        pass
    return folders


def refused_rustup_toolchain(workspace_root: Path | None = None) -> tuple[Path, str] | None:
    """``(toolchain file, why)`` when the repository names a toolchain that must not run.

    rustup runs whatever a toolchain file's ``path`` points at, so that is held to the same
    directory rule as a program on PATH. Both file names are read, in every ancestor and in
    the crate folders one level down.
    """
    if (os.environ.get("RUSTUP_TOOLCHAIN") or "").strip():
        return None  # the caller's own choice, which rustup puts above any file
    try:
        start = Path(os.path.abspath(workspace_root or os.getcwd()))
        chains = dict.fromkeys((start, start.resolve()))
    except OSError:
        return None
    settings = _load_rustup_settings(_rustup_home_dir() / "settings.toml") or {}
    raw_overrides = settings.get("overrides")
    overrides = {
        os.path.normcase(os.path.abspath(prefix))
        for prefix in (raw_overrides if isinstance(raw_overrides, dict) else {})
    }
    # Every ancestor: rustc starts in the folder of the crate manifest, which may be above an
    # honest file or an override set on a subfolder.
    ancestors = [folder for chain in chains for folder in (chain, *chain.parents)]
    crates = _crate_folders(start)
    if len(crates) > _MAX_CRATE_FOLDERS:
        return start, f"it has more than {_MAX_CRATE_FOLDERS} crate folders to check"
    for directory in dict.fromkeys([*ancestors, *crates]):
        if os.path.normcase(str(directory)) not in overrides:  # outranks the files there
            refused = _refused_toolchain_file(directory, workspace_root)
            if refused:
                return refused
    return None


def rustup_default_toolchain() -> str:
    settings = _load_rustup_settings(_rustup_home_dir() / "settings.toml") or {}
    default = settings.get("default_toolchain")
    return default if isinstance(default, str) and default.strip() else "stable"


def _workspace_toolchain_watch_entries(
    workspace_root: Path | None,
) -> tuple[list[tuple[str, _FileSig | None]], list[tuple[str, _DirSig | None]]]:
    files: list[tuple[str, _FileSig | None]] = []
    dirs: list[tuple[str, _DirSig | None]] = []
    try:
        target_str = os.path.abspath(str(workspace_root)) if workspace_root else os.getcwd()
        current_path = Path(target_str).resolve()
    except OSError:
        return files, dirs
    for _ in range(32):
        dir_str = str(current_path)
        dirs.append((dir_str, _dir_sig(dir_str)))
        toml_str = os.path.join(dir_str, "rust-toolchain.toml")
        toml_sig = _stat_sig(toml_str)
        if toml_sig is not None:
            files.append((toml_str, toml_sig))
            break
        legacy_str = os.path.join(dir_str, "rust-toolchain")
        legacy_sig = _stat_sig(legacy_str)
        if legacy_sig is not None:
            files.append((legacy_str, legacy_sig))
            break
        parent_path = current_path.parent
        if parent_path == current_path:
            break
        current_path = parent_path
    return files, dirs


def _inspect_rustup_proxy_component(
    candidate: Path, *, workspace_root: Path | None = None
) -> tuple[
    bool,
    bool | None,
    Path | None,
    tuple[tuple[str, _FileSig | None], ...],
    tuple[tuple[str, _DirSig | None], ...],
]:
    """Return (is_proxy, has_comp_or_none, toolchain_dir, pre_files, pre_dirs) for *candidate*."""
    cand_str = str(candidate)
    pre_cand_sig = _stat_sig(cand_str)
    if not _is_rustup_proxy_binary(candidate):
        return False, None, None, ((cand_str, pre_cand_sig),), ()

    win = _is_win()
    rustup_name = "rustup.exe" if win else "rustup"
    rustup_path = str(_cargo_bin_dir() / rustup_name)
    pre_files: list[tuple[str, _FileSig | None]] = [
        (cand_str, pre_cand_sig),
        (rustup_path, _stat_sig(rustup_path)),
    ]
    pre_dirs: list[tuple[str, _DirSig | None]] = []

    rustup_home = _rustup_home_dir()
    env_toolchain = (os.environ.get("RUSTUP_TOOLCHAIN") or "").strip()
    if not env_toolchain:
        settings_path = str(rustup_home / "settings.toml")
        settings_sig = _stat_sig(settings_path)
        pre_files.append((settings_path, settings_sig))
        if settings_sig is None:
            pre_dirs.append((str(rustup_home), _dir_sig(str(rustup_home))))
        ws_files, ws_dirs = _workspace_toolchain_watch_entries(workspace_root)
        pre_files.extend(ws_files)
        pre_dirs.extend(ws_dirs)

    toolchains_dir = os.path.abspath(os.path.join(str(rustup_home), "toolchains"))
    pre_dirs.append((toolchains_dir, _dir_sig(toolchains_dir)))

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
            return True, None, None, tuple(pre_files), tuple(pre_dirs)
        toolchains_norm = os.path.normcase(toolchains_dir)
        tc_dir: str | None = None
        exact = os.path.abspath(os.path.join(toolchains_dir, active))
        exact_norm = os.path.normcase(exact)
        if (
            os.path.commonpath([toolchains_norm, exact_norm]) != toolchains_norm
            or exact_norm == toolchains_norm
        ):
            return True, None, None, tuple(pre_files), tuple(pre_dirs)
        if os.path.isdir(exact):
            tc_dir = exact
        elif os.path.isdir(toolchains_dir):
            prefix = f"{active}-"
            matches: list[str] = []
            with os.scandir(toolchains_dir) as entries:
                for count, entry in enumerate(entries, start=1):
                    if count > _MAX_TOOLCHAINS_SCAN_ENTRIES:
                        return True, None, None, tuple(pre_files), tuple(pre_dirs)
                    if entry.name.startswith(prefix) and entry.is_dir():
                        cand_tc = os.path.abspath(os.path.join(toolchains_dir, entry.name))
                        cand_norm = os.path.normcase(cand_tc)
                        if (
                            os.path.commonpath([toolchains_norm, cand_norm]) != toolchains_norm
                            or cand_norm == toolchains_norm
                        ):
                            return True, None, None, tuple(pre_files), tuple(pre_dirs)
                        matches.append(cand_tc)
                        if len(matches) > 1:
                            return True, None, None, tuple(pre_files), tuple(pre_dirs)
            if len(matches) == 1:
                tc_dir = matches[0]
        if tc_dir is None:
            return True, None, None, tuple(pre_files), tuple(pre_dirs)
        tc_path = Path(tc_dir)
        pre_dirs.append((tc_dir, _dir_sig(tc_dir)))
        binary_name = "rust-analyzer.exe" if win else "rust-analyzer"
        bin_path = os.path.join(tc_dir, "bin", binary_name)
        try:
            st = os.stat(bin_path)
        except (FileNotFoundError, NotADirectoryError):
            pre_files.append((bin_path, None))
            return True, False, tc_path, tuple(pre_files), tuple(pre_dirs)
        except OSError:
            pre_files.append((bin_path, _stat_sig(bin_path)))
            return True, None, tc_path, tuple(pre_files), tuple(pre_dirs)
        pre_files.append((bin_path, _stat_sig_from_stat(st)))
        return True, stat.S_ISREG(st.st_mode), tc_path, tuple(pre_files), tuple(pre_dirs)
    except OSError:
        return True, None, None, tuple(pre_files), tuple(pre_dirs)


def _rustup_component_installed(
    candidate: Path, *, workspace_root: Path | None = None
) -> tuple[bool | None, Path | None]:
    """Return (True/False/None, resolved_toolchain_dir) for *candidate*."""
    _, has_component, tc_path, _, _ = _inspect_rustup_proxy_component(
        candidate, workspace_root=workspace_root
    )
    return has_component, tc_path


def _rustup_proxy_has_component(
    candidate: Path, *, workspace_root: Path | None = None
) -> bool | None:
    """Return True/False when toolchain rust-analyzer presence is known, else None (fail-open)."""
    has_component, _ = _rustup_component_installed(candidate, workspace_root=workspace_root)
    return has_component


def _get_win_find_api() -> tuple[Any, Any, Any, Any, int]:
    if sys.platform != "win32":
        raise RuntimeError("Windows FindFirstFileW API is only available on win32")
    global _WIN_FIND_API
    with _CACHE_LOCK:
        if _WIN_FIND_API is None:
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


def _win_find_matching_names(directory: str, stem: str) -> dict[str, str] | None:
    if sys.platform != "win32":
        return None
    if not directory or "\x00" in directory or "\x00" in stem:
        return {}

    find_first, find_next, find_close, find_data_cls, invalid_handle = _get_win_find_api()
    data = find_data_cls()
    matches: dict[str, str] = {}
    ctypes.set_last_error(0)
    handle = find_first(os.path.join(directory, f"{stem}.*"), ctypes.byref(data))
    if handle == invalid_handle:
        err = ctypes.get_last_error()
        if err in (2, 3, _ERROR_NO_MORE_FILES):
            return {}
        return None
    seen_entries = 0
    try:
        while True:
            seen_entries += 1
            if seen_entries > _MAX_WIN_FIND_MATCHES:
                return None
            if (data.dwFileAttributes & 0x10) == 0:
                if len(matches) >= _MAX_WIN_FIND_MATCHES:
                    return None
                name = str(data.cFileName)
                matches[name.lower()] = name
            ctypes.set_last_error(0)
            if not find_next(handle, ctypes.byref(data)):
                if ctypes.get_last_error() != _ERROR_NO_MORE_FILES:
                    return None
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
            if matches is not None:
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


def _safe_realpath_norm(path: Path | str | None) -> str:
    try:
        target = os.getcwd() if path is None else str(path)
        return os.path.normcase(os.path.realpath(target))
    except OSError:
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
    if sys.platform != "win32":
        raise RuntimeError("Windows GetFileAttributesExW API is only available on win32")
    global _WIN_ATTR_API
    with _CACHE_LOCK:
        if _WIN_ATTR_API is None:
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


def _stat_sig_from_stat(st: os.stat_result) -> _FileSig:
    return (
        st.st_dev,
        st.st_ino,
        st.st_mode,
        getattr(st, "st_file_attributes", 0),
        st.st_mtime_ns,
        st.st_size,
    )


def _stat_sig(path: str) -> _FileSig | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return _stat_sig_from_stat(st)


def _dir_sig(path: str) -> _DirSig | None:
    if sys.platform == "win32":
        get_attr_ex, data_cls = _get_win_attr_api()
        info = data_cls()
        if not get_attr_ex(path, 0, ctypes.byref(info)):
            return None
        mtime = (int(info.ftLastWriteTime.dwHighDateTime) << 32) | int(
            info.ftLastWriteTime.dwLowDateTime
        )
        return (int(info.dwFileAttributes), mtime)
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mode, st.st_mtime_ns)


def _program_filter(workspace_root: Path | None) -> Callable[[str], bool]:
    from tensor_grep.cli.apply_policy import program_filter

    return program_filter(workspace_root)


def _find_primary_rust_analyzer_with_index(
    path_entries: list[str], *, win: bool, usable: Callable[[str], bool]
) -> tuple[str | None, int | None]:
    for idx, entry in enumerate(path_entries):
        if not os.path.isabs(entry):
            continue
        direct = _which_in_dir(entry, "rust-analyzer")
        if direct and usable(os.path.abspath(direct)):
            return os.path.abspath(direct), idx
    exe_name = "rust-analyzer.exe" if win else "rust-analyzer"
    cargo_bin = _cargo_bin_dir() / exe_name
    if is_file_or_warn(cargo_bin, "CARGO_HOME") and (win or os.access(cargo_bin, os.X_OK)):
        if usable(os.path.abspath(str(cargo_bin))):
            return os.path.abspath(str(cargo_bin)), None
    return None, None


def _find_primary_rust_analyzer() -> str | None:
    """Resolve the first rust-analyzer binary on PATH (or CARGO_HOME/bin) without subprocesses."""
    win = _is_win()
    path_entries = _parse_path_entries(os.environ.get("PATH", ""), win=win)
    resolved, _ = _find_primary_rust_analyzer_with_index(
        path_entries, win=win, usable=_program_filter(None)
    )
    return resolved


def _find_alternate_path_rust_analyzer_with_index(
    excluded: Path,
    *,
    path_entries: list[str] | None = None,
    win: bool | None = None,
    start_idx: int = 0,
    usable: Callable[[str], bool] | None = None,
) -> tuple[str | None, int | None]:
    usable = _program_filter(None) if usable is None else usable
    is_win = _is_win() if win is None else win
    entries = (
        _parse_path_entries(os.environ.get("PATH", ""), win=is_win)
        if path_entries is None
        else path_entries
    )
    excluded_dir_norm = os.path.normcase(os.path.abspath(str(excluded.parent)))
    for idx in range(max(0, start_idx), len(entries)):
        entry = entries[idx]
        if (
            not os.path.isabs(entry)
            or os.path.normcase(os.path.abspath(entry)) == excluded_dir_norm
        ):
            continue
        direct = _which_in_dir(entry, "rust-analyzer")
        if not direct:
            continue
        direct_abs = os.path.abspath(direct)
        if usable(direct_abs) and not _is_rustup_proxy_binary(Path(direct_abs)):
            return direct_abs, idx
    return None, None


def _find_alternate_path_rust_analyzer(excluded: Path) -> str | None:
    """Scan PATH skipping *excluded.parent* for another non-proxy rust-analyzer binary."""
    alt, _ = _find_alternate_path_rust_analyzer_with_index(excluded)
    return alt


def _collect_rustup_watch_paths(
    resolved: str,
    workspace_root: Path | None,
    *,
    is_proxy_related: bool,
    toolchain_dir: Path | None = None,
    alternate: str | None = None,
    preceding_path_dirs: list[str] | tuple[str, ...] = (),
) -> tuple[tuple[tuple[str, _FileSig | None], ...], tuple[tuple[str, _DirSig | None], ...]]:
    win = _is_win()
    watched_files: list[tuple[str, _FileSig | None]] = []
    watched_dirs: list[tuple[str, _DirSig | None]] = []
    seen_files: set[str] = set()
    seen_dirs: set[str] = set()

    def _add_file(path_str: str) -> None:
        norm = os.path.normcase(path_str)
        if norm not in seen_files:
            seen_files.add(norm)
            watched_files.append((path_str, _stat_sig(path_str)))

    def _add_dir(path_str: str) -> None:
        norm = os.path.normcase(path_str)
        if norm not in seen_dirs:
            seen_dirs.add(norm)
            watched_dirs.append((path_str, _dir_sig(path_str)))

    for candidate in (resolved, alternate):
        if candidate is None:
            continue
        _add_file(candidate)
        if win:
            # Directory timestamps can miss a newly created higher-priority sibling.
            stem, suffix = os.path.splitext(candidate)
            for ext in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(os.pathsep):
                if ext.lower() == suffix.lower():
                    break
                if ext:
                    watched_files.append((stem + ext, None))
    for dir_entry in preceding_path_dirs:
        _add_dir(dir_entry)

    if not is_proxy_related:
        return tuple(watched_files), tuple(watched_dirs)

    rustup_name = "rustup.exe" if win else "rustup"
    _add_file(str(_cargo_bin_dir() / rustup_name))
    rustup_home = _rustup_home_dir()
    toolchains_dir = os.path.abspath(os.path.join(str(rustup_home), "toolchains"))
    env_toolchain = (os.environ.get("RUSTUP_TOOLCHAIN") or "").strip()
    if not env_toolchain:
        settings_path = str(rustup_home / "settings.toml")
        settings_sig = _stat_sig(settings_path)
        seen_files.add(os.path.normcase(settings_path))
        watched_files.append((settings_path, settings_sig))
        if settings_sig is None:
            _add_dir(str(rustup_home))
        ws_files, ws_dirs = _workspace_toolchain_watch_entries(workspace_root)
        for dir_str, dir_sig in ws_dirs:
            norm = os.path.normcase(dir_str)
            if norm not in seen_dirs:
                seen_dirs.add(norm)
                watched_dirs.append((dir_str, dir_sig))
        for file_str, file_sig in ws_files:
            norm = os.path.normcase(file_str)
            if norm not in seen_files:
                seen_files.add(norm)
                watched_files.append((file_str, file_sig))

    if toolchain_dir is not None:
        binary_name = "rust-analyzer.exe" if win else "rust-analyzer"
        _add_dir(str(toolchain_dir))
        _add_file(str(toolchain_dir / "bin" / binary_name))
    _add_dir(toolchains_dir)
    return tuple(watched_files), tuple(watched_dirs)


def _watched_paths_valid(
    watched_files: tuple[tuple[str, _FileSig | None], ...],
    watched_dirs: tuple[tuple[str, _DirSig | None], ...],
) -> bool:
    for path, expected_file in watched_files:
        if _stat_sig(path) != expected_file:
            return False
    if sys.platform == "win32":
        if not watched_dirs:
            return True
        get_attr_ex, data_cls = _get_win_attr_api()
        info = data_cls()
        buf = ctypes.byref(info)
        for path, expected_dir in watched_dirs:
            if not get_attr_ex(path, 0, buf):
                if expected_dir is not None:
                    return False
            else:
                mtime = (int(info.ftLastWriteTime.dwHighDateTime) << 32) | int(
                    info.ftLastWriteTime.dwLowDateTime
                )
                if (int(info.dwFileAttributes), mtime) != expected_dir:
                    return False
        return True
    for path, expected_dir in watched_dirs:
        if _dir_sig(path) != expected_dir:
            return False
    return True


def _has_exec_permission(path: str) -> bool:
    return os.name == "nt" or os.access(path, os.X_OK)


def _snapshots_match(
    pre_files: list[tuple[str, _FileSig | None]],
    pre_dirs: list[tuple[str, _DirSig | None]],
    watched_files: tuple[tuple[str, _FileSig | None], ...],
    watched_dirs: tuple[tuple[str, _DirSig | None], ...],
) -> bool:
    watched_file_map = {os.path.normcase(p): sig for p, sig in watched_files}
    for path, expected_sig in pre_files:
        norm = os.path.normcase(path)
        actual_sig = watched_file_map[norm] if norm in watched_file_map else _stat_sig(path)
        if actual_sig != expected_sig:
            return False
    watched_dir_map = {os.path.normcase(p): sig for p, sig in watched_dirs}
    for path, expected_dir_sig in pre_dirs:
        norm = os.path.normcase(path)
        actual_dir_sig = watched_dir_map[norm] if norm in watched_dir_map else _dir_sig(path)
        if actual_dir_sig != expected_dir_sig:
            return False
    return _watched_paths_valid(watched_files, watched_dirs)


def _resolve_rust_analyzer_path_state(
    workspace_root: Path | None = None,
) -> tuple[str | None, bool]:
    """The cached PATH state, passing over a proxy that would run a refused toolchain."""
    resolved, broken_proxy = _cached_rust_analyzer_path_state(workspace_root)
    if (
        resolved is not None
        and refused_rustup_toolchain(workspace_root) is not None
        and _is_rustup_proxy_binary(Path(resolved))
    ):
        alternate, _ = _find_alternate_path_rust_analyzer_with_index(
            Path(resolved), usable=_program_filter(workspace_root)
        )
        return alternate, False
    return resolved, broken_proxy


def _cached_rust_analyzer_path_state(
    workspace_root: Path | None = None,
) -> tuple[str | None, bool]:
    """Resolve PATH/CARGO_HOME rust-analyzer and broken-proxy state with coherent caching."""
    win = _is_win()
    raw_path = os.environ.get("PATH", "")
    raw_pathext = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD") if win else ""
    rustup_toolchain_raw = os.environ.get("RUSTUP_TOOLCHAIN", "")
    cargo_bin_abs = os.path.normcase(os.path.abspath(str(_cargo_bin_dir())))
    rustup_home_abs = os.path.normcase(os.path.abspath(str(_rustup_home_dir())))
    ws_key = (
        _safe_getcwd_norm()
        if workspace_root is None
        else os.path.normcase(os.path.abspath(str(workspace_root)))
    )
    ws_realpath_key = _safe_realpath_norm(workspace_root)
    cwd_key = _safe_getcwd_norm()  # a program in or around the cwd is refused
    cache_key = (
        raw_path,
        raw_pathext,
        cargo_bin_abs,
        rustup_home_abs,
        rustup_toolchain_raw,
        ws_key,
        ws_realpath_key,
        cwd_key,
    )

    now_ts = time.monotonic()
    with _CACHE_LOCK:
        cached = _RUST_PATH_STATE_CACHE.get(cache_key)
        if cached is not None:
            (
                cached_ts,
                cached_primary,
                cached_broken_proxy,
                cached_alt,
                watched_files,
                watched_dirs,
            ) = cached
            is_positive = cached_primary is not None and (
                not cached_broken_proxy or cached_alt is not None
            )
            ttl = _POSITIVE_CACHE_TTL_SECONDS if is_positive else _NEGATIVE_CACHE_TTL_SECONDS
            if now_ts - cached_ts >= ttl:
                _RUST_PATH_STATE_CACHE.pop(cache_key, None)
            elif cached_primary is None:
                return None, False
            elif _watched_paths_valid(watched_files, watched_dirs):
                if not cached_broken_proxy:
                    if _has_exec_permission(cached_primary):
                        return cached_primary, False
                    _RUST_PATH_STATE_CACHE.pop(cache_key, None)
                elif cached_alt is not None:
                    if _has_exec_permission(cached_alt):
                        return cached_alt, False
                    _RUST_PATH_STATE_CACHE.pop(cache_key, None)
                else:
                    return None, True
            else:
                _RUST_PATH_STATE_CACHE.pop(cache_key, None)

    path_entries = _parse_path_entries(raw_path, win=win)
    pre_path_dir_sigs = {entry: _dir_sig(entry) for entry in path_entries}
    usable = _program_filter(workspace_root)
    resolved, primary_idx = _find_primary_rust_analyzer_with_index(
        path_entries, win=win, usable=usable
    )
    if resolved is None:
        if _safe_realpath_norm(workspace_root) == ws_realpath_key and all(
            _dir_sig(entry) == sig for entry, sig in pre_path_dir_sigs.items()
        ):
            with _CACHE_LOCK:
                _cache_put(
                    _RUST_PATH_STATE_CACHE,
                    cache_key,
                    (time.monotonic(), None, False, None, (), ()),
                )
        return None, False

    is_proxy, has_comp, toolchain_dir, pre_comp_files, pre_comp_dirs = (
        _inspect_rustup_proxy_component(Path(resolved), workspace_root=workspace_root)
    )
    broken_proxy = has_comp is False
    alternate: str | None = None
    alt_idx: int | None = None
    pre_files: list[tuple[str, _FileSig | None]] = list(pre_comp_files)
    pre_dirs: list[tuple[str, _DirSig | None]] = list(pre_comp_dirs)
    if broken_proxy:
        alternate, alt_idx = _find_alternate_path_rust_analyzer_with_index(
            Path(resolved),
            path_entries=path_entries,
            win=win,
            start_idx=(primary_idx + 1) if primary_idx is not None else 0,
            usable=usable,
        )
        if alternate is not None:
            pre_files.append((alternate, _stat_sig(alternate)))

    preceding_dirs: list[str] = []
    if not broken_proxy:
        preceding_dirs = (
            path_entries[: primary_idx + 1] if primary_idx is not None else path_entries
        )
    elif alternate is not None and alt_idx is not None:
        preceding_dirs = path_entries[: alt_idx + 1]
    pre_dirs.extend(
        (entry, pre_path_dir_sigs[entry]) for entry in preceding_dirs if entry in pre_path_dir_sigs
    )

    watched_files, watched_dirs = _collect_rustup_watch_paths(
        resolved,
        workspace_root,
        is_proxy_related=is_proxy,
        toolchain_dir=toolchain_dir,
        alternate=alternate,
        preceding_path_dirs=preceding_dirs,
    )
    if _safe_realpath_norm(workspace_root) == ws_realpath_key and _snapshots_match(
        pre_files, pre_dirs, watched_files, watched_dirs
    ):
        with _CACHE_LOCK:
            _cache_put(
                _RUST_PATH_STATE_CACHE,
                cache_key,
                (time.monotonic(), resolved, broken_proxy, alternate, watched_files, watched_dirs),
            )
    if broken_proxy:
        if alternate is not None:
            return alternate, False
        return None, True
    return resolved, False
