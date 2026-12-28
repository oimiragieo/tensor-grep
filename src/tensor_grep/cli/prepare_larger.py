"""LARGER-style lazy lexical seeding and 1-2 hop ego-subgraph hydration for `tg prepare`."""

import hashlib
import hmac
import json
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from pathlib import Path
from typing import Any, cast

_LARGER_LAZY_MIN_FILES = 64
_LARGER_SEED_CAP = 16
_LARGER_EGO_MAX_FILES = 48
_LARGER_SEARCH_TIMEOUT_S = 1.5
_PROJECT_CONFIG_FILES = (
    "pyproject.toml",
    "tsconfig.json",
    "Cargo.toml",
    "package.json",
    "go.mod",
)


def build_config_meta(
    context_root: Path, cache_root: Path, max_bytes: int
) -> dict[str, dict[str, Any]]:
    from tensor_grep.cli import prepare_service as _prepare_service
    from tensor_grep.io.confined import read_confined

    roots = [context_root]
    if cache_root != context_root:
        roots.append(cache_root)
    meta: dict[str, dict[str, Any]] = {}
    for base in roots:
        for cfg_name in _PROJECT_CONFIG_FILES:
            cfg_path = base / cfg_name
            stat_key = _prepare_service._lstat_regular_file(cfg_path)
            if stat_key is None:
                continue
            key = str(cfg_path)
            if stat_key[2] > max_bytes:
                meta[key] = {
                    "mtime_ns": stat_key[0],
                    "ctime_ns": stat_key[1],
                    "size": stat_key[2],
                    "oversized": True,
                }
                continue
            try:
                content = read_confined(cache_root, cfg_path, max_bytes)
                digest = hashlib.sha256(content).hexdigest()
            except OSError:
                meta[key] = {"unreadable": True}
                continue
            meta[key] = {
                "mtime_ns": stat_key[0],
                "ctime_ns": stat_key[1],
                "size": stat_key[2],
                "sha256": digest,
            }
    return meta


def build_file_meta(
    file_paths: Iterable[str],
    *,
    cache_root: Path,
    max_bytes: int,
    deadline_monotonic: float | None = None,
) -> dict[str, dict[str, Any]] | None:
    from tensor_grep.cli import prepare_service as _prepare_service
    from tensor_grep.io.confined import read_confined

    meta: dict[str, dict[str, Any]] = {}
    for f_str in file_paths:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return None
        fp = Path(f_str)
        stat_key = _prepare_service._lstat_regular_file(fp)
        if stat_key is None:
            return None
        if stat_key[2] > max_bytes:
            meta[f_str] = {
                "mtime_ns": stat_key[0],
                "ctime_ns": stat_key[1],
                "size": stat_key[2],
                "oversized": True,
            }
            continue
        try:
            content = read_confined(cache_root, fp, max_bytes)
            digest = hashlib.sha256(content).hexdigest()
        except OSError:
            return None
        meta[f_str] = {
            "mtime_ns": stat_key[0],
            "ctime_ns": stat_key[1],
            "size": stat_key[2],
            "sha256": digest,
        }
    return meta


_LARGER_STOPWORDS = frozenset({
    "a",
    "an",
    "and",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "into",
    "is",
    "it",
    "of",
    "on",
    "or",
    "over",
    "that",
    "the",
    "this",
    "to",
    "via",
    "with",
})


_SYMBOL_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)+|[A-Za-z0-9_]+\.[A-Za-z0-9]+")


def _is_symbol_identifier(token: str) -> bool:
    if "_" in token:
        return True
    has_lower = any("a" <= c <= "z" for c in token)
    has_upper = any("A" <= c <= "Z" for c in token)
    return has_lower and has_upper


