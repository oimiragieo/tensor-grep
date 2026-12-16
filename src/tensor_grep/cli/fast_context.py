"""FastContext (arXiv:2606.14066): bounded multi-turn parallel read-only exploration with verbatim span compaction."""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from tensor_grep.cli import repo_map as _repo_map
from tensor_grep.cli.lang_registry import split_source_lines
from tensor_grep.core.retrieval_lexical import split_terms
from tensor_grep.io.confined import read_confined

_DEFAULT_MAX_TURNS = 2
_MAX_ALLOWED_TURNS = 4
_DEFAULT_MAX_WORKERS = 4
_MAX_ALLOWED_WORKERS = 4
_MAX_GLOBAL_FAST_CONTEXT_WORKERS = 16
_FAST_CONTEXT_WORKER_SEMAPHORE = threading.BoundedSemaphore(_MAX_GLOBAL_FAST_CONTEXT_WORKERS)
_DEFAULT_MAX_FILES = 6
_DEFAULT_MAX_SPANS_PER_FILE = 3
_DEFAULT_CONTEXT_RADIUS = 3
_DEFAULT_MAX_TOKENS = 4000
_MAX_ALLOWED_TOKENS = 32_768
_MAX_ALLOWED_REPO_FILES = 10_000

_STOPWORDS = frozenset({
    "a",
    "about",
    "add",
    "an",
    "and",
    "as",
    "at",
    "be",
    "between",
    "by",
    "fix",
    "for",
    "from",
    "in",
    "into",
    "is",
    "it",
    "new",
    "of",
    "on",
    "or",
    "over",
    "that",
    "the",
    "this",
    "to",
    "used",
    "via",
    "when",
    "where",
    "which",
    "with",
})

_DEF_LINE_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class|fn|func|function|struct|enum|trait|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)"
)


def _extract_query_terms(query: str) -> list[str]:
    raw_words = [w.lower() for w in re.findall(r"[A-Za-z0-9_]+", query) if len(w) >= 2]
    primary = [w for w in raw_words if w not in _STOPWORDS]
    expanded = [
        t
        for t in (_repo_map._symbol_query_terms(query) or _repo_map._query_terms(query))
        if len(t) >= 3 and t not in _STOPWORDS
    ]
    terms = list(dict.fromkeys([*primary, *expanded]))
    if not terms:
        terms = list(dict.fromkeys(raw_words))
    return terms[:12]


