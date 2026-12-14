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
    from tensor_grep.backends.ast_backend import normalize_ast_language
    from tensor_grep.cli import ast_workflow_rules, ast_workflows

    norm_root = Path(clean_windows_extended_path(str(_resolve_path_with_fallback(root))))
    cfg = _join_if_relative(config_path, norm_root)
    sgconfig = Path(clean_windows_extended_path(str(_resolve_path_with_fallback(cfg))))
    if sgconfig.exists() and sgconfig.stat().st_mtime > cache_mtime:
        return True

    raw_cache = confined.read_confined(norm_root, cache_file, _MAX_AST_CACHE_BYTES)
    data = json.loads(raw_cache.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("AST cache root payload must be a JSON object")

    if not ast_workflow_rules._verify_authenticated_project_cache(data, norm_root):
        return True

    version = data.get("cache_schema_version")
    if type(version) is not int or version != ast_workflows._PROJECT_DATA_CACHE_SCHEMA_VERSION:
        return True

    if not sgconfig.exists():
        return True
    cached_cfg_path = data.get("config_path")
    if not isinstance(cached_cfg_path, str) or not cached_cfg_path:
        return True
    try:
        resolved_cached_cfg = clean_windows_extended_path(
            str(_resolve_path_with_fallback(Path(clean_windows_extended_path(cached_cfg_path))))
        )
    except (OSError, ValueError):
        return True
    if os.path.normcase(resolved_cached_cfg) != os.path.normcase(str(sgconfig)):
        return True

    expected_cfg_sha = data.get("config_sha256")
    if not isinstance(expected_cfg_sha, str):
        return True
    cfg_bytes = _read_config_bytes(norm_root, cfg)
    if hashlib.sha256(cfg_bytes).hexdigest() != expected_cfg_sha:
        return True

    cached_project_cfg = data.get("project_cfg")
    if not isinstance(cached_project_cfg, dict):
        return True
    raw_cfg = ast_workflows._load_yaml_dict(sgconfig)
    current_rule_dirs = ast_workflows._normalize_string_list(raw_cfg.get("ruleDirs"), ["rules"])
    current_test_dirs = ast_workflows._normalize_string_list(raw_cfg.get("testDirs"), ["tests"])
    current_language = normalize_ast_language(str(raw_cfg.get("language") or "python"))
    cached_rule_dirs = ast_workflows._normalize_string_list(
        cached_project_cfg["ruleDirs"]
        if "ruleDirs" in cached_project_cfg
        else cached_project_cfg.get("rule_dirs"),
        ["rules"],
    )
    cached_test_dirs = ast_workflows._normalize_string_list(
        cached_project_cfg["testDirs"]
        if "testDirs" in cached_project_cfg
        else cached_project_cfg.get("test_dirs"),
        ["tests"],
    )
    cached_language = normalize_ast_language(str(cached_project_cfg.get("language") or "python"))
    if (
        cached_rule_dirs != current_rule_dirs
        or cached_test_dirs != current_test_dirs
        or cached_language != current_language
        or not all(
            ast_workflow_rules._relative_subdir_confined_to_root(rd, norm_root)
            for rd in cached_rule_dirs
        )
        or not all(
            ast_workflow_rules._relative_subdir_confined_to_root(td, norm_root)
            for td in cached_test_dirs
        )
    ):
        return True

    val_meta = data.get("validation_metadata")
    if not isinstance(val_meta, dict):
        return True
    for req_field in (
        "rule_files",
        "test_files",
        "tree_dirs",
        "rule_file_sha256",
        "test_file_sha256",
    ):
        if not isinstance(val_meta.get(req_field), dict):
            return True

    for files_field, sha_field in (
        ("rule_files", "rule_file_sha256"),
        ("test_files", "test_file_sha256"),
    ):
        file_entries = val_meta[files_field]
        sha_entries = val_meta[sha_field]
        if set(file_entries.keys()) != set(sha_entries.keys()):
            return True
        for file_path_str, recorded_mtime_ns in file_entries.items():
            expected_sha = sha_entries[file_path_str]
            if (
                not isinstance(file_path_str, str)
                or type(recorded_mtime_ns) is not int
                or not isinstance(expected_sha, str)
            ):
                return True
            p = _resolve_confined_candidate(file_path_str, norm_root)
            if p is None:
                return True
            try:
                entry_stat = confined.stat_confined(norm_root, p)
            except FileNotFoundError:
                return True
            if entry_stat.st_mtime_ns != recorded_mtime_ns:
                return True
            try:
                raw_yaml = confined.read_confined(norm_root, p, _MAX_YAML_FILE_BYTES)
            except FileNotFoundError:
                return True
            if hashlib.sha256(raw_yaml).hexdigest() != expected_sha:
                return True

    recorded_rule_keys = ast_workflow_rules._recorded_yaml_keys(val_meta["rule_files"], norm_root)
    recorded_test_keys = ast_workflow_rules._recorded_yaml_keys(val_meta["test_files"], norm_root)
    current_rule_keys = ast_workflow_rules._current_yaml_keys(norm_root, cached_rule_dirs)
    current_test_keys = ast_workflow_rules._current_yaml_keys(norm_root, cached_test_dirs)
    if (
        recorded_rule_keys is None
        or recorded_test_keys is None
        or current_rule_keys is None
        or current_test_keys is None
        or recorded_rule_keys != current_rule_keys
        or recorded_test_keys != current_test_keys
    ):
        return True

    for dir_path_str, recorded_mtime_ns in val_meta["tree_dirs"].items():
        if not isinstance(dir_path_str, str) or type(recorded_mtime_ns) is not int:
            return True
        p = _resolve_confined_candidate(dir_path_str, norm_root)
        if p is None:
            return True
        if not p.exists() or p.is_symlink() or p.lstat().st_mtime_ns != recorded_mtime_ns:
            return True

    rule_specs = data.get("rule_specs")
    if not isinstance(rule_specs, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("pattern"), str)
        and isinstance(item.get("language"), str)
        and (
            "patterns" not in item
            or (
                isinstance(item["patterns"], list)
                and all(isinstance(p, str) for p in item["patterns"])
            )
        )
        and ("severity" not in item or isinstance(item["severity"], str))
        and ("message" not in item or isinstance(item["message"], str))
        for item in rule_specs
    ):
        return True

    candidate_files = data.get("candidate_files")
    if not isinstance(candidate_files, list) or not all(
        isinstance(c, str) and ast_workflow_rules._path_confined_to_root(c, norm_root)
        for c in candidate_files
    ):
        return True

    test_data = data.get("test_data")
    if not isinstance(test_data, list) or not all(
        isinstance(td, dict)
        and (
            "file" not in td or ast_workflow_rules._path_confined_to_root(td.get("file"), norm_root)
        )
        for td in test_data
    ):
        return True

    orchestration_hints = data.get("orchestration_hints")
    if not isinstance(orchestration_hints, dict):
        return True
    if "backend_hints" in orchestration_hints:
        backend_hints = orchestration_hints["backend_hints"]
        if not isinstance(backend_hints, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in backend_hints.items()
        ):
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