def _larger_query_terms(query: str) -> list[str]:
    from tensor_grep.cli import repo_map as _repo_map

    symbol_terms: list[str] = []
    for backticked in re.findall(r"`([^`]+)`", query):
        for tok in _SYMBOL_TOKEN_RE.findall(backticked):
            low = tok.lower()
            if len(low) >= 2 and low not in _LARGER_STOPWORDS:
                symbol_terms.append(low)
            for part in _repo_map._symbol_query_terms(tok):
                if len(part) >= 3 and part not in _LARGER_STOPWORDS:
                    symbol_terms.append(part)
    for path_tok in _PATH_TOKEN_RE.findall(query):
        for tok in _SYMBOL_TOKEN_RE.findall(path_tok):
            low = tok.lower()
            if len(low) >= 2 and low not in _LARGER_STOPWORDS:
                symbol_terms.append(low)
    for tok in _SYMBOL_TOKEN_RE.findall(query):
        if _is_symbol_identifier(tok):
            low = tok.lower()
            if len(low) >= 2 and low not in _LARGER_STOPWORDS:
                symbol_terms.append(low)
            for part in _repo_map._symbol_query_terms(tok):
                if len(part) >= 3 and part not in _LARGER_STOPWORDS:
                    symbol_terms.append(part)

    raw_words = [w.lower() for w in re.findall(r"[A-Za-z0-9_]+", query) if len(w) >= 2]
    primary = [w for w in raw_words if w not in _LARGER_STOPWORDS]
    expanded = [
        t
        for t in (_repo_map._symbol_query_terms(query) or _repo_map._query_terms(query))
        if len(t) >= 3 and t not in _LARGER_STOPWORDS
    ]
    terms = list(dict.fromkeys([*symbol_terms, *primary, *expanded]))
    if not terms:
        terms = list(dict.fromkeys(raw_words))
    return terms[:10]


def _seed_larger_candidates(
    root: Path,
    query: str,
    context_files: list[Path],
    *,
    generation: Any = None,
    deadline_monotonic: float | None = None,
) -> tuple[list[Path], bool]:
    from tensor_grep.cli import repo_map as _repo_map
    from tensor_grep.cli.frontdoor_hops import probe_env
    from tensor_grep.cli.runtime_paths import resolve_native_tg_binary, resolve_ripgrep_binary

    terms = _larger_query_terms(query)
    norm_to_path = {os.path.normcase(os.path.abspath(str(p))): p for p in context_files}
    lexical_hits: set[str] = set()
    symbol_hits: set[str] = set()
    lexical_ok = not terms

    if terms:
        timeout_s = _LARGER_SEARCH_TIMEOUT_S
        if deadline_monotonic is not None:
            timeout_s = min(timeout_s, max(0.1, deadline_monotonic - time.monotonic()))
        pattern = "|".join(re.escape(t) for t in terms)
        native_tg = resolve_native_tg_binary()
        rg_bin = resolve_ripgrep_binary()
        candidates: list[tuple[list[str], dict[str, str] | None, str | None]] = []
        if native_tg is not None and native_tg.is_file():
            candidates.append((
                [str(native_tg), "search", "-i", "-l", pattern, str(root)],
                probe_env(),
                "tg",
            ))
        if rg_bin is not None and rg_bin.is_file():
            candidates.append((
                [str(rg_bin), "-i", "-l", "--no-messages", pattern, str(root)],
                None,
                "rg",
            ))
        active_kind: str | None = None
        active_bin: Path | None = None
        active_env: dict[str, str] | None = None
        for cmd, child_env, kind in candidates:
            try:
                proc = subprocess.run(
                    cmd,
                    env=child_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                )
                if proc.returncode in (0, 1):
                    lexical_ok = True
                    active_kind = kind
                    active_bin = native_tg if kind == "tg" else rg_bin
                    active_env = child_env
                    for line in proc.stdout.splitlines():
                        c = line.strip()
                        if c:
                            fp = Path(c) if Path(c).is_absolute() else root / c
                            key = os.path.normcase(os.path.abspath(str(fp)))
                            if key in norm_to_path:
                                lexical_hits.add(key)
                    break
            except (OSError, subprocess.SubprocessError):
                pass
        if not lexical_ok:
            # Pure-Python bounded fallback when native tg / rg binaries are absent,
            # cache-invalidated, or timed out under heavy CI load.
            term_re = re.compile(pattern, re.IGNORECASE)
            def_re = re.compile(
                rf"\b(?:def|class|fn|func|function|struct|enum|trait|interface|type)\s+(?:{pattern})\b",
                re.IGNORECASE,
            )
            try:
                for fp in context_files:
                    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                        break
                    text = fp.read_text(encoding="utf-8", errors="replace")
                    if term_re.search(text):
                        key = os.path.normcase(os.path.abspath(str(fp)))
                        lexical_hits.add(key)
                        if def_re.search(text):
                            symbol_hits.add(key)
                lexical_ok = True
            except OSError:
                lexical_ok = False
        elif active_bin is not None:
            def_pat = rf"\b(?:def|class|fn|func|function|struct|enum|trait|interface|type)\s+(?:{pattern})\b"
            def_cmd = (
                [str(active_bin), "search", "-i", "-l", def_pat, str(root)]
                if active_kind == "tg"
                else [str(active_bin), "-i", "-l", "--no-messages", def_pat, str(root)]
            )
            try:
                def_proc = subprocess.run(
                    def_cmd,
                    env=active_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                )
                if def_proc.returncode in (0, 1):
                    for line in def_proc.stdout.splitlines():
                        c = line.strip()
                        if c:
                            fp = Path(c) if Path(c).is_absolute() else root / c
                            key = os.path.normcase(os.path.abspath(str(fp)))
                            if key in norm_to_path:
                                symbol_hits.add(key)
            except (OSError, subprocess.SubprocessError):
                pass

    if len(lexical_hits) > _LARGER_SEED_CAP and not symbol_hits:
        lexical_ok = False

    wants_test = "test" in terms or "tests" in terms
    pool = (
        [norm_to_path[k] for k in (lexical_hits | symbol_hits)]
        if (lexical_hits or symbol_hits)
        else context_files
    )

    def _stem_path_score(fp: Path) -> int:
        from tensor_grep.core.retrieval_lexical import split_terms

        stem_tokens = set(re.findall(r"[a-z0-9]+", fp.stem.lower())) | set(split_terms(fp.stem))
        path_tokens = set(re.findall(r"[a-z0-9]+", str(fp).lower())) | set(split_terms(str(fp)))
        score = 0
        for t in terms:
            if t in stem_tokens:
                score += 4
            elif len(t) > 4 and t in fp.stem.lower():
                score += 2
            if t in path_tokens:
                score += 2
            elif len(t) > 4 and t in str(fp).lower():
                score += 1
        return score

    scored = sorted(
        pool,
        key=lambda fp: (
            -(1 if os.path.normcase(os.path.abspath(str(fp))) in symbol_hits else 0),
            -(1 if os.path.normcase(os.path.abspath(str(fp))) in lexical_hits else 0),
            -_stem_path_score(fp),
            0 if (wants_test or not _repo_map._is_test_file(fp)) else 1,
            str(fp),
        ),
    )
    return scored[:_LARGER_SEED_CAP], lexical_ok


