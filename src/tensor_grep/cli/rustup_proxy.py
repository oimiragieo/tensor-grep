"""Zero-subprocess rustup proxy and active-toolchain component inspection."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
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


def _is_win() -> bool:
    return sys.platform.startswith("win")


def _cargo_bin_dir() -> Path:
    cargo_home = os.environ.get("CARGO_HOME")
    return (Path(cargo_home) if cargo_home else (Path.home() / ".cargo")) / "bin"


def _rustup_home_dir() -> Path:
    rustup_home = os.environ.get("RUSTUP_HOME")
    return Path(rustup_home) if rustup_home else (Path.home() / ".rustup")


def _open_regular_file(path: Path) -> tuple[int, os.stat_result]:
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


def _find_alternate_path_rust_analyzer(excluded: Path) -> str | None:
    """Scan PATH skipping *excluded.parent* for another non-proxy rust-analyzer binary."""
    excluded_dir = os.path.normcase(os.path.abspath(str(excluded.parent)))
    win = _is_win()
    exe_name = "rust-analyzer.exe" if win else "rust-analyzer"
    seen: set[str] = {excluded_dir}
    for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_entry:
            continue
        abs_entry = os.path.abspath(raw_entry)
        norm_entry = os.path.normcase(abs_entry)
        if norm_entry in seen:
            continue
        seen.add(norm_entry)
        cand_str = os.path.abspath(os.path.join(abs_entry, exe_name))
        if not os.path.isfile(cand_str):
            continue
        if not win and not os.access(cand_str, os.X_OK):
            continue
        if not _is_rustup_proxy_binary(Path(cand_str)):
            return cand_str
    return None
