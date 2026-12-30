"""Bounded confined file discovery and repo-map slice extraction for TDAD change slices."""

from __future__ import annotations

import contextlib
import hashlib
import stat
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root
from tensor_grep.io.confined import validate_confined_parent_prefix
from tensor_grep.io.project_path import join_project_path

_RG_MAX_STDOUT_BYTES = 256 * 1024
_RG_MAX_STDOUT_LINES = 256


def _strip_dot_slash(value: str) -> str:
    norm = value.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _norm_path(path_value: str | Path, *, repo_root: Path | None = None) -> str:
    raw = str(path_value)
    if repo_root is not None:
        p = Path(path_value)
        if p.is_absolute() and join_project_path(repo_root, raw):
            try:
                rel = p.resolve().relative_to(repo_root.resolve())
                if rel == Path("."):
                    return ""
                return _strip_dot_slash(str(rel))
            except (OSError, ValueError):
                pass
    return _strip_dot_slash(raw)


def is_test_path(path_str: str) -> bool:
    """Return True if path matches standard test file/directory conventions."""
    p = Path(_norm_path(path_str))
    if any(part in ("tests", "test", "__tests__") for part in p.parts):
        return True
    name = p.name.lower()
    return name.startswith("test_") or name.endswith((
        "_test.py",
        "_test.go",
        "_test.rs",
        "_test.js",
        "_test.ts",
        ".test.js",
        ".test.ts",
        ".spec.js",
        ".spec.ts",
    ))


def _is_confined_relative_target(norm: str) -> bool:
    if not norm:
        return False
    p = Path(norm)
    return (
        not p.is_absolute() and not p.drive and not p.root and ".." not in p.parts and bool(p.parts)
    )