def _expand_larger_ego_files(
    *,
    cache_root: Path,
    seed_files: list[Path],
    context_files: list[Path],
    tests: list[Path],
    generation: Any,
    max_parse_bytes: int,
    deadline_monotonic: float | None = None,
    already_parsed: set[str] | None = None,
) -> tuple[
    list[str],
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, tuple[int, int | None, int, str | None]],
]:
    from tensor_grep.cli import prepare_service as _prepare_service
    from tensor_grep.cli import repo_map as _repo_map
    from tensor_grep.io.confined import read_confined

    stem_index: dict[str, list[Path]] = {}
    norm_to_path: dict[str, Path] = {}
    for fp in context_files:
        stem_index.setdefault(fp.stem.lower(), []).append(fp)
        norm_to_path[os.path.normcase(os.path.abspath(str(fp)))] = fp
    test_by_stem = [(t, t.stem.lower()) for t in tests]
    queue: deque[tuple[Path, int]] = deque((fp, 0) for fp in seed_files)

    seen_norm: set[str] = set()
    parsed_paths, symbols, imports = [], [], []
    parsed_meta: dict[str, dict[str, Any]] = {}
    pre_stats: dict[str, tuple[int, int | None, int, str | None]] = {}
    skip_parsed = already_parsed or set()

    while queue and len(seen_norm) < _LARGER_EGO_MAX_FILES:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            break
        current, hop = queue.popleft()
        norm_key = os.path.normcase(os.path.abspath(str(current)))
        if norm_key in seen_norm:
            continue
        seen_norm.add(norm_key)
        p_str = str(current)
        if p_str in skip_parsed:
            continue
        stat_key = _prepare_service._lstat_regular_file(current)
        if stat_key is None:
            continue
        if stat_key[2] > max_parse_bytes:
            parsed_meta[p_str] = {
                "mtime_ns": stat_key[0],
                "ctime_ns": stat_key[1],
                "size": stat_key[2],
                "oversized": True,
            }
            pre_stats[p_str] = (stat_key[0], stat_key[1], stat_key[2], None)
            continue
        try:
            pre_digest = hashlib.sha256(
                read_confined(cache_root, current, max_parse_bytes)
            ).hexdigest()
            cur_imports, cur_symbols = generation.product(
                current, partial(_repo_map._imports_and_symbols_for_path, current)
            )
            if (
                _prepare_service._lstat_regular_file(current) != stat_key
                or hashlib.sha256(read_confined(cache_root, current, max_parse_bytes)).hexdigest()
                != pre_digest
            ):
                continue
        except OSError:
            continue
        parsed_paths.append(p_str)
        parsed_meta[p_str] = {
            "mtime_ns": stat_key[0],
            "ctime_ns": stat_key[1],
            "size": stat_key[2],
            "sha256": pre_digest,
        }
        pre_stats[p_str] = (stat_key[0], stat_key[1], stat_key[2], pre_digest)
        if cur_imports:
            imports.append({
                "file": p_str,
                "imports": cur_imports,
                "provenance": _repo_map._symbol_navigation_provenance_for_path(p_str),
            })
        symbols.extend(cur_symbols)
        if hop < 2:
            for imp in cur_imports:
                tail = re.split(r"[./:\\]+", str(imp).strip())[-1].lower()
                for neighbor in stem_index.get(tail, [])[:4] if tail else ():
                    queue.append((neighbor, hop + 1))
            if hop == 0 and current.stem:
                for test_fp, test_stem in test_by_stem:
                    if current.stem.lower() in test_stem and test_fp != current:
                        queue.append((test_fp, 1))
                        if len(queue) >= _LARGER_EGO_MAX_FILES:
                            break
    return parsed_paths, symbols, imports, parsed_meta, pre_stats


