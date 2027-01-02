"""AST-workflow rule/project-data loading helpers, split out of `ast_workflows.py`.

Imports `ast_workflows` locally inside helpers to avoid a module-level cycle and keep
monkeypatches to `ast_workflows._YAML_MODULE` / `_YAML_LOADER` visible.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterator, Mapping
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from tensor_grep.backends.ast_backend import is_native_ast_language, normalize_ast_language
from tensor_grep.cli import terminal_output as _terminal_output
from tensor_grep.cli._index_lock import atomic_write_bytes
from tensor_grep.io.project_path import join_project_path

# NOTE: `ast_workflows` is imported locally in callers below to avoid an import cycle.

if TYPE_CHECKING:
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import MatchLine, SearchResult
    from tensor_grep.io.directory_scanner import DirectoryScanner


def _stamp_ast_scan_incompleteness(payload: dict[str, Any], result: SearchResult) -> None:
    """Project backend partial-result metadata into scan's existing disclosure fields."""
    if not result.result_incomplete:
        return
    reason_class = result.incomplete_reason_class or "incomplete_results"
    reason = result.incomplete_reason or "some requested files or rules were not fully scanned"
    remediation = (
        "AST backend reported incomplete scan coverage: "
        f"{reason}. Findings cover only the scanned portion and do NOT prove the remaining scope is clean."
    )
    if payload.get("partial"):
        current = str(payload.get("remediation") or "").strip()
        if remediation not in current:
            payload["remediation"] = (
                f"{current} Additionally, {remediation}" if current else remediation
            )
    else:
        payload["partial"] = True
        payload["partial_reason"] = reason_class
        payload["remediation"] = remediation


_AST_PROJECT_CACHE_HMAC_DOMAIN = b"ast-project-cache-v6"
_HEX_64_RE = re.compile(r"^[0-9a-f]{64}$")