def _is_confined_repo_file(resolved_root: Path, candidate: Path) -> bool:
    try:
        rel_parts = candidate.relative_to(resolved_root).parts
        if not rel_parts or ".." in rel_parts:
            return False
        exact_candidate = resolved_root.joinpath(*rel_parts)
        validate_confined_parent_prefix(resolved_root, exact_candidate)
        st = exact_candidate.lstat()
        if not stat.S_ISREG(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
            return False
        resolved = exact_candidate.resolve()
        return resolved.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def _read_confined_repo_file_bytes(
    resolved_root: Path,
    rel_path: Path,
    *,
    max_bytes: int,
) -> bytes | None:
    from tensor_grep.cli.diff_impact_git import (
        BlobOverCap,
        PathChanged,
        UnreadablePath,
        read_regular_file_confined,
    )

    try:
        if (
            rel_path.is_absolute()
            or bool(rel_path.drive)
            or bool(rel_path.root)
            or ".." in rel_path.parts
            or not rel_path.parts
        ):
            return None
        fp = resolved_root.joinpath(*rel_path.parts)
        validate_confined_parent_prefix(resolved_root, fp)
        return read_regular_file_confined(resolved_root, rel_path, max_bytes)
    except (BlobOverCap, PathChanged, UnreadablePath, OSError, ValueError):
        return None


def _enclosing_symbol_name(symbols: Sequence[Mapping[str, Any]], call_line: int) -> str:
    best_name, best_key = "", (-1, 10**9)
    for sym in symbols:
        if isinstance(sym, Mapping) and sym.get("name"):
            start = int(sym.get("start_line", sym.get("line", 0)) or 0)
            end = int(sym.get("end_line", start) or start)
            if 0 < start <= call_line <= end and (start, -(end - start)) > best_key:
                best_key, best_name = (start, -(end - start)), str(sym["name"])
    return best_name


def _discover_bounded_candidate_files(
    resolved_root: Path,
    search_terms: Sequence[str],
    changed_stems: set[str],
    *,
    deadline: float,
    max_candidates: int = 64,
    max_parse_bytes: int = 2 * 1024 * 1024,
) -> tuple[list[tuple[str, Path]], bool, bool, bool]:
    from tensor_grep.cli import repo_map
    from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary

    if deadline - time.monotonic() <= 0.05:
        return [], False, True, False

    candidates: dict[str, Path] = {}
    truncated_candidates = False
    deadline_exceeded = False
    unparsed_or_oversized = False
    rg_bin = resolve_ripgrep_binary()
    rg_available = rg_bin is not None and rg_bin.is_file()
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        return [], False, True, False
    rg_ok = False
    if rg_available and search_terms:
        cmd = [
            str(rg_bin),
            "-l",
            "-F",
            "--no-messages",
            "--max-count",
            "1",
        ]
        for term in search_terms:
            cmd.extend(["-e", term])
        cmd.extend(["--", str(resolved_root)])
        proc: subprocess.Popen[bytes] | None = None
        timed_out = False
        stopped_early = False
        timer: threading.Timer | None = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

            def _kill_proc() -> None:
                nonlocal timed_out
                timed_out = True
                if proc is not None:
                    with contextlib.suppress(OSError):
                        proc.kill()

            timer_remaining = deadline - time.monotonic()
            if timer_remaining <= 0.0:
                timed_out = True
            else:
                timer = threading.Timer(max(0.001, timer_remaining), _kill_proc)
                timer.daemon = True
                timer.start()

            bytes_read = 0
            lines_read = 0
            stdout = proc.stdout
            while not timed_out and stdout is not None:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                raw_line = stdout.readline(8192)
                if not raw_line:
                    break
                bytes_read += len(raw_line)
                if bytes_read > _RG_MAX_STDOUT_BYTES:
                    truncated_candidates = True
                    stopped_early = True
                    break
                lines_read += 1
                if lines_read > _RG_MAX_STDOUT_LINES:
                    truncated_candidates = True
                    stopped_early = True
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                fp = Path(line)
                fp = fp if fp.is_absolute() else (resolved_root / fp)
                if repo_map._is_repo_context_file(fp, resolved_root):
                    try:
                        file_size = fp.lstat().st_size
                    except OSError:
                        unparsed_or_oversized = True
                        continue
                    if _is_confined_repo_file(resolved_root, fp):
                        rel = _norm_path(fp, repo_root=resolved_root)
                        if rel:
                            if file_size > max_parse_bytes:
                                unparsed_or_oversized = True
                                continue
                            candidates[rel] = fp
                if len(candidates) >= max_candidates:
                    truncated_candidates = True
                    stopped_early = True
                    break
        except (OSError, subprocess.SubprocessError):
            rg_ok = False
        finally:
            if timer is not None:
                timer.cancel()
            if proc is not None:
                if proc.stdout is not None:
                    with contextlib.suppress(OSError, ValueError):
                        proc.stdout.close()
                if stopped_early or timed_out or proc.poll() is None:
                    if timed_out or time.monotonic() >= deadline:
                        with contextlib.suppress(OSError):
                            proc.kill()
                    else:
                        with contextlib.suppress(OSError):
                            proc.terminate()
                remaining_wait = max(0.0, deadline - time.monotonic())
                if remaining_wait > 0.0:
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=min(0.25, remaining_wait))
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    remaining_wait = max(0.0, deadline - time.monotonic())
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=min(0.05, remaining_wait))
                if timed_out or time.monotonic() >= deadline:
                    deadline_exceeded = True
                    rg_ok = True
                elif proc.returncode == 2:
                    unparsed_or_oversized = True
                    if stopped_early:
                        rg_ok = True
                elif stopped_early or proc.returncode in (0, 1):
                    rg_ok = True

    if not rg_ok and not deadline_exceeded and time.monotonic() < deadline:
        term_bytes = [t.encode("utf-8") for t in search_terms if t]
        walk_deadline = repo_map._DeadlineBreakFlag()
        walk_unreadable = repo_map._UnreadablePathFlag()
        walked = repo_map._iter_repo_files(
            resolved_root,
            max_files=512,
            deadline_monotonic=deadline,
            deadline_hit=walk_deadline,
            unreadable_hit=walk_unreadable,
        )
        if walk_unreadable.hit:
            unparsed_or_oversized = True
        if walk_deadline.hit or time.monotonic() >= deadline:
            deadline_exceeded = True
        if len(walked) >= 512:
            truncated_candidates = True
        for fp in walked:
            if time.monotonic() >= deadline:
                deadline_exceeded = True
                break
            if len(candidates) >= max_candidates:
                truncated_candidates = True
                break
            if not _is_confined_repo_file(resolved_root, fp) or not repo_map._is_repo_context_file(
                fp, resolved_root
            ):
                continue
            rel = _norm_path(fp, repo_root=resolved_root)
            if not rel:
                continue
            if not (is_test_path(rel) and any(s in fp.stem.lower() for s in changed_stems)):
                data = _read_confined_repo_file_bytes(
                    resolved_root, Path(rel), max_bytes=max_parse_bytes
                )
                if data is None:
                    unparsed_or_oversized = True
                    continue
                if b"\0" in data[:8192] or (
                    term_bytes and not any(tb in data for tb in term_bytes)
                ):
                    continue
            candidates[rel] = fp
    elif time.monotonic() >= deadline:
        deadline_exceeded = True

    ordered = [(rel, candidates[rel]) for rel in sorted(candidates)[:max_candidates]]
    return ordered, truncated_candidates, deadline_exceeded, unparsed_or_oversized