def _open_larger_generation(root: Path, deadline_monotonic: float | None) -> tuple[Path, int, Any]:
    from tensor_grep.cli import repo_map as _repo_map
    from tensor_grep.cli.repo_map_fast_cache import canonical_symbol_cache_root
    from tensor_grep.cli.symbols_cache import SymbolGeneration, authenticated_content_root

    cache_root = canonical_symbol_cache_root(
        root, _repo_map._infer_project_root, authenticated_content_root()
    )
    max_parse_bytes = _repo_map._max_parse_bytes()
    generation = SymbolGeneration(
        cache_root,
        scope=root,
        max_bytes=max_parse_bytes,
        ignore_policy=sorted(_repo_map._SKIP_DIR_NAMES),
        deadline=deadline_monotonic,
    )
    return cache_root, max_parse_bytes, generation


def build_larger_lazy_repo_map(
    path: str, max_repo_files: int, query: str, deadline_monotonic: float | None
) -> (
    tuple[
        dict[str, Any],
        dict[str, dict[str, Any]],
        tuple[dict[str, tuple[int, int | None, int, str | None]], dict[str, dict[str, Any]]],
    ]
    | None
):
    from tensor_grep.cli import prepare_service as _prepare_service
    from tensor_grep.cli import repo_map as _repo_map
    from tensor_grep.cli.incompleteness import budget_remediable

    root = _repo_map._resolved_input_path(path)
    if not _repo_map._path_exists_with_receipt(root) or not _repo_map._is_dir_with_receipt(root):
        return None
    _repo_map._clear_all_source_caches()
    _repo_map._load_gitignore_matcher.cache_clear()
    _repo_map._prime_all_language_repo_contexts(root)
    walk_deadline, walk_unreadable = _repo_map._DeadlineBreakFlag(), _repo_map._UnreadablePathFlag()
    all_files = _repo_map._iter_repo_files(
        root,
        max_files=max_repo_files,
        deadline_monotonic=deadline_monotonic,
        deadline_hit=walk_deadline,
        unreadable_hit=walk_unreadable,
    )
    if walk_deadline.hit or walk_unreadable.hit:
        return None
    context_files = [c for c in all_files if _repo_map._is_repo_context_file(c, root)]
    if len(context_files) <= _LARGER_LAZY_MIN_FILES:
        return None

    cache_root, max_parse_bytes, generation = _open_larger_generation(root, deadline_monotonic)
    config_meta = build_config_meta(root, cache_root, max_parse_bytes)
    test_paths = [c for c in context_files if _repo_map._is_test_file(c)]
    tests = [str(c) for c in test_paths]
    source_files = [str(c) for c in context_files if not _repo_map._is_test_file(c)] or tests
    seed_files, lexical_ok = _seed_larger_candidates(
        root, query, context_files, generation=generation, deadline_monotonic=deadline_monotonic
    )
    if not lexical_ok:
        if generation.connection is not None:
            generation.connection.close()
        return None
    parsed_paths, symbols, imports, parsed_meta, pre_stats = _expand_larger_ego_files(
        cache_root=cache_root,
        seed_files=seed_files,
        context_files=context_files,
        tests=test_paths,
        generation=generation,
        max_parse_bytes=max_parse_bytes,
        deadline_monotonic=deadline_monotonic,
    )
    file_meta = dict(parsed_meta)
    for current in context_files:
        p_str = str(current)
        if p_str not in file_meta:
            stat_key = _prepare_service._lstat_regular_file(current)
            if stat_key is None:
                return None
            file_meta[p_str] = {
                "mtime_ns": stat_key[0],
                "ctime_ns": stat_key[1],
                "size": stat_key[2],
                "unparsed": True,
            }
            pre_stats[p_str] = (stat_key[0], stat_key[1], stat_key[2], None)

    capped_count = len(all_files)
    _capped = capped_count >= max_repo_files
    _cause = (
        _repo_map._scan_limit_cause(all_files, root, capped_count, max_repo_files)
        if _capped
        else "project-files"
    )
    _truncated = _capped and _cause == "project-files"
    rm = _repo_map._envelope(root)
    query_key = " ".join(_larger_query_terms(query))
    rm.update({
        "files": source_files,
        "symbols": symbols,
        "imports": imports,
        "tests": tests,
        "related_paths": sorted(dict.fromkeys([*source_files, *tests])),
        "lazy_larger": True,
        "parsed_files": sorted(dict.fromkeys(parsed_paths)),
        "hydrated_queries": [query_key] if (query_key and parsed_paths) else [],
        "scan_limit": {
            "max_repo_files": max_repo_files,
            "scanned_files": capped_count,
            "possibly_truncated": _truncated,
            "truncation_cause": _cause if _capped else None,
            **({"budget_remediable": budget_remediable(_cause)} if _capped else {}),
        },
        "scan_remediation": _repo_map._SCAN_LIMIT_TRUNCATED_REMEDIATION if _truncated else None,
    })
    generation.finish(rm, complete=False)
    return rm, file_meta, (pre_stats, config_meta)


