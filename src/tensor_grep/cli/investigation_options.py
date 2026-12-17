"""Shared option validation and final find evidence enrichment."""

from __future__ import annotations

import sys
import time

from tensor_grep.core.dependency_grounding import dependency_grounding, validate_grounding
from tensor_grep.core.pipeline import ConfigurationError
from tensor_grep.core.result import SearchResult


def validate_investigation_options(grounding: str, rerank: str) -> None:
    validate_grounding(grounding)
    if rerank not in {"off", "auto", "cross-encoder"}:
        raise ConfigurationError("rerank must be off, auto, or cross-encoder")


def finish_find(
    result: SearchResult,
    query: str,
    path: str,
    grounding: str,
    rerank: str,
    *,
    deadline_monotonic: float | None,
    max_tokens: int,
) -> SearchResult:
    from tensor_grep.core.cross_encoder import apply_cross_encoder

    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        if rerank != "off":
            raise ConfigurationError("rerank cannot run after the shared deadline")
    result = apply_cross_encoder(result, query, rerank, deadline_monotonic=deadline_monotonic)
    if result.total_matches == 0:
        result.dependency_grounding = None
        return result
    tokens_used = sum(max(1, len(match.text) // 4) for match in result.matches)
    result.dependency_grounding = dependency_grounding(
        path,
        grounding,
        deadline_monotonic=deadline_monotonic,
        max_tokens=max(0, max_tokens - tokens_used) if max_tokens > 0 else None,
    )
    return result


def parse_gpu_device_ids_or_exit(
    raw: str | None,
    *,
    parse_fn: object,
    json_mode: bool,
    exit_error_fn: object,
) -> list[int] | None:
    import typer

    try:
        return parse_fn(raw)  # type: ignore[operator, no-any-return]
    except typer.BadParameter as exc:
        if json_mode and callable(exit_error_fn):
            exit_error_fn("configuration_error", str(exc), json_mode=True)
        raise


def _set_semantic_rank_fallback_reason(all_results: SearchResult) -> None:
    """Probe dense-leg availability and set ``rank_fallback_reason``."""
    from tensor_grep.core.retrieval_dense import dense_available

    available, unavailable_reason = dense_available()
    if not available:
        all_results.rank_fallback_reason = unavailable_reason
        sys.stderr.write(f"tg: {unavailable_reason}\n")


def _note_late_rerank_degraded(all_results: SearchResult, reason: str) -> None:
    """Append (or set) ``rank_fallback_reason`` for a RECOVERABLE late-rerank degrade."""
    if all_results.rank_fallback_reason:
        all_results.rank_fallback_reason = f"{all_results.rank_fallback_reason}; {reason}"
    else:
        all_results.rank_fallback_reason = reason
    sys.stderr.write(f"tg: {reason}\n")


def apply_semantic_zero_match_bm25_fallback(
    all_results: SearchResult,
    pattern: str,
    candidate_files_ordered: list[str],
    *,
    max_count: int | None,
    corpus_chunk_cap: int,
    set_fallback_reason_fn: object,
) -> None:
    """Populate hybrid (or BM25 fallback) hits when ``tg search --semantic`` found 0 regex matches."""
    if max_count is not None and max_count <= 0:
        return
    from tensor_grep.core.retrieval_dense import (
        DenseIndex,
        DenseUnavailableError,
        dense_available,
        load_preferred_dense_model,
    )

    available, _reason = dense_available()
    if not available and callable(set_fallback_reason_fn):
        set_fallback_reason_fn(all_results)
    if not candidate_files_ordered:
        return
    from tensor_grep.core import retrieval_chunker as _retrieval_chunker
    from tensor_grep.core.reranker import rank_chunks, select_deduplicated_find_matches
    from tensor_grep.core.result import MatchLine
    from tensor_grep.core.retrieval_bm25 import Bm25Index
    from tensor_grep.core.retrieval_chunker import Chunk, split_physical_lines
    from tensor_grep.core.retrieval_lexical import split_terms

    chunks: list[Chunk] = []
    corpus_cap_exceeded = False
    corpus_cap_truncated = False
    incomplete_reasons: list[str] = []
    incomplete_reason_class: str | None = None
    total_candidates = len(candidate_files_ordered)
    for file_idx, file_path in enumerate(candidate_files_ordered, start=1):
        chunk_file = _retrieval_chunker.chunk_file
        try:
            if chunk_file is not _retrieval_chunker._UNPATCHED_CHUNK_FILE:
                file_chunks = chunk_file(str(file_path))
                outcome = _retrieval_chunker.ChunkFileOutcome(chunks=file_chunks)
            else:
                outcome = _retrieval_chunker.chunk_file_with_status(str(file_path))
        except OSError as exc:
            reason = (
                f"skipped unreadable file {file_path} ({exc}) -- ranking covers a partial corpus. "
                "More budget will not fix this: the path(s) need to become readable, or scope the "
                "search away from them"
            )
            incomplete_reasons.append(reason)
            incomplete_reason_class = "unreadable_path"
            sys.stderr.write(f"tg: {reason}\n")
            continue
        except RuntimeError as exc:
            reason = f"skipped {file_path}: {exc}"
            incomplete_reasons.append(reason)
            sys.stderr.write(f"tg: {reason}\n")
            continue
        if outcome.skip_reason == "unreadable":
            detail = f" ({outcome.error})" if outcome.error else ""
            reason = (
                f"skipped unreadable file {file_path}{detail} -- ranking covers a partial corpus. "
                "More budget will not fix this: the path(s) need to become readable, or scope the "
                "search away from them"
            )
            incomplete_reasons.append(reason)
            incomplete_reason_class = "unreadable_path"
            sys.stderr.write(f"tg: {reason}\n")
            continue
        if outcome.skip_reason == "oversized":
            detail = f" ({outcome.error})" if outcome.error else ""
            reason = (
                f"skipped oversized file {file_path}{detail} -- ranking covers a partial corpus"
            )
            incomplete_reasons.append(reason)
            if incomplete_reason_class is None:
                incomplete_reason_class = "scan_limit"
            sys.stderr.write(f"tg: {reason}\n")
            continue
        chunks.extend(outcome.chunks)
        if len(chunks) > corpus_chunk_cap:
            corpus_cap_exceeded = True
            corpus_cap_truncated = file_idx < total_candidates
            break
    if corpus_cap_exceeded:
        reason = (
            "semantic ranking unavailable: corpus chunk cap "
            f"({corpus_chunk_cap}) exceeded across the candidate file set -- narrow "
            "the search to fewer files for a semantic rerank"
        )
        all_results.rank_fallback_reason = (
            f"{all_results.rank_fallback_reason}; {reason}"
            if all_results.rank_fallback_reason
            else reason
        )
        sys.stderr.write(f"tg: {reason}\n")
        if corpus_cap_truncated:
            incomplete_reasons.append(reason)
            if incomplete_reason_class is None:
                incomplete_reason_class = "scan_limit"
    if incomplete_reasons:
        all_results.result_incomplete = True
        merged_reason = "; ".join(incomplete_reasons)
        all_results.incomplete_reason = (
            f"{all_results.incomplete_reason}; {merged_reason}"
            if all_results.incomplete_reason
            else merged_reason
        )
        if (
            all_results.incomplete_reason_class == "unreadable_path"
            or incomplete_reason_class == "unreadable_path"
        ):
            all_results.incomplete_reason_class = "unreadable_path"
        elif all_results.incomplete_reason_class is None and incomplete_reason_class is not None:
            all_results.incomplete_reason_class = incomplete_reason_class
    if not chunks:
        return
    query_terms = set(split_terms(pattern))
    top_k = max_count if (max_count is not None and max_count > 0) else 20
    bm25_index = Bm25Index(chunks)
    dense_index: DenseIndex | None = None
    if not corpus_cap_exceeded and available:
        try:
            model, dense_meta = load_preferred_dense_model()
            if dense_meta.get("fallback_reason"):
                reason = str(dense_meta["fallback_reason"])
                all_results.rank_fallback_reason = reason
                sys.stderr.write(f"tg: {reason}\n")
            dense_index = DenseIndex(chunks, model)
        except DenseUnavailableError as exc:
            all_results.rank_fallback_reason = str(exc)
            sys.stderr.write(f"tg: {exc}\n")

    if dense_index is not None:
        try:
            fused_order, rank_fallback = rank_chunks(
                pattern,
                chunks,
                bm25_index=bm25_index,
                dense_index=dense_index,
                late_reranker=None,
            )
            if rank_fallback:
                all_results.rank_fallback_reason = (
                    f"{all_results.rank_fallback_reason}; {rank_fallback}"
                    if all_results.rank_fallback_reason
                    else rank_fallback
                )
            ranked_indices = fused_order
        except DenseUnavailableError as exc:
            _note_late_rerank_degraded(all_results, str(exc))
            dense_index = None
            if not query_terms:
                return
            ranked_indices = [idx for idx, _ in bm25_index.query(pattern, top_k=len(chunks))]
    else:
        if not query_terms:
            return
        ranked_indices = [idx for idx, _ in bm25_index.query(pattern, top_k=len(chunks))]

    if not ranked_indices:
        return

    def _rep_line(chunk: Chunk, terms: set[str]) -> tuple[int, str]:
        lines = split_physical_lines(chunk.text) or [""]
        for offset, line in enumerate(lines):
            if terms & set(split_terms(line)):
                return chunk.start_line + offset, line
        return chunk.start_line, lines[0]

    matches, _ = select_deduplicated_find_matches(
        chunks,
        ranked_indices,
        query_terms,
        limit=top_k,
        why_ranked=False,
        find_representative_line=_rep_line,
    )
    if not matches:
        return
    all_results.matches = [
        MatchLine(m.line_number, m.text, m.file, range=m.range, why_ranked=m.why_ranked)
        for m in matches
    ]
    all_results.total_matches = len(all_results.matches)
    all_results.matched_file_paths = sorted({m.file for m in all_results.matches})
    all_results.total_files = len(all_results.matched_file_paths)
    all_results.match_counts_by_file = {}
    for match in all_results.matches:
        all_results.match_counts_by_file[match.file] = (
            all_results.match_counts_by_file.get(match.file, 0) + 1
        )
    all_results.routing_reason = (
        "semantic_hybrid_fallback" if dense_index is not None else "semantic_bm25_fallback"
    )
