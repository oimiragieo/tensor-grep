"""Re-rank an existing SearchResult by BM25 chunk relevance (and, for the hybrid variant, an
RRF fusion of BM25 + dense embedding [+ opt-in path/filename] relevance).

This is the lightweight post-processing seam for ``tg search --rank`` / ``tg search --semantic``:
the normal backend produces matches in grep order, and this re-orders them by the relevance score
of the chunk that contains each match. Matches whose chunk does not score (or whose file is not in
the corpus) sink to the end. The sort is stable, so equal-score matches keep their original grep
order.
"""

from __future__ import annotations

import dataclasses
import os
import sys
import threading
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, TypeVar

from tensor_grep.core import retrieval_symbols
from tensor_grep.core.hybrid_rrf import (
    HYBRID_SCHEMA_VERSION,
    HybridSQLiteIndex,
    _estimate_query_idf_weight,
    adaptive_idf_rrf_score,
)
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.core.retrieval_bm25 import Bm25Index
from tensor_grep.core.retrieval_chunker import MAX_CHUNKS, Chunk, chunk_file
from tensor_grep.core.retrieval_dense import DenseIndex
from tensor_grep.core.retrieval_fusion import DEFAULT_K, reciprocal_rank_fusion
from tensor_grep.core.retrieval_late import LateReranker, LateRerankUnavailableError
from tensor_grep.core.retrieval_lexical import split_terms
from tensor_grep.io.confined import prepare_directory

HYBRID_INDEX_REL_PATH = Path(".tg_cache") / "hybrid_v1" / "index.sqlite3"
MAX_HYBRID_INDEX_BYTES = 512 * 1024 * 1024
_HYBRID_CACHE_LOCK_TIMEOUT_S = 5.0
_HYBRID_CACHE_RETRY_BASE_S = 0.01
_HYBRID_CACHE_RETRY_MAX_S = 0.08
_WINDOWS_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
_T = TypeVar("_T")

# PR-S2 (channelized RRF, sverklo steal-list #2): a third, opt-in fusion leg that ranks chunks by
# filename-token overlap with the query -- a precision signal (a query mentioning "invoice" should
# surface invoice_parser.py's chunks first). DEFAULT-OFF (gated by `_RRF_CHANNELS_ENV`) so this is
# an additive experiment pending retrieval-quality measurements before any default flip.
# The separate TG_RRF_SYMBOLS channel parses the existing chunk snapshot in retrieval_symbols.
_RRF_CHANNELS_ENV: str = "TG_RRF_CHANNELS"
PATH_CHANNEL_WEIGHT: float = 1.5


def _rrf_channels_enabled() -> bool:
    return os.environ.get(_RRF_CHANNELS_ENV) == "1"


# T5/T6 (design doc "The seam" + "Fail-closed contract",
# docs/plans/design-tensor-grep-late-rerank-2026-07-09.md): a 4th, opt-in, ORDER-ONLY stage that
# MaxSim-reranks the head of the RRF-fused pool via an injected `LateReranker`
# (core/retrieval_late.py, T0-T4, not modified here). The caller (`_apply_semantic_rerank` in
# cli/main.py) owns the `TG_LATE_RERANK=1` gate, late-leg availability, and model load; this
# module only needs the pool size and the latency budget, both read directly from the
# environment right where they are used (mirrors `_RRF_CHANNELS_ENV` above) so `rerank_hybrid`'s
# signature gains a single new `late_reranker` kwarg and nothing else has to be threaded through.
_RERANK_POOL_K_ENV: str = "TG_RERANK_POOL_K"
_RERANK_BUDGET_MS_ENV: str = "TG_RERANK_BUDGET_MS"
_DEFAULT_RERANK_POOL_K: int = 50
_MAX_RERANK_POOL_K: int = 100
_DEFAULT_RERANK_BUDGET_MS: int = 2000
_MAX_RERANK_BUDGET_MS: int = 60_000
_LATE_RERANK_IN_FLIGHT = threading.Lock()

# #128d (backlog cluster-1 P0-CORRECTNESS, MED-1): retrieval_chunker.MAX_CHUNKS bounds a single
# chunk_file() call (per FILE). A matched-file set of many small files can still blow past a sane
# CORPUS-wide total even though no single file trips the per-file guard -- plain `tg search --rank`
# (CLI cli/main.py:7222-7225, MCP cli/mcp_server.py:4258-4263, both funnel through the
# `index is None` / `bm25_index is None` branches below) had NO total cap at all, unlike the
# `--semantic` path's `_SEMANTIC_CORPUS_CHUNK_CAP` (cli/main.py, shipped by #527/A2). This mirrors
# that cap at the shared reranker.py chokepoint instead, so CLI, MCP, and any future caller are
# covered with ZERO call-site edits. Env-tunable (unlike the semantic path's plain constant)
# because an operator may want to raise/lower it without a code change; the default equals
# MAX_CHUNKS, the same threshold the per-file guard and the semantic cap already share, so there is
# still exactly one number to tune in the common case.
_RANK_CORPUS_CHUNK_CAP_ENV: str = "TG_RANK_CORPUS_CHUNK_CAP"


