"""Zero-subprocess rustup proxy and active-toolchain component inspection."""

from __future__ import annotations

import os
import stat
import sys
import tomllib
from pathlib import Path
from typing import Any

_RUSTUP_PROXY_CHUNK_BYTES = 64 * 1024
_RUSTUP_TOOLCHAIN_FILE_MAX_BYTES = 4096
_RUSTUP_SETTINGS_FILE_MAX_BYTES = 64 * 1024
_SETTINGS_TOML_CACHE: tuple[str, int, int, dict[str, Any]] | None = None


def _is_win() -> bool:
    return sys.platform.startswith("win")


def _cargo_bin_dir() -> Path:
    cargo_home = os.environ.get("CARGO_HOME")
    return (Path(cargo_home) if cargo_home else (Path.home() / ".cargo")) / "bin"


def _rustup_home_dir() -> Path:
    rustup_home = os.environ.get("RUSTUP_HOME")
    return Path(rustup_home) if rustup_home else (Path.home() / ".rustup")


def _read_bounded_utf8_file(path: Path, max_bytes: int) -> str | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None
    if len(raw) > max_bytes:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_rustup_proxy_binary(candidate: Path) -> bool:
    """Return True iff *candidate* is a rustup proxy inside CARGO_HOME/bin."""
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
        cand_stat = os.stat(candidate)
        rustup_stat = os.stat(rustup_path)
        if not (stat.S_ISREG(cand_stat.st_mode) and stat.S_ISREG(rustup_stat.st_mode)):
            return False
        if os.path.samestat(cand_stat, rustup_stat):
            return True
        size = cand_stat.st_size
        if size <= 0 or size != rustup_stat.st_size:
            return False
        chunk = _RUSTUP_PROXY_CHUNK_BYTES
        with candidate.open("rb") as cand_handle, rustup_path.open("rb") as rustup_handle:
            if cand_handle.read(chunk) != rustup_handle.read(chunk):
                return False
            if size > chunk:
                tail_offset = max(0, size - chunk)
                cand_handle.seek(tail_offset)
                rustup_handle.seek(tail_offset)
                if cand_handle.read(chunk) != rustup_handle.read(chunk):
                    return False
        return True
    except OSError:
        return False


def _load_rustup_settings(settings_path: Path) -> dict[str, Any] | None:
    global _SETTINGS_TOML_CACHE
    try:
        st = os.stat(settings_path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > _RUSTUP_SETTINGS_FILE_MAX_BYTES:
        return None
    key = (str(settings_path), st.st_mtime_ns, st.st_size)
    cached = _SETTINGS_TOML_CACHE
    if cached is not None and cached[:3] == key:
        return cached[3]
    settings_text = _read_bounded_utf8_file(settings_path, _RUSTUP_SETTINGS_FILE_MAX_BYTES)
    if settings_text is None:
        return None
    try:
        parsed = tomllib.loads(settings_text)
    except tomllib.TOMLDecodeError:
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

    current_dir = target_str
    for _ in range(32):
        toml_file = os.path.join(current_dir, "rust-toolchain.toml")
        if os.path.isfile(toml_file):
            text = _read_bounded_utf8_file(Path(toml_file), _RUSTUP_TOOLCHAIN_FILE_MAX_BYTES)
            if text is None:
                return None
            try:
                parsed = tomllib.loads(text)
            except tomllib.TOMLDecodeError:
                return None
            toolchain_section = parsed.get("toolchain")
            if isinstance(toolchain_section, dict):
                channel = toolchain_section.get("channel")
                if isinstance(channel, str) and channel.strip():
                    return channel.strip()
        legacy_file = os.path.join(current_dir, "rust-toolchain")
        if os.path.isfile(legacy_file):
            text = _read_bounded_utf8_file(Path(legacy_file), _RUSTUP_TOOLCHAIN_FILE_MAX_BYTES)
            if text is None:
                return None
            for line in text.splitlines():
                stripped = line.strip()
                if stripped:
                    return stripped
        parent_dir = os.path.dirname(current_dir)
        if parent_dir == current_dir:
            break
        current_dir = parent_dir

    settings = _load_rustup_settings(_rustup_home_dir() / "settings.toml")
    if settings is None:
        return None

    overrides = settings.get("overrides")
    if isinstance(overrides, dict):
        try:
            target_norm = Path(os.path.normcase(str(Path(target_str).resolve())))
        except OSError:
            return None
        best_len = -1
        best_toolchain: str | None = None
        for raw_prefix, raw_tc in overrides.items():
            if not isinstance(raw_prefix, str) or not isinstance(raw_tc, str):
                continue
            tc_name = raw_tc.strip()
            if not tc_name:
                continue
            try:
                override_path = Path(os.path.normcase(str(Path(raw_prefix).resolve())))
            except OSError:
                continue
            if target_norm == override_path or target_norm.is_relative_to(override_path):
                prefix_len = len(str(override_path))
                if prefix_len > best_len:
                    best_len = prefix_len
                    best_toolchain = tc_name
        if best_toolchain is not None:
            return best_toolchain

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
        toolchains_dir = os.path.join(str(_rustup_home_dir()), "toolchains")
        active = _resolve_rustup_active_toolchain(workspace_root=workspace_root)
        if not active or "/" in active or "\\" in active or active in {".", ".."}:
            return None
        tc_dir: str | None = None
        exact = os.path.join(toolchains_dir, active)
        if os.path.isdir(exact):
            tc_dir = exact
        elif os.path.isdir(toolchains_dir):
            prefix = f"{active}-"
            matches = [
                os.path.join(toolchains_dir, entry.name)
                for entry in os.scandir(toolchains_dir)
                if entry.is_dir() and entry.name.startswith(prefix)
            ]
            if len(matches) == 1:
                tc_dir = matches[0]
        if tc_dir is None:
            return None
        binary_name = "rust-analyzer.exe" if _is_win() else "rust-analyzer"
        return os.path.isfile(os.path.join(tc_dir, "bin", binary_name))
    except OSError:
        return None


def _find_alternate_path_rust_analyzer(excluded: Path) -> str | None:
    """Scan PATH skipping *excluded.parent* for another non-proxy rust-analyzer binary."""
    try:
        excluded_dir = os.path.normcase(str(excluded.parent.resolve()))
    except OSError:
        excluded_dir = os.path.normcase(str(excluded.parent))
    win = _is_win()
    exe_name = "rust-analyzer.exe" if win else "rust-analyzer"
    seen: set[str] = {excluded_dir}
    for raw_entry in os.environ.get("PATH", "").split(os.pathsep):
        if not raw_entry:
            continue
        norm_entry = os.path.normcase(os.path.normpath(raw_entry))
        if norm_entry in seen:
            continue
        seen.add(norm_entry)
        cand_str = os.path.join(raw_entry, exe_name)
        if not os.path.isfile(cand_str):
            continue
        if not win and not os.access(cand_str, os.X_OK):
            continue
        try:
            resolved_dir = os.path.normcase(str(Path(raw_entry).resolve()))
        except OSError:
            resolved_dir = norm_entry
        if resolved_dir == excluded_dir:
            continue
        if not _is_rustup_proxy_binary(Path(cand_str)):
            return cand_str
    return None