def _read_confined_text(
    root: Path, file_path: Path, max_bytes: int
) -> tuple[str | None, str | None]:
    try:
        st = file_path.lstat()
    except OSError:
        return None, "unreadable"
    if not stat.S_ISREG(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
        return None, "symlink"
    if st.st_size > max_bytes:
        return None, "oversized"
    try:
        raw = read_confined(root, file_path, max_bytes)
    except OSError as exc:
        msg = str(exc)
        if "exceeds " in msg and " bytes:" in msg:
            return None, "oversized"
        if "non-regular source" in msg:
            return None, "symlink"
        return None, "unreadable"
    if b"\x00" in raw:
        return None, "binary"
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n"), None


def _deadline_expired(deadline_monotonic: float | None) -> bool:
    return deadline_monotonic is not None and time.monotonic() >= deadline_monotonic


def _score_file_worker(
    args: tuple[Path, Path, list[str], bool, int, float | None],
) -> dict[str, Any] | None:
    root, file_path, terms, wants_test, max_parse_bytes, deadline_monotonic = args
    if _deadline_expired(deadline_monotonic):
        return None
    text, read_reason = _read_confined_text(root, file_path, max_parse_bytes)
    if text is None:
        if read_reason in ("unreadable", "oversized"):
            return {"file": str(file_path), "path": str(file_path), "_read_omission": read_reason}
        return None
    if _deadline_expired(deadline_monotonic):
        return None

    lines = split_source_lines(text)
    full_tokens = max(1, _repo_map._estimate_tokens(text))
    stem_tokens = set(re.findall(r"[a-z0-9]+", file_path.stem.lower()))
    stem_split = set(split_terms(file_path.stem))
    path_tokens = set(re.findall(r"[a-z0-9]+", str(file_path).lower())) | set(
        split_terms(str(file_path))
    )

    path_score = 0
    if "tg" in terms and "cli" in path_tokens:
        path_score += 20
    for term in terms:
        if term in stem_tokens or term in stem_split:
            path_score += 12
        elif len(term) > 4 and term in file_path.stem.lower():
            path_score += 5
        if term in path_tokens:
            path_score += 4
        elif len(term) > 4 and term in str(file_path).lower():
            path_score += 2

    line_hits: list[tuple[int, int, str, str | None]] = []
    matched_terms_in_file: set[str] = set()
    current_symbol: str | None = None
    best_symbol: str | None = None
    best_symbol_line = 1
    best_line_score = -1

    term_set = set(terms)
    def_symbol_bonus = 0
    for idx, line in enumerate(lines, start=1):
        if idx % 128 == 0 and _deadline_expired(deadline_monotonic):
            return None
        def_match = _DEF_LINE_RE.match(line)
        matched_def_symbol = False
        if def_match:
            current_symbol = def_match.group(1)
            sym_lower = current_symbol.lower()
            sym_parts = set(split_terms(current_symbol))
            is_top_level = not line[:1].isspace()
            is_specific_symbol = (
                "_" in current_symbol or len(sym_parts) > 1 or len(current_symbol) >= 8
            )
            if sym_lower in term_set:
                if is_top_level or is_specific_symbol:
                    def_symbol_bonus = max(def_symbol_bonus, 40)
                    matched_def_symbol = True
                else:
                    def_symbol_bonus = max(def_symbol_bonus, 10)
            elif sym_parts & term_set:
                def_symbol_bonus = max(def_symbol_bonus, 6)
        lowered = line.lower()
        line_tokens = set(re.findall(r"[a-z0-9_]+", lowered)) | set(split_terms(line))
        hits = 0
        for term in terms:
            if term in line_tokens or (
                len(term) >= 4 and (f"{term}s" in line_tokens or term.rstrip("s") in line_tokens)
            ):
                hits += 2 if ("_" in term or len(term) >= 9) else 1
                matched_terms_in_file.add(term)
            elif len(term) >= 5 and term in lowered:
                hits += 1
                matched_terms_in_file.add(term)
        if hits > 0:
            score = hits * 4 + (20 if matched_def_symbol else (3 if def_match else 0))
            line_hits.append((idx, score, line, current_symbol))
            if score > best_line_score:
                best_line_score = score
                best_symbol = current_symbol
                best_symbol_line = idx

    is_test = _repo_map._is_test_file(file_path)
    if not line_hits and path_score == 0:
        return None

    total_score = (
        path_score
        + def_symbol_bonus
        + len(matched_terms_in_file) * 10
        + sum(item[1] for item in sorted(line_hits, key=lambda x: -x[1])[:5])
    )
    if is_test and not wants_test:
        total_score = max(1, total_score // 3)

    return {
        "file": str(file_path),
        "score": total_score,
        "path_score": path_score,
        "matched_terms": len(matched_terms_in_file),
        "line_hits": line_hits,
        "full_file_tokens": full_tokens,
        "total_lines": len(lines),
        "best_symbol": best_symbol,
        "best_line": best_symbol_line if line_hits else 1,
        "is_test": is_test,
    }


def _slice_file_spans_worker(
    args: tuple[Path, dict[str, Any], int, int, int, float | None],
) -> dict[str, Any]:
    root, candidate, max_spans_per_file, context_radius, max_parse_bytes, deadline_monotonic = args
    file_path = Path(str(candidate["file"]))
    if _deadline_expired(deadline_monotonic):
        return {"file": str(file_path), "spans": [], "full_file_tokens": 0}
    text, read_reason = _read_confined_text(root, file_path, max_parse_bytes)
    if text is None:
        omission_payload: dict[str, Any] = {
            "file": str(file_path),
            "spans": [],
            "full_file_tokens": 0,
        }
        if read_reason in ("unreadable", "oversized"):
            omission_payload["path"] = str(file_path)
            omission_payload["_read_omission"] = read_reason
        return omission_payload
    if _deadline_expired(deadline_monotonic):
        return {"file": str(file_path), "spans": [], "full_file_tokens": 0}

    lines = split_source_lines(text)
    total_lines = len(lines)
    full_file_tokens = max(1, _repo_map._estimate_tokens(text))
    line_hits: list[tuple[int, int, str, str | None]] = list(candidate.get("line_hits") or [])
    if not line_hits:
        end = min(total_lines, max(1, context_radius * 2 + 1))
        snippet_lines = lines[:end]
        snippet_text = "\n".join(snippet_lines)
        return {
            "file": str(file_path),
            "full_file_tokens": full_file_tokens,
            "spans": [
                {
                    "file": str(file_path),
                    "start_line": 1,
                    "end_line": end,
                    "symbol": candidate.get("best_symbol"),
                    "text": snippet_text,
                    "line_map": [
                        {"line": idx, "text": content}
                        for idx, content in enumerate(snippet_lines, start=1)
                    ],
                    "matched_lines": [],
                    "token_estimate": max(1, _repo_map._estimate_tokens(snippet_text)),
                    "evidence": ["verbatim-span", "parallel-read-only"],
                }
            ],
        }

    top_hits = sorted(line_hits, key=lambda item: (-item[1], item[0]))[: max_spans_per_file * 2]
    windows: list[tuple[int, int, list[int], str | None]] = []
    for line_no, _score, _line, symbol in sorted(top_hits, key=lambda item: item[0]):
        start = max(1, line_no - context_radius)
        end = min(total_lines, line_no + context_radius)
        if windows and start <= windows[-1][1] + 2:
            prev_start, prev_end, prev_lines, prev_sym = windows[-1]
            windows[-1] = (
                prev_start,
                max(prev_end, end),
                [*prev_lines, line_no],
                prev_sym or symbol,
            )
        else:
            windows.append((start, end, [line_no], symbol))

    selected_windows = windows[:max_spans_per_file]
    spans: list[dict[str, Any]] = []
    for start, end, matched_lines, symbol in selected_windows:
        snippet_lines = lines[start - 1 : end]
        snippet_text = "\n".join(snippet_lines)
        tok_est = max(1, _repo_map._estimate_tokens(snippet_text))
        spans.append({
            "file": str(file_path),
            "start_line": start,
            "end_line": end,
            "symbol": symbol,
            "text": snippet_text,
            "line_map": [
                {"line": idx, "text": content}
                for idx, content in enumerate(snippet_lines, start=start)
            ],
            "matched_lines": matched_lines,
            "token_estimate": tok_est,
            "evidence": ["verbatim-span", "parallel-read-only"],
        })

    return {
        "file": str(file_path),
        "full_file_tokens": full_file_tokens,
        "spans": spans,
    }


def _neighbor_files_for_candidates(
    candidates: list[dict[str, Any]],
    all_context_files: list[Path],
    *,
    limit: int = 3,
) -> list[Path]:
    selected_paths = {os.path.normcase(os.path.abspath(str(c["file"]))) for c in candidates}
    stems = [Path(str(c["file"])).stem.lower() for c in candidates if Path(str(c["file"])).stem]
    neighbors: list[Path] = []
    for fp in all_context_files:
        key = os.path.normcase(os.path.abspath(str(fp)))
        if key in selected_paths:
            continue
        fp_stem = fp.stem.lower()
        if any(stem in fp_stem or fp_stem in stem for stem in stems if len(stem) >= 4):
            neighbors.append(fp)
            if len(neighbors) >= limit:
                break
    return neighbors


def _fit_span_to_budget(span: dict[str, Any], remaining_tokens: int) -> dict[str, Any] | None:
    if remaining_tokens <= 0:
        return None
    tok = int(span["token_estimate"])
    if tok <= remaining_tokens:
        return span

    line_map = list(span.get("line_map") or [])
    if not line_map:
        return None

    selected_entries: list[dict[str, Any]] = []
    for entry in line_map:
        candidate_entries = [*selected_entries, entry]
        candidate_text = "\n".join(str(item["text"]) for item in candidate_entries)
        if max(1, _repo_map._estimate_tokens(candidate_text)) <= remaining_tokens:
            selected_entries = candidate_entries
        else:
            break

    if not selected_entries:
        first_entry = line_map[0]
        raw_line = str(first_entry["text"])
        lo, hi = 0, len(raw_line)
        best_prefix = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate_text = raw_line[:mid]
            est = _repo_map._estimate_tokens(candidate_text) if candidate_text else 0
            if est <= remaining_tokens:
                best_prefix = candidate_text
                lo = mid + 1
            else:
                hi = mid - 1
        if not best_prefix:
            best_prefix = raw_line[:1]
        selected_entries = [{"line": int(first_entry["line"]), "text": best_prefix}]

    fitted_text = "\n".join(str(item["text"]) for item in selected_entries)
    fitted_tokens = max(1, _repo_map._estimate_tokens(fitted_text))
    if fitted_tokens > remaining_tokens:
        return None
    end_line = int(selected_entries[-1]["line"])
    matched_lines = [int(ln) for ln in (span.get("matched_lines") or []) if int(ln) <= end_line]
    evidence = list(span.get("evidence") or [])
    if "truncated-to-budget" not in evidence:
        evidence.append("truncated-to-budget")
    return {
        **span,
        "end_line": end_line,
        "text": fitted_text,
        "line_map": selected_entries,
        "matched_lines": matched_lines,
        "token_estimate": fitted_tokens,
        "evidence": evidence,
    }


def _run_bounded_pool(
    worker_fn: Callable[[Any], Any],
    tasks: list[Any],
    *,
    max_workers: int,
    thread_name_prefix: str,
    deadline_monotonic: float | None,
) -> tuple[list[Any], bool]:
    if not tasks:
        return [], False
    if _deadline_expired(deadline_monotonic):
        return [], True

    def _guarded_worker(item: Any) -> Any:
        try:
            return worker_fn(item)
        finally:
            _FAST_CONTEXT_WORKER_SEMAPHORE.release()

    pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
    timed_out = False
    ordered_results: dict[int, Any] = {}
    pending: set[Future[Any]] = set()
    try:
        future_to_idx: dict[Future[Any], int] = {}
        for idx, task in enumerate(tasks):
            if _deadline_expired(deadline_monotonic):
                timed_out = True
                break
            if deadline_monotonic is None:
                acquired = _FAST_CONTEXT_WORKER_SEMAPHORE.acquire()
            else:
                remaining = max(0.0, deadline_monotonic - time.monotonic())
                acquired = _FAST_CONTEXT_WORKER_SEMAPHORE.acquire(timeout=remaining)
            if not acquired:
                timed_out = True
                break
            submitted = False
            try:
                future_to_idx[pool.submit(_guarded_worker, task)] = idx
                submitted = True
            finally:
                if not submitted:
                    _FAST_CONTEXT_WORKER_SEMAPHORE.release()
        pending = set(future_to_idx)
        while pending and not timed_out:
            timeout = (
                None
                if deadline_monotonic is None
                else max(0.0, deadline_monotonic - time.monotonic())
            )
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            # Always harvest completed futures before checking deadline expiry so
            # unreadable omissions completed at the boundary are never dropped.
            for fut in done:
                ordered_results[future_to_idx[fut]] = fut.result()
            if _deadline_expired(deadline_monotonic):
                timed_out = True
                break
        if timed_out:
            still_pending: set[Future[Any]] = set()
            for fut in pending:
                if fut.done():
                    ordered_results[future_to_idx[fut]] = fut.result()
                elif fut.cancel():
                    _FAST_CONTEXT_WORKER_SEMAPHORE.release()
                else:
                    still_pending.add(fut)
            pending = still_pending
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
    return [ordered_results[i] for i in sorted(ordered_results)], timed_out


def run_fast_context_explore(
    query: str,
    path: str = ".",
    *,
    max_turns: int = _DEFAULT_MAX_TURNS,
    max_workers: int = _DEFAULT_MAX_WORKERS,
    max_files: int = _DEFAULT_MAX_FILES,
    max_spans_per_file: int = _DEFAULT_MAX_SPANS_PER_FILE,
    context_radius: int = _DEFAULT_CONTEXT_RADIUS,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
    max_repo_files: int | None = None,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """Run bounded multi-turn parallel read-only exploration with verbatim span compaction."""
    bounded_turns = max(1, min(int(max_turns), _MAX_ALLOWED_TURNS))
    bounded_workers = max(1, min(int(max_workers), _MAX_ALLOWED_WORKERS))
    bounded_files = max(1, min(int(max_files), 16))
    bounded_spans = max(1, min(int(max_spans_per_file), 8))
    bounded_radius = max(0, min(int(context_radius), 20))
    bounded_tokens = max(1, min(int(max_tokens), _MAX_ALLOWED_TOKENS))

    raw_path = Path(path).expanduser()
    try:
        raw_st = raw_path.lstat()
    except OSError as exc:
        raise FileNotFoundError(f"Path not found: {path}") from exc
    if stat.S_ISLNK(raw_st.st_mode) or (getattr(raw_st, "st_file_attributes", 0) & 0x400):
        raise ValueError(f"Path cannot be a symlink or reparse point: {path}")

    root = _repo_map._resolved_input_path(path)
    if not _repo_map._path_exists_with_receipt(root):
        raise FileNotFoundError(f"Path not found: {path}")

    context_root = root if _repo_map._is_dir_with_receipt(root) else root.parent
    raw_limit = (
        int(max_repo_files)
        if max_repo_files is not None
        else _repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT
    )
    effective_limit = max(1, min(raw_limit, _MAX_ALLOWED_REPO_FILES))
    walk_deadline = _repo_map._DeadlineBreakFlag()
    walk_unreadable = _repo_map._UnreadablePathFlag()
    repo_limit_hit = False
    if _repo_map._is_dir_with_receipt(root):
        raw_files = _repo_map._iter_repo_files(
            root,
            max_files=effective_limit + 1,
            deadline_monotonic=deadline_monotonic,
            deadline_hit=walk_deadline,
            unreadable_hit=walk_unreadable,
        )
        repo_limit_hit = len(raw_files) > effective_limit
        raw_files = raw_files[:effective_limit]
        context_files = [
            current
            for current in raw_files
            if _repo_map._is_repo_context_file(current, context_root)
        ]
    else:
        context_files = [root]

    terms = _extract_query_terms(query)
    wants_test = "test" in terms or "tests" in terms
    max_parse_bytes = _repo_map._max_parse_bytes()

    turns_used = 1
    parallel_ops = 0
    deadline_hit = walk_deadline.hit or _deadline_expired(deadline_monotonic)
    unreadable_hit = walk_unreadable.hit
    partial = deadline_hit or unreadable_hit

    # Turn 1: Bounded parallel map + lexical grep scoring
    omitted_unreadable_paths: set[str] = set()
    omitted_oversized_paths: set[str] = set()

    def _consume_read_omission(item: dict[str, Any] | None) -> bool:
        if item is None:
            return True
        omission = item.get("_read_omission")
        if omission not in ("unreadable", "oversized"):
            return False
        raw_path = item.get("path") or item.get("file") or ""
        norm_path = (
            os.path.normcase(os.path.abspath(str(raw_path)))
            if raw_path
            else f"<unknown:{id(item)}>"
        )
        if omission == "unreadable":
            omitted_unreadable_paths.add(norm_path)
        else:
            omitted_oversized_paths.add(norm_path)
        return True

    scored_candidates: list[dict[str, Any]] = []
    if context_files and terms and not partial:
        tasks = [
            (context_root, fp, terms, wants_test, max_parse_bytes, deadline_monotonic)
            for fp in context_files
        ]
        parallel_ops += len(tasks)
        t1_results, t1_timed_out = _run_bounded_pool(
            _score_file_worker,
            tasks,
            max_workers=bounded_workers,
            thread_name_prefix="tg-fast-context-t1",
            deadline_monotonic=deadline_monotonic,
        )
        for item in t1_results:
            if not _consume_read_omission(item) and item is not None:
                scored_candidates.append(item)
        if t1_timed_out:
            partial = True

    scored_candidates.sort(
        key=lambda item: (-int(item["score"]), -int(item["matched_terms"]), str(item["file"]))
    )
    selected_candidates = scored_candidates[:bounded_files]

    all_spans: list[dict[str, Any]] = []
    naive_full_file_tokens = 0
    compacted_tokens = 0

    def _admit_spans(sliced_list: list[dict[str, Any]]) -> None:
        nonlocal naive_full_file_tokens, compacted_tokens
        for sliced in sliced_list:
            naive_full_file_tokens += int(sliced["full_file_tokens"])
            for span in sliced["spans"]:
                remaining_tokens = bounded_tokens - compacted_tokens
                if remaining_tokens <= 0:
                    break
                tok = int(span["token_estimate"])
                if tok <= remaining_tokens:
                    all_spans.append(span)
                    compacted_tokens += tok
                elif compacted_tokens == 0:
                    fitted = _fit_span_to_budget(span, remaining_tokens)
                    if fitted is not None:
                        all_spans.append(fitted)
                        compacted_tokens += int(fitted["token_estimate"])

    # Turn 2: Bounded parallel verbatim span slice + compaction
    if bounded_turns >= 2 and selected_candidates and not partial:
        if _deadline_expired(deadline_monotonic):
            partial = True
        else:
            turns_used = 2
            slice_tasks = [
                (
                    context_root,
                    cand,
                    bounded_spans,
                    bounded_radius,
                    max_parse_bytes,
                    deadline_monotonic,
                )
                for cand in selected_candidates
            ]
            parallel_ops += len(slice_tasks)
            sliced_results, t2_timed_out = _run_bounded_pool(
                _slice_file_spans_worker,
                slice_tasks,
                max_workers=bounded_workers,
                thread_name_prefix="tg-fast-context-t2",
                deadline_monotonic=deadline_monotonic,
            )
            if t2_timed_out:
                partial = True
            for sliced in sliced_results:
                _consume_read_omission(sliced)
            _admit_spans(sliced_results)

    # Turn 3+: Optional bounded parallel neighbor verification slice
    if (
        bounded_turns >= 3
        and selected_candidates
        and not partial
        and compacted_tokens < bounded_tokens
    ):
        if _deadline_expired(deadline_monotonic):
            partial = True
        else:
            neighbors = _neighbor_files_for_candidates(selected_candidates, context_files, limit=3)
            if neighbors:
                turns_used = 3
                neighbor_tasks = [
                    (context_root, fp, terms, True, max_parse_bytes, deadline_monotonic)
                    for fp in neighbors
                ]
                parallel_ops += len(neighbor_tasks)
                t3_results, t3_timed_out = _run_bounded_pool(
                    _score_file_worker,
                    neighbor_tasks,
                    max_workers=bounded_workers,
                    thread_name_prefix="tg-fast-context-t3",
                    deadline_monotonic=deadline_monotonic,
                )
                if t3_timed_out:
                    partial = True
                neighbor_candidates = [
                    item
                    for item in t3_results
                    if not _consume_read_omission(item) and item is not None
                ]
                if neighbor_candidates and not partial:
                    if _deadline_expired(deadline_monotonic):
                        partial = True
                    else:
                        slice_tasks = [
                            (
                                context_root,
                                cand,
                                1,
                                max(1, bounded_radius - 1),
                                max_parse_bytes,
                                deadline_monotonic,
                            )
                            for cand in neighbor_candidates[:2]
                        ]
                        parallel_ops += len(slice_tasks)
                        t3_slices, t3_slice_timed_out = _run_bounded_pool(
                            _slice_file_spans_worker,
                            slice_tasks,
                            max_workers=bounded_workers,
                            thread_name_prefix="tg-fast-context-t3-slice",
                            deadline_monotonic=deadline_monotonic,
                        )
                        if t3_slice_timed_out:
                            partial = True
                        for sliced in t3_slices:
                            _consume_read_omission(sliced)
                        _admit_spans(t3_slices)

    if naive_full_file_tokens == 0 and selected_candidates:
        naive_full_file_tokens = sum(int(c["full_file_tokens"]) for c in selected_candidates)

    tokens_saved = max(0, naive_full_file_tokens - compacted_tokens)
    token_reduction_pct = (
        round((tokens_saved / naive_full_file_tokens) * 100.0, 2)
        if naive_full_file_tokens > 0
        else 0.0
    )

    primary_target: dict[str, Any] = {
        "file": str(selected_candidates[0]["file"]) if selected_candidates else "",
        "symbol": selected_candidates[0].get("best_symbol") if selected_candidates else None,
        "kind": "symbol"
        if (selected_candidates and selected_candidates[0].get("best_symbol"))
        else "file",
        "line": int(selected_candidates[0].get("best_line") or 1) if selected_candidates else 1,
        "confidence": 0.85 if selected_candidates else 0.0,
        "evidence": ["parallel-read-only", "verbatim-span"],
    }
    alternative_targets = [
        {
            "file": str(cand["file"]),
            "symbol": cand.get("best_symbol"),
            "kind": "symbol" if cand.get("best_symbol") else "file",
            "line": int(cand.get("best_line") or 1),
            "score": int(cand["score"]),
        }
        for cand in selected_candidates[1:5]
    ]

    omitted_unreadable_files = len(omitted_unreadable_paths)
    omitted_oversized_files = len(omitted_oversized_paths)
    incomplete_cause: str | None = None
    if unreadable_hit or omitted_unreadable_files > 0:
        incomplete_cause = "unreadable"
    elif deadline_hit or partial:
        incomplete_cause = "deadline"
    elif repo_limit_hit:
        incomplete_cause = "max_repo_files"
    elif omitted_oversized_files > 0:
        incomplete_cause = "max_parse_bytes"
    incomplete_status = incomplete_cause is not None
    budget_remediable = incomplete_cause in ("deadline", "max_repo_files", "max_parse_bytes")
    incomplete_payload: dict[str, Any] = {
        "status": incomplete_status,
        "cause": incomplete_cause,
        "budget_remediable": budget_remediable,
    }
    if omitted_unreadable_files > 0:
        incomplete_payload["omitted_unreadable_files"] = omitted_unreadable_files
    if omitted_oversized_files > 0:
        incomplete_payload["omitted_oversized_files"] = omitted_oversized_files

    return {
        "version": 1,
        "schema_version": 1,
        "routing_backend": "FastContext",
        "routing_reason": "fast-context-parallel-explore",
        "sidecar_used": False,
        "mode": "fast_context",
        "read_only": True,
        "path": str(root),
        "query": query,
        "turns_used": turns_used,
        "max_turns": bounded_turns,
        "parallel_workers": bounded_workers,
        "parallel_ops": parallel_ops,
        "files_considered": len(context_files),
        "localized_files": [
            {
                "file": str(cand["file"]),
                "score": int(cand["score"]),
                "matched_terms": int(cand["matched_terms"]),
                "matched_line_count": len(cand["line_hits"]),
                "full_file_tokens": int(cand["full_file_tokens"]),
            }
            for cand in selected_candidates
        ],
        "primary_target": primary_target,
        "alternative_targets": alternative_targets,
        "spans": all_spans,
        "token_budget": {
            "max_tokens": bounded_tokens,
            "compacted_tokens": compacted_tokens,
            "naive_full_file_tokens": naive_full_file_tokens,
            "tokens_saved": tokens_saved,
            "token_reduction_pct": token_reduction_pct,
        },
        "incomplete": incomplete_payload,
    }


_FAST_CONTEXT_REASON_CLASS: dict[str, str] = {
    "unreadable": "unreadable_path",
    "deadline": "deadline",
    "max_repo_files": "scan_limit",
    "max_parse_bytes": "scan_limit",
}

_REASON_CLASS_PRECEDENCE: dict[str, int] = {
    "unreadable_path": 3,
    "deadline": 2,
    "scan_limit": 1,
}

_FAST_CONTEXT_REASON_TEXT: dict[str, str] = {
    "unreadable": "FastContext encountered unreadable paths while exploring the repository.",
    "deadline": "FastContext stopped early when the --deadline expired.",
    "max_repo_files": "FastContext reached the repository file scan limit (--max-repo-files).",
    "max_parse_bytes": "FastContext skipped oversized files exceeding TENSOR_GREP_MAX_PARSE_BYTES.",
}


def _effective_existing_reason_class(payload: dict[str, Any]) -> str | None:
    existing_class = payload.get("incomplete_reason_class")
    best_class = existing_class if isinstance(existing_class, str) and existing_class else None
    if best_class is not None and best_class not in _REASON_CLASS_PRECEDENCE:
        return best_class

    def _promote(candidate: str) -> None:
        nonlocal best_class
        if best_class is None or (
            _REASON_CLASS_PRECEDENCE[candidate] > _REASON_CLASS_PRECEDENCE[best_class]
        ):
            best_class = candidate

    unreadable_paths = payload.get("unreadable_paths")
    if isinstance(unreadable_paths, dict) and unreadable_paths.get("count"):
        _promote("unreadable_path")
    deadline_limit = payload.get("deadline_limit")
    if payload.get("partial_reason") == "deadline" or (
        isinstance(deadline_limit, dict) and deadline_limit.get("deadline_exceeded") is True
    ):
        _promote("deadline")
    for limit_key in ("scan_limit", "caller_scan_limit"):
        limit = payload.get(limit_key)
        if isinstance(limit, dict) and limit.get("possibly_truncated"):
            _promote("scan_limit")
    return best_class


def enrich_prepare_payload_with_fast_context(
    payload: dict[str, Any],
    *,
    query: str,
    path: str,
    max_turns: int = _DEFAULT_MAX_TURNS,
    max_tokens: int = _DEFAULT_MAX_TOKENS,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    """Attach bounded FastContext verbatim span compaction onto a `tg prepare` payload."""
    fast_result = run_fast_context_explore(
        query=query,
        path=path,
        max_turns=max_turns,
        max_tokens=max_tokens,
        deadline_monotonic=deadline_monotonic,
    )
    fast_incomplete = dict(fast_result["incomplete"])
    payload["fast_context"] = {
        "mode": "fast_context",
        "read_only": True,
        "turns_used": fast_result["turns_used"],
        "parallel_workers": fast_result["parallel_workers"],
        "parallel_ops": fast_result["parallel_ops"],
        "localized_files": fast_result["localized_files"],
        "spans": fast_result["spans"],
        "token_budget": fast_result["token_budget"],
        "incomplete": fast_incomplete,
    }
    if fast_incomplete.get("status"):
        payload["fast_context_limit"] = dict(fast_incomplete)
        payload["result_incomplete"] = True
        cause = str(fast_incomplete.get("cause") or "")
        mapped_class = _FAST_CONTEXT_REASON_CLASS.get(cause, "scan_limit")
        existing_class = _effective_existing_reason_class(payload)
        if existing_class is None or (
            existing_class in _REASON_CLASS_PRECEDENCE
            and _REASON_CLASS_PRECEDENCE[mapped_class] >= _REASON_CLASS_PRECEDENCE[existing_class]
        ):
            payload["incomplete_reason_class"] = mapped_class
        else:
            payload["incomplete_reason_class"] = existing_class
        reason_text = _FAST_CONTEXT_REASON_TEXT.get(
            cause, f"FastContext exploration was incomplete ({cause or 'unknown'})."
        )
        existing_reason = payload.get("incomplete_reason")
        if isinstance(existing_reason, str) and existing_reason:
            if reason_text not in existing_reason:
                payload["incomplete_reason"] = f"{existing_reason}; {reason_text}"
        else:
            payload["incomplete_reason"] = reason_text
        if cause == "deadline":
            payload["partial"] = True
            payload["partial_reason"] = payload.get("partial_reason") or "deadline"
            deadline_limit = dict(payload.get("deadline_limit") or {})
            deadline_limit["deadline_exceeded"] = True
            deadline_limit["fast_context"] = True
            payload["deadline_limit"] = deadline_limit
    return payload
