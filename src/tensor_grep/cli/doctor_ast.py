"""Confinement-checked helpers for AST resident worker and AST cache diagnostics."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

from tensor_grep.io import confined

_MAX_WORKER_PORT_FILE_BYTES = 4096
_MAX_AST_CACHE_BYTES = 64 * 1024 * 1024
_MAX_CONFIG_FILE_BYTES = 4 * 1024 * 1024
_MAX_YAML_FILE_BYTES = 16 * 1024 * 1024


def clean_windows_extended_path(path_str: str) -> str:
    """Strip Windows extended-length drive/UNC prefixes while preserving device namespaces."""
    if path_str[:8].isascii() and path_str[:8].lower() == "\\\\?\\unc\\":
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\") and len(path_str) >= 7:
        rest = path_str[4:]
        if rest[0].isascii() and rest[0].isalpha() and rest[1] == ":" and rest[2] in ("\\", "/"):
            return rest
    return path_str


def _resolve_path_with_fallback(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return Path(os.path.abspath(path))


def _join_if_relative(path_str: str | Path, root: Path | None) -> Path:
    expanded = Path(path_str).expanduser()
    if root is not None and not expanded.is_absolute() and not os.path.isabs(expanded):
        return root / expanded
    return expanded


def ast_cache_filename(config_path: str | Path, *, root: Path | None = None) -> str:
    """Return the Rust-compatible AST project cache filename for a config path."""
    joined = _join_if_relative(config_path, root)
    canonical = clean_windows_extended_path(str(_resolve_path_with_fallback(joined)))
    if Path(canonical).name == "sgconfig.yml":
        return "project_data_v6.json"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"project_data_v6_{digest}.json"


def _resolve_confined_candidate(file_path_str: str, norm_root: Path) -> Path | None:
    if not file_path_str:
        return None
    cleaned = clean_windows_extended_path(file_path_str)
    candidate = _join_if_relative(cleaned, norm_root)
    try:
        resolved_candidate = Path(clean_windows_extended_path(str(candidate.resolve(strict=False))))
        if not resolved_candidate.is_relative_to(norm_root):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    norm_candidate = Path(os.path.normpath(candidate))
    if norm_candidate.is_relative_to(norm_root):
        return norm_candidate
    return resolved_candidate


def _read_bounded_external_file(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError(f"config path refuses symlink: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"config path refuses non-regular file: {path}")
    if info.st_size > limit:
        raise OSError(f"config file exceeds {limit} bytes: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or getattr(opened, "st_file_attributes", 0) & 0x400:
            raise OSError(f"config path refuses non-regular file: {path}")
        if opened.st_size > limit:
            raise OSError(f"config file exceeds {limit} bytes: {path}")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(limit + 1)
    finally:
        if fd != -1:
            os.close(fd)
    if len(data) > limit:
        raise OSError(f"config file exceeds {limit} bytes: {path}")
    return data


def _read_config_bytes(norm_root: Path, cfg: Path) -> bytes:
    cfg_norm = Path(clean_windows_extended_path(os.path.normpath(cfg)))
    if cfg_norm.is_relative_to(norm_root):
        return confined.read_confined(norm_root, cfg_norm, _MAX_CONFIG_FILE_BYTES)
    cfg_leaf = (
        Path(clean_windows_extended_path(str(_resolve_path_with_fallback(cfg.parent)))) / cfg.name
    )
    if cfg_leaf.is_relative_to(norm_root):
        return confined.read_confined(norm_root, cfg_leaf, _MAX_CONFIG_FILE_BYTES)
    return _read_bounded_external_file(cfg_leaf, _MAX_CONFIG_FILE_BYTES)


def is_ast_cache_stale(root: Path, cache_file: Path, config_path: str, cache_mtime: float) -> bool:
    """Check whether an AST project cache file is stale or fails schema/hash validation."""
    norm_root = Path(clean_windows_extended_path(str(_resolve_path_with_fallback(root))))
    cfg = _join_if_relative(config_path, norm_root)
    sgconfig = Path(clean_windows_extended_path(str(_resolve_path_with_fallback(cfg))))
    if sgconfig.exists() and sgconfig.stat().st_mtime > cache_mtime:
        return True

    raw_cache = confined.read_confined(norm_root, cache_file, _MAX_AST_CACHE_BYTES)
    data = json.loads(raw_cache.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("AST cache root payload must be a JSON object")

    if "cache_schema_version" in data:
        from tensor_grep.cli import ast_workflows

        version = data["cache_schema_version"]
        if type(version) is not int or version != ast_workflows._PROJECT_DATA_CACHE_SCHEMA_VERSION:
            return True

    if "config_sha256" in data and sgconfig.exists():
        expected_cfg_sha = data["config_sha256"]
        if not isinstance(expected_cfg_sha, str):
            raise ValueError("invalid config_sha256 metadata")
        cfg_bytes = _read_config_bytes(norm_root, cfg)
        if hashlib.sha256(cfg_bytes).hexdigest() != expected_cfg_sha:
            return True

    val_meta = data.get("validation_metadata", {})
    if not isinstance(val_meta, dict):
        raise ValueError("invalid validation_metadata")

    for field in ("rule_files", "test_files", "tree_dirs"):
        entries = val_meta.get(field, {})
        if not isinstance(entries, dict):
            raise ValueError(f"invalid {field} metadata")
        for file_path_str, recorded_mtime_ns in entries.items():
            if not isinstance(file_path_str, str) or type(recorded_mtime_ns) is not int:
                raise ValueError(f"invalid {field} entry")
            p = _resolve_confined_candidate(file_path_str, norm_root)
            if p is None:
                return True
            if field in ("rule_files", "test_files"):
                try:
                    entry_stat = confined.stat_confined(norm_root, p)
                except FileNotFoundError:
                    return True
                if entry_stat.st_mtime_ns != recorded_mtime_ns:
                    return True
            elif not p.exists() or p.is_symlink() or p.lstat().st_mtime_ns != recorded_mtime_ns:
                return True

    for files_field, sha_field in (
        ("rule_files", "rule_file_sha256"),
        ("test_files", "test_file_sha256"),
    ):
        if sha_field not in val_meta:
            continue
        sha_entries = val_meta[sha_field]
        if not isinstance(sha_entries, dict):
            raise ValueError(f"invalid {sha_field} metadata")
        file_entries = val_meta.get(files_field, {})
        if isinstance(file_entries, dict) and set(file_entries.keys()) != set(sha_entries.keys()):
            return True
        for file_path_str, expected_sha in sha_entries.items():
            if not isinstance(file_path_str, str) or not isinstance(expected_sha, str):
                raise ValueError(f"invalid {sha_field} entry")
            p = _resolve_confined_candidate(file_path_str, norm_root)
            if p is None or not p.exists():
                return True
            raw_yaml = confined.read_confined(norm_root, p, _MAX_YAML_FILE_BYTES)
            if hashlib.sha256(raw_yaml).hexdigest() != expected_sha:
                return True

    return False


def read_resident_worker_port(root: Path, port_file: Path) -> int:
    """Read and validate the resident AST worker TCP port from a confined endpoint file."""
    raw = confined.read_confined(root, port_file, _MAX_WORKER_PORT_FILE_BYTES)
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ValueError("invalid worker port file") from None
    if not text:
        raise ValueError("invalid worker port file")

    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError("invalid worker port file") from None
        if not isinstance(data, dict):
            raise ValueError("invalid worker port file")
        raw_port = data.get("port")
        if type(raw_port) is int and 1 <= raw_port <= 65535:
            return int(raw_port)
        raise ValueError("invalid worker port")

    if not (text.isascii() and text.isdigit()):
        raise ValueError("invalid worker port")
    port = int(text)
    if not (1 <= port <= 65535):
        raise ValueError("invalid worker port")
    return port
