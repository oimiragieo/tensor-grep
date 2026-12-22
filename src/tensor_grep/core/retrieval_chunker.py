"""Split source files into newline-aligned, overlapping chunks for BM25/semantic ranking.

Per-chunk (not per-line, not per-file) is the granularity the design council settled on: it keeps
the vector/posting count bounded while preserving intra-file locality. :func:`chunk_file` is the
default, always-on path -- plain line windows, no AST required. A loud MAX_CHUNKS guard prevents a
pathological repo from OOM-ing.

:func:`chunk_file_structural` adds an OPT-IN alternative: cAST (arxiv 2506.15655) structural AST
chunking via tree-sitter split-then-merge -- parse the file, recursively split any AST node whose
own non-whitespace-char span exceeds the budget (module -> class/def -> block -> statement),
then greedily merge adjacent small sibling spans back up to the budget so chunk boundaries land on
syntactic units instead of arbitrary line counts. It is wired in transparently: :func:`chunk_file`
itself checks the ``TG_CHUNKER`` environment variable and dispatches to the structural path when
(and only when) it is set to ``"structural"`` -- every existing caller (``reranker.py``,
``semantic_index.py``, ``main.py``) already calls ``chunk_file()`` with no signature change, so
setting the env var is the entire opt-in surface. Unset (or any other value) is BYTE-IDENTICAL to
the pre-cAST behavior -- this PR does not flip the default; that is a separate, evidence-gated
change after a golden-set retrieval-quality measurement (chunk boundaries are ranking-fragile).

FAIL-OPEN CONTRACT: :func:`chunk_file_structural` never raises. Any condition that would prevent a
faithful structural chunking -- no tree-sitter grammar registered for the file's suffix, an
unreadable/undecodable file, a syntax-error parse (``tree.root_node.has_error``), or a budget
pathology that would itself blow past ``MAX_CHUNKS`` -- falls open to today's line-window chunker
(:func:`chunk_file`'s defaults) instead. The one loud exception in this module remains the
line-window path's own ``MAX_CHUNKS`` guard (unchanged), which the fail-open fallback can still
trip on a genuinely pathological file.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from tensor_grep.core.lang_suffixes import JS_TS_SUFFIXES, TS_SUFFIXES

MAX_CHUNKS: int = 100_000
MAX_CHUNK_FILE_BYTES: int = 16 * 1024 * 1024
MAX_CAST_DEPTH: int = 64

# The env var that opts a caller into cAST structural chunking. Anything other than this exact
# value (including unset) keeps today's line-window behavior byte-identical.
CHUNKER_MODE_ENV_VAR = "TG_CHUNKER"
_STRUCTURAL_MODE_VALUE = "structural"
AUTO_CHUNKER_MODE = "auto"
STRUCTURAL_CHUNKER_MODE = "structural"
FIXED_WINDOW_CHUNKER_MODE = "fixed-window"

# Heuristic mapping from chunk_file's line-based ``chunk_size``/``overlap`` contract onto the
# paper's non-whitespace-char budget, used only by chunk_file()'s TG_CHUNKER=structural dispatch.
# Not a precision claim -- just a reasonable default so the opt-in path targets roughly the same
# chunk granularity as the line-window default (30 lines) it stands beside.
_STRUCTURAL_CHARS_PER_LINE = 40
DEFAULT_STRUCTURAL_BUDGET = 30 * _STRUCTURAL_CHARS_PER_LINE  # 1200

_STRUCTURAL_JS_SUFFIXES = JS_TS_SUFFIXES - TS_SUFFIXES
_PYTHON_SUFFIXES = frozenset({".py", ".pyi", ".pyw"})
_C_SUFFIXES = frozenset({".c", ".h"})
_CPP_SUFFIXES = frozenset({".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"})
_SEQUENCE_CONTAINER_NODE_TYPES = frozenset({
    "module",
    "program",
    "source_file",
    "translation_unit",
    "block",
    "suite",
    "statement_block",
    "compound_statement",
    "declaration_list",
    "class_body",
    "field_declaration_list",
    "enum_variant_list",
    "namespace_definition",
    "block_statement",
})


@dataclass(frozen=True)
class Chunk:
    """A contiguous window of a file. Line numbers are 1-based and inclusive."""

    file_path: str
    start_line: int
    end_line: int
    text: str


@dataclass(frozen=True)
class ChunkFileOutcome:
    """Result of chunking a single file, preserving unreadable or oversized skip status."""

    chunks: list[Chunk]
    skip_reason: Literal["unreadable", "oversized"] | None = None
    error: str | None = None


def current_chunker_mode(chunk_mode: str | None = None) -> str:
    """The chunker mode :func:`chunk_file` will use right now.

    Exposed so ``semantic_index.py`` can fold the active mode into its persisted index's
    schema/version key -- a structural-chunked index and a fixed-window index must never silently
    fuse (the silent-mixed-chunker bug class), so the persisted meta records which mode built it
    and the loader refuses to reuse an index built under a different mode.
    """
    if chunk_mode == STRUCTURAL_CHUNKER_MODE:
        return STRUCTURAL_CHUNKER_MODE
    if chunk_mode == FIXED_WINDOW_CHUNKER_MODE:
        return FIXED_WINDOW_CHUNKER_MODE
    if os.environ.get(CHUNKER_MODE_ENV_VAR) == _STRUCTURAL_MODE_VALUE:
        return STRUCTURAL_CHUNKER_MODE
    return FIXED_WINDOW_CHUNKER_MODE


def _bytes_look_like_binary(data: bytes) -> bool:
    head = data[:8192]
    if head[:2] in (b"\xff\xfe", b"\xfe\xff") or head.startswith(b"\x00\x00\xfe\xff"):
        return False
    return b"\0" in head


def _looks_like_binary_file(path: Path) -> bool:
    """Return True if ``path`` contains a NUL byte in its first 8 KiB (excluding UTF-16/32 BOMs)."""
    try:
        with path.open("rb") as handle:
            data = handle.read(8192)
    except OSError:
        return False
    return _bytes_look_like_binary(data)


def chunk_file_with_status(
    file_path: str,
    *,
    chunk_size: int = 30,
    overlap: int = 5,
    chunk_mode: str | None = None,
) -> ChunkFileOutcome:
    """Split ``file_path`` into chunks while preserving unreadable/oversized skip metadata."""
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    if overlap < 0:
        raise ValueError(f"overlap must be non-negative, got {overlap}")
    if current_chunker_mode(chunk_mode) == STRUCTURAL_CHUNKER_MODE:
        budget = max(1, chunk_size) * _STRUCTURAL_CHARS_PER_LINE
        try:
            return _chunk_file_structural_with_status(
                file_path,
                budget=budget,
                overlap_context=overlap,
                chunk_size=chunk_size,
                overlap=overlap,
            )
        except Exception:
            # Last-resort net: structural chunking already fails open internally for every
            # expected condition; degrade to line windows on unexpected internal errors.
            pass

    return _chunk_file_line_windows_with_status(file_path, chunk_size=chunk_size, overlap=overlap)


def chunk_file(
    file_path: str,
    *,
    chunk_size: int = 30,
    overlap: int = 5,
    chunk_mode: str | None = None,
) -> list[Chunk]:
    """Split ``file_path`` into ``chunk_size``-ish windows, line-window by default.

    Returns an empty list for unreadable, binary, or empty files. Raises ``RuntimeError`` if the
    file would produce more than :data:`MAX_CHUNKS` chunks (a loud failure beats a silent OOM).

    When ``chunk_mode="structural"`` or ``TG_CHUNKER=structural`` is active, dispatches to
    :func:`chunk_file_structural` instead (mapping ``chunk_size``/``overlap`` onto its
    char-budget/overlap-context contract) -- see the module docstring. ``chunk_mode="auto"``
    or ``None`` with ``TG_CHUNKER`` unset stays byte-identical to pre-cAST line windows.
    """
    return chunk_file_with_status(
        file_path,
        chunk_size=chunk_size,
        overlap=overlap,
        chunk_mode=chunk_mode,
    ).chunks


def decode_text_with_bom(data: bytes) -> str:
    """Decode text bytes supporting UTF-32/UTF-16 BOMs and normalizing line endings."""
    if data.startswith(b"\x00\x00\xfe\xff"):
        text = data.decode("utf-32-be", errors="replace").lstrip("\ufeff")
    elif data.startswith(b"\xff\xfe\x00\x00"):
        text = data.decode("utf-32-le", errors="replace").lstrip("\ufeff")
    elif data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", errors="replace").lstrip("\ufeff")
    else:
        text = data.decode("utf-8", errors="replace")
    return text.replace("\r\n", "\n")


def _read_bounded_file_bytes_with_status(
    file_path: Path, max_bytes: int | None = None
) -> tuple[bytes | None, Literal["unreadable", "oversized", "binary"] | None, str | None]:
    limit = MAX_CHUNK_FILE_BYTES if max_bytes is None else max_bytes
    try:
        with file_path.open("rb") as handle:
            if os.fstat(handle.fileno()).st_size > limit:
                header = handle.read(8192)
                if _bytes_look_like_binary(header):
                    return None, "binary", None
                return None, "oversized", f"exceeds {limit} byte limit"
            data = handle.read(limit + 1)
            if len(data) > limit:
                header = data if len(data) >= 8192 else data + handle.read(8192 - len(data))
                if _bytes_look_like_binary(header):
                    return None, "binary", None
                return None, "oversized", f"exceeds {limit} byte limit"
    except OSError as exc:
        return None, "unreadable", str(exc)
    if _bytes_look_like_binary(data):
        return None, "binary", None
    return data, None, None


def _read_text_bytes_or_outcome(path_obj: Path) -> tuple[bytes | None, ChunkFileOutcome | None]:
    data, status, error = _read_bounded_file_bytes_with_status(path_obj)
    if status == "binary":
        return None, ChunkFileOutcome(chunks=[])
    if status == "unreadable" or status == "oversized":
        return None, ChunkFileOutcome(chunks=[], skip_reason=status, error=error)
    if not data:
        return None, ChunkFileOutcome(chunks=[])
    return data, None


def _read_bounded_file_bytes(file_path: Path, max_bytes: int | None = None) -> bytes | None:
    data, _skip_reason, _error = _read_bounded_file_bytes_with_status(
        file_path, max_bytes=max_bytes
    )
    return data


def _read_text_with_bom(file_path: Path, max_bytes: int | None = None) -> str | None:
    data = _read_bounded_file_bytes(file_path, max_bytes=max_bytes)
    if data is None:
        return None
    return decode_text_with_bom(data)


def _chunk_file_line_windows_with_status(
    file_path: str,
    *,
    chunk_size: int = 30,
    overlap: int = 5,
) -> ChunkFileOutcome:
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size}")
    data, early_outcome = _read_text_bytes_or_outcome(Path(file_path))
    if early_outcome is not None or data is None:
        return early_outcome or ChunkFileOutcome(chunks=[])

    raw = decode_text_with_bom(data)
    lines = split_physical_lines_keepends(raw)
    total = len(lines)
    if total == 0:
        return ChunkFileOutcome(chunks=[])

    step = max(1, chunk_size - overlap)
    chunks: list[Chunk] = []
    start = 0  # 0-based index into ``lines``
    while start < total:
        end = min(start + chunk_size, total)  # exclusive
        chunks.append(
            Chunk(
                file_path=file_path,
                start_line=start + 1,
                end_line=end,
                text="".join(lines[start:end]),
            )
        )
        if len(chunks) > MAX_CHUNKS:
            raise RuntimeError(
                f"MAX_CHUNKS ({MAX_CHUNKS}) exceeded while chunking {file_path!r}. "
                "Use a larger chunk_size or scope the search to fewer files."
            )
        if end == total:
            break
        start += step

    return ChunkFileOutcome(chunks=chunks)


def _chunk_file_line_windows(
    file_path: str,
    *,
    chunk_size: int = 30,
    overlap: int = 5,
) -> list[Chunk]:
    """The original (pre-cAST) line-window chunker. Kept as a private helper so both
    :func:`chunk_file`'s default path and :func:`chunk_file_structural`'s fail-open fallback share
    one implementation."""
    return _chunk_file_line_windows_with_status(
        file_path, chunk_size=chunk_size, overlap=overlap
    ).chunks


# ---------------------------------------------------------------------------
# cAST structural chunking (arxiv 2506.15655): tree-sitter split-then-merge.
# ---------------------------------------------------------------------------


def _make_ts_parser(raw_language: Any) -> Any:
    import tree_sitter

    return tree_sitter.Parser(tree_sitter.Language(raw_language))


@lru_cache(maxsize=16)
def _load_structural_parser(lang_key: str) -> Any | None:
    try:
        if lang_key == "python":
            import tree_sitter_python

            return _make_ts_parser(tree_sitter_python.language())
        if lang_key == "javascript":
            import tree_sitter_javascript

            return _make_ts_parser(tree_sitter_javascript.language())
        if lang_key == "typescript":
            import tree_sitter_typescript

            return _make_ts_parser(tree_sitter_typescript.language_typescript())
        if lang_key == "tsx":
            import tree_sitter_typescript

            return _make_ts_parser(tree_sitter_typescript.language_tsx())
        if lang_key == "rust":
            import tree_sitter_rust

            return _make_ts_parser(tree_sitter_rust.language())
        if lang_key == "go":
            import tree_sitter_go

            return _make_ts_parser(tree_sitter_go.language())
        if lang_key == "java":
            import tree_sitter_java

            return _make_ts_parser(tree_sitter_java.language())
        if lang_key == "c":
            import tree_sitter_c

            return _make_ts_parser(tree_sitter_c.language())
        if lang_key == "cpp":
            import tree_sitter_cpp

            return _make_ts_parser(tree_sitter_cpp.language())
        if lang_key == "csharp":
            import tree_sitter_c_sharp

            return _make_ts_parser(tree_sitter_c_sharp.language())
        if lang_key == "php":
            import tree_sitter_php

            return _make_ts_parser(tree_sitter_php.language_php())
    except ImportError:
        return None
    return None


def _structural_typescript_parser(*, tsx: bool) -> Any | None:
    return _load_structural_parser("tsx" if tsx else "typescript")


def _structural_parser_for_path(file_path: str) -> Any | None:
    """Best-effort tree-sitter parser for ``file_path``'s suffix, or ``None`` when the language is
    unregistered here or its grammar package is not installed -- either way the caller falls open
    to line windows. Mirrors ``repo_map.py``'s per-language parser factories rather than importing
    them: ``repo_map.py`` (cli layer) already imports from ``core``, so importing back would cycle.
    """
    suffix = Path(file_path).suffix.lower()
    if suffix in _PYTHON_SUFFIXES:
        return _load_structural_parser("python")
    if suffix in _STRUCTURAL_JS_SUFFIXES:
        return _load_structural_parser("javascript")
    if suffix in TS_SUFFIXES:
        return _structural_typescript_parser(tsx=suffix == ".tsx")
    if suffix == ".rs":
        return _load_structural_parser("rust")
    if suffix == ".go":
        return _load_structural_parser("go")
    if suffix == ".java":
        return _load_structural_parser("java")
    if suffix in _C_SUFFIXES:
        return _load_structural_parser("c")
    if suffix in _CPP_SUFFIXES:
        return _load_structural_parser("cpp")
    if suffix == ".cs":
        return _load_structural_parser("csharp")
    if suffix == ".php":
        return _load_structural_parser("php")
    return None


def _non_ws_len(text: str) -> int:
    """Non-whitespace character count -- the paper's chunk-size unit (not raw char/line count, so
    indentation and blank-line padding don't inflate a chunk's measured size)."""
    return sum(1 for ch in text if not ch.isspace())


def _line_non_ws_prefix(lines: list[str]) -> list[int]:
    prefix = [0]
    running = 0
    for line in lines:
        running += _non_ws_len(line)
        prefix.append(running)
    return prefix


class _MaxChunksExceeded(Exception):
    """Internal sentinel raised when structural span emission exceeds MAX_CHUNKS."""


def _span_non_ws_len(span: tuple[int, int], prefix: list[int]) -> int:
    max_line = len(prefix) - 1
    if max_line <= 0:
        return 0
    start = max(1, span[0])
    end = min(max_line, span[1])
    if end < start:
        return 0
    return prefix[end] - prefix[start - 1]


def _node_line_span(node: Any, total_lines: int) -> tuple[int, int]:
    start_row, _ = node.start_point
    end_row, end_col = node.end_point
    start_line = max(1, min(total_lines, start_row + 1))
    raw_end = end_row if (end_col == 0 and end_row > start_row) else end_row + 1
    end_line = max(start_line, min(total_lines, raw_end))
    return (start_line, end_line)


def _record_span_budget(emitted: list[int], max_chunks: int, count: int = 1) -> None:
    emitted[0] += count
    if emitted[0] > max_chunks:
        raise _MaxChunksExceeded


def _slice_lines_by_budget(
    start_line: int,
    end_line: int,
    line_prefix: list[int],
    budget: int,
    emitted: list[int],
    max_chunks: int,
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    cur = start_line
    while cur <= end_line:
        run_end = cur
        while run_end < end_line and _span_non_ws_len((cur, run_end + 1), line_prefix) <= budget:
            run_end += 1
        _record_span_budget(emitted, max_chunks)
        spans.append((cur, run_end))
        cur = run_end + 1
    return spans


def _cast_chunk_spans(
    node: Any,
    total_lines: int,
    line_prefix: list[int],
    budget: int,
    *,
    depth: int = 0,
    max_depth: int | None = None,
    max_chunks: int | None = None,
    emitted: list[int] | None = None,
) -> list[tuple[int, int]]:
    """cAST (arXiv:2506.15655) sibling-scoped recursive split-then-merge over AST nodes.

    Fits an entire node into one span whenever its O(1) prefix-sum non-whitespace char count
    <= ``budget`` (or it occupies a single line). Otherwise recursively splits oversized children
    up to ``MAX_CAST_DEPTH`` (falling back to bounded line slicing deeper) and greedily merges
    adjacent small siblings within the same scope up to ``budget``, enforcing ``MAX_CHUNKS``
    incrementally.
    """
    depth_limit = MAX_CAST_DEPTH if max_depth is None else max_depth
    chunk_limit = MAX_CHUNKS if max_chunks is None else max_chunks
    counter = [0] if emitted is None else emitted

    start_line, end_line = _node_line_span(node, total_lines)
    if start_line == end_line or _span_non_ws_len((start_line, end_line), line_prefix) <= budget:
        _record_span_budget(counter, chunk_limit)
        return [(start_line, end_line)]

    children = node.children
    if not children:
        return _slice_lines_by_budget(
            start_line, end_line, line_prefix, budget, counter, chunk_limit
        )
    if depth >= depth_limit:
        return _slice_lines_by_budget(
            start_line, end_line, line_prefix, budget, counter, chunk_limit
        )

    out: list[tuple[int, int]] = []
    pending: tuple[int, int] | None = None
    is_seq_container = node.type in _SEQUENCE_CONTAINER_NODE_TYPES

    for child in children:
        c_span = _node_line_span(child, total_lines)
        child_fits = (
            c_span[0] == c_span[1]
            or not child.children
            or _span_non_ws_len(c_span, line_prefix) <= budget
        )
        if child_fits:
            if pending is None:
                pending = c_span
            else:
                candidate = (min(pending[0], c_span[0]), max(pending[1], c_span[1]))
                if c_span[0] <= pending[1] or _span_non_ws_len(candidate, line_prefix) <= budget:
                    pending = candidate
                else:
                    _record_span_budget(counter, chunk_limit)
                    out.append(pending)
                    pending = c_span
        else:
            child_spans = _cast_chunk_spans(
                child,
                total_lines,
                line_prefix,
                budget,
                depth=depth + 1,
                max_depth=depth_limit,
                max_chunks=chunk_limit,
                emitted=counter,
            )
            if pending is not None:
                if not is_seq_container and child_spans:
                    merged_head = (
                        min(pending[0], child_spans[0][0]),
                        max(pending[1], child_spans[0][1]),
                    )
                    if _span_non_ws_len(merged_head, line_prefix) <= budget:
                        child_spans[0] = merged_head
                        pending = None
                if pending is not None:
                    _record_span_budget(counter, chunk_limit)
                    out.append(pending)
                    pending = None
            out.extend(child_spans)

    if pending is not None:
        _record_span_budget(counter, chunk_limit)
        out.append(pending)
    return out


def _collapse_same_line_units(
    spans: list[tuple[int, int]],
    line_prefix: list[int],
    budget: int,
) -> list[tuple[int, int]]:
    """Normalize duplicate or overlapping line spans while preserving disjoint sibling boundaries."""
    normalized: list[tuple[int, int]] = []
    for start, end in spans:
        if end < start:
            continue
        if not normalized:
            normalized.append((start, end))
            continue
        prev_start, prev_end = normalized[-1]
        if start > prev_end:
            normalized.append((start, end))
            continue
        if end <= prev_end:
            continue
        if start <= prev_start:
            normalized[-1] = (min(prev_start, start), end)
            continue
        merged = (prev_start, end)
        if _span_non_ws_len(merged, line_prefix) <= budget:
            normalized[-1] = merged
        else:
            trimmed_start = prev_end + 1
            if trimmed_start <= end:
                normalized.append((trimmed_start, end))
    return normalized


def _materialize_structural_chunks(
    file_path: str,
    spans: list[tuple[int, int]],
    lines: list[str],
    overlap_context: int,
) -> list[Chunk]:
    total = len(lines)
    chunks: list[Chunk] = []
    for start, end in spans:
        ctx_start = max(1, start - overlap_context)
        ctx_end = min(total, end + overlap_context)
        chunks.append(
            Chunk(
                file_path=file_path,
                start_line=ctx_start,
                end_line=ctx_end,
                text="".join(lines[ctx_start - 1 : ctx_end]),
            )
        )
    return chunks


def _chunk_file_structural_with_status(
    file_path: str,
    *,
    budget: int = DEFAULT_STRUCTURAL_BUDGET,
    overlap_context: int = 0,
    chunk_size: int = 30,
    overlap: int = 5,
) -> ChunkFileOutcome:
    source_bytes, early_outcome = _read_text_bytes_or_outcome(Path(file_path))
    if early_outcome is not None or source_bytes is None:
        return early_outcome or ChunkFileOutcome(chunks=[])

    parser = _structural_parser_for_path(file_path)
    if parser is None:
        return ChunkFileOutcome(
            chunks=_chunk_file_line_windows(file_path, chunk_size=chunk_size, overlap=overlap)
        )

    try:
        tree = parser.parse(source_bytes)
        if tree.root_node.has_error:
            return ChunkFileOutcome(
                chunks=_chunk_file_line_windows(file_path, chunk_size=chunk_size, overlap=overlap)
            )

        text = decode_text_with_bom(source_bytes)
        lines = split_physical_lines_keepends(text)
        if not lines:
            return ChunkFileOutcome(chunks=[])

        line_prefix = _line_non_ws_prefix(lines)
        merged_spans = _cast_chunk_spans(tree.root_node, len(lines), line_prefix, budget)
        merged_spans = _collapse_same_line_units(merged_spans, line_prefix, budget)
        if not merged_spans or len(merged_spans) > MAX_CHUNKS:
            return ChunkFileOutcome(
                chunks=_chunk_file_line_windows(file_path, chunk_size=chunk_size, overlap=overlap)
            )

        chunks = _materialize_structural_chunks(file_path, merged_spans, lines, overlap_context)
    except _MaxChunksExceeded:
        return ChunkFileOutcome(
            chunks=_chunk_file_line_windows(file_path, chunk_size=chunk_size, overlap=overlap)
        )
    except Exception:
        return ChunkFileOutcome(
            chunks=_chunk_file_line_windows(file_path, chunk_size=chunk_size, overlap=overlap)
        )

    if len(chunks) > MAX_CHUNKS:
        return ChunkFileOutcome(
            chunks=_chunk_file_line_windows(file_path, chunk_size=chunk_size, overlap=overlap)
        )

    return ChunkFileOutcome(chunks=chunks)


def chunk_file_structural(
    file_path: str,
    *,
    budget: int = DEFAULT_STRUCTURAL_BUDGET,
    overlap_context: int = 0,
) -> list[Chunk]:
    """cAST (arxiv 2506.15655) structural AST chunking: parse ``file_path``, recursively split any
    AST node whose non-whitespace span exceeds ``budget`` (module -> class/def -> block ->
    statement) into its children, then greedily merge adjacent small sibling spans back up to
    ``budget``. ``overlap_context`` optionally pads each resulting chunk by that many extra lines
    of surrounding context on each side (0 = chunks are exactly the merged structural spans, no
    overlap).

    FAIL-OPEN (never raises): falls back to :func:`chunk_file`'s plain line-window defaults
    (``chunk_size=30, overlap=5``) whenever the file's language has no tree-sitter grammar
    registered/installed, the file exceeds ``MAX_CHUNK_FILE_BYTES`` or can't be read, the parse
    contains a syntax error (``tree.root_node.has_error``), the structural pass raises for any
    other reason, or the resulting chunk count would itself exceed :data:`MAX_CHUNKS` (a budget
    pathology -- the fallback's own loud MAX_CHUNKS guard still applies to a genuinely oversized
    file).
    """
    return _chunk_file_structural_with_status(
        file_path, budget=budget, overlap_context=max(0, overlap_context)
    ).chunks


def split_physical_lines(text: str) -> list[str]:
    """Split text strictly on LF (``\\n``) boundaries, stripping an optional CRLF ``\\r``."""
    if text == "":
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]


def split_physical_lines_keepends(text: str) -> list[str]:
    """Split text strictly on LF (``\\n``) boundaries while preserving ``\\n`` endings."""
    if text == "":
        return []
    raw_lines = text.split("\n")
    if text.endswith("\n"):
        raw_lines.pop()
        return [f"{line}\n" for line in raw_lines]
    return [*(f"{line}\n" for line in raw_lines[:-1]), raw_lines[-1]]


_UNPATCHED_CHUNK_FILE = chunk_file
