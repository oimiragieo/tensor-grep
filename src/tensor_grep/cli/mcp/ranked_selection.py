"""Ranked match selection and context attachment helpers for MCP query responses."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .. import mcp_search_bounds as _bounds


def group_matches_by_file(matches: Sequence[Any]) -> dict[str, list[Any]]:
    by_file: dict[str, list[Any]] = {}
    for match in matches:
        by_file.setdefault(match.file, []).append(match)
    return by_file


def select_ranked_matches(
    matches: Sequence[Any],
    *,
    rendered_file_limit: int,
    rendered_result_limit: int,
) -> tuple[list[Any], int, int]:
    """Select up to ``rendered_result_limit`` actual matches across at most
    ``rendered_file_limit`` distinct files while preserving global rank order."""
    if not matches or rendered_file_limit <= 0 or rendered_result_limit <= 0:
        return [], 0, 0
    selected: list[Any] = []
    seen_files: set[str] = set()
    kept_actual_count = 0
    for match in matches:
        if _bounds._is_context_item(match):
            continue
        if kept_actual_count >= rendered_result_limit:
            break
        if match.file not in seen_files:
            if len(seen_files) >= rendered_file_limit:
                continue
            seen_files.add(match.file)
        selected.append(match)
        kept_actual_count += 1
    return selected, kept_actual_count, len(seen_files)


def _context_in_window(
    ctx_line: Any,
    match_line: Any,
    other_line: Any,
    *,
    other_omitted: bool,
    context_lines: int,
    is_after: bool,
) -> bool:
    if not isinstance(ctx_line, int) or not isinstance(match_line, int):
        return False
    dist = (ctx_line - match_line) if is_after else (match_line - ctx_line)
    if dist <= 0:
        return False
    if context_lines > 0:
        return dist <= context_lines
    if not other_omitted or not isinstance(other_line, int):
        return True
    other_dist = (other_line - ctx_line) if is_after else (ctx_line - other_line)
    return dist <= other_dist if is_after else dist < other_dist


def attach_ranked_context(
    matches: Sequence[Any],
    selected_actual: list[Any],
    *,
    context_lines: int = 0,
) -> tuple[dict[str, list[Any]], list[Any]]:
    """Attach adjacent context lines to winning ranked matches without altering match selection."""
    if not selected_actual or not any(_bounds._is_context_item(item) for item in matches):
        return group_matches_by_file(selected_actual), selected_actual

    selected_ids = {id(item) for item in selected_actual}
    by_file = group_matches_by_file(matches)
    selected_files = list(dict.fromkeys(item.file for item in selected_actual))
    before_by_match: dict[int, list[Any]] = {}
    after_by_match: dict[int, list[Any]] = {}
    kept_context_ids: set[int] = set()
    ordered_file_items: dict[str, list[Any]] = {}

    for filepath in selected_files:
        entries = list(by_file.get(filepath, ()))
        if all(isinstance(getattr(item, "line_number", None), int) for item in entries):
            entries.sort(
                key=lambda item: (item.line_number, 1 if _bounds._is_context_item(item) else 0)
            )
        ordered_file_items[filepath] = entries
        actual_positions = [
            idx for idx, item in enumerate(entries) if not _bounds._is_context_item(item)
        ]
        for pos_idx, pos in enumerate(actual_positions):
            match = entries[pos]
            if id(match) not in selected_ids:
                continue
            prev_pos = actual_positions[pos_idx - 1] if pos_idx > 0 else -1
            next_pos = (
                actual_positions[pos_idx + 1]
                if pos_idx + 1 < len(actual_positions)
                else len(entries)
            )
            prev_item = entries[prev_pos] if prev_pos >= 0 else None
            next_item = entries[next_pos] if next_pos < len(entries) else None
            prev_omitted = prev_item is not None and id(prev_item) not in selected_ids
            next_omitted = next_item is not None and id(next_item) not in selected_ids
            match_line = getattr(match, "line_number", None)

            before: list[Any] = []
            for item in entries[prev_pos + 1 : pos]:
                if _bounds._is_context_item(item) and _context_in_window(
                    getattr(item, "line_number", None),
                    match_line,
                    getattr(prev_item, "line_number", None),
                    other_omitted=prev_omitted,
                    context_lines=context_lines,
                    is_after=False,
                ):
                    before.append(item)
                    kept_context_ids.add(id(item))
            after: list[Any] = []
            for item in entries[pos + 1 : next_pos]:
                if _bounds._is_context_item(item) and _context_in_window(
                    getattr(item, "line_number", None),
                    match_line,
                    getattr(next_item, "line_number", None),
                    other_omitted=next_omitted,
                    context_lines=context_lines,
                    is_after=True,
                ):
                    after.append(item)
                    kept_context_ids.add(id(item))
            before_by_match[id(match)] = before
            after_by_match[id(match)] = after

    ranked_with_context: list[Any] = []
    seen_context_keys: set[tuple[str, Any]] = set()
    actual_keys: set[tuple[str, Any]] = {
        (item.file, getattr(item, "line_number", None))
        for item in selected_actual
        if isinstance(getattr(item, "line_number", None), int)
    }
    for match in selected_actual:
        for ctx in before_by_match.get(id(match), ()):
            key = (ctx.file, getattr(ctx, "line_number", id(ctx)))
            if key not in seen_context_keys and key not in actual_keys:
                seen_context_keys.add(key)
                ranked_with_context.append(ctx)
        ranked_with_context.append(match)
        for ctx in after_by_match.get(id(match), ()):
            key = (ctx.file, getattr(ctx, "line_number", id(ctx)))
            if key not in seen_context_keys and key not in actual_keys:
                seen_context_keys.add(key)
                ranked_with_context.append(ctx)

    rendered_by_file = {
        filepath: [
            item
            for item in ordered_file_items[filepath]
            if id(item) in selected_ids or id(item) in kept_context_ids
        ]
        for filepath in selected_files
    }
    return rendered_by_file, ranked_with_context


def select_matches(
    matches: Sequence[Any],
    *,
    ranked: bool,
    rendered_file_limit: int,
    rendered_result_limit: int,
    context_lines: int = 0,
) -> tuple[dict[str, list[Any]], list[Any] | None, int, int]:
    """Select bounded matches; ranked mode preserves global rank order."""
    if ranked:
        selected, rendered_match_count, rendered_file_count = select_ranked_matches(
            matches,
            rendered_file_limit=rendered_file_limit,
            rendered_result_limit=rendered_result_limit,
        )
        rendered_by_file, ranked_with_context = attach_ranked_context(
            matches, selected, context_lines=context_lines
        )
        return (
            rendered_by_file,
            ranked_with_context,
            rendered_match_count,
            rendered_file_count,
        )
    by_file = group_matches_by_file(matches)
    rendered_by_file, rendered_match_count, rendered_file_count = _bounds._select_bounded_matches(
        by_file,
        rendered_file_limit=rendered_file_limit,
        rendered_result_limit=rendered_result_limit,
        context_lines=context_lines,
    )
    return rendered_by_file, None, rendered_match_count, rendered_file_count