def _parse_confined_imports_and_symbols(
    resolved_root: Path,
    rel: str,
    fp: Path,
    *,
    max_parse_bytes: int,
) -> tuple[list[str], list[dict[str, Any]]] | None:
    from tensor_grep.cli import repo_map

    data = _read_confined_repo_file_bytes(resolved_root, Path(rel), max_bytes=max_parse_bytes)
    if data is None:
        return None
    digest = hashlib.sha256(data).hexdigest()
    with lang_registry.source_snapshot(fp, data, digest):
        return repo_map._imports_and_symbols_for_path(fp)


def _build_bounded_repo_map(
    resolved_root: Path,
    changed_files: list[str],
    *,
    deadline: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from tensor_grep.cli import repo_map

    max_parse_bytes = repo_map._max_parse_bytes()
    omission_reasons: list[str] = []
    truncated_changed = len(changed_files) > 64
    if truncated_changed:
        omission_reasons.append("changed_files_cap_64")
    deadline_exceeded = time.monotonic() >= deadline
    truncated_candidates = False
    unparsed_or_oversized = False

    parsed_imports: dict[str, list[str]] = {}
    parsed_symbols: dict[str, list[dict[str, Any]]] = {}
    for rel in changed_files[:64]:
        if time.monotonic() >= deadline:
            deadline_exceeded = True
            break
        rel_p = Path(rel)
        fp = resolved_root.joinpath(*rel_p.parts) if rel_p.parts else resolved_root
        if _is_confined_relative_target(rel) and _is_confined_repo_file(resolved_root, fp):
            parsed = _parse_confined_imports_and_symbols(
                resolved_root, rel, fp, max_parse_bytes=max_parse_bytes
            )
            if parsed is not None:
                imps, syms = parsed
                parsed_imports[rel], parsed_symbols[rel] = list(imps), list(syms)
            else:
                unparsed_or_oversized = True

    seen_names: list[str] = []
    for syms in parsed_symbols.values():
        if time.monotonic() >= deadline:
            deadline_exceeded = True
            break
        for sym in syms:
            name = str(sym.get("name", "")) if isinstance(sym, Mapping) else ""
            if name and name not in seen_names and len(seen_names) < 20:
                seen_names.append(name)

    changed_stems = {
        Path(f).stem.lower()
        for f in changed_files[:64]
        if Path(f).stem.lower() not in {"", "__init__", "index", "mod"} and len(Path(f).stem) >= 2
    }
    search_terms = list(dict.fromkeys([*seen_names, *sorted(changed_stems)]))[:32]
    candidates: list[tuple[str, Path]] = []
    if time.monotonic() >= deadline:
        deadline_exceeded = True
    else:
        candidates, truncated_candidates, disc_deadline, disc_unparsed = (
            _discover_bounded_candidate_files(
                resolved_root,
                search_terms,
                changed_stems,
                deadline=deadline,
                max_parse_bytes=max_parse_bytes,
            )
        )
        if disc_deadline:
            deadline_exceeded = True
        if disc_unparsed:
            unparsed_or_oversized = True
        if truncated_candidates:
            omission_reasons.append("candidate_cap_64")

    for cand_rel, cand_fp in candidates:
        if time.monotonic() >= deadline:
            deadline_exceeded = True
            break
        if cand_rel not in parsed_symbols:
            parsed = _parse_confined_imports_and_symbols(
                resolved_root, cand_rel, cand_fp, max_parse_bytes=max_parse_bytes
            )
            if parsed is not None:
                imps, syms = parsed
                parsed_imports[cand_rel], parsed_symbols[cand_rel] = list(imps), list(syms)
            else:
                unparsed_or_oversized = True

    if unparsed_or_oversized:
        omission_reasons.append("unparsed_or_oversized_files")
    if deadline_exceeded:
        omission_reasons.append("deadline_exceeded")

    payload = {
        "path": str(resolved_root),
        "files": sorted({*changed_files, *(r for r, _ in candidates if not is_test_path(r))}),
        "tests": sorted(r for r, _ in candidates if is_test_path(r)),
        "symbols": [
            {**dict(s), "file": rel}
            for rel, syms in parsed_symbols.items()
            for s in syms
            if isinstance(s, Mapping) and s.get("name")
        ],
        "imports": [{"file": rel, "imports": imps} for rel, imps in parsed_imports.items() if imps],
    }
    meta = {
        "truncated_candidates": truncated_candidates,
        "deadline_exceeded": deadline_exceeded,
        "omission_reasons": omission_reasons,
    }
    return payload, meta


def _filter_warm_repo_map_for_slice(
    loaded_rm: dict[str, Any],
    resolved_root: Path,
    changed_files: list[str],
    *,
    max_files: int = 128,
) -> dict[str, Any]:
    raw_files = list(loaded_rm.get("files") or ())
    if len(raw_files) <= max_files:
        return loaded_rm
    root_prefix = str(resolved_root).replace("\\", "/").rstrip("/") + "/"

    def _rel(val: Any) -> str:
        s = str(val).replace("\\", "/")
        if s.startswith(root_prefix):
            return _strip_dot_slash(s[len(root_prefix) :])
        return _strip_dot_slash(s)

    changed_rels = {_strip_dot_slash(f) for f in changed_files}
    stems = {Path(f).stem.lower() for f in changed_rels if len(Path(f).stem) >= 3}
    keep: set[str] = set(changed_rels)
    raw_imports = loaded_rm.get("imports") or []
    for imp in raw_imports:
        if not isinstance(imp, Mapping):
            continue
        f_rel = _rel(imp.get("file", ""))
        if not f_rel or f_rel in keep:
            continue
        imp_str = " ".join(str(x).lower() for x in (imp.get("imports") or ()))
        if any(stem in imp_str for stem in stems):
            keep.add(f_rel)
            if len(keep) >= max_files:
                break
    if len(keep) < max_files:
        for t in loaded_rm.get("tests") or ():
            t_rel = _rel(t)
            if t_rel and any(stem in t_rel.lower() for stem in stems):
                keep.add(t_rel)
                if len(keep) >= max_files:
                    break
    sliced = dict(loaded_rm)
    sliced["files"] = [f for f in raw_files if _rel(f) in keep]
    sliced["tests"] = [t for t in (loaded_rm.get("tests") or ()) if _rel(t) in keep]
    sliced["symbols"] = [
        s
        for s in (loaded_rm.get("symbols") or ())
        if isinstance(s, Mapping) and _rel(s.get("file", "")) in keep
    ]
    sliced["imports"] = [
        i for i in raw_imports if isinstance(i, Mapping) and _rel(i.get("file", "")) in keep
    ]
    return sliced


def load_or_build_slice_repo_map(
    resolved_root: Path,
    changed_files: list[str],
    *,
    deadline: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from tensor_grep.cli import repo_map as _repo_map

    _repo_map._resolved_path_str.cache_clear()
    if time.monotonic() >= deadline:
        return (
            {
                "path": str(resolved_root),
                "files": list(changed_files),
                "tests": [],
                "symbols": [],
                "imports": [],
            },
            {
                "truncated_candidates": False,
                "deadline_exceeded": True,
                "omission_reasons": ["deadline_exceeded"],
            },
        )
    cache_file = (
        resolve_canonical_cache_root(resolved_root)
        / ".tg_cache"
        / "prepare_v1"
        / "repo_map_cache.json"
    )
    if cache_file.is_file():
        from tensor_grep.cli import prepare_service

        loaded_rm, _, cached_file_meta, _ = prepare_service._load_warm_prepare_cache(
            str(resolved_root), 2000, deadline_monotonic=deadline
        )
        if isinstance(loaded_rm, dict):
            reasons: list[str] = []
            raw_reasons = loaded_rm.get("omission_reasons")
            if isinstance(raw_reasons, Sequence) and not isinstance(raw_reasons, (str, bytes)):
                for reason in raw_reasons:
                    if isinstance(reason, str) and reason:
                        reasons.append(reason)
            scan_limit = loaded_rm.get("scan_limit")
            deadline_limit = loaded_rm.get("deadline_limit")
            coverage = loaded_rm.get("symbol_cache_coverage")
            unreadable_paths = loaded_rm.get("unreadable_paths")
            raw_omitted = loaded_rm.get("omitted_files")
            has_omitted_files = bool(
                (
                    isinstance(raw_omitted, int)
                    and not isinstance(raw_omitted, bool)
                    and raw_omitted > 0
                )
                or (
                    isinstance(raw_omitted, Sequence)
                    and not isinstance(raw_omitted, (str, bytes))
                    and len(raw_omitted) > 0
                )
                or (
                    isinstance(coverage, Mapping)
                    and (
                        int(coverage.get("omitted_files") or 0) > 0 or bool(coverage.get("sample"))
                    )
                )
            )
            has_unparsed_or_oversized = bool(
                (
                    isinstance(coverage, Mapping)
                    and (
                        int(coverage.get("omitted_files") or 0) > 0 or bool(coverage.get("sample"))
                    )
                )
                or (
                    isinstance(unreadable_paths, Mapping)
                    and (
                        int(unreadable_paths.get("count") or 0) > 0
                        or bool(unreadable_paths.get("sample"))
                    )
                )
                or (
                    isinstance(cached_file_meta, Mapping)
                    and any(
                        isinstance(meta, Mapping)
                        and (meta.get("oversized") is True or meta.get("unparsed") is True)
                        for meta in cached_file_meta.values()
                    )
                )
                or (
                    bool(loaded_rm.get("lazy_larger"))
                    and len(loaded_rm.get("parsed_files") or ())
                    < len(loaded_rm.get("related_paths") or ())
                )
            )
            dead = bool(
                time.monotonic() >= deadline
                or loaded_rm.get("deadline_exceeded")
                or (isinstance(scan_limit, Mapping) and scan_limit.get("deadline_exceeded"))
                or (isinstance(deadline_limit, Mapping) and deadline_limit.get("deadline_exceeded"))
            )
            trunc = bool(
                loaded_rm.get("partial")
                or (isinstance(scan_limit, Mapping) and scan_limit.get("possibly_truncated"))
                or has_omitted_files
            )
            if dead:
                reasons.append("deadline_exceeded")
            if trunc:
                reasons.append("warm_cache_truncated")
            if has_omitted_files:
                reasons.append("omitted_files")
            if has_unparsed_or_oversized:
                reasons.append("unparsed_or_oversized_files")
            deduped_reasons = list(dict.fromkeys(reasons))
            return _filter_warm_repo_map_for_slice(loaded_rm, resolved_root, changed_files), {
                "truncated_candidates": trunc,
                "deadline_exceeded": dead,
                "omission_reasons": deduped_reasons,
            }
    return _build_bounded_repo_map(resolved_root, changed_files, deadline=deadline)
