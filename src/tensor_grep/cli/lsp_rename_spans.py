"""Parser- and tokenizer-verified symbol identifier spans for native LSP rename.

Replaces raw substring scanning (`_symbol_columns`) so string literals, comments,
and unrelated syntactic positions are never rewritten, and unparsed/syntax-broken
files fail closed (`None`) instead of producing partial or heuristic edits.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.diff_impact_refs import _opened_file_path
from tensor_grep.cli.lsp_rename_python import (
    _PYTHON_SUFFIXES,
    ConfinedDocument,
    _collect_python_spans,
    _is_confined_path,
    _merge_sorted_spans,
    _utf8_byte_col_to_cp,
    plan_python_workspace_rename,
)

MAX_RENAME_FILE_BYTES = 2 * 1024 * 1024
MAX_RENAME_TOTAL_BYTES = 32 * 1024 * 1024

_TS_IDENTIFIER_NODE_TYPES = frozenset({
    "identifier",
    "property_identifier",
    "field_identifier",
    "type_identifier",
    "shorthand_property_identifier",
    "shorthand_property_identifier_pattern",
    "constant",
    "name",
})

_TS_INTERPOLATION_ANCESTORS = frozenset({
    "template_substitution",
    "interpolation",
    "embedded_expression",
})

_TS_NON_CODE_ANCESTORS = frozenset({
    "comment",
    "line_comment",
    "block_comment",
    "string",
    "string_literal",
    "raw_string_literal",
    "template_string",
    "interpreted_string_literal",
    "char_literal",
})


@dataclass(frozen=True)
class NativeRenamePlan:
    """Verified native rename documents and per-file ``line -> [(start_cp, end_cp)]`` spans."""

    docs_by_resolved: dict[str, ConfinedDocument]
    spans_by_file: dict[str, dict[int, list[tuple[int, int]]]]


def _read_confined_file_text_with_raw_size(
    raw_path: str | Path,
    root_resolved: Path,
    *,
    max_bytes: int | None = None,
) -> tuple[Path, str, int] | None:
    """Open *raw_path* once without symlink following, returning ``(opened, text, raw_bytes)``."""
    byte_limit = MAX_RENAME_FILE_BYTES if max_bytes is None else max_bytes
    if byte_limit < 0:
        return None
    try:
        root = root_resolved.resolve()
        candidate = Path(raw_path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not _is_confined_path(candidate, root):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(candidate, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > byte_limit:
            return None
        opened = _opened_file_path(fd, candidate).resolve()
        if not _is_confined_path(opened, root):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw_bytes = handle.read(byte_limit + 1)
        if len(raw_bytes) > byte_limit:
            return None
        text = raw_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        return (opened, text, len(raw_bytes))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        os.close(fd)


def read_confined_file_text(
    raw_path: str | Path,
    root_resolved: Path,
    *,
    max_bytes: int | None = None,
) -> tuple[Path, str] | None:
    """Open *raw_path* once without symlink following, enforcing confinement and byte caps."""
    result = _read_confined_file_text_with_raw_size(raw_path, root_resolved, max_bytes=max_bytes)
    if result is None:
        return None
    opened, text, _raw_size = result
    return (opened, text)


def _is_definition_entry(entry: dict[str, Any]) -> bool:
    kind = str(entry.get("kind", "")).lower()
    return kind not in {"reference", "call", "string-reference"}


def _spec_for_path_ensured(file_path: str) -> lang_registry.LanguageSpec | None:
    if not lang_registry.LANGUAGE_REGISTRY:
        from tensor_grep.cli import repo_map as _repo_map  # noqa: F401
    return lang_registry.spec_for_path(file_path)


def _ts_inside_non_code(node: Any) -> bool:
    parent = getattr(node, "parent", None)
    while parent is not None:
        parent_type = str(getattr(parent, "type", ""))
        if parent_type in _TS_INTERPOLATION_ANCESTORS:
            return False
        if parent_type in _TS_NON_CODE_ANCESTORS:
            return True
        parent = getattr(parent, "parent", None)
    return False


def _collect_tree_sitter_spans(
    source_text: str,
    file_path: str,
    symbol: str,
) -> dict[int, list[tuple[int, int]]] | None:
    spec = _spec_for_path_ensured(file_path)
    if spec is None or spec.parser_for_path is None:
        return None
    try:
        parser = spec.parser_for_path(Path(file_path))
    except (ImportError, OSError, ValueError):
        return None
    if parser is None:
        return None

    try:
        source_bytes = source_text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    tree = parser.parse(source_bytes)
    if tree is None or tree.root_node is None or tree.root_node.has_error:
        return None

    lines = source_text.split("\n")
    spans_by_line: dict[int, list[tuple[int, int]]] = {}
    stack: list[Any] = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.child_count == 0:
            if str(node.type) not in _TS_IDENTIFIER_NODE_TYPES:
                continue
            start_row, start_byte_col = node.start_point
            end_row, end_byte_col = node.end_point
            if start_row != end_row or not (0 <= start_row < len(lines)):
                continue
            try:
                text = source_bytes[node.start_byte : node.end_byte].decode("utf-8")
            except UnicodeDecodeError:
                return None
            if text != symbol or _ts_inside_non_code(node):
                continue
            start_cp = _utf8_byte_col_to_cp(lines[start_row], start_byte_col)
            end_cp = _utf8_byte_col_to_cp(lines[start_row], end_byte_col)
            if start_cp is None or end_cp is None or end_cp <= start_cp:
                return None
            spans_by_line.setdefault(start_row, []).append((start_cp, end_cp))
        else:
            stack.extend(reversed(node.children))

    return spans_by_line


def extract_verified_file_symbol_spans(
    source_text: str,
    file_path: str,
    symbol: str,
    entries: list[dict[str, Any]],
) -> dict[int, list[tuple[int, int]]] | None:
    """Return verified ``line_no -> [(start_cp, end_cp), ...]`` spans for all *entries*.

    Parses *source_text* once using Python's ``ast``+``tokenize`` or the language's
    tree-sitter grammar from ``lang_registry``. Fails closed (``None``) on syntax
    errors, unsupported languages, missing parsers, or any entry whose line has zero
    verified identifier occurrences for *symbol*.
    """
    if not symbol or not entries:
        return None

    lines = source_text.split("\n")
    suffix = Path(file_path).suffix.lower()

    if suffix in _PYTHON_SUFFIXES:
        collected = _collect_python_spans(source_text, symbol)
        if collected is None:
            return None
        def_spans, ref_spans = collected
        selected_by_line: dict[int, list[tuple[int, int]]] = {}
        for entry in entries:
            line_no = int(entry.get("line", 1)) - 1
            if not (0 <= line_no < len(lines)):
                return None
            if _is_definition_entry(entry):
                line_spans = [*def_spans.get(line_no, []), *ref_spans.get(line_no, [])]
            else:
                line_spans = list(ref_spans.get(line_no, []))
            if not line_spans:
                return None
            selected_by_line[line_no] = _merge_sorted_spans([
                *selected_by_line.get(line_no, []),
                *line_spans,
            ])
        return selected_by_line

    ts_spans = _collect_tree_sitter_spans(source_text, file_path, symbol)
    if ts_spans is None:
        return None
    selected_ts: dict[int, list[tuple[int, int]]] = {}
    for entry in entries:
        line_no = int(entry.get("line", 1)) - 1
        if not (0 <= line_no < len(lines)):
            return None
        line_spans = ts_spans.get(line_no, [])
        if not line_spans:
            return None
        selected_ts[line_no] = _merge_sorted_spans([
            *selected_ts.get(line_no, []),
            *line_spans,
        ])
    return selected_ts


def verified_symbol_spans_for_entry(
    source_text: str,
    file_path: str,
    symbol: str,
    entry: dict[str, Any],
) -> list[tuple[int, int]] | None:
    """Return verified ``[(start_cp, end_cp), ...]`` spans for a single entry, or ``None``."""
    spans_by_line = extract_verified_file_symbol_spans(source_text, file_path, symbol, [entry])
    if spans_by_line is None:
        return None
    line_no = int(entry.get("line", 1)) - 1
    spans = spans_by_line.get(line_no)
    return spans if spans else None


def _partition_workspace_definitions(
    defs_payload: dict[str, Any],
    root_resolved: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    python_defs: list[dict[str, Any]] = []
    non_python_defs: list[dict[str, Any]] = []
    for current in defs_payload.get("definitions", []):
        raw_file = str(current["file"])
        try:
            resolved = Path(raw_file).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if not _is_confined_path(resolved, root_resolved):
            continue
        record = dict(current)
        record["resolved_file"] = str(resolved)
        if resolved.suffix.lower() in _PYTHON_SUFFIXES:
            python_defs.append(record)
        else:
            non_python_defs.append(record)
    return python_defs, non_python_defs


def _consume_doc_budget(
    text: str,
    *,
    file_limit: int,
    remaining_bytes: list[int],
    raw_bytes: int | None = None,
) -> bool:
    try:
        encoded_bytes = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    doc_bytes = max(raw_bytes, encoded_bytes) if raw_bytes is not None else encoded_bytes
    if doc_bytes > file_limit or doc_bytes > remaining_bytes[0]:
        return False
    remaining_bytes[0] -= doc_bytes
    return True


def _load_confined_doc(
    raw_path: str | Path,
    *,
    workspace_root: Path,
    root_resolved: Path,
    open_buffers: dict[str, ConfinedDocument],
    docs_by_resolved: dict[str, ConfinedDocument],
    file_limit: int,
    remaining_bytes: list[int],
) -> tuple[ConfinedDocument | None, bool]:
    """Load a confined document snapshot once. Returns ``(doc, failed_in_root)``."""
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = workspace_root / candidate
    try:
        pre_resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        # If the unresolved path sits inside root_resolved, missing/broken target must fail closed.
        try:
            abs_candidate = candidate.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return None, True
        return None, _is_confined_path(abs_candidate, root_resolved)
    if not _is_confined_path(pre_resolved, root_resolved):
        return None, False
    key = str(pre_resolved)
    if key in docs_by_resolved:
        return docs_by_resolved[key], False
    if key in open_buffers:
        buf_doc = open_buffers[key]
        if not _consume_doc_budget(
            buf_doc.text, file_limit=file_limit, remaining_bytes=remaining_bytes
        ):
            return None, True
        docs_by_resolved[key] = buf_doc
        return buf_doc, False
    if remaining_bytes[0] < 0:
        return None, True
    read_limit = min(file_limit, remaining_bytes[0])
    read_result = _read_confined_file_text_with_raw_size(
        pre_resolved, root_resolved, max_bytes=read_limit
    )
    if read_result is None:
        return None, True
    opened, text, raw_size = read_result
    if not _consume_doc_budget(
        text, file_limit=file_limit, remaining_bytes=remaining_bytes, raw_bytes=raw_size
    ):
        return None, True
    doc = ConfinedDocument(resolved_path=opened, uri=opened.as_uri(), text=text)
    docs_by_resolved[str(opened)] = doc
    return doc, False


def collect_open_buffers(
    cached_items: list[tuple[str, str]],
    uri_to_path: Callable[[str], Path],
    workspace_root: Path,
) -> dict[str, ConfinedDocument]:
    """Build confined ``resolved_path_str -> ConfinedDocument`` preserving exact client URIs."""
    root_resolved = workspace_root.resolve()
    open_buffers: dict[str, ConfinedDocument] = {}
    for cached_uri, cached_text in cached_items:
        try:
            cached_path = uri_to_path(cached_uri).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if _is_confined_path(cached_path, root_resolved):
            open_buffers[str(cached_path)] = ConfinedDocument(
                resolved_path=cached_path,
                uri=cached_uri,
                text=cached_text,
            )
    return open_buffers


def build_native_rename_plan(
    *,
    workspace_root: Path,
    current_repo_map: dict[str, Any],
    defs_payload: dict[str, Any],
    refs_payload: dict[str, Any],
    symbol: str,
    open_buffers: dict[str, ConfinedDocument],
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
) -> NativeRenamePlan | None:
    """Construct a single-open, TOCTOU-free, binding-sound, byte-bounded native rename plan."""
    if not symbol:
        return None
    file_limit = MAX_RENAME_FILE_BYTES if max_file_bytes is None else max_file_bytes
    total_limit = MAX_RENAME_TOTAL_BYTES if max_total_bytes is None else max_total_bytes
    if file_limit < 0 or total_limit < 0:
        return None
    remaining_bytes = [total_limit]

    root_resolved = workspace_root.resolve()
    python_def_records, non_python_def_records = _partition_workspace_definitions(
        defs_payload, root_resolved
    )
    if python_def_records and (non_python_def_records or len(python_def_records) != 1):
        return None

    docs_by_resolved: dict[str, ConfinedDocument] = {}
    entries_by_file: dict[str, list[dict[str, Any]]] = {}
    for current in [*defs_payload.get("definitions", []), *refs_payload.get("references", [])]:
        raw_file = str(current["file"])
        doc, failed_in_root = _load_confined_doc(
            raw_file,
            workspace_root=workspace_root,
            root_resolved=root_resolved,
            open_buffers=open_buffers,
            docs_by_resolved=docs_by_resolved,
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
        )
        if failed_in_root:
            return None
        if doc is None:
            continue
        entries_by_file.setdefault(str(doc.resolved_path), []).append(dict(current))

    if python_def_records:
        target_def_doc, failed_target = _load_confined_doc(
            str(python_def_records[0]["file"]),
            workspace_root=workspace_root,
            root_resolved=root_resolved,
            open_buffers=open_buffers,
            docs_by_resolved=docs_by_resolved,
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
        )
        if failed_target or target_def_doc is None:
            return None

        python_docs: dict[str, ConfinedDocument] = {}
        for key, doc in open_buffers.items():
            if doc.resolved_path.suffix.lower() not in _PYTHON_SUFFIXES:
                continue
            if key not in docs_by_resolved:
                if not _consume_doc_budget(
                    doc.text, file_limit=file_limit, remaining_bytes=remaining_bytes
                ):
                    return None
                docs_by_resolved[key] = doc
            python_docs[key] = docs_by_resolved[key]

        for key, doc in docs_by_resolved.items():
            if doc.resolved_path.suffix.lower() in _PYTHON_SUFFIXES:
                python_docs.setdefault(key, doc)

        for raw_file in [
            *current_repo_map.get("files", []),
            *current_repo_map.get("tests", []),
        ]:
            candidate = Path(str(raw_file))
            if candidate.suffix.lower() not in _PYTHON_SUFFIXES:
                continue
            doc, failed_in_root = _load_confined_doc(
                candidate,
                workspace_root=workspace_root,
                root_resolved=root_resolved,
                open_buffers=open_buffers,
                docs_by_resolved=docs_by_resolved,
                file_limit=file_limit,
                remaining_bytes=remaining_bytes,
            )
            if failed_in_root:
                return None
            if doc is not None:
                python_docs.setdefault(str(doc.resolved_path), doc)

        spans_by_file = plan_python_workspace_rename(
            workspace_root=root_resolved,
            target_def_doc=target_def_doc,
            symbol=symbol,
            candidate_docs=python_docs,
            ref_entries_by_file=entries_by_file,
        )
        if spans_by_file is None:
            return None
        return NativeRenamePlan(docs_by_resolved=python_docs, spans_by_file=spans_by_file)

    non_python_spans: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for key, entries in sorted(entries_by_file.items()):
        doc = docs_by_resolved.get(key)
        if doc is None:
            return None
        file_spans = extract_verified_file_symbol_spans(
            doc.text, str(doc.resolved_path), symbol, entries
        )
        if file_spans is None:
            return None
        if file_spans:
            non_python_spans[key] = file_spans
    if not non_python_spans:
        return None
    return NativeRenamePlan(docs_by_resolved=docs_by_resolved, spans_by_file=non_python_spans)


__all__ = [
    "MAX_RENAME_FILE_BYTES",
    "MAX_RENAME_TOTAL_BYTES",
    "ConfinedDocument",
    "NativeRenamePlan",
    "build_native_rename_plan",
    "collect_open_buffers",
    "extract_verified_file_symbol_spans",
    "plan_python_workspace_rename",
    "read_confined_file_text",
    "verified_symbol_spans_for_entry",
]