def hydrate_warm_larger_repo_map(
    path: str,
    rm: dict[str, Any],
    file_meta: dict[str, dict[str, Any]] | None,
    query: str,
    deadline_monotonic: float | None,
    *,
    cache_dirty: bool = False,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]] | None, bool] | None:
    from tensor_grep.cli import repo_map as _repo_map

    if not rm.get("lazy_larger"):
        return rm, file_meta, False
    root = _repo_map._resolved_input_path(path)
    if not _repo_map._is_dir_with_receipt(root):
        return rm, file_meta, False
    query_key = " ".join(_larger_query_terms(query))
    hydrated_queries = [str(q) for q in (rm.get("hydrated_queries") or []) if isinstance(q, str)]
    if not cache_dirty and query_key and query_key in hydrated_queries:
        return rm, file_meta, False
    already_parsed = {str(p) for p in (rm.get("parsed_files") or [])}
    context_files = [Path(p) for p in (rm.get("related_paths") or [])]
    test_paths = [Path(p) for p in (rm.get("tests") or [])]
    cache_root, max_parse_bytes, generation = _open_larger_generation(root, deadline_monotonic)
    seed_files, lexical_ok = _seed_larger_candidates(
        root, query, context_files, generation=generation, deadline_monotonic=deadline_monotonic
    )
    if not lexical_ok:
        if generation.connection is not None:
            generation.connection.close()
        return None
    if not seed_files:
        if generation.connection is not None:
            generation.connection.close()
        return rm, file_meta, False
    if not any(str(sf) not in already_parsed for sf in seed_files):
        if generation.connection is not None:
            generation.connection.close()
        return rm, file_meta, False
    parsed_paths, new_symbols, new_imports, parsed_meta, _ = _expand_larger_ego_files(
        cache_root=cache_root,
        seed_files=seed_files,
        context_files=context_files,
        tests=test_paths,
        generation=generation,
        max_parse_bytes=max_parse_bytes,
        deadline_monotonic=deadline_monotonic,
        already_parsed=already_parsed,
    )
    if not parsed_paths:
        if generation.connection is not None:
            generation.connection.close()
        return rm, file_meta, False
    updated_queries = (
        [*hydrated_queries, query_key][-32:]
        if query_key and query_key not in hydrated_queries
        else hydrated_queries
    )
    updated_rm = {
        **rm,
        "symbols": [*(rm.get("symbols") or []), *new_symbols],
        "imports": [*(rm.get("imports") or []), *new_imports],
        "parsed_files": sorted(already_parsed | set(parsed_paths)),
        "hydrated_queries": updated_queries,
    }
    updated_meta = {**(file_meta or {}), **parsed_meta}
    generation.finish(updated_rm, complete=False)
    return updated_rm, updated_meta, True


