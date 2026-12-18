"""Range clamping and DocumentSymbol selection-range helpers for the native LSP server."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from lsprotocol.types import Location, Position, Range

from tensor_grep.cli import lsp_rename_python, lsp_rename_python_scopes, lsp_rename_spans
from tensor_grep.cli.lsp_position_encoding import (
    codepoint_to_col,
    resolve_symbol_location_and_span,
    split_lsp_lines,
)

AstSpans = tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]]
SymbolAstSpanIndex = dict[str | tuple[str, int, int], AstSpans]


def _pos_key(pos: Position) -> tuple[int, int]:
    return (int(pos.line), int(pos.character))


def collect_document_symbol_ast_spans(
    text: str | None,
    file_path: str,
    entries: Sequence[Mapping[str, Any]],
) -> SymbolAstSpanIndex:
    """Parse *text* once and index declaration spans by name and symbol range."""
    if text is None or not entries:
        return {}
    wanted_names = {str(entry.get("name", "")) for entry in entries if entry.get("name")}
    entry_keys = {
        (
            str(entry["name"]),
            int(entry.get("line", 0)),
            int(entry.get("end_line", entry.get("line", 0))),
        )
        for entry in entries
        if entry.get("name")
    }
    if not wanted_names:
        return {}
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    suffix = Path(file_path).suffix.lower()
    if suffix in lsp_rename_python._PYTHON_SUFFIXES:
        try:
            tree = ast.parse(normalized)
        except (SyntaxError, ValueError):
            return {}
        tokens = lsp_rename_python._python_token_stream(normalized)
        if tokens is None:
            return {}
        py_defs: dict[str, dict[int, list[tuple[int, int]]]] = {}
        py_precise: dict[tuple[str, int, int], dict[int, list[tuple[int, int]]]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name not in wanted_names:
                    continue
                resolved = lsp_rename_python_scopes._find_python_def_name_span(
                    node, lines, tokens, node.name
                )
                if resolved is not None:
                    line_no, span = resolved
                    py_defs.setdefault(node.name, {}).setdefault(line_no, []).append(span)
                    key = (node.name, node.lineno, node.end_lineno or node.lineno)
                    if key in entry_keys:
                        py_precise.setdefault(key, {}).setdefault(line_no, []).append(span)
        return {
            **{name: (def_spans, {}) for name, def_spans in py_defs.items()},
            **{key: (def_spans, {}) for key, def_spans in py_precise.items()},
        }

    try:
        spec = lsp_rename_spans._spec_for_path_ensured(file_path)
        parser = spec.parser_for_path(Path(file_path)) if spec and spec.parser_for_path else None
        source_bytes = normalized.encode("utf-8")
    except (ImportError, OSError, UnicodeEncodeError, ValueError):
        return {}
    if parser is None:
        return {}
    ts_tree = parser.parse(source_bytes)
    if ts_tree is None or ts_tree.root_node is None:
        return {}
    leaves = lsp_rename_spans._iter_ts_code_leaves(
        ts_tree.root_node, source_bytes, lines, lsp_rename_spans._TS_NODE_TYPES
    )
    if leaves is None:
        return {}
    wanted_by_key: dict[str, set[str]] = {}
    for name in wanted_names:
        wanted_by_key.setdefault(lsp_rename_spans._canonical_ts_ident(name, suffix), set()).add(
            name
        )
    ts_defs: dict[str, dict[int, list[tuple[int, int]]]] = {}
    ts_precise: dict[tuple[str, int, int], dict[int, list[tuple[int, int]]]] = {}
    for node, _node_type, leaf_text, row, sb, eb in leaves:
        parent = getattr(node, "parent", None)
        parent_type = str(getattr(parent, "type", "")) if parent is not None else ""
        if parent_type == "lifetime":
            continue
        targets = set(
            wanted_by_key.get(lsp_rename_spans._canonical_ts_ident(leaf_text, suffix), ())
        )
        if leaf_text in wanted_names:
            targets.add(leaf_text)
        if not targets:
            continue
        is_decl = lsp_rename_spans._ts_is_declaration_site(node) or (
            parent is not None
            and parent_type == "method_definition"
            and parent.child_by_field_name("name") == node
        )
        if not is_decl:
            continue
        scp = lsp_rename_python_scopes._utf8_byte_col_to_cp(lines[row], sb)
        ecp = lsp_rename_python_scopes._utf8_byte_col_to_cp(lines[row], eb)
        if scp is None or ecp is None:
            continue
        for name in targets:
            ts_defs.setdefault(name, {}).setdefault(row, []).append((scp, ecp))
            ancestor = parent
            while ancestor is not None:
                key = (name, row + 1, int(ancestor.end_point[0]) + 1)
                if int(ancestor.start_point[0]) == row and key in entry_keys:
                    ts_precise.setdefault(key, {}).setdefault(row, []).append((scp, ecp))
                    break
                ancestor = ancestor.parent
    all_defs: dict[str | tuple[str, int, int], dict[int, list[tuple[int, int]]]] = {}
    for name, spans in ts_defs.items():
        all_defs[name] = spans
    for key, spans in ts_precise.items():
        all_defs[key] = spans
    return {
        key: (
            {
                row: lsp_rename_python_scopes._merge_sorted_spans(cols)
                for row, cols in spans.items()
            },
            {},
        )
        for key, spans in all_defs.items()
    }


def document_symbol_ast_spans(
    spans: SymbolAstSpanIndex, entry: Mapping[str, Any]
) -> AstSpans | None:
    name = str(entry.get("name", ""))
    line = int(entry.get("line", 0))
    key = (name, line, int(entry.get("end_line", line)))
    return spans.get(key) or spans.get(name)


def clamp_location_from_entry(
    entry: Mapping[str, Any],
    *,
    text: str | None,
    encoding: str,
    path_to_uri: Callable[[str], str],
) -> Location:
    """Build a ``Location`` whose end position is clamped to the actual target document line."""
    raw_start = int(entry.get("line", entry.get("start_line", 1)))
    start_line = max(0, raw_start - 1)
    end_line = max(start_line, int(entry.get("end_line", raw_start)) - 1)
    if text is not None:
        lines = split_lsp_lines(text)
        if lines:
            last_idx = len(lines) - 1
            start_line = min(start_line, last_idx)
            end_line = min(max(start_line, end_line), last_idx)
            end_line_text = lines[end_line]
            end_character = codepoint_to_col(encoding, end_line_text, len(end_line_text))
        else:
            start_line = 0
            end_line = 0
            end_character = 0
    elif end_line > start_line:
        end_line += 1
        end_character = 0
    else:
        raw_text = str(entry.get("text", ""))
        end_character = max(1, len(raw_text.strip()) or len(str(entry.get("name", ""))))
    return Location(
        uri=path_to_uri(str(entry["file"])),
        range=Range(
            start=Position(line=start_line, character=0),
            end=Position(line=end_line, character=end_character),
        ),
    )


def definition_location_from_entry(
    entry: Mapping[str, Any],
    *,
    text: str | None,
    encoding: str,
    path_to_uri: Callable[[str], str],
    ast_spans: AstSpans | None = None,
) -> Location:
    """Resolve an identifier-precise definition ``Location`` with clamped fallback bounds."""
    fallback = clamp_location_from_entry(
        entry, text=text, encoding=encoding, path_to_uri=path_to_uri
    )
    return resolve_symbol_location_and_span(
        entry,
        fallback,
        text=text,
        encoding=encoding,
        is_definition=True,
        ast_spans=ast_spans,
    )[0]


def document_symbol_ranges(
    entry: Mapping[str, Any],
    *,
    text: str | None,
    encoding: str,
    path_to_uri: Callable[[str], str],
    ast_spans: AstSpans | None = None,
) -> tuple[Range, Range]:
    """Return ``(full_range, selection_range)`` for a native ``DocumentSymbol`` entry."""
    full_loc = clamp_location_from_entry(
        entry, text=text, encoding=encoding, path_to_uri=path_to_uri
    )
    full_range = full_loc.range
    sel_loc, _ = resolve_symbol_location_and_span(
        entry,
        full_loc,
        text=text,
        encoding=encoding,
        is_definition=True,
        ast_spans=ast_spans,
    )
    sel_range = sel_loc.range
    start = (
        sel_range.start
        if _pos_key(sel_range.start) >= _pos_key(full_range.start)
        else full_range.start
    )
    end = sel_range.end if _pos_key(sel_range.end) <= _pos_key(full_range.end) else full_range.end
    selection_range = full_range if _pos_key(start) > _pos_key(end) else Range(start=start, end=end)
    return full_range, selection_range