def _int_env(name: str, default: int) -> int:
    """Parse a numeric ``TG_*`` env var, falling back to ``default`` on any missing or
    non-numeric value -- a malformed override must degrade gracefully, never crash the whole
    search (the same fail-closed spirit as the rest of the late-rerank contract)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _path_channel_ranking(chunks: list[Chunk], query: str) -> list[int]:
    """Rank chunk indices by query-token overlap with their file's stem (basename minus
    extension), best-first. Reuses ``retrieval_lexical.split_terms`` -- the same tokenizer the
    BM25 leg uses -- so "parse_invoice" query terms match an "invoice_parser.py" filename despite
    the different word order. Only chunks with at least one overlapping token are included
    (mirrors ``Bm25Index.query`` excluding zero-score docs, so a non-matching filename contributes
    0 to this leg rather than an arbitrary tie-broken rank). Ties break by ascending chunk index
    for full determinism.
    """
    query_terms = set(split_terms(query))
    if not query_terms:
        return []

    scored: list[tuple[int, int]] = []
    for i, chunk in enumerate(chunks):
        stem = os.path.splitext(os.path.basename(chunk.file_path))[0]
        overlap = len(query_terms & set(split_terms(stem)))
        if overlap > 0:
            scored.append((i, overlap))

    ranked = sorted(scored, key=lambda item: (-item[1], item[0]))
    return [chunk_index for chunk_index, _overlap in ranked]


def _rank_corpus_chunk_cap() -> int:
    """The corpus-wide chunk cap for the ``index is None`` / ``bm25_index is None`` build loops
    below -- ``TG_RANK_CORPUS_CHUNK_CAP`` if set to a valid positive int, else :data:`MAX_CHUNKS`.
    A non-positive or malformed override falls back to the default rather than pathologically
    capping at (near) zero -- the same "a malformed override must degrade gracefully" spirit as
    :func:`_int_env`."""
    cap = _int_env(_RANK_CORPUS_CHUNK_CAP_ENV, MAX_CHUNKS)
    return cap if cap > 0 else MAX_CHUNKS


def _chunk_corpus_with_total_cap(
    file_paths: list[str],
    *,
    chunk_size: int,
    overlap: int,
    chunk_mode: str | None = None,
) -> tuple[list[Chunk], str | None]:
    """Chunk every file in ``file_paths`` in order, STOPPING before the accumulated chunk count
    would exceed :func:`_rank_corpus_chunk_cap` -- the chokepoint fix for #128d (MED-1): plain
    `tg search --rank` previously chunked the ENTIRE matched-file set with no total bound (only a
    per-FILE bound existed, ``retrieval_chunker.MAX_CHUNKS``), so a broad query on a large repo
    could rechunk thousands of files before ranking even started -- unbounded CPU/memory, reachable
    from both the CLI and the MCP ``rank``/``tg_search`` tool.

    Returns ``(chunks, fallback_reason)``. ``fallback_reason`` is ``None`` when every file was
    chunked (the common case -- byte-identical to the pre-cap behavior). When the cap trips it is a
    human-readable string the caller MUST surface on the returned ``SearchResult`` (append, never
    clobber -- the same convention every other rank/semantic degrade in this codebase follows, see
    ``rerank_hybrid``'s late-rerank combination below and ``cli/main.py``'s semantic-cap degrade) --
    silently truncating would be indistinguishable from "the corpus was simply small", exactly the
    suppression-reads-as-absence failure the Backend Fail-Closed Contract forbids for a full engine
    swap and this project's partial-results contract forbids for a soft per-item suppression.

    Matches are NEVER dropped by this cap -- the rerank contract is order-only (see each caller's
    docstring). Files left unchunked past the trip point simply have no scored chunk, so their
    matches sink to the end via the existing zero-score path -- identical to how an unmatched file
    behaves today.
    """
    cap = _rank_corpus_chunk_cap()
    chunks: list[Chunk] = []
    fallback_reason: str | None = None
    chunked_file_count = 0
    for path in file_paths:
        if chunk_mode is not None:
            chunks.extend(
                chunk_file(path, chunk_size=chunk_size, overlap=overlap, chunk_mode=chunk_mode)
            )
        else:
            chunks.extend(chunk_file(path, chunk_size=chunk_size, overlap=overlap))
        chunked_file_count += 1
        if len(chunks) > cap:
            fallback_reason = (
                f"bm25 rank corpus cap reached ({cap} chunks over {chunked_file_count} of "
                f"{len(file_paths)} matched files); ranking covers the first "
                f"{chunked_file_count} files, remaining matches keep grep order"
            )
            sys.stderr.write(f"tg: {fallback_reason}\n")
            break
    return chunks, fallback_reason


def rerank_by_bm25(
    result: SearchResult,
    query: str,
    file_paths: list[str],
    *,
    chunk_size: int = 30,
    overlap: int = 5,
    chunk_mode: str | None = None,
    index: Bm25Index | None = None,
) -> SearchResult:
    """Return a copy of ``result`` with matches re-sorted by best BM25 chunk score (desc).

    When ``index`` is not supplied, the corpus built from ``file_paths`` is bounded by
    :func:`_chunk_corpus_with_total_cap` (#128d) -- see its docstring for the chokepoint fix.
    Passing a prebuilt ``index`` (e.g. a caller's own deliberately-capped corpus, as the
    ``--semantic`` degrade path does) bypasses this bound entirely, same as before.
    """
    if not result.matches:
        return dataclasses.replace(result, matches=list(result.matches))

    corpus_cap_reason: str | None = None
    if index is None:
        chunks, corpus_cap_reason = _chunk_corpus_with_total_cap(
            file_paths, chunk_size=chunk_size, overlap=overlap, chunk_mode=chunk_mode
        )
        index = Bm25Index(chunks)

    # Best score per chunk index for this query.
    chunk_scores: dict[int, float] = dict(index.query(query, top_k=max(1, len(index.chunks))))

    # file -> [(start_line, end_line, chunk_index)] for line-containment lookup.
    by_file: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for i, chunk in enumerate(index.chunks):
        by_file[chunk.file_path].append((chunk.start_line, chunk.end_line, i))

    def match_score(match) -> float:  # type: ignore[no-untyped-def]
        best = 0.0
        for start, end, i in by_file.get(match.file, ()):
            if start <= match.line_number <= end:
                best = max(best, chunk_scores.get(i, 0.0))
        return best

    # Stable sort by descending score (Python's sort is stable -> ties keep grep order).
    reranked = sorted(result.matches, key=match_score, reverse=True)
    if corpus_cap_reason is not None:
        # Append rather than overwrite: a pre-existing reason on the input result (should a future
        # caller ever pass one in) must survive alongside the corpus-cap reason -- mirrors
        # rerank_hybrid's late-rerank combination below and cli/main.py's semantic-cap degrade.
        combined_reason = (
            f"{result.rank_fallback_reason}; {corpus_cap_reason}"
            if result.rank_fallback_reason
            else corpus_cap_reason
        )
        result = dataclasses.replace(result, rank_fallback_reason=combined_reason)
    if retrieval_symbols.enabled():
        fused = rerank_hybrid(result, query, file_paths, bm25_index=index)
        evidence = dict(fused.rank_fusion or {})
        symbols = evidence.get("ast_symbols")
        if isinstance(symbols, dict) and symbols.get("ranked_chunks"):
            return fused
        # No exact-definition vote: preserve BM25's score ties in original grep order.
        # In particular, the unrelated optional path channel must not affect --rank here.
        for key in ("combine", "k", "weights"):
            evidence.pop(key, None)
        evidence.update(method="bm25", tie_break="input_match_order")
        return dataclasses.replace(fused, matches=reranked, rank_fusion=evidence)
    return dataclasses.replace(result, matches=reranked)


def _is_retryable_hybrid_cache_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) in _WINDOWS_TRANSIENT_WINERRORS:
        return True
    msg = str(exc)
    return (
        "symbol cache lock deadline exceeded" in msg or "confined source changed during read" in msg
    )


def _retry_hybrid_cache_io(
    fn: Callable[[], _T], *, timeout_s: float = _HYBRID_CACHE_LOCK_TIMEOUT_S
) -> _T:
    import random
    import time

    overall_deadline = time.monotonic() + timeout_s
    attempt = 0
    while True:
        try:
            return fn()
        except OSError as exc:
            remaining = overall_deadline - time.monotonic()
            if remaining <= 0 or not _is_retryable_hybrid_cache_error(exc):
                raise
            delay = min(
                _HYBRID_CACHE_RETRY_MAX_S,
                _HYBRID_CACHE_RETRY_BASE_S * (2 ** min(attempt, 4)),
                remaining,
            )
            delay *= 0.75 + 0.5 * random.random()
            time.sleep(max(0.001, min(delay, remaining)))
            attempt += 1


def _with_hybrid_cache_lock(
    resolved_root: Path,
    db_path: Path,
    fn: Callable[[], _T],
) -> _T:
    import time

    from tensor_grep.cli.symbols_cache_io import cache_lock

    overall_deadline = time.monotonic() + _HYBRID_CACHE_LOCK_TIMEOUT_S

    def _locked() -> _T:
        with cache_lock(resolved_root, db_path, overall_deadline):
            return fn()

    return _retry_hybrid_cache_io(_locked, timeout_s=_HYBRID_CACHE_LOCK_TIMEOUT_S)


def _canonical_hybrid_cache_root(cache_root: Path) -> Path:
    """Anchor ``.tg_cache`` to the canonical git/project root under confinement bounds."""
    from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root

    return resolve_canonical_cache_root(Path(cache_root))


def _validate_hybrid_sqlite_schema(work_db: Path) -> str | None:
    import sqlite3
    import time

    conn = sqlite3.connect(str(work_db))
    try:
        conn.setlimit(sqlite3.SQLITE_LIMIT_TRIGGER_DEPTH, 0)
        conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        # CPU time, not wall time: a busy machine must not make a healthy index look corrupt.
        end = time.thread_time() + 2.0
        conn.set_progress_handler(lambda: int(time.thread_time() >= end), 1000)
        if conn.execute("PRAGMA quick_check").fetchone() != ("ok",):
            return "corrupt_index"
        ver_row = conn.execute("PRAGMA user_version").fetchone()
        user_ver = int(ver_row[0]) if ver_row is not None else 0
        if user_ver != HYBRID_SCHEMA_VERSION:
            return (
                "legacy_schema" if user_ver < HYBRID_SCHEMA_VERSION else "schema_version_mismatch"
            )
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        allowed_tables = {
            "files",
            "documents",
            "documents_fts",
            "documents_fts_content",
            "documents_fts_data",
            "documents_fts_idx",
            "documents_fts_docsize",
            "documents_fts_config",
        }
        if not ({"files", "documents", "documents_fts"} <= tables and tables <= allowed_tables):
            return "corrupt_index"
        triggers = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        normalized_triggers = {
            (str(name), " ".join(str(sql or "").split())) for name, sql in triggers
        }
        expected_trigger = (
            "documents_ad",
            "CREATE TRIGGER documents_ad AFTER DELETE ON documents BEGIN "
            "DELETE FROM documents_fts WHERE rowid = old.id; END",
        )
        if normalized_triggers != {expected_trigger}:
            return "corrupt_index"
        doc_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
        expected_doc_cols = {
            "id",
            "doc_id",
            "file_id",
            "start_line",
            "end_line",
            "inline_content",
            "content_hash",
            "alias_tokens",
            "embedding_blob",
            "binary_blob",
        }
        if doc_cols != expected_doc_cols:
            return "corrupt_index"
        conn.set_progress_handler(None, 0)
        return None
    finally:
        conn.close()


_HYBRID_VIEW_MANIFEST_SYNC_HOOK: Callable[[Path, int], None] | None = None


def register_hybrid_view_manifest_sync(hook: Callable[[Path, int], None] | None) -> None:
    """Register a CLI-layer callback to sync ``hybrid_v1`` into the unified manifest."""
    global _HYBRID_VIEW_MANIFEST_SYNC_HOOK
    _HYBRID_VIEW_MANIFEST_SYNC_HOOK = hook


def _sync_hybrid_view_manifest(resolved_root: Path, *, committed_write: bool) -> None:
    if not committed_write:
        return
    hook = _HYBRID_VIEW_MANIFEST_SYNC_HOOK
    if hook is None:
        return
    try:
        hook(resolved_root, HYBRID_SCHEMA_VERSION)
    except (OSError, ValueError):
        return


def _run_cache_fts_query(
    index: HybridSQLiteIndex,
    query: str,
    chunks: list[Chunk],
    *,
    cache_root: Path | None,
    resolved_root: Path | None,
    db_path: Path | None,
    needs_publish: bool,
    telemetry: dict[str, Any] | None,
) -> tuple[dict[str, int], bool]:
    doc_rows = [
        {
            "doc_id": str(i),
            "content": chunk.text,
            "file_path": chunk.file_path,
            "start_line": chunk.start_line,
            "end_line": chunk.end_line,
            "embedding": None,
        }
        for i, chunk in enumerate(chunks)
    ]
    index.upsert_documents(doc_rows)
    if cache_root is not None:
        index.remove_missing([str(doc["doc_id"]) for doc in doc_rows])
    fts_ranks = index._fts_rankings(query, limit=len(chunks))
    committed_write = False
    if (
        cache_root is not None
        and resolved_root is not None
        and db_path is not None
        and (needs_publish or index._dirty)
    ):
        if not index._is_memory:
            index._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            index._conn.execute("PRAGMA journal_mode=DELETE")
        index.close()
        if index.db_path.stat().st_size > MAX_HYBRID_INDEX_BYTES:
            if telemetry is not None:
                telemetry["hybrid_cache_skipped"] = "exceeds_size_cap"
        else:
            from tensor_grep.io.confined import publish_confined

            payload = index.db_path.read_bytes()
            published_identity = _with_hybrid_cache_lock(
                resolved_root,
                db_path,
                lambda: publish_confined(resolved_root, db_path, payload),
            )
            committed_write = isinstance(published_identity, tuple)
    return fts_ranks, committed_write


def hybrid_rerank(
    query: str,
    chunks: list[Chunk],
    *,
    dense_index: DenseIndex | None = None,
    k: int = DEFAULT_K,
    idf_weight: float | None = None,
    cache_root: Path | None = None,
    telemetry: dict[str, Any] | None = None,
) -> list[int]:
    """Rank chunks using ``HybridSQLiteIndex`` (FTS5 + adaptive IDF-weighted RRF)."""
    if not chunks:
        return []
    import sqlite3
    import stat
    import struct
    import tempfile

    if cache_root is None:
        with HybridSQLiteIndex(":memory:") as index:
            fts_ranks, _committed = _run_cache_fts_query(
                index,
                query,
                chunks,
                cache_root=None,
                resolved_root=None,
                db_path=None,
                needs_publish=False,
                telemetry=telemetry,
            )
    else:
        from tensor_grep.io.confined import read_confined

        resolved_root = _canonical_hybrid_cache_root(cache_root)
        db_path = resolved_root / HYBRID_INDEX_REL_PATH
        _retry_hybrid_cache_io(lambda: prepare_directory(resolved_root, db_path.parent))

        def _read_existing() -> tuple[bytes | None, str | None]:
            try:
                info = db_path.lstat()
            except FileNotFoundError:
                return None, None
            if not stat.S_ISREG(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
                raise OSError(f"symbol cache refuses non-regular source: {db_path}")
            if info.st_size > MAX_HYBRID_INDEX_BYTES:
                return None, "exceeds_size_cap"
            try:
                return read_confined(resolved_root, db_path, MAX_HYBRID_INDEX_BYTES), None
            except OSError as exc:
                if "exceeds" in str(exc):
                    return None, "exceeds_size_cap"
                raise

        raw_bytes, rebuilt_reason = _with_hybrid_cache_lock(resolved_root, db_path, _read_existing)
        committed_write = False
        with tempfile.TemporaryDirectory(prefix="tg_hybrid_") as tmpdir:
            work_db = Path(tmpdir) / "hybrid.sqlite3"
            needs_publish = raw_bytes is None
            if raw_bytes is not None:
                work_db.write_bytes(raw_bytes)
                try:
                    rebuilt_reason = _validate_hybrid_sqlite_schema(work_db)
                except (sqlite3.DatabaseError, struct.error, ValueError):
                    rebuilt_reason = "corrupt_index"
                if rebuilt_reason is not None:
                    for suffix in ("", "-wal", "-shm"):
                        Path(f"{work_db}{suffix}").unlink(missing_ok=True)
                    needs_publish = True
            if rebuilt_reason is not None and telemetry is not None:
                telemetry["hybrid_index_rebuilt_reason"] = rebuilt_reason
            try:
                with HybridSQLiteIndex(work_db) as index:
                    fts_ranks, committed_write = _run_cache_fts_query(
                        index,
                        query,
                        chunks,
                        cache_root=cache_root,
                        resolved_root=resolved_root,
                        db_path=db_path,
                        needs_publish=needs_publish,
                        telemetry=telemetry,
                    )
            except (sqlite3.DatabaseError, struct.error, ValueError):
                if telemetry is not None:
                    telemetry["hybrid_index_rebuilt_reason"] = "corrupt_index"
                for suffix in ("", "-wal", "-shm"):
                    Path(f"{work_db}{suffix}").unlink(missing_ok=True)
                with HybridSQLiteIndex(work_db) as fresh_index:
                    fts_ranks, committed_write = _run_cache_fts_query(
                        fresh_index,
                        query,
                        chunks,
                        cache_root=cache_root,
                        resolved_root=resolved_root,
                        db_path=db_path,
                        needs_publish=True,
                        telemetry=telemetry,
                    )
        if committed_write and db_path.is_file():
            _sync_hybrid_view_manifest(resolved_root, committed_write=committed_write)
    dense_ranks = (
        {
            chunk_idx: rank
            for rank, (chunk_idx, _score) in enumerate(
                dense_index.query(query, top_k=len(chunks)), start=1
            )
        }
        if dense_index is not None
        else {}
    )
    if not fts_ranks and not dense_ranks:
        return []
    resolved_idf_weight = (
        _estimate_query_idf_weight(query, total_docs=len(chunks), fts_hits=len(fts_ranks))
        if idf_weight is None
        else float(idf_weight)
    )
    candidate_ids = {int(doc_id) for doc_id in fts_ranks} | set(dense_ranks)
    scored = [
        (
            adaptive_idf_rrf_score(
                fts_ranks.get(str(idx)),
                dense_ranks.get(idx),
                idf_weight=resolved_idf_weight,
                k=k,
            ),
            idx,
        )
        for idx in candidate_ids
    ]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [idx for _score, idx in scored]


def rank_chunks(
    query: str,
    chunks: list[Chunk],
    *,
    bm25_index: Bm25Index,
    dense_index: DenseIndex | None,
    late_reranker: LateReranker | None,
    k: int = DEFAULT_K,
    dense_weight: float = 1.0,
    combine: Literal["sum", "max"] = "max",
    evidence: dict[str, Any] | None = None,
    hybrid: bool = False,
    cache_root: Path | None = None,
) -> tuple[list[int], str | None]:
    """Fuse BM25 [+ dense] [+ path] chunk rankings via RRF, then optionally MaxSim-rerank the head
    via ``late_reranker`` -- the pure, fail-closed rank core shared by :func:`rerank_hybrid` and
    (per the ``tg find`` plan, Wave 2a) any future caller needing the identical ordering. Extracted
    byte-identically out of ``rerank_hybrid``: callers building their own ``bm25_index`` /
    ``dense_index`` (and, for ``rerank_hybrid``, the corpus-cap chunking) are unaffected -- this
    function only fuses and (optionally) late-reranks an already-built corpus.

    ``dense_weight`` (#189, ledger DENSE-WEIGHT SWEEP): a per-call multiplier on the dense leg's
    RRF weight, relative to the BM25 leg's fixed 1.0 -- ``weights=[1.0, dense_weight]`` when
    ``dense_index`` is present and ``dense_weight`` is non-default. ``dense_weight=1.0`` (the
    default) is a byte-identical no-op: no ``weights`` list is even built for this reason alone, so
    fusion falls through to the exact same ``weights=None`` call ``rerank_hybrid`` (which never
    passes ``dense_weight``) has always made. Composes with the ``TG_RRF_CHANNELS`` path channel
    below: when both are active, the path leg's ``PATH_CHANNEL_WEIGHT`` is appended AFTER the dense
    weight, so ``weights`` becomes ``[1.0, dense_weight, PATH_CHANNEL_WEIGHT]`` -- one entry per
    ``rankings`` leg, in the same order they were built. Ignored (no effect) when
    ``dense_index is None``: there is no dense leg to weight. Callers own picking a non-default
    value; `tg find` is the only current caller that ever does (``cli/main.py``'s
    ``_find_dense_weight``, itself gated behind ``TG_FIND_DENSE_WEIGHT`` and default-OFF).

    ``combine`` (accuracy-leg campaign; passed straight through to
    :func:`~tensor_grep.core.retrieval_fusion.reciprocal_rank_fusion`, see its own docstring for
    the full derivation): ``"max"`` (this function's default, matching that function's own default
    -- an omitted kwarg here is therefore byte-identical to one there) lifts NL/vocabulary-mismatched
    queries (ndcg@10 +62.6% on the frozen 40-query golden set) but REGRESSES single-token
    literal/identifier lookups (measured on ``benchmarks/datasets/literal_golden.jsonl``: sum=1.0
    exact vs max=0.9631) -- a literal query's true answer is often independently ranked #1 by BOTH
    legs, and ``"sum"``'s per-leg-agreement bonus is exactly the signal ``"max"`` discards. `tg
    find` (``cli/main.py``'s ``_find_combine_mode``) is the one caller that ever passes a
    non-default value, choosing per-query on the SAME whitespace predicate
    ``_find_dense_weight`` already uses for its own knob, so the two adaptive decisions can never
    disagree on what counts as literal. :func:`rerank_hybrid` (the ``tg search --semantic`` path)
    never passes this kwarg, so it always gets the default ``"max"`` -- unaffected by this fix.

    ``TG_RRF_SYMBOLS=1`` adds exact parser-backed declaration evidence from the same chunks.
    When a definition matches, it overrides the above weights/combine with equal BM25/dense/AST
    weights and sum RRF; an enabled path leg retains its 1.5 weight. With no definition match,
    the existing fusion is preserved. Optional ``evidence`` receives the actual legs and weights.

    Returns ``(fused_order, rank_fallback_reason)``:

    - ``fused_order``: chunk indices (into ``chunks``) in final rank order -- RRF-fused, then
      MaxSim-reordered over its head when ``late_reranker`` is supplied and does not degrade.
    - ``rank_fallback_reason``: includes any unavailable/incomplete AST leg or late degradation (the
      ``TG_RERANK_BUDGET_MS`` wall-clock budget exceeded, or a recoverable
      :class:`~tensor_grep.core.retrieval_late.LateRerankUnavailableError`). An UNRECOVERABLE
      encode-time fault (anything else, including a ``BackendExecutionError`` or a
      ``KeyboardInterrupt``/``SystemExit`` user-abort) is NOT caught here and propagates to the
      caller, per the Backend Fail-Closed Contract.
    """
    total = max(1, len(chunks))
    symbol_reason: str | None = None
    hybrid_reason: str | None = None
    if hybrid:
        hybrid_telemetry: dict[str, Any] = {}
        fused_order = hybrid_rerank(
            query,
            chunks,
            dense_index=dense_index,
            k=k,
            cache_root=cache_root,
            telemetry=hybrid_telemetry,
        )
        if hybrid_telemetry:
            if evidence is not None:
                evidence.update(hybrid_telemetry)
            hybrid_parts = [f"{key}={val}" for key, val in sorted(hybrid_telemetry.items())]
            hybrid_reason = "; ".join(hybrid_parts)
            sys.stderr.write(f"tg: {hybrid_reason}\n")
    else:
        bm25_ranking = [chunk_idx for chunk_idx, _ in bm25_index.query(query, top_k=total)]
        rankings: list[list[int]] = [bm25_ranking]
        if dense_index is not None:
            dense_ranking = [chunk_idx for chunk_idx, _ in dense_index.query(query, top_k=total)]
            rankings.append(dense_ranking)

        weights: list[float] | None = None
        path_ranking: list[int] = []
        if dense_index is not None and dense_weight != 1.0:
            weights = [1.0, dense_weight]
        if _rrf_channels_enabled():
            weights = weights if weights is not None else [1.0] * len(rankings)
            path_ranking = _path_channel_ranking(chunks, query)
            if path_ranking:
                rankings.append(path_ranking)
                weights.append(PATH_CHANNEL_WEIGHT)

        if retrieval_symbols.enabled():
            symbol_order, symbol_evidence = retrieval_symbols.symbol_ranking(chunks, query)
            if symbol_order:
                rankings.append(symbol_order)
                # Exact definitions use equal AST/lexical/dense agreement votes.
                # Queries without definition evidence keep their existing ordering.
                weights = [1.0] * len(rankings)
                if path_ranking:
                    weights[-2] = PATH_CHANNEL_WEIGHT
                combine = "sum"
            symbol_reason = retrieval_symbols.fallback_reason(symbol_evidence)
            if evidence is not None:
                evidence.update(
                    method="rrf",
                    combine=combine,
                    k=k,
                    bm25={"evidence": "lexical", "ranked_chunks": len(bm25_ranking)},
                    dense={"evidence": "model", "available": dense_index is not None},
                    ast_symbols=symbol_evidence,
                    weights={
                        "bm25": 1.0,
                        "dense": (1.0 if symbol_order else dense_weight)
                        if dense_index is not None
                        else 0.0,
                        "ast_symbols": 1.0 if symbol_order else 0.0,
                        "path": PATH_CHANNEL_WEIGHT if path_ranking else 0.0,
                    },
                )
        fused_order = reciprocal_rank_fusion(rankings, k=k, weights=weights, combine=combine)

    # T5/T6: the late-interaction splice. Order-only over `fused_order`'s chunk indices -- same
    # matches, same membership, same JSON shape (design doc "The seam"). `late_reranker=None`
    # (the default) skips this block entirely: byte-identical to the pre-T5 fused order.
    late_fallback_reason: str | None = None
    if late_reranker is not None:
        pool_k = max(
            0, min(_int_env(_RERANK_POOL_K_ENV, _DEFAULT_RERANK_POOL_K), _MAX_RERANK_POOL_K)
        )
        raw_budget_ms = _int_env(_RERANK_BUDGET_MS_ENV, _DEFAULT_RERANK_BUDGET_MS)
        budget_ms = (
            _DEFAULT_RERANK_BUDGET_MS
            if raw_budget_ms <= 0
            else min(raw_budget_ms, _MAX_RERANK_BUDGET_MS)
        )
        head = fused_order[:pool_k]
        rerank_result: list[list[int]] = []
        rerank_error: list[BaseException] = []
        handoff = threading.Lock()
        ownership = "pending"

        def _run_late_rerank() -> None:
            nonlocal ownership
            with handoff:
                if ownership == "cancelled":
                    return
                ownership = "worker"
            try:
                rerank_result.append(
                    late_reranker.rerank(query, [chunks[i].text for i in head], head)
                )
            except (
                BaseException
            ) as exc:  # classified + re-raised (if non-recoverable) by the caller
                rerank_error.append(exc)
            finally:
                _LATE_RERANK_IN_FLIGHT.release()

        worker = threading.Thread(target=_run_late_rerank, name="tg-late-rerank", daemon=True)
        if not _LATE_RERANK_IN_FLIGHT.acquire(blocking=False):
            late_fallback_reason = "late rerank unavailable: another rerank is in progress"
            sys.stderr.write(f"tg: {late_fallback_reason}\n")
            reasons = [
                reason for reason in (symbol_reason, hybrid_reason, late_fallback_reason) if reason
            ]
            return fused_order, "; ".join(reasons) or None
        try:
            worker.start()
        except BaseException:
            with handoff:
                if ownership == "pending":
                    ownership = "cancelled"
                    _LATE_RERANK_IN_FLIGHT.release()
            raise
        worker.join(timeout=budget_ms / 1000.0)

        if worker.is_alive():
            # shortcut: a stuck worker keeps reranking unavailable until restart; use process isolation for recovery.
            late_fallback_reason = (
                f"late rerank unavailable: budget exceeded (>{budget_ms}ms at pool_k={pool_k})"
            )
            sys.stderr.write(f"tg: {late_fallback_reason}\n")
        elif rerank_error:
            exc = rerank_error[0]
            if isinstance(exc, LateRerankUnavailableError):
                # RECOVERABLE (e.g. a malformed embedding shape): degrade, never crash.
                late_fallback_reason = str(exc)
                sys.stderr.write(f"tg: {late_fallback_reason}\n")
            else:
                # A genuine encode-time fault -> propagate (Backend Fail-Closed Contract): never
                # silently degrade a real error into a plausible-but-wrong ranking.
                raise exc
        else:
            fused_order = rerank_result[0] + fused_order[pool_k:]

    reasons = [reason for reason in (symbol_reason, hybrid_reason, late_fallback_reason) if reason]
    return fused_order, "; ".join(reasons) or None


def rerank_hybrid(
    result: SearchResult,
    query: str,
    file_paths: list[str],
    *,
    chunk_size: int = 30,
    overlap: int = 5,
    chunk_mode: str | None = None,
    k: int = DEFAULT_K,
    bm25_index: Bm25Index | None = None,
    dense_index: DenseIndex | None = None,
    late_reranker: LateReranker | None = None,
) -> SearchResult:
    """Return a copy of ``result`` re-sorted by best RRF-fused (BM25 + dense) chunk score (desc).

    Mirrors :func:`rerank_by_bm25`: SAME matches as the input, only the order changes. The BM25
    leg always runs; the dense leg is optional -- the caller owns dense-leg availability and the
    fail-closed BM25-only degrade (see ``core/retrieval_dense.py``), so ``dense_index=None`` here
    simply means "fuse with the BM25 leg alone" (still routed through RRF).

    A third, opt-in PATH channel (see :func:`_path_channel_ranking`) ranks chunks by
    filename-token overlap with the query at ``PATH_CHANNEL_WEIGHT`` (1.5x) vs the BM25/dense
    legs' implicit 1.0x. It is gated behind the ``TG_RRF_CHANNELS=1`` environment variable and is
    DEFAULT-OFF: with the flag unset (the default), fusion runs BM25 [+ dense] with
    ``weights=None`` exactly as before -- a byte-identical no-op (see
    :func:`~tensor_grep.core.retrieval_fusion.reciprocal_rank_fusion`) -- so this is a zero-risk
    additive change pending a golden-set default-flip in a separate PR.

    ``late_reranker`` (optional, T5, design doc "The seam"): a 4th, ORDER-ONLY stage layered on
    top of the fused ranking above -- it MaxSim-reranks the head of ``fused_order`` (size
    ``TG_RERANK_POOL_K``, default 50, hard-capped at 100) and leaves the tail untouched in its RRF
    order. Same matches, same membership, same JSON shape -- only a permutation of the head.
    ``late_reranker=None`` (the default) skips this stage entirely: a byte-identical no-op,
    mirroring ``dense_index=None`` and the ``TG_RRF_CHANNELS`` pattern above. The caller
    (``_apply_semantic_rerank`` in ``cli/main.py``) owns late-leg availability and model load; a
    RECOVERABLE failure at rerank time (a malformed embedding shape, or the
    ``TG_RERANK_BUDGET_MS`` latency budget -- default 2000ms -- exceeded) degrades in-place here
    to the plain RRF order for that pool and is reported via the returned result's
    ``rank_fallback_reason`` (appended, never clobbering an existing reason); an UNRECOVERABLE
    ``BackendExecutionError`` from the injected encoder is NOT caught here and propagates to the
    CLI boundary, per the Backend Fail-Closed Contract.

    NOTE (F15): a BM25-only RRF degrade is NOT byte-identical to :func:`rerank_by_bm25` on a BM25
    SCORE TIE -- RRF breaks ties by ascending chunk index, whereas ``rerank_by_bm25``'s stable sort
    preserves grep order. Both are valid orderings; when ``--semantic`` is requested the fused path
    is authoritative, so this is a benign ordering divergence, not a correctness gap.
    """
    if not result.matches:
        return dataclasses.replace(result, matches=list(result.matches))

    corpus_cap_reason: str | None = None
    if bm25_index is None:
        chunks, corpus_cap_reason = _chunk_corpus_with_total_cap(
            file_paths, chunk_size=chunk_size, overlap=overlap, chunk_mode=chunk_mode
        )
        bm25_index = Bm25Index(chunks)
    chunks = bm25_index.chunks

    fusion_evidence: dict[str, Any] | None = {} if retrieval_symbols.enabled() else None
    fused_order, late_rank_fallback_reason = rank_chunks(
        query,
        chunks,
        bm25_index=bm25_index,
        dense_index=dense_index,
        late_reranker=late_reranker,
        k=k,
        evidence=fusion_evidence,
    )

    # Position in the fused order is a monotonic proxy for the underlying RRF score: RRF ties are
    # already broken by ascending chunk index before this list is built, so using position
    # preserves the exact fused ordering while giving `match_score` below a single comparable
    # per-chunk number (mirrors `chunk_scores` in `rerank_by_bm25`).
    fused_score: dict[int, float] = {
        chunk_idx: 1.0 / (1 + position) for position, chunk_idx in enumerate(fused_order)
    }

    # file -> [(start_line, end_line, chunk_index)] for line-containment lookup.
    by_file: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for i, chunk in enumerate(chunks):
        by_file[chunk.file_path].append((chunk.start_line, chunk.end_line, i))

    def match_score(match) -> float:  # type: ignore[no-untyped-def]
        best = 0.0
        for start, end, i in by_file.get(match.file, ()):
            if start <= match.line_number <= end:
                best = max(best, fused_score.get(i, 0.0))
        return best

    # Stable sort by descending fused score (Python's sort is stable -> ties keep grep order).
    reranked = sorted(result.matches, key=match_score, reverse=True)
    # Append rather than overwrite, folding in EVERY reason source in the order it was produced:
    # the caller's own pre-existing reason (e.g. a dense-leg degrade set before this call), then
    # the corpus-cap reason (#128d, set while building the BM25 index above), then the late-rerank
    # reason (set last, during the late-interaction stage above) -- see T6's bidirectional
    # invariant (exactly one of "order provably changed, reason untouched" / "reason non-None"
    # holds; this is the "reason non-None" side, generalized from two sources to three).
    combined_parts = [
        part
        for part in (result.rank_fallback_reason, corpus_cap_reason, late_rank_fallback_reason)
        if part
    ]
    if combined_parts:
        return dataclasses.replace(
            result,
            matches=reranked,
            rank_fallback_reason="; ".join(combined_parts),
            rank_fusion=fusion_evidence,
        )
    return dataclasses.replace(result, matches=reranked, rank_fusion=fusion_evidence)


def route_labels(
    dense_index: object | None,
    fusion: dict[str, object] | None = None,
    *,
    hybrid: bool = False,
) -> tuple[str, str, str]:
    """(routing_backend, routing_reason, install_state) for `_execute_find`'s envelope, keyed on
    whether the dense leg is present. Both `routing_backend`/`routing_reason` are `required`/
    minLength-1 in the shared envelope `tg find` reuses; `install_state` is the S6 explicit-state
    field so a caller never has to infer readiness from the other two.
    """
    if hybrid:
        install_state = (
            "dense_ready"
            if dense_index is not None
            else "fts5_rrf_ready (dense unavailable; run tg install-dense)"
        )
        return "HybridFindBackend", "hybrid-fts5-rrf", install_state
    symbols = (fusion or {}).get("ast_symbols")
    if isinstance(symbols, dict) and symbols.get("ranked_chunks"):
        if dense_index is not None:
            return "SymbolHybridFindBackend", "find_bm25_dense_ast_rrf", "dense_ready"
        return (
            "SymbolHybridFindBackend",
            "find_bm25_ast_rrf",
            "ast_bm25_ready (dense unavailable; run tg install-dense)",
        )
    if dense_index:
        return "HybridFindBackend", "find_bm25_dense_rrf", "dense_ready"
    return "Bm25FindBackend", "find_bm25_only", "bm25_only (run tg install-dense)"


def build_why_ranked_reasons(
    chunk: Chunk, query_terms: set[str], enabled: bool
) -> list[str] | None:
    """Human-readable reasons a chunk's representative line was ranked/matched, for the `tg find
    --why-ranked` explanation column: which query terms matched (if any) and the chunk's source
    line span. `enabled` folds the `--why-ranked` gate in here so callers stay a one-liner and
    `main.py`'s file-size ratchet holds.
    """
    if not enabled:
        return None
    matched_terms = [t for t in query_terms if t.lower() in chunk.text.lower()]
    reasons = [f"terms: {', '.join(sorted(matched_terms))}"] if matched_terms else []
    reasons.append(f"lines {chunk.start_line}-{chunk.end_line}")
    return reasons


def select_deduplicated_find_matches(
    chunks: list[Chunk],
    fused_order: list[int],
    query_terms: set[str],
    *,
    limit: int,
    why_ranked: bool,
    find_representative_line: Callable[[Chunk, set[str]], tuple[int, str]],
) -> tuple[list[MatchLine], list[int]]:
    """Select up to ``limit`` deduplicated ``tg find`` matches in ``fused_order``.

    Overlapping chunks from the same file can resolve to the same representative line.
    Deduplicate by canonical ``(normcase(abspath(file_path)), line_number)`` keeping the
    highest-ranked (first-seen) entry, and return ``(matches, selected_chunk_indices)`` so
    ``rerank_texts`` stays aligned with ``matches``.
    """
    if limit <= 0:
        return [], []
    matches: list[MatchLine] = []
    selected_chunk_indices: list[int] = []
    seen: set[tuple[str, int]] = set()
    for chunk_index in fused_order:
        chunk = chunks[chunk_index]
        line_number, line_text = find_representative_line(chunk, query_terms)
        dedup_key = (os.path.normcase(os.path.abspath(chunk.file_path)), line_number)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        why = build_why_ranked_reasons(chunk, query_terms, why_ranked)
        matches.append(MatchLine(line_number, line_text, chunk.file_path, why_ranked=why))
        selected_chunk_indices.append(chunk_index)
        if len(matches) == limit:
            break
    return matches, selected_chunk_indices