def _verify_authenticated_project_cache(cached_data: object, root_dir: Path) -> bool:
    import hmac

    from tensor_grep.cli.symbols_cache_auth import load_rust_domain_mac_key

    if not isinstance(cached_data, dict):
        return False
    cache_mac_hex = cached_data.get("cache_mac_hex")
    if not isinstance(cache_mac_hex, str) or not _HEX_64_RE.match(cache_mac_hex):
        return False
    mac_key = load_rust_domain_mac_key(root_dir, _AST_PROJECT_CACHE_HMAC_DOMAIN)
    if mac_key is None:
        return False
    payload_without_mac = {k: v for k, v in cached_data.items() if k != "cache_mac_hex"}
    try:
        canonical_bytes = json.dumps(
            payload_without_mac, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        return False
    expected_mac = hmac.new(mac_key, canonical_bytes, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_mac, cache_mac_hex)


def _strip_windows_extended_prefix(path_str: str) -> str:
    if path_str[:8].lower() == "\\\\?\\unc\\":
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _ast_project_cache_path(resolved_config: Path, cache_dir: Path) -> Path:
    clean_config = _strip_windows_extended_prefix(str(resolved_config))
    if Path(clean_config).name == "sgconfig.yml":
        return cache_dir / "project_data_v6.json"
    config_hash = hashlib.sha256(clean_config.encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"project_data_v6_{config_hash}.json"


def _raise_walk_error(err: OSError) -> None:
    raise err


def _relative_yaml_key(path: Path, norm_root: Path) -> str | None:
    raw = _strip_windows_extended_prefix(str(path))
    if not raw or "\0" in raw:
        return None
    p = Path(os.path.normpath(raw))
    if not p.is_absolute():
        return None if p.drive or p.root or not p.parts or ".." in p.parts else "/".join(p.parts)
    rp = Path(os.path.normpath(_strip_windows_extended_prefix(str(norm_root)))).parts
    nc = os.path.normcase
    if len(p.parts) <= len(rp) or any(nc(a) != nc(b) for a, b in zip(p.parts, rp, strict=False)):
        return None
    return None if ".." in (rel := p.parts[len(rp) :]) else "/".join(rel)


def _current_yaml_keys(norm_root: Path, dirs: list[str]) -> set[str] | None:
    keys = [_relative_yaml_key(p, norm_root) for p in _iter_yaml_files(norm_root, dirs)]
    return None if None in keys else {k for k in keys if k is not None}


def _recorded_yaml_keys(paths: object, norm_root: Path) -> set[str] | None:
    if not isinstance(paths, Mapping):
        return None
    out = {k for r in paths if isinstance(r, str) and (k := _relative_yaml_key(Path(r), norm_root))}
    return out if len(out) == len(paths) else None


def _path_confined_to_root(path_value: object, resolved_root: Path) -> bool:
    if not isinstance(path_value, str) or not path_value:
        return False
    try:
        cleaned = _strip_windows_extended_prefix(path_value)
        candidate = join_project_path(resolved_root, cleaned)
        if candidate is None:
            return False
        resolved_candidate = Path(
            _strip_windows_extended_prefix(str(candidate.resolve(strict=False)))
        )
        norm_root = Path(_strip_windows_extended_prefix(str(resolved_root)))
        return resolved_candidate.is_relative_to(norm_root)
    except (OSError, ValueError, RuntimeError):
        return False


def _relative_subdir_confined_to_root(subdir: str, resolved_root: Path) -> bool:
    try:
        rel = Path(subdir)
        named = join_project_path(resolved_root, subdir)
        if not subdir.strip() or not named or rel.anchor or ".." in rel.parts:
            return False
        norm_root = Path(_strip_windows_extended_prefix(str(resolved_root.resolve())))
        resolved_target = Path(
            _strip_windows_extended_prefix(str((norm_root / rel).resolve(strict=False)))
        )
        return resolved_target.is_relative_to(norm_root)
    except (OSError, ValueError, RuntimeError):
        return False


def _confine_configured_subdir(base_dir: Path, rel_dir: str, kind: str) -> Path:
    """Resolve a configured rule/test subdirectory and fail closed if it escapes `base_dir`."""
    rel = Path(rel_dir)
    named = join_project_path(base_dir, rel_dir)
    if not rel_dir.strip() or not named or rel.anchor or ".." in rel.parts:
        raise ValueError(f"Configured {kind} directory escapes project root: {rel_dir!r}")
    norm_base = Path(_strip_windows_extended_prefix(str(base_dir.resolve())))
    resolved_target = Path(
        _strip_windows_extended_prefix(str((norm_base / rel).resolve(strict=False)))
    )
    if not resolved_target.is_relative_to(norm_base):
        raise ValueError(f"Configured {kind} directory escapes project root: {rel_dir!r}")
    return resolved_target


_MAX_CONFINED_YAML_BYTES = 16 * 1024 * 1024
_MAX_CONFINED_PROJECT_CACHE_BYTES = 64 * 1024 * 1024


def _load_confined_yaml_dict(root_dir: Path, path: Path) -> tuple[dict[str, object], int]:
    """Read and stat a YAML file via anchored, no-follow confinement under `root_dir`."""
    from tensor_grep.cli import ast_workflows
    from tensor_grep.io.confined import read_confined, stat_confined

    norm_root = Path(_strip_windows_extended_prefix(str(root_dir.resolve())))
    norm_path = Path(_strip_windows_extended_prefix(str(path)))
    try:
        st = stat_confined(norm_root, norm_path)
        raw_bytes = read_confined(norm_root, norm_path, _MAX_CONFINED_YAML_BYTES)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"Configured rule/test file failed confined read under project root: {path}"
        ) from exc
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Invalid UTF-8 in YAML file {path}: {exc}") from exc
    return ast_workflows._parse_yaml_dict_text(text, norm_path), st.st_mtime_ns


def _validate_cached_yaml_entries(entries: object, digests: object, root_dir: Path) -> bool:
    if not isinstance(entries, dict) or not isinstance(digests, dict):
        return False
    if set(digests) != set(entries):
        return False

    from tensor_grep.io.confined import read_confined, stat_confined

    norm_root = Path(_strip_windows_extended_prefix(str(root_dir.resolve())))
    for entry_path, recorded_mtime in entries.items():
        expected_digest = digests.get(entry_path)
        if (
            not isinstance(entry_path, str)
            or not isinstance(expected_digest, str)
            or isinstance(recorded_mtime, bool)
            or not _path_confined_to_root(entry_path, root_dir)
        ):
            return False
        try:
            recorded_mtime_ns = int(recorded_mtime)
            raw_candidate = Path(_strip_windows_extended_prefix(entry_path))
            candidate = raw_candidate if raw_candidate.is_absolute() else norm_root / raw_candidate
            norm_path = norm_root / candidate.relative_to(norm_root)
            if stat_confined(norm_root, norm_path).st_mtime_ns != recorded_mtime_ns:
                return False
            raw_bytes = read_confined(norm_root, norm_path, _MAX_CONFINED_YAML_BYTES)
            if hashlib.sha256(raw_bytes).hexdigest() != expected_digest:
                return False
        except (OSError, ValueError, TypeError):
            return False
    return True


def _load_ast_project_data(
    config_path: str | None,
) -> tuple[dict[str, Any], list[dict[str, str]], list[str], list[dict[str, Any]], dict[str, Any]]:
    """
    Load project config, rule specs, test files, and candidate files.
    Uses a unified JSON cache for maximum speed with robust invalidation.
    """
    from tensor_grep.cli import ast_workflows

    resolved_config = Path(
        _strip_windows_extended_prefix(str(Path(config_path or "sgconfig.yml").resolve()))
    )
    if not resolved_config.exists():
        raise FileNotFoundError(
            f"Config file {resolved_config} not found. Use `tg new` to create one."
        )

    root_dir = resolved_config.parent
    cache_dir = ast_workflows._get_cache_dir(root_dir)
    cache_file = _ast_project_cache_path(resolved_config, cache_dir)

    # Check unified cache via anchored no-follow read/stat (refuse symlink/junction swap)
    if (
        cache_file.exists()
        and not cache_file.is_symlink()
        and _path_confined_to_root(str(cache_file), root_dir)
    ):
        try:
            from tensor_grep.io.confined import read_confined, stat_confined

            cache_mtime_ns = stat_confined(root_dir, cache_file).st_mtime_ns

            # Validation 1: Config file itself + HMAC authentication
            if cache_mtime_ns >= os.stat(resolved_config).st_mtime_ns:
                cached_bytes = read_confined(
                    root_dir, cache_file, _MAX_CONFINED_PROJECT_CACHE_BYTES
                )
                cached_data = json.loads(cached_bytes.decode("utf-8"))
                still_valid = _verify_authenticated_project_cache(cached_data, root_dir)
                validation = cached_data.get("validation_metadata", {}) if still_valid else {}
                if still_valid and not isinstance(validation, dict):
                    still_valid = False
                cached_rule_dirs: list[str] = []
                cached_test_dirs: list[str] = []
                cached_language = "python"

                # Validation 1a (M16/F3): reject legacy-schema caches. Their
                # rule_specs lack composite members and severity/message even
                # when mtime-fresh; treat as a cache miss and rebuild from
                # source (same gate as the Rust writer, which owns this file).
                if still_valid and (
                    cached_data.get("cache_schema_version")
                    != ast_workflows._PROJECT_DATA_CACHE_SCHEMA_VERSION
                ):
                    still_valid = False

                if still_valid:
                    cached_cfg_path = cached_data.get("config_path")
                    try:
                        resolved_cached_path = (
                            Path(
                                _strip_windows_extended_prefix(str(Path(cached_cfg_path).resolve()))
                            )
                            if isinstance(cached_cfg_path, str) and cached_cfg_path
                            else None
                        )
                    except (OSError, ValueError, TypeError):
                        resolved_cached_path = None
                    if resolved_cached_path is None or os.path.normcase(
                        str(resolved_cached_path)
                    ) != os.path.normcase(str(resolved_config)):
                        still_valid = False

                if still_valid:
                    current_sha256 = hashlib.sha256(resolved_config.read_bytes()).hexdigest()
                    if cached_data.get("config_sha256") != current_sha256:
                        still_valid = False

                if still_valid:
                    cached_project_cfg = cached_data.get("project_cfg")
                    if not isinstance(cached_project_cfg, dict):
                        still_valid = False
                    else:
                        raw_cfg = ast_workflows._load_yaml_dict(resolved_config)
                        current_rule_dirs = ast_workflows._normalize_string_list(
                            raw_cfg.get("ruleDirs"), ["rules"]
                        )
                        current_test_dirs = ast_workflows._normalize_string_list(
                            raw_cfg.get("testDirs"), ["tests"]
                        )
                        current_language = normalize_ast_language(
                            raw_cfg.get("language") or "python"
                        )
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
                        cached_language = normalize_ast_language(
                            cached_project_cfg.get("language") or "python"
                        )
                        if (
                            cached_rule_dirs != current_rule_dirs
                            or cached_test_dirs != current_test_dirs
                            or cached_language != current_language
                            or not all(
                                _relative_subdir_confined_to_root(rd, root_dir)
                                for rd in cached_rule_dirs
                            )
                            or not all(
                                _relative_subdir_confined_to_root(td, root_dir)
                                for td in cached_test_dirs
                            )
                        ):
                            still_valid = False

                if still_valid:
                    # Validation 2 & 3: Rule and test files (confined, exact mtime + SHA-256)
                    still_valid = _validate_cached_yaml_entries(
                        validation.get("rule_files", {}),
                        validation.get("rule_file_sha256", {}),
                        root_dir,
                    ) and _validate_cached_yaml_entries(
                        validation.get("test_files", {}),
                        validation.get("test_file_sha256", {}),
                        root_dir,
                    )

                if still_valid:
                    nr = Path(_strip_windows_extended_prefix(str(root_dir.resolve())))
                    rr = _recorded_yaml_keys(validation.get("rule_files", {}), nr)
                    rt = _recorded_yaml_keys(validation.get("test_files", {}), nr)
                    cr = _current_yaml_keys(nr, cached_rule_dirs)
                    ct = _current_yaml_keys(nr, cached_test_dirs)
                    if rr is None or rt is None or rr != cr or rt != ct:
                        still_valid = False

                if still_valid:
                    # Validation 4: Traversed directory mtimes (tree-wide, confined to root_dir)
                    tree_dirs = validation.get("tree_dirs", {})
                    if not isinstance(tree_dirs, dict):
                        still_valid = False
                    else:
                        for td_str, td_mtime in tree_dirs.items():
                            if not _path_confined_to_root(td_str, root_dir):
                                still_valid = False
                                break
                            try:
                                if os.stat(td_str).st_mtime_ns != int(td_mtime):
                                    still_valid = False
                                    break
                            except (OSError, ValueError, TypeError):
                                still_valid = False
                                break

                if still_valid:
                    # Validation 5: Rule/Test directory mtimes (explicit config)
                    for rd in cached_rule_dirs:
                        rd_path = os.path.join(str(root_dir), rd)
                        try:
                            if os.stat(rd_path).st_mtime_ns > cache_mtime_ns:
                                still_valid = False
                                break
                        except OSError:
                            pass
                    if still_valid:
                        for td in cached_test_dirs:
                            td_path = os.path.join(str(root_dir), td)
                            try:
                                if os.stat(td_path).st_mtime_ns > cache_mtime_ns:
                                    still_valid = False
                                    break
                            except OSError:
                                pass

                if still_valid:
                    cached_candidates = cached_data.get("candidate_files", [])
                    cached_tests = cached_data.get("test_data", [])
                    cached_rules = cached_data.get("rule_specs")
                    cached_hints = cached_data.get("orchestration_hints", {})
                    if (
                        not isinstance(cached_rules, list)
                        or not isinstance(cached_candidates, list)
                        or not isinstance(cached_tests, list)
                        or not isinstance(cached_hints, dict)
                        or not all(_path_confined_to_root(c, root_dir) for c in cached_candidates)
                        or not all(
                            isinstance(td, dict)
                            and (
                                "file" not in td or _path_confined_to_root(td.get("file"), root_dir)
                            )
                            for td in cached_tests
                        )
                    ):
                        still_valid = False

                if still_valid:
                    normalized_project_cfg: dict[str, Any] = {
                        "config_path": resolved_config,
                        "root_dir": root_dir,
                        "rule_dirs": cached_rule_dirs,
                        "test_dirs": cached_test_dirs,
                        "language": cached_language,
                    }
                    return (
                        normalized_project_cfg,
                        cached_data["rule_specs"],
                        [_strip_windows_extended_prefix(c) for c in cached_candidates],
                        cached_data.get("test_data", []),
                        cached_data.get("orchestration_hints", {}),
                    )
        except (OSError, json.JSONDecodeError, KeyError):
            pass

    # Cache miss: load project config
    raw_cfg = ast_workflows._load_yaml_dict(resolved_config)
    rule_dirs = ast_workflows._normalize_string_list(raw_cfg.get("ruleDirs"), ["rules"])
    test_dirs = ast_workflows._normalize_string_list(raw_cfg.get("testDirs"), ["tests"])
    for rd in rule_dirs:
        _confine_configured_subdir(root_dir, rd, "rule")
    for td in test_dirs:
        _confine_configured_subdir(root_dir, td, "test")
    project_cfg: dict[str, Any] = {
        "config_path": str(resolved_config),
        "root_dir": str(root_dir),
        "rule_dirs": rule_dirs,
        "test_dirs": test_dirs,
        "language": normalize_ast_language(raw_cfg.get("language") or "python"),
    }

    # Load rule specs and track files
    rule_specs, _rule_files_meta = _load_rule_specs_and_meta(project_cfg)

    # Load test data and track files
    test_data, _test_files_meta = _load_test_data_and_meta(project_cfg)

    from tensor_grep.core.config import SearchConfig
    from tensor_grep.io.directory_scanner import DirectoryScanner, format_scanner_incompleteness

    scanner = DirectoryScanner(
        SearchConfig(ast=True, ast_prefer_native=True, lang=cast(str, project_cfg["language"]))
    )
    candidate_files, _, _ = _collect_candidate_files(scanner, [str(root_dir)])
    if (inc := format_scanner_incompleteness(scanner, strict_attributes=False)) is not None:
        project_cfg["scanner_incompleteness"] = inc
        if getattr(scanner, "unreadable_path_count", 0):
            project_cfg["scanner_unreadable_paths"] = {
                "count": int(scanner.unreadable_path_count),
                "sample": list(getattr(scanner, "unreadable_path_sample", [])),
            }
    orchestration_hints = _precompute_orchestration_hints(project_cfg, rule_specs, test_data)

    # Note: Python no longer saves to the unified cache.
    # Rust is the canonical owner and authoritative writer of project_data_v6.json.
    # Python remains a compatibility reader for sidecar/editor-plane tasks.

    # Ensure internal use gets Path objects
    project_cfg["config_path"] = resolved_config
    project_cfg["root_dir"] = root_dir
    return project_cfg, rule_specs, candidate_files, test_data, orchestration_hints


def _precompute_orchestration_hints(
    project_cfg: dict[str, Any], rule_specs: list[dict[str, str]], test_data: list[dict[str, Any]]
) -> dict[str, Any]:
    """
    Precompute backend selection and wrapper batching hints to avoid repeated work on cache hits.
    """
    backend_hints = {}

    for rule in rule_specs:
        # M16 F3: composite-aware — a rule whose members need the ast-grep
        # wrapper must never be hinted to a backend that serves only the first
        # member (e.g. bare `alpha` -> native, which cannot serve `alpha(1)`).
        backend_name = _select_ast_backend_name_for_rule(rule, project_cfg["language"])
        backend_hints[rule["id"]] = backend_name

    return {
        "backend_hints": backend_hints,
    }


def _pattern_is_native_shaped(pattern: str) -> bool:
    """Shape-only native-query check (M16 F3): a bare identifier or a
    parenthesised s-expression is native-shaped; anything else (ast-grep DSL,
    metavariables, calls like `alpha(1)`) needs the ast-grep wrapper.
    Language/availability are deliberately NOT consulted here."""
    from tensor_grep.cli import ast_workflows

    stripped = pattern.strip()
    if not stripped:
        return False
    if stripped.startswith("("):
        return True
    if ast_workflows._SUPPORTED_NATIVE_PATTERN_RE is None:
        ast_workflows._SUPPORTED_NATIVE_PATTERN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
    return bool(ast_workflows._SUPPORTED_NATIVE_PATTERN_RE.fullmatch(stripped))


def _rule_needs_ast_grep_wrapper(rule: Mapping[str, object]) -> bool:
    """M16 F3: True when a rule has MULTIPLE member patterns and ANY member is
    not native-shaped. A composite rule must never be routed through a backend
    that only serves its first member (e.g. a bare `alpha` first member routed
    to tree-sitter native, which cannot serve a DSL member like `alpha(1)`).
    Single-pattern rules keep the legacy single-pattern routing."""
    members = _rule_member_patterns(rule)
    return len(members) > 1 and any(not _pattern_is_native_shaped(m) for m in members)


def _select_ast_backend_name_for_rule(rule: Mapping[str, object], language: str) -> str:
    """Composite-aware backend NAME (M16 F3): a composite with any non-native
    member always names the ast-grep wrapper; an all-native composite is served
    by the same backend as its first member; single-pattern rules keep the
    legacy `_select_ast_backend_name_for_pattern` decision."""
    if _rule_needs_ast_grep_wrapper(rule):
        return "AstGrepWrapperBackend"
    return _select_ast_backend_name_for_pattern(_rule_member_patterns(rule)[0], language)


def _select_ast_backend_name_for_pattern(pattern: str, language: str) -> str:
    """
    Lightweight backend selection logic that doesn't instantiate anything.
    """
    from tensor_grep.cli import ast_workflows

    if ast_workflows._SUPPORTED_NATIVE_PATTERN_RE is None:
        ast_workflows._SUPPORTED_NATIVE_PATTERN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

    stripped_pattern = pattern.strip()
    supports_native_pattern = bool(
        stripped_pattern
        and (
            stripped_pattern.startswith("(")
            or ast_workflows._SUPPORTED_NATIVE_PATTERN_RE.fullmatch(stripped_pattern)
        )
    )
    return (
        "AstBackend"
        if supports_native_pattern and is_native_ast_language(language)
        else "AstGrepWrapperBackend"
    )


def _load_rule_specs_and_meta(
    project_cfg: dict[str, Any],
) -> tuple[list[dict[str, str]], dict[str, int]]:
    from tensor_grep.cli import ast_workflows

    ast_workflows._get_yaml()

    root_dir = Path(project_cfg["root_dir"])
    rule_dirs = cast("list[str]", project_cfg["rule_dirs"])
    default_language = cast("str", project_cfg["language"])

    specs: list[dict[str, str]] = []
    meta: dict[str, int] = {}
    for rule_file in _iter_yaml_files(root_dir, rule_dirs):
        payload, mtime_ns = _load_confined_yaml_dict(root_dir, rule_file)
        meta[str(rule_file)] = mtime_ns

        raw_rules = payload.get("rules")
        if isinstance(raw_rules, list):
            for idx, item in enumerate(raw_rules):
                if not isinstance(item, dict):
                    continue
                member_patterns = _extract_rule_member_patterns(item)
                if not member_patterns:
                    _reject_constrained_rule(
                        item, str(item.get("id") or f"{rule_file.stem}-{idx + 1}")
                    )
                    continue
                spec = {
                    "id": str(item.get("id") or f"{rule_file.stem}-{idx + 1}"),
                    "pattern": member_patterns[0],
                    "language": normalize_ast_language(
                        item.get("language") or payload.get("language") or default_language
                    ),
                    "severity": str(item.get("severity") or payload.get("severity") or "warning"),
                    "message": str(item.get("message") or payload.get("message") or ""),
                }
                if len(member_patterns) > 1:
                    # M16: composite (multi-pattern any-of) rules carry ALL
                    # members; `pattern` stays the FIRST member so existing
                    # single-pattern consumers keep working.
                    spec["patterns"] = member_patterns  # type: ignore[assignment]
                specs.append(spec)
            continue

        member_patterns = _extract_rule_member_patterns(payload)
        if not member_patterns:
            _reject_constrained_rule(payload, str(payload.get("id") or rule_file.stem))
            continue
        spec = {
            "id": str(payload.get("id") or rule_file.stem),
            "pattern": member_patterns[0],
            "language": normalize_ast_language(payload.get("language") or default_language),
            "severity": str(payload.get("severity") or "warning"),
            "message": str(payload.get("message") or ""),
        }
        if len(member_patterns) > 1:
            # M16: composite members (see the rules-sequence branch above).
            spec["patterns"] = member_patterns  # type: ignore[assignment]
        specs.append(spec)

    return specs, meta


def _append_test_pattern_failure(
    linked_rule: object,
    rules_by_id: Mapping[str, Mapping[str, Any]],
    test_file: str,
    case_id: str,
    failures: list[str],
) -> bool:
    if isinstance(linked_rule, str) and linked_rule in rules_by_id:
        failure = f"{test_file}:{case_id}: rule {linked_rule} has an empty pattern"
    else:
        failure = f"{test_file}:{case_id}: missing pattern or ruleId"
    failures.append(failure)
    return True


def _load_test_data_and_meta(
    project_cfg: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    from tensor_grep.cli import ast_workflows

    ast_workflows._get_yaml()

    root_dir = Path(project_cfg["root_dir"])
    test_dirs = cast("list[str]", project_cfg["test_dirs"])

    test_data = []
    meta: dict[str, int] = {}
    for test_file in _iter_yaml_files(root_dir, test_dirs):
        payload, mtime_ns = _load_confined_yaml_dict(root_dir, test_file)
        meta[str(test_file)] = mtime_ns
        raw_cases = payload.get("tests")
        cases = (
            [case for case in raw_cases if isinstance(case, dict)]
            if isinstance(raw_cases, list)
            else [payload]
        )
        test_data.append({"file": str(test_file), "stem": test_file.stem, "cases": cases})
    return test_data, meta


def _iter_yaml_files(base_dir: Path, rel_dirs: list[str]) -> list[Path]:
    norm_base = Path(_strip_windows_extended_prefix(str(base_dir.resolve())))
    candidates: list[Path] = []
    for rel_dir in rel_dirs:
        target = _confine_configured_subdir(norm_base, rel_dir, "rule/test")
        if target.is_file() and target.suffix.lower() in {".yml", ".yaml"}:
            candidates.append(target)
            continue
        if not target.is_dir():
            continue
        for current_root, dirnames, filenames in os.walk(
            target, followlinks=False, onerror=_raise_walk_error
        ):
            current_root_path = Path(current_root)
            for dirname in list(dirnames):
                sub_path = current_root_path / dirname
                resolved_sub = Path(
                    _strip_windows_extended_prefix(str(sub_path.resolve(strict=False)))
                )
                if not resolved_sub.is_relative_to(norm_base):
                    raise ValueError(
                        f"Configured rule/test subdirectory escapes project root: {sub_path}"
                    )
            for filename in filenames:
                if not filename.lower().endswith((".yml", ".yaml")):
                    continue
                file_path = current_root_path / filename
                resolved_str = _strip_windows_extended_prefix(str(file_path.resolve(strict=False)))
                if not Path(resolved_str).is_relative_to(norm_base):
                    raise ValueError(f"Configured rule/test file escapes project root: {file_path}")
                raw_norm = os.path.normpath(_strip_windows_extended_prefix(str(file_path)))
                candidates.append(Path(raw_norm))
    return [Path(p) for p in sorted({str(p) for p in candidates})]


def _reject_constrained_rule(rule_data: dict[str, object], rule_id: str) -> None:
    def _fail(msg: str) -> None:
        raise ValueError(f"Rule '{rule_id}' uses unsupported constraints {msg}")

    if "constraints" in rule_data:
        _fail(": ['constraints']")
    if "pattern" in rule_data and "rule" in rule_data:
        _fail("combining pattern with rule")
    node = rule_data.get("rule")
    if not isinstance(node, dict):
        return
    for key_name in ("pattern", "any"):
        if key_name in node and (extra := sorted(str(k) for k in node if k != key_name)):
            _fail(f"alongside rule.{key_name}: {extra}")
    if "pattern" in node and not isinstance(node["pattern"], str):
        _fail(f"inside rule.pattern: {type(node['pattern']).__name__}")
    if "any" not in node:
        return
    any_members = node.get("any")
    if not isinstance(any_members, list) or not any_members:
        _fail("inside rule.any: ['empty or non-list']")
    else:
        for member in any_members:
            if not isinstance(member, dict):
                _fail(f"inside rule.any: {type(member).__name__}")
            key = "pattern" if "pattern" in member else ("rule" if "rule" in member else None)
            if key is None:
                _fail(f"inside rule.any: {sorted(str(k) for k in member)}")
            if member_extra := sorted(str(k) for k in member if k != key):
                _fail(f"inside rule.any: {member_extra}")
            if key == "rule":
                inner_rule = member.get("rule")
                if not isinstance(inner_rule, dict):
                    _fail(f"inside rule.any.rule: {type(inner_rule).__name__}")
                inner_extra = sorted(str(k) for k in inner_rule if k != "pattern")
                if inner_extra or "pattern" not in inner_rule:
                    _fail(f"inside rule.any.rule: {inner_extra or ['missing pattern']}")
                if not isinstance(inner_rule["pattern"], str) or not inner_rule["pattern"].strip():
                    _fail("inside rule.any.rule: ['empty pattern']")
            elif not isinstance(member["pattern"], str) or not member["pattern"].strip():
                _fail("inside rule.any: ['empty pattern']")


def _extract_rule_member_patterns(rule_data: dict[str, object]) -> list[str] | None:
    """Extract flat pattern, rule.pattern, or rule.any (mirrors Rust twin)."""
    if "constraints" in rule_data or ("pattern" in rule_data and "rule" in rule_data):
        return None
    direct = rule_data.get("pattern")
    if isinstance(direct, str) and direct.strip():
        return [direct.strip()]
    if isinstance(direct, list):
        members = [item.strip() for item in direct if isinstance(item, str) and item.strip()]
        return members if members and len(members) == len(direct) else None
    rule_node = rule_data.get("rule")
    if not isinstance(rule_node, dict):
        return None
    nested = rule_node.get("pattern")
    if isinstance(nested, str) and nested.strip():
        return [nested.strip()] if set(rule_node.keys()) <= {"pattern"} else None
    any_members = rule_node.get("any")
    if not isinstance(any_members, list) or not any_members or set(rule_node.keys()) > {"any"}:
        return None
    members = []
    for member in any_members:
        if not isinstance(member, dict):
            return None
        keys = set(member.keys())
        if keys == {"pattern"}:
            member_pattern: object = member.get("pattern")
        elif keys == {"rule"}:
            inner_rule = member.get("rule")
            if not isinstance(inner_rule, dict) or set(inner_rule.keys()) != {"pattern"}:
                return None
            member_pattern = inner_rule.get("pattern")
        else:
            return None
        if not isinstance(member_pattern, str) or not member_pattern.strip():
            return None
        members.append(member_pattern.strip())
    return members or None


def _empty_rule_ids(project_cfg: dict[str, Any]) -> set[str]:
    root_dir = Path(project_cfg["root_dir"])
    rule_dirs = cast("list[str]", project_cfg["rule_dirs"])
    empty_ids: set[str] = set()

    for rule_file in _iter_yaml_files(root_dir, rule_dirs):
        payload, _ = _load_confined_yaml_dict(root_dir, rule_file)
        raw_rules = payload.get("rules")
        items = raw_rules if isinstance(raw_rules, list) else [payload]
        for idx, item in enumerate(items):
            if not isinstance(item, dict) or _extract_rule_member_patterns(item) is not None:
                continue
            raw_pattern = item.get("pattern")
            rule_node = item.get("rule")
            if raw_pattern is None and isinstance(rule_node, dict):
                raw_pattern = rule_node.get("pattern")
            if not isinstance(raw_pattern, str) or raw_pattern.strip():
                continue
            rule_id = str(
                item.get("id") or (f"{rule_file.stem}-{idx + 1}" if raw_rules else rule_file.stem)
            )
            empty_ids.add(rule_id)
    return empty_ids


def _load_test_rule_index(
    project_cfg: dict[str, Any], rules: list[dict[str, Any]]
) -> dict[str, dict[str, Any]] | None:
    rule_index = {rule["id"]: rule for rule in rules}
    for rule_id in _empty_rule_ids(project_cfg):
        rule_index.setdefault(
            rule_id,
            {"id": rule_id, "pattern": "", "language": project_cfg["language"]},
        )
    if not rule_index:
        print("Error: No valid rules found in configured rule directories.", file=sys.stderr)
        return None
    return rule_index


def _rule_member_patterns(rule: Mapping[str, object]) -> list[str]:
    """Return rule member patterns (composite `patterns` or single `pattern`)."""
    patterns = rule.get("patterns")
    if isinstance(patterns, list) and patterns:
        return [str(pattern) for pattern in patterns]
    return [str(rule["pattern"])]


def _match_node_identity(
    match: MatchLine, fallback_file: str | None = None
) -> tuple[str, int, int]:
    """Composite-rule dedupe key: (file, start_byte, end_byte), else (file, -1, line)."""
    file_path = match.file or fallback_file or ""
    if match.start_byte is not None and match.end_byte is not None:
        return (file_path, match.start_byte, match.end_byte)
    return (file_path, -1, match.line_number)


def _suffix_for_language(language: str) -> str:
    from tensor_grep.cli import ast_workflows

    return ast_workflows._SUFFIX_CACHE.get(language.lower(), ".py")


def _collect_candidate_files(
    scanner: DirectoryScanner, paths: list[str]
) -> tuple[list[str], set[str], set[str]]:
    ordered = []
    seen = set()
    tree_dirs = set()
    for p in paths:
        base_path = Path(p).resolve()
        for current_file in scanner.walk(p):
            if current_file not in seen:
                seen.add(current_file)
                ordered.append(current_file)
            if base_path.is_file():
                continue
            current_path = Path(current_file).resolve()
            try:
                current_path.relative_to(base_path)
            except ValueError:
                continue
            for parent in current_path.parents:
                tree_dirs.add(str(parent))
                if parent == base_path:
                    break
    return ordered, seen, tree_dirs


def _batch_search_snippets(
    backend: object,
    *,
    temp_dir_path: Path,
    case_cfg: SearchConfig,
    pattern: str,
    language: str,
    snippets: list[str],
    snippet_cache: dict[tuple[str, str], str],
) -> list[bool]:
    """
    Batch search snippets by writing them to disk once and using search_many.
    Works for both native and wrapper backends.
    """
    from tensor_grep.cli import ast_workflows

    if not snippets:
        return []

    suffix = _suffix_for_language(language)
    snippet_paths: list[str] = []

    # Use unique snippet names with uuid for maximum collision robustness
    for snippet in snippets:
        cache_key = (snippet, language)
        if cache_key in snippet_cache:
            snippet_paths.append(snippet_cache[cache_key])
            continue

        # Write unique snippet with uuid for maximum collision robustness.
        # H2 (#859 class ratchet): `temp_dir_path` is a caller-supplied PARAMETER, not created
        # inside this function -- unlike the sanctioned self-contained-temp-artifact shape
        # elsewhere in this codebase, confinement cannot be statically proven from a parameter
        # alone, so this must route through the anchored helper rather than a raw write_text
        # (which follows a destination symlink).
        snippet_path = temp_dir_path / f"snip_{uuid4().hex}{suffix}"
        atomic_write_bytes(snippet_path, snippet.encode("utf-8"))
        path_str = str(snippet_path)
        snippet_cache[cache_key] = path_str
        snippet_paths.append(path_str)

    # Use explicit paths to avoid DirectoryScanner overhead inside the backend
    result = cast(Any, backend).search_many(snippet_paths, pattern, config=case_cfg)

    # Resolve matches against the written paths. We use fast string normalization.
    matched_paths = {ast_workflows._fast_norm(p) for p in result.matched_file_paths}
    matched_paths.update(
        ast_workflows._fast_norm(match.file) for match in result.matches if match.file
    )

    return [ast_workflows._fast_norm(p) in matched_paths for p in snippet_paths]


def _describe_ast_backend_mode(backend_name: str) -> str:
    if backend_name == "AstBackend":
        return "native AST matching"
    if backend_name == "AstGrepWrapperBackend":
        return "ast-grep structural matching"
    return backend_name


def _describe_ast_backend_modes(backend_names: set[str]) -> str:
    if not backend_names:
        return "adaptive AST routing"
    if len(backend_names) == 1:
        return _describe_ast_backend_mode(next(iter(backend_names)))
    return "adaptive AST routing"


def _inject_run_json_fields(json_str: str, mode: str) -> str:
    """Ensure every ``tg run --json`` payload carries a consistent envelope.

    Four distinct output shapes exist in ``run_command``:
      - ``"search"``       - plain AST search result (total_matches present)
      - ``"rewrite-plan"`` - preview of pending edits (total_matches absent in some paths)
      - ``"apply"``        - applied-edit result (total_matches absent in some paths)
      - ``"stdin"``        - search over piped stdin input

    This helper is called on *all four* paths to guarantee that
    ``version``, ``schema_version``, ``mode``, and ``total_matches``
    are **always** present as top-level keys so consumers can key on them
    without a KeyError.  Existing keys are **never** renamed or removed;
    only missing keys are backfilled.

    M3: batch-rewrite payloads (mode ``"rewrite-plan"`` / ``"apply"``) come from
    ``execute_rewrite_plan_json`` / ``execute_rewrite_apply_json`` in
    ``mcp_server.py`` and may lack ``mode`` and ``total_matches``.
    """
    try:
        payload = json.loads(json_str)
    except (json.JSONDecodeError, ValueError):
        return json_str
    if not isinstance(payload, dict):
        return json_str
    payload.setdefault("version", 1)
    payload.setdefault("schema_version", 1)
    payload.setdefault("mode", mode)
    payload.setdefault("total_matches", 0)
    return json.dumps(payload)


def _safe_stdout_line(text: str) -> None:
    if _terminal_output.stdout_is_tty(sys.stdout):
        text = _terminal_output.sanitize_terminal_controls(text)
    try:
        print(text)
    except UnicodeEncodeError:
        payload = f"{text}\n".encode("utf-8", errors="replace")
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            buffer.write(payload)
            flush = getattr(buffer, "flush", None)
            if callable(flush):
                flush()
            return
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        escaped_text = f"{text}\n".encode(encoding, errors="backslashreplace").decode(
            encoding, errors="ignore"
        )
        sys.stdout.write(escaped_text)
        flush = getattr(sys.stdout, "flush", None)
        if callable(flush):
            flush()


def _warn_windows_single_quote_pattern(pattern: str) -> None:
    if os.name != "nt":
        return
    stripped = pattern.strip()
    if len(stripped) >= 2 and stripped.startswith("'") and stripped.endswith("'"):
        print(
            "No AST matches found. cmd.exe treats single quotes literally; use double quotes "
            "in cmd.exe or run this pattern from PowerShell/Git Bash where single quotes quote "
            "literal text.",
            file=sys.stderr,
        )


# static idiom catalog for zero-match `tg run` remediation. Deliberately NOT a
# "did-you-mean X" correction against the user's actual pattern -- a guessed correction could
# be actively wrong and mislead the caller (AGENTS.md's Backend Fail-Closed / honest-empty
# discipline); a static shape catalog can never be wrong, only unhelpful.
_AST_RUN_REMEDIATION_IDIOMS: tuple[str, ...] = (
    "def $NAME($$$ARGS): $$$BODY",
    "def $NAME($$$ARGS) -> $RET: $$$BODY",
    "function $NAME($$$) { $$$ }",
)

_PYTHON_RETURN_TYPE_ADVISORY_HINT = (
    "Typed Python functions (`def ... -> ...:`) were found that did not match this pattern; "
    "pass `--selector function_definition` or use `def $NAME($$$ARGS) -> $RET: $$$BODY` "
    "to match return-annotated definitions."
)

_MAX_ADVISORY_FILES = 64
_MAX_ADVISORY_SECONDS = 0.25
_MAX_ADVISORY_FILE_BYTES = 256 * 1024


def _extract_python_def_target_name(pattern: str) -> str | None:
    match = re.search(r"\bdef\s+(\$[A-Za-z0-9_$]*|[A-Za-z_][A-Za-z0-9_]*)", pattern)
    if match is None:
        return None
    name = match.group(1)
    return None if name.startswith("$") else name


def _source_has_unmatched_typed_def(
    source: str, matched_lines: set[int], target_name: str | None = None
) -> bool:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if target_name is not None and node.name != target_name:
                continue
            if node.returns is not None and node.lineno not in matched_lines:
                return True
    return False


def _collect_python_return_type_advisory_hints(
    *,
    pattern: str,
    lang: str | None,
    selector: str | None,
    result: SearchResult,
    search_path: str,
    stdin: bool = False,
    stdin_input: str | None = None,
    cfg: SearchConfig | None = None,
    candidate_files: list[str] | None = None,
) -> list[str]:
    deadline = time.monotonic() + _MAX_ADVISORY_SECONDS
    if not lang or lang.strip().lower() not in {"py", "python"}:
        return []
    if "->" in pattern or not re.search(r"\bdef\b", pattern):
        return []
    if selector == "function_definition" or result.result_incomplete:
        return []

    target_name = _extract_python_def_target_name(pattern)

    if stdin:
        if len(stdin_input or "") > _MAX_ADVISORY_FILE_BYTES:
            return []
        matched_lines = {m.line_number for m in result.matches}
        if _source_has_unmatched_typed_def(stdin_input or "", matched_lines, target_name):
            return [_PYTHON_RETURN_TYPE_ADVISORY_HINT]
        return []

    matched_lines_by_file: dict[str, set[int]] = {}
    for file, run in groupby(result.matches, key=lambda m: m.file):  # one resolve per run
        if time.monotonic() >= deadline:
            return []
        if file:
            norm = os.path.normcase(os.path.abspath(file))
            matched_lines_by_file.setdefault(norm, set()).update(m.line_number for m in run)

    def _iter_advisory_files() -> Iterator[str]:
        yield from result.matched_file_paths
        yield from dict.fromkeys(m.file for m in result.matches if m.file)
        if candidate_files is not None:
            yield from candidate_files
            return
        target = Path(search_path)
        if target.is_file():
            yield str(target)
        elif target.is_dir() and cfg is not None:
            from tensor_grep.io.directory_scanner import DirectoryScanner

            yield from DirectoryScanner(cfg).walk(search_path)

    explicit_file = Path(search_path).is_file()
    seen: set[str] = set()
    inspected = 0
    for file_path in _iter_advisory_files():
        if inspected >= _MAX_ADVISORY_FILES or time.monotonic() >= deadline:
            break
        norm = os.path.normcase(os.path.abspath(file_path))
        if norm in seen:
            continue
        seen.add(norm)
        if not explicit_file and Path(file_path).suffix.lower() not in {".py", ".pyi"}:
            continue
        inspected += 1
        try:
            path_obj = Path(file_path)
            if path_obj.stat().st_size > _MAX_ADVISORY_FILE_BYTES:
                continue
            source = path_obj.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _source_has_unmatched_typed_def(
            source, matched_lines_by_file.get(norm, set()), target_name
        ):
            return [_PYTHON_RETURN_TYPE_ADVISORY_HINT]
    return []


def _emit_ast_run_advisory_hints(hints: list[str]) -> None:
    for hint in hints:
        print(f"advisory_hints: {hint}", file=sys.stderr)


def _ast_run_remediation_lines(pattern: str, lang: str | None) -> list[str]:
    """Static/heuristic remediation lines for a zero-match ``tg run`` (scope: ``tg run`` only)."""
    lines = [
        "No AST matches found. Common idiom shapes: " + " | ".join(_AST_RUN_REMEDIATION_IDIOMS),
        "Run `tg ast-info` to list supported LANGUAGES.",
    ]
    if (lang and lang.strip().lower() in {"py", "python"}) or "def " in pattern:
        lines.append(
            "For Python functions with return annotations, try `def $NAME($$$ARGS) -> $RET: $$$BODY` "
            "or pass `--selector function_definition` to match any function definition."
        )
    if "$" not in pattern:
        lines.append(
            "The pattern has no metavariable ($) -- add one like $NAME to match "
            "structurally varying code."
        )
    if not lang:
        lines.append(
            "No --lang was passed -- pass --lang <language> to parse against the right grammar."
        )
    return lines


def _emit_ast_run_remediation(
    pattern: str,
    lang: str | None,
    *,
    json_payload: dict[str, Any] | None = None,
) -> None:
    """Emit static/heuristic remediation for a zero-match ``tg run``.

    SCOPE: ``tg run`` ONLY -- callers must never call this from ``scan_command``, where a
    0-finding scan is a clean pass (exit 0), not a failure state the way a 0-match ``tg run``
    search is. Text output modes pass ``json_payload=None`` and get the hint on STDERR (stdout
    stays clean/parseable); ``--json`` mode passes the payload dict about to be serialized and
    gets an ADDITIVE ``"remediation"`` key -- every existing envelope key
    (version/schema_version/mode/total_matches/...) is left untouched.
    """
    lines = _ast_run_remediation_lines(pattern, lang)
    if json_payload is not None:
        json_payload["remediation"] = {"hints": lines}
        return
    print("\n".join(lines), file=sys.stderr)


def _build_ast_run_search_payload(
    *,
    stdin: bool,
    backend_name: str,
    pattern: str,
    path: str,
    result: Any,
    lang: str | None,
    advisory_hints: list[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "version": 1,
        "schema_version": 1,
        "mode": "stdin" if stdin else "search",
        "routing_backend": backend_name,
        "routing_reason": "ast",
        "sidecar_used": False,
        "query": pattern,
        "path": path,
        "total_matches": result.total_matches,
        "matches": [
            {"file": match.file, "line": match.line_number, "text": match.text}
            for match in result.matches
        ],
    }
    if result.result_incomplete:
        payload.update(result_incomplete=True, incomplete_reason=result.incomplete_reason)
        if result.incomplete_reason_class is not None:
            payload["incomplete_reason_class"] = result.incomplete_reason_class
    if result.total_matches == 0 and not result.result_incomplete:
        _emit_ast_run_remediation(pattern, lang, json_payload=payload)
    if advisory_hints:
        payload["advisory_hints"] = list(advisory_hints)
    if result.skipped_files_note:
        payload["skipped_files_note"] = result.skipped_files_note
    return payload


def _emit_ast_run_incomplete(reason: str | None) -> None:
    from tensor_grep.cli.terminal_output import sanitize_terminal_controls

    detail = reason or "AST scan could not cover all requested paths"
    print(f"tg: AST run incomplete: {sanitize_terminal_controls(detail)}", file=sys.stderr)


def _emit_ast_run_search_results(
    *,
    json_mode: bool,
    files_with_matches: bool,
    stdin: bool,
    stdin_input: str | None,
    backend_name: str,
    pattern: str,
    search_path: str,
    result: SearchResult,
    lang: str | None,
    selector: str | None,
    cfg: SearchConfig,
    candidate_files: list[str] | None,
) -> int:
    advisory_hints = _collect_python_return_type_advisory_hints(
        pattern=pattern,
        lang=lang,
        selector=selector,
        result=result,
        search_path=search_path,
        stdin=stdin,
        stdin_input=stdin_input,
        cfg=cfg,
        candidate_files=candidate_files,
    )
    if json_mode:
        payload = _build_ast_run_search_payload(
            stdin=stdin,
            backend_name=backend_name,
            pattern=pattern,
            path=search_path,
            result=result,
            lang=lang,
            advisory_hints=advisory_hints,
        )
        _safe_stdout_line(json.dumps(payload))
        if result.total_matches == 0:
            if result.result_incomplete:
                return 2
            _warn_windows_single_quote_pattern(pattern)
            return 1
        return 2 if result.result_incomplete else 0

    if files_with_matches:
        seen_paths: set[str] = set()
        ordered_paths: list[str] = []
        for match in result.matches:
            if match.file and match.file not in seen_paths:
                seen_paths.add(match.file)
                ordered_paths.append(match.file)
        if not ordered_paths:
            for matched_path in result.matched_file_paths:
                if matched_path not in seen_paths:
                    seen_paths.add(matched_path)
                    ordered_paths.append(matched_path)
        for matched_path in ordered_paths:
            _safe_stdout_line(matched_path)
        if not ordered_paths:
            if result.result_incomplete:
                _emit_ast_run_incomplete(result.incomplete_reason)
                return 2
            _warn_windows_single_quote_pattern(pattern)
            _emit_ast_run_remediation(pattern, lang)
            _emit_ast_run_advisory_hints(advisory_hints)
            return 1
        if result.result_incomplete:
            _emit_ast_run_incomplete(result.incomplete_reason)
            return 2
        _emit_ast_run_advisory_hints(advisory_hints)
        return 0

    from tensor_grep.cli.formatters.ripgrep_fmt import RipgrepFormatter
    from tensor_grep.core.config import SearchConfig

    formatter = RipgrepFormatter(SearchConfig(with_filename=not stdin))  # as the native run
    _safe_stdout_line(formatter.format(result))
    if result.result_incomplete:
        _emit_ast_run_incomplete(result.incomplete_reason)
        return 2
    if result.total_matches == 0:
        _warn_windows_single_quote_pattern(pattern)
        _emit_ast_run_remediation(pattern, lang)
    _emit_ast_run_advisory_hints(advisory_hints)
    return 1 if result.total_matches == 0 else 0


def main_entry(argv: list[str] | None = None) -> None:
    from tensor_grep.cli import ast_workflows

    # Manual fast path for scan and test to avoid argparse overhead
    if argv and len(argv) >= 1:
        # Check for --help or -h anywhere in the arguments
        if "--help" in argv or "-h" in argv:
            # Fall through to argparse for help display
            pass
        elif argv[0] == "scan" and (
            len(argv) == 1 or (len(argv) == 3 and argv[1] in ("--config", "-c"))
        ):
            config = "sgconfig.yml"
            if len(argv) >= 3:
                config = argv[2]
            raise SystemExit(ast_workflows.scan_command(config=config))
        elif argv[0] == "test" and (
            len(argv) == 1 or (len(argv) == 3 and argv[1] in ("--config", "-c"))
        ):
            config = "sgconfig.yml"
            if len(argv) >= 3:
                config = argv[2]
            raise SystemExit(ast_workflows.test_command(config=config))

    import argparse

    parser = argparse.ArgumentParser(add_help=True, prog="tg")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run")
    run_parser.add_argument("positionals", nargs="*")
    run_parser.add_argument("--pattern", "-p", dest="pattern_option", default=None)
    run_parser.add_argument("--rewrite", "-r", default=None)
    run_parser.add_argument("--lang", "-l", default=None)
    run_parser.add_argument("--apply", action="store_true")
    run_parser.add_argument("--verify", action="store_true")
    run_parser.add_argument("--json", action="store_true")
    run_parser.add_argument("--checkpoint", action="store_true")
    run_parser.add_argument("--audit-manifest", default=None)
    run_parser.add_argument("--audit-signing-key", default=None)
    run_parser.add_argument("--lint-cmd", default=None)
    run_parser.add_argument("--test-cmd", default=None)
    run_parser.add_argument("--policy", default=None)
    run_parser.add_argument("--interactive", "-i", action="store_true")
    run_parser.add_argument("--filter", dest="filter_regex", default=None)
    run_parser.add_argument("--files-with-matches", action="store_true")
    run_parser.add_argument("--selector", default=None)
    run_parser.add_argument("--strictness", default=None)
    run_parser.add_argument("--stdin", action="store_true")
    run_parser.add_argument("--globs", action="append", default=None)
    run_parser.add_argument("--verbose", "-v", action="store_true")

    scan_parser = subparsers.add_parser("scan")
    scan_parser.add_argument("path", nargs="?", default=".")
    scan_parser.add_argument("--config", "-c", default="sgconfig.yml")
    scan_parser.add_argument("--ruleset", default=None)
    scan_parser.add_argument("--inline-rules", default=None)
    scan_parser.add_argument("--json", action="store_true")
    scan_parser.add_argument("--include-evidence-snippets", action="store_true")
    scan_parser.add_argument("--max-evidence-snippets-per-file", type=int, default=1)
    scan_parser.add_argument("--max-evidence-snippet-chars", type=int, default=120)
    scan_parser.add_argument("--glob", "-g", action="append", default=None)
    scan_parser.add_argument("--type", "-t", dest="file_type", action="append", default=None)
    scan_parser.add_argument("--max-depth", type=int, default=None)
    scan_parser.add_argument("--allow-broad-generated-scan", action="store_true")

    test_parser = subparsers.add_parser("test")
    test_parser.add_argument("--config", "-c", default="sgconfig.yml")

    new_parser = subparsers.add_parser("new")
    new_parser.add_argument("--config", "-c", default="sgconfig.yml")

    args = parser.parse_args(argv)
    if args.command == "run":
        positionals = list(args.positionals or [])
        if args.pattern_option is not None:
            if len(positionals) > 1:
                parser.error("run --pattern accepts at most one positional PATH argument")
            pattern = args.pattern_option
            path = positionals[0] if positionals else None
        else:
            if len(positionals) > 2:
                parser.error("run accepts at most PATTERN and PATH positionals")
            semantic = args.selector is not None or args.strictness is not None
            error = ast_workflows.lone_path_error(
                positionals, semantic_options=bool(semantic or args.stdin or args.globs)
            )
            if error:
                parser.error(error)
            pattern = positionals[0] if positionals else None
            path = positionals[1] if len(positionals) > 1 else None
        if not pattern:
            parser.error("run requires --pattern <PATTERN> or positional PATTERN")
        raise SystemExit(
            ast_workflows.run_command(
                pattern,
                path,
                rewrite=args.rewrite,
                lang=args.lang,
                apply=args.apply,
                verify=args.verify,
                json_mode=args.json,
                checkpoint=args.checkpoint,
                audit_manifest=args.audit_manifest,
                audit_signing_key=args.audit_signing_key,
                lint_cmd=args.lint_cmd,
                test_cmd=args.test_cmd,
                policy=args.policy,
                interactive=args.interactive,
                filter_regex=args.filter_regex,
                files_with_matches=args.files_with_matches,
                selector=args.selector,
                strictness=args.strictness,
                stdin=args.stdin,
                globs=args.globs,
                verbose=args.verbose,
            )
        )
    if args.command == "scan":
        raise SystemExit(
            ast_workflows.scan_command(
                config=args.config,
                ruleset=getattr(args, "ruleset", None),
                inline_rules=getattr(args, "inline_rules", None),
                path=getattr(args, "path", None),
                json_mode=getattr(args, "json", False),
                include_evidence=getattr(args, "include_evidence_snippets", False),
                max_evidence_snippets_per_file=getattr(args, "max_evidence_snippets_per_file", 1),
                max_evidence_snippet_chars=getattr(args, "max_evidence_snippet_chars", 120),
                glob=getattr(args, "glob", None),
                file_type=getattr(args, "file_type", None),
                max_depth=getattr(args, "max_depth", None),
                allow_broad_generated_scan=getattr(args, "allow_broad_generated_scan", False),
            )
        )
    if args.command == "test":
        raise SystemExit(ast_workflows.test_command(config=args.config))
    if args.command == "new":
        # 'new' is handled by the full Typer CLI for now as it's not perf-critical
        from tensor_grep.cli.main import main_entry as full_main_entry

        full_main_entry()
    raise SystemExit(2)


def ast_info_command(*, json_output: bool = False) -> None:
    """List supported AST language identifiers."""
    import typer

    from tensor_grep.backends.ast_backend import get_supported_languages

    languages = get_supported_languages()
    if json_output:
        typer.echo(json.dumps({"languages": languages}))
        return

    typer.echo("Supported AST Languages:")
    for lang in languages:
        typer.echo(f"- {lang}")
