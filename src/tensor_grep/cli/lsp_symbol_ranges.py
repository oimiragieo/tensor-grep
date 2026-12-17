"""Range clamping and DocumentSymbol selection-range helpers for the native LSP server."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from lsprotocol.types import Location, Position, Range

from tensor_grep.cli.lsp_position_encoding import (
    codepoint_to_col,
    resolve_symbol_location_and_span,
    split_lsp_lines,
)

AstSpans = tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]]


def _pos_key(pos: Position) -> tuple[int, int]:
    return (int(pos.line), int(pos.character))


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