def resolve_warm_merkle_contract_fast(
    input_path: str,
    resolved_root_path: Path,
    rm: dict[str, Any],
    cached_file_meta: dict[str, dict[str, Any]] | None,
    manifest: dict[str, Any] | None,
    *,
    view_name: str = "prepare_v1",
    deadline_monotonic: float | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Resolve ``(merkle_root, source_address)`` without re-walking when warm meta matches."""
    from tensor_grep.cli import repo_map as _repo_map
    from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root
    from tensor_grep.cli.unified_cache import (
        build_source_address_contract_from_meta,
        resolve_prepare_merkle_contract,
    )

    scan_limit = rm.get("scan_limit")
    rm_truncated = bool(
        isinstance(scan_limit, dict) and scan_limit.get("possibly_truncated")
    ) or bool(rm.get("possibly_truncated"))
    if (
        cached_file_meta is not None
        and not rm.get("partial")
        and not rm.get("unreadable_paths")
        and not rm_truncated
        and isinstance(manifest, dict)
    ):
        try:
            input_root = _repo_map._resolved_input_path(input_path)
            canonical_root = resolve_canonical_cache_root(resolved_root_path)
        except OSError:
            input_root = None
            canonical_root = None
        view_entry = (manifest.get("views") or {}).get(view_name)
        if (
            input_root is not None
            and canonical_root is not None
            and input_root == canonical_root
            and isinstance(view_entry, dict)
            and view_entry.get("ready") is True
        ):
            fast_contract = build_source_address_contract_from_meta(
                resolved_root_path, cached_file_meta
            )
            if fast_contract is not None and manifest.get("merkle_root") == fast_contract[0]:
                return fast_contract
    return resolve_prepare_merkle_contract(
        resolved_root_path, deadline_monotonic=deadline_monotonic
    )


_PREPARE_CAPSULES_REL_PATH = Path(".tg_cache") / "prepare_v1" / "capsules_v1.json"
_ORIENT_CAPSULES_REL_PATH = Path(".tg_cache") / "orient_v1" / "capsules_v1.json"
_PREPARE_CAPSULES_MAX_BYTES = 8 * 1024 * 1024
_PREPARE_CAPSULES_MAX_ENTRIES = 16


def _sign_capsules(
    secret: bytes,
    payload_json: str,
    *,
    view_name: str,
    capsules_rel_path: Path,
) -> str:
    domain = f"tg-prepare-capsules-v1\0{view_name}\0{capsules_rel_path.as_posix()}\0".encode()
    return hmac.new(
        secret,
        domain + payload_json.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _normalize_capsule_config(
    view_name: str,
    query: str,
    max_repo_files: int,
    capsule_config: Mapping[str, Any] | None,
) -> dict[str, Any]:
    raw_cfg = dict(capsule_config or {})
    raw_cfg.setdefault("tier", view_name)
    raw_cfg.setdefault("query", query)
    raw_cfg.setdefault("max_repo_files", max_repo_files)
    return cast(
        "dict[str, Any]",
        json.loads(json.dumps(raw_cfg, sort_keys=True, separators=(",", ":"), ensure_ascii=True)),
    )


def _capsule_entry_key(normalized_config: Mapping[str, Any]) -> str:
    return json.dumps(normalized_config, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _is_valid_cached_capsule(view_name: str, capsule: Any, *, query: str) -> bool:
    if not isinstance(capsule, dict) or capsule.get("partial"):
        return False
    if view_name == "orient_v1":
        return (
            capsule.get("routing_reason") == "orient"
            and isinstance(capsule.get("path"), str)
            and isinstance(capsule.get("central_files"), list)
            and isinstance(capsule.get("entry_points"), list)
            and isinstance(capsule.get("symbol_map"), dict)
            and isinstance(capsule.get("snippets"), list)
            and type(capsule.get("token_estimate")) is int
            and isinstance(capsule.get("token_budget_label"), str)
            and isinstance(capsule.get("truncated"), bool)
            and isinstance(capsule.get("deweighted_trees"), list)
            and isinstance(capsule.get("auto_deweight"), bool)
        )
    if view_name == "prepare_v1":
        return (
            type(capsule.get("schema_version")) is int
            and capsule.get("schema_version") == 1
            and type(capsule.get("version")) is int
            and capsule.get("version") == 1
            and capsule.get("routing_reason") == "agent-context-capsule"
            and capsule.get("query") == query
            and isinstance(capsule.get("path"), str)
            and isinstance(capsule.get("primary_target"), dict)
            and isinstance(capsule.get("confidence"), dict)
            and isinstance(capsule.get("validation_plan"), list)
        )
    return False


def build_prepare_capsule_config(
    *,
    max_repo_files: int,
    lazy_larger: bool,
    max_parse_bytes: int,
    lsp_confidence_boost: bool,
    outbound_deps: bool,
    inline_callers: bool,
    rescue_call_site_evidence: bool = True,
) -> dict[str, Any]:
    return {
        "tier": "prepare_v1",
        "max_files": 3,
        "max_sources": 5,
        "max_tokens": 1200,
        "token_budget": 1200,
        "max_repo_files": max_repo_files,
        "model": None,
        "include_blast_radius": True,
        "semantic_provider": "native",
        "gpu_device_ids": None,
        "include_git_history": False,
        "ignore": [],
        "plan_hops": False,
        "grounding": "local",
        "rerank": "off",
        "lazy_larger": lazy_larger,
        "max_parse_bytes": max_parse_bytes,
        "lsp_confidence_boost": lsp_confidence_boost,
        "outbound_deps": outbound_deps,
        "inline_callers": inline_callers,
        "rescue_call_site_evidence": rescue_call_site_evidence,
    }


def resolve_warm_prepare_capsule(
    *,
    input_path: str,
    query: str,
    max_repo_files: int,
    rm: dict[str, Any],
    cached_file_meta: dict[str, dict[str, Any]] | None,
    can_use_warm_cache: bool,
    warm_hit: bool,
    cache_dirty: bool,
    deadline_monotonic: float | None,
    build_capsule_fn: Callable[[], dict[str, Any]],
    capsules_rel_path: Path = _PREPARE_CAPSULES_REL_PATH,
    view_name: str = "prepare_v1",
    capsule_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a Merkle-verified cached prepare/orient capsule or build and persist one."""
    from tensor_grep.cli import prepare_service as _prepare_service
    from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root
    from tensor_grep.cli.symbols_cache_io import cache_lock
    from tensor_grep.cli.unified_cache import (
        build_source_address_contract_from_meta,
        load_unified_manifest,
    )
    from tensor_grep.io.confined import prepare_directory, publish_confined, read_confined

    scan_limit = rm.get("scan_limit")
    rm_truncated = bool(
        isinstance(scan_limit, dict) and scan_limit.get("possibly_truncated")
    ) or bool(rm.get("possibly_truncated"))
    if (
        not can_use_warm_cache
        or rm.get("partial")
        or rm.get("unreadable_paths")
        or rm_truncated
        or cached_file_meta is None
    ):
        return build_capsule_fn()

    ctx = _prepare_service._prepare_cache_context(input_path)
    if ctx is None:
        return build_capsule_fn()
    root, cache_root, signing_key = ctx
    if root != resolve_canonical_cache_root(root):
        return build_capsule_fn()

    contract = build_source_address_contract_from_meta(cache_root, cached_file_meta)
    if contract is None:
        return build_capsule_fn()
    merkle_root = contract[0]
    capsules_path = cache_root / capsules_rel_path
    artifact_rel_posix = capsules_rel_path.as_posix()
    normalized_config = _normalize_capsule_config(view_name, query, max_repo_files, capsule_config)
    entry_key = _capsule_entry_key(normalized_config)

    existing_entries: dict[str, dict[str, Any]] = {}
    if capsules_path.is_file():
        try:
            raw_bytes = read_confined(cache_root, capsules_path, _PREPARE_CAPSULES_MAX_BYTES)
            envelope = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(envelope, dict) and set(envelope.keys()) == {"payload", "mac"}:
                payload_json = envelope.get("payload")
                mac = envelope.get("mac")
                expected_mac = (
                    _sign_capsules(
                        signing_key,
                        payload_json,
                        view_name=view_name,
                        capsules_rel_path=capsules_rel_path,
                    )
                    if isinstance(payload_json, str)
                    else ""
                )
                if (
                    isinstance(payload_json, str)
                    and isinstance(mac, str)
                    and hmac.compare_digest(expected_mac, mac)
                ):
                    data = json.loads(payload_json)
                    if (
                        isinstance(data, dict)
                        and data.get("version") == _prepare_service._PREPARE_CACHE_SCHEMA
                        and data.get("view_name") == view_name
                        and data.get("artifact_rel_path") == artifact_rel_posix
                        and data.get("merkle_root") == merkle_root
                        and data.get("scope") == str(root)
                        and not isinstance(data.get("max_repo_files"), bool)
                        and data.get("max_repo_files") == max_repo_files
                        and isinstance(data.get("capsules"), dict)
                    ):
                        for k, item in data["capsules"].items():
                            if (
                                isinstance(k, str)
                                and isinstance(item, dict)
                                and set(item.keys()) == {"config", "capsule"}
                                and isinstance(item.get("config"), dict)
                                and _is_valid_cached_capsule(
                                    view_name,
                                    item.get("capsule"),
                                    query=str(item["config"].get("query", "")),
                                )
                            ):
                                existing_entries[k] = item
        except (OSError, ValueError, TypeError):
            existing_entries = {}

    if warm_hit and not cache_dirty and entry_key in existing_entries:
        manifest = load_unified_manifest(cache_root, deadline_monotonic=deadline_monotonic)
        view_ready = (
            isinstance(manifest, dict)
            and manifest.get("merkle_root") == merkle_root
            and (manifest.get("views") or {}).get(view_name, {}).get("ready") is True
        )
        if view_ready:
            cached_entry = existing_entries[entry_key]
            cached_capsule = cached_entry.get("capsule")
            if (
                isinstance(cached_capsule, dict)
                and cached_entry.get("config") == normalized_config
                and _is_valid_cached_capsule(view_name, cached_capsule, query=query)
            ):
                return dict(cached_capsule)

    capsule = build_capsule_fn()
    if not _is_valid_cached_capsule(view_name, capsule, query=query) or (
        deadline_monotonic is not None and time.monotonic() >= deadline_monotonic
    ):
        return capsule

    existing_entries[entry_key] = {"config": normalized_config, "capsule": capsule}
    if len(existing_entries) > _PREPARE_CAPSULES_MAX_ENTRIES:
        for oldest in list(existing_entries)[
            : len(existing_entries) - _PREPARE_CAPSULES_MAX_ENTRIES
        ]:
            existing_entries.pop(oldest, None)
    payload_obj = {
        "version": _prepare_service._PREPARE_CACHE_SCHEMA,
        "view_name": view_name,
        "artifact_rel_path": artifact_rel_posix,
        "merkle_root": merkle_root,
        "scope": str(root),
        "max_repo_files": max_repo_files,
        "capsules": existing_entries,
    }
    payload_json = json.dumps(payload_obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    envelope_bytes = json.dumps(
        {
            "payload": payload_json,
            "mac": _sign_capsules(
                signing_key,
                payload_json,
                view_name=view_name,
                capsules_rel_path=capsules_rel_path,
            ),
        },
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    if len(envelope_bytes) <= _PREPARE_CAPSULES_MAX_BYTES:
        try:
            prepare_directory(cache_root, capsules_path.parent)
            with cache_lock(cache_root, capsules_path, deadline_monotonic):
                publish_confined(cache_root, capsules_path, envelope_bytes)
        except (OSError, ValueError):
            pass
    return capsule


def scope_lazy_rm(rm: dict[str, Any]) -> dict[str, Any]:
    if not rm.get("lazy_larger"):
        return rm
    parsed_set = set(rm.get("parsed_files") or [])
    if not parsed_set:
        return rm
    return {
        **rm,
        "lazy_larger_scoped": True,
        "files": [p for p in (rm.get("files") or []) if p in parsed_set] or sorted(parsed_set),
        "tests": [p for p in (rm.get("tests") or []) if p in parsed_set],
        "related_paths": sorted(parsed_set),
    }
