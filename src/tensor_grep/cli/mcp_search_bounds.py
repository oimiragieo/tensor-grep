"""Output bounds for MCP match rendering (``tg_search`` / ``tg_ast_search``).

``max_results`` bounds the ROW COUNT, not row size: one minified-JS line is a multi-megabyte
row. These helpers bound the width of each rendered match and the total rendered bytes. They
live outside ``mcp_server.py`` (size-ratcheted) and import nothing from it, so ``mcp_server``
can import them at module level without a cycle.
"""

from __future__ import annotations

import functools
import itertools
import json
from collections.abc import Iterable, Sequence
from typing import Any

from tensor_grep.cli.incompleteness import disclosed_incomplete, unified_incomplete_envelope

_MCP_MATCH_TEXT_MAX_CHARS = 400
_MCP_MATCH_WINDOW_LEAD_CHARS = 100
_MCP_MATCHES_MAX_BYTES = 256 * 1024
_MCP_OUTPUT_TRUNCATED_NOTICE = (
    f"... output truncated at {_MCP_MATCHES_MAX_BYTES} bytes; "
    "narrow the search or lower max_results"
)
SNAPSHOT_LIMIT_PLAIN_PREFIX = "Search stopped at snapshot limit:"


class _PlainSearchOutput(str):
    """Plain-text MCP search output carrying authenticated incompleteness state."""

    is_incomplete: bool
    error_code: str | None
    error_message: str | None
    retryable: bool

    def __new__(
        cls,
        value: str,
        *,
        is_incomplete: bool = False,
        error_code: str | None = None,
        error_message: str | None = None,
        retryable: bool = False,
    ) -> _PlainSearchOutput:
        obj = super().__new__(cls, value)
        obj.is_incomplete = bool(is_incomplete)
        obj.error_code = error_code
        obj.error_message = error_message
        obj.retryable = bool(retryable)
        return obj


def _is_untrusted_plain_body_or_header_line(line: str) -> bool:
    return (
        not line.strip()
        or line.startswith("  ")
        or line.startswith(("Found ", "No matches found for ", "Routing: ", "[routing:"))
        or line.endswith(":")
    )


def _plain_footer_line_is_incomplete(line: str) -> bool:
    if _is_untrusted_plain_body_or_header_line(line):
        return False
    return (
        disclosed_incomplete(line, None)
        or line.startswith((
            "... output truncated",
            "Scan capped at ",
            "Search result is incomplete",
        ))
        or line == _MCP_OUTPUT_TRUNCATED_NOTICE
        or (line.startswith("... and ") and line.endswith(" more files."))
        or "exceeded the wall-clock deadline" in line
        or "timeout and was stopped" in line
        or "timed out; returning the partial " in line
        or ("rg exit 2" in line and "partial results" in line)
    )


def _format_plain_incomplete_reason(incomplete_reason: str | None) -> str:
    raw_reason = (incomplete_reason or "").strip()
    if len(raw_reason) > _MCP_ECHO_MAX_CHARS:
        raw_reason = raw_reason[:_MCP_ECHO_MAX_CHARS]
    if not raw_reason:
        return "Search result is incomplete; results may be partial."
    first_line = raw_reason.split("\n", 1)[0]
    if _plain_footer_line_is_incomplete(first_line) and not first_line.endswith(":"):
        return raw_reason
    reason = f"Search result is incomplete: {raw_reason}"
    reason_lines = reason.split("\n")
    if reason_lines[0].endswith(":"):
        reason_lines[0] = f"{reason_lines[0].rstrip(':')}."
        reason = "\n".join(reason_lines)
    return reason


def emit_mcp_plain_search_output(
    lines: list[str],
    *,
    result_incomplete: bool,
    incomplete_reason: str | None,
    truncated: bool = False,
) -> str:
    trailing_reason: str | None = None
    if result_incomplete:
        reason = _format_plain_incomplete_reason(incomplete_reason)
        if not any(
            reason in subline and _plain_footer_line_is_incomplete(subline)
            for line in lines
            for subline in line.split("\n")
        ):
            trailing_reason = f"\n{reason}"
    capped_lines, byte_capped = _cap_output_lines_with_status(
        lines, trailing_reason=trailing_reason
    )
    return _PlainSearchOutput(
        "\n".join(capped_lines),
        is_incomplete=bool(result_incomplete or truncated or byte_capped),
    )


def mcp_plain_search_output_is_incomplete(output: str) -> bool:
    if isinstance(output, _PlainSearchOutput):
        return output.is_incomplete
    return any(_plain_footer_line_is_incomplete(line) for line in output.split("\n"))


_MCP_MAX_SUBMATCHES_EXAMINED = 1000


def _utf8(text: str) -> bytes:
    return text.encode("utf-8")


def _span_text(data: bytes, start: int, end: int) -> str:
    """Decode ONE candidate span (strict, falling back to replacement for invalid bytes) so
    "visible" is decided with the same Unicode semantics as the final ``str.strip()`` -- a
    ``bytes.strip`` treats U+2003 / U+00A0 as visible. Spans do not overlap, so the total decode
    work across the examined candidates stays linear in the line."""
    chunk = data[start:end]
    try:
        return chunk.decode("utf-8")
    except UnicodeDecodeError:
        return chunk.decode("utf-8", "replace")


def _anchor_char(raw: str, match: Any) -> int | None:
    """Char index (in ``raw``) to centre the window on, or None to use the stripped head.

    Preference, falling through until one is usable: (1) the first submatch whose BYTE span holds
    a non-whitespace character (ripgrep reports byte offsets; a regex such as ` +|NEEDLE` can report a
    whitespace-only first submatch that would blank the window); (2) the first non-whitespace
    character of the line; (3) None -> the stripped head.

    Linear work: the line is encoded ONCE, spans are tested with ``bytes.strip`` (no decoding),
    at most ``_MCP_MAX_SUBMATCHES_EXAMINED`` submatches are examined (a 128k-submatch line must not
    cost 128k encodes), and only the CHOSEN offset is converted to a character index."""
    subs = getattr(match, "submatches", None)
    if subs:
        data = _utf8(raw)
        for sub in itertools.islice(subs, _MCP_MAX_SUBMATCHES_EXAMINED):
            try:
                start = int(sub.get("start", 0))
                end = int(sub.get("end", start))
            except (TypeError, ValueError, AttributeError):
                continue
            if _span_text(data, start, end).strip():  # SAME Unicode semantics as the final strip
                return len(data[:start].decode("utf-8", "ignore"))
    first_visible = len(raw) - len(raw.lstrip())
    return first_visible if first_visible < len(raw) else None


def _clip_match_text(match: Any) -> tuple[str, int]:
    """Return ``(text, removed_chars)`` for one match, bounded to the per-match cap.

    ``removed_chars == 0`` means the text is the full stripped line. Otherwise the text is a
    window cut from the RAW line (anchor coordinates are raw) and stripped afterwards; it never
    strips to empty while the line has visible content. A wider-than-cap line with NO visible
    content renders empty, honestly, and is flagged (``removed_chars`` = the line length)."""
    raw = str(match.text)
    stripped = raw.strip()
    if not stripped:
        return "", (len(raw) if len(raw) > _MCP_MATCH_TEXT_MAX_CHARS else 0)
    if len(stripped) <= _MCP_MATCH_TEXT_MAX_CHARS:
        return stripped, 0
    anchor = _anchor_char(raw, match)
    if anchor is None:
        window = stripped[:_MCP_MATCH_TEXT_MAX_CHARS]
    else:
        lo = max(0, anchor - _MCP_MATCH_WINDOW_LEAD_CHARS)
        window = (
            raw[lo : lo + _MCP_MATCH_TEXT_MAX_CHARS].strip() or stripped[:_MCP_MATCH_TEXT_MAX_CHARS]
        )
    return window, max(0, len(stripped) - len(window))


def _is_context_item(item: Any) -> bool:
    if isinstance(item, dict):
        return item.get("kind") == "context"
    rg_kind = getattr(item, "rg_kind", None)
    if rg_kind is not None:
        return bool(rg_kind == "context")
    return getattr(item, "citation_matched", None) is False


def _actual_match_rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [row for row in rows if isinstance(row, dict) and row.get("kind") != "context"]


def _bounded_match_row(filepath: str, match: Any) -> dict[str, Any]:
    """One ``matches[]`` row. A line wider than the cap is windowed around the first submatch and
    flagged additively with ``text_truncated`` / ``text_chars`` so a caller can tell the text is
    a window."""
    text, removed = _clip_match_text(match)
    row: dict[str, Any] = {"file": filepath, "line_number": match.line_number, "text": text}
    if _is_context_item(match):
        row["kind"] = "context"
    if removed:
        row["text_truncated"] = True
        row["text_chars"] = len(str(match.text))
    return row


def _plain_match_text(match: Any) -> str:
    """Per-line bound for the plain-text branches: the same window as the JSON rows, plus an ASCII
    marker whenever text was removed (plain text has no per-row flag)."""
    text, removed = _clip_match_text(match)
    return f"{text} ...[truncated {removed} chars]" if removed else text


def _rendered_row_bytes(row: dict[str, Any]) -> int:
    """UTF-8 bytes this row occupies in the tool's FINAL output (measured as rendered, not
    compact). The tools serialize with ``json.dumps(payload, indent=2)`` and the rows sit at
    nesting depth 2 (payload -> "matches" -> row), so every line of the row's own indent=2
    rendering gains 4 leading spaces, plus a ",\\n" separator."""
    rendered = json.dumps(row, indent=2)
    return len(rendered.encode("utf-8")) + 4 * (rendered.count("\n") + 1) + 2


def _cap_match_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    kept: list[dict[str, Any]] = []
    used = 0
    for row in rows:
        used += _rendered_row_bytes(row)
        if used > _MCP_MATCHES_MAX_BYTES:
            return kept, True
        kept.append(row)
    return kept, False


# --- Lazy rendering: the byte cap must bound the WORK, not just the output ---------------------
_MCP_MAX_RENDERED_ROWS = 2000  # fixed rendering ceiling, whatever ``max_results`` the caller passes


def _select_bounded_matches(
    by_file: dict[str, list[Any]],
    *,
    rendered_file_limit: int,
    rendered_result_limit: int,
    context_lines: int = 0,
) -> tuple[dict[str, list[Any]], int, int]:
    """Bound ``by_file`` by actual matches/files while keeping adjacent context lines attached."""
    if not by_file or rendered_file_limit <= 0 or rendered_result_limit <= 0:
        return {}, 0, 0
    rendered_by_file: dict[str, list[Any]] = {}
    rendered_actual_match_count = 0
    for filepath, entries in by_file.items():
        if (
            len(rendered_by_file) >= rendered_file_limit
            or rendered_actual_match_count >= rendered_result_limit
        ):
            break
        match_indices = [idx for idx, item in enumerate(entries) if not _is_context_item(item)]
        remaining_budget = rendered_result_limit - rendered_actual_match_count
        kept_match_indices = match_indices[:remaining_budget]
        if not kept_match_indices:
            continue
        if len(kept_match_indices) == len(match_indices):
            selected = list(entries)
        else:
            last_kept_pos = kept_match_indices[-1]
            next_omitted_pos = match_indices[len(kept_match_indices)]
            selected = list(entries[: last_kept_pos + 1])
            last_kept_line = getattr(entries[last_kept_pos], "line_number", None)
            next_omitted_line = getattr(entries[next_omitted_pos], "line_number", None)
            for item in entries[last_kept_pos + 1 : next_omitted_pos]:
                line_no = getattr(item, "line_number", None)
                if isinstance(line_no, int) and isinstance(last_kept_line, int):
                    if context_lines > 0:
                        keep = line_no <= last_kept_line + context_lines
                    elif isinstance(next_omitted_line, int):
                        keep = (line_no - last_kept_line) <= (next_omitted_line - line_no)
                    else:
                        keep = False
                else:
                    keep = False
                if not keep:
                    break
                selected.append(item)
        rendered_by_file[filepath] = selected
        rendered_actual_match_count += len(kept_match_indices)
    return rendered_by_file, rendered_actual_match_count, len(rendered_by_file)


def _cap_counts(rows: list[dict[str, Any]], all_results: Any) -> tuple[int, int, int]:
    """``(omitted_matches, omitted_files, rendered_file_count)`` for the actual match rows
    actually kept, derived arithmetically from the original totals."""
    actual_rows = _actual_match_rows(rows)
    rendered_matches = len(actual_rows)
    rendered_files = len({row["file"] for row in actual_rows})
    return (
        max(0, all_results.total_matches - rendered_matches),
        max(0, all_results.total_files - rendered_files),
        rendered_files,
    )


def _render_row_items(
    items: Iterable[tuple[str, Any]], *, include_context: bool
) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    used = 0
    for filepath, match in items:
        if not include_context and _is_context_item(match):
            continue
        row = _bounded_match_row(filepath, match)
        used += _rendered_row_bytes(row)
        if used > _MCP_MATCHES_MAX_BYTES:
            return rows, True
        rows.append(row)
    return rows, False


def _render_items(
    items: Sequence[tuple[str, Any]], all_results: Any
) -> tuple[list[dict[str, Any]], tuple[int, int, int] | None]:
    """Render selected rows lazily, retrying without context rows when the byte budget trips."""
    rows, capped = _render_row_items(items, include_context=True)
    if not capped:
        return rows, None
    if any(_is_context_item(match) for _, match in items):
        actual_rows, _actual_capped = _render_row_items(items, include_context=False)
        return actual_rows, _cap_counts(actual_rows, all_results)
    return rows, _cap_counts(rows, all_results)


def _render_rows(
    rendered_by_file: dict[str, list[Any]], all_results: Any
) -> tuple[list[dict[str, Any]], tuple[int, int, int] | None]:
    """Render the selected matches LAZILY, keeping a running rendered-byte total (the accounting
    ``_cap_match_rows`` uses) and stopping at the first row that would cross the budget: at most
    ``retained + 1`` render calls, however many matches the caller selected. When context rows are
    present and the budget is exceeded, retry rendering actual matches only so matches survive."""
    return _render_items(
        [(filepath, match) for filepath, matches in rendered_by_file.items() for match in matches],
        all_results,
    )


def _render_selected_rows(
    rendered_by_file: dict[str, list[Any]],
    ranked_matches: list[Any] | None,
    all_results: Any,
) -> tuple[list[dict[str, Any]], tuple[int, int, int] | None]:
    """Render selected rows; ranked mode emits winning matches in global rank order."""
    if ranked_matches is None:
        return _render_rows(rendered_by_file, all_results)
    return _render_items([(match.file, match) for match in ranked_matches], all_results)


def _plain_footer_reserved_bytes(
    *,
    omission_footer: str | None = None,
    scan_capped_footer: str | None = None,
    result_incomplete: bool = False,
    incomplete_reason: str | None = None,
    include_truncated_notice: bool = False,
) -> int:
    total = 0
    if include_truncated_notice:
        total += len(_MCP_OUTPUT_TRUNCATED_NOTICE.encode("utf-8")) + 1
    if omission_footer:
        total += len(omission_footer.encode("utf-8")) + 1
    if scan_capped_footer:
        total += len(scan_capped_footer.encode("utf-8")) + 1
    if result_incomplete:
        trailing_reason = f"\n{_format_plain_incomplete_reason(incomplete_reason)}"
        total += len(trailing_reason.encode("utf-8")) + 1
    return total


def _is_plain_context_line(line: str) -> bool:
    if not line.startswith("  "):
        return False
    sep = line.find("- ", 2)
    if sep <= 2:
        return False
    digits = line[2:sep]
    return digits.isascii() and digits.isdigit()


def _render_plain_pass(
    output: list[str],
    rendered_by_file: dict[str, list[Any]],
    *,
    include_context: bool,
    reserved_bytes: int = 0,
    ranked_matches: Sequence[Any] | None = None,
) -> tuple[int, int, bool]:
    budget = max(0, _MCP_MATCHES_MAX_BYTES - max(0, reserved_bytes))
    used = sum(len(line.encode("utf-8")) + 1 for line in output)
    rendered_matches = 0
    seen_files: set[str] = set()
    current_file: str | None = None
    items: Iterable[tuple[str, Any]] = (
        ((match.file, match) for match in ranked_matches)
        if ranked_matches is not None
        else (
            (filepath, match) for filepath, matches in rendered_by_file.items() for match in matches
        )
    )
    for filepath, match in items:
        is_context = _is_context_item(match)
        if not include_context and is_context:
            continue
        need_header = filepath != current_file
        header = f"\n{filepath}:"
        sep = "-" if is_context else ":"
        line = f"  {match.line_number}{sep} {_plain_match_text(match)}"
        cost = len(line.encode("utf-8")) + 1 + (len(header.encode()) + 1 if need_header else 0)
        if used + cost > budget:
            output.append(_MCP_OUTPUT_TRUNCATED_NOTICE)
            return rendered_matches, len(seen_files), True
        if need_header:
            output.append(header)
            current_file = filepath
        if not is_context:
            seen_files.add(filepath)
            rendered_matches += 1
        output.append(line)
        used += cost
    return rendered_matches, len(seen_files), False


def _render_plain(
    output: list[str],
    rendered_by_file: dict[str, list[Any]],
    *,
    reserved_bytes: int = 0,
    capped_reserved_bytes: int | None = None,
    ranked_matches: Sequence[Any] | None = None,
) -> tuple[int, int, bool]:
    """Append file headers and match lines to ``output`` lazily, stopping (and appending the ASCII
    notice) at the first line that would cross the cumulative byte budget. When context rows are
    present and the budget is exceeded, retry rendering actual match lines only."""
    initial_len = len(output)
    rendered_matches, rendered_files, capped = _render_plain_pass(
        output,
        rendered_by_file,
        include_context=True,
        reserved_bytes=reserved_bytes,
        ranked_matches=ranked_matches,
    )
    if not capped:
        return rendered_matches, rendered_files, False
    has_context = (
        any(_is_context_item(match) for match in ranked_matches)
        if ranked_matches is not None
        else any(
            _is_context_item(match) for matches in rendered_by_file.values() for match in matches
        )
    )
    if has_context:
        del output[initial_len:]
        notice_bytes = len(_MCP_OUTPUT_TRUNCATED_NOTICE.encode("utf-8")) + 1
        retry_reserved = reserved_bytes if capped_reserved_bytes is None else capped_reserved_bytes
        total_retry_reserved = max(0, retry_reserved) + notice_bytes
        initial_used = sum(len(line.encode("utf-8")) + 1 for line in output)
        if (
            initial_used + total_retry_reserved >= _MCP_MATCHES_MAX_BYTES
            and initial_used + max(0, reserved_bytes) + notice_bytes < _MCP_MATCHES_MAX_BYTES
        ):
            total_retry_reserved = max(0, reserved_bytes) + notice_bytes
        rendered_matches, rendered_files, actual_capped = _render_plain_pass(
            output,
            rendered_by_file,
            include_context=False,
            reserved_bytes=total_retry_reserved,
            ranked_matches=ranked_matches,
        )
        if not actual_capped:
            output.append(_MCP_OUTPUT_TRUNCATED_NOTICE)
        return rendered_matches, rendered_files, True
    return rendered_matches, rendered_files, True


def _render_ast_plain(output: list[str], by_file: dict[str, list[Any]], total_matches: int) -> None:
    subset = {filepath: matches[:10] for filepath, matches in list(by_file.items())[:15]}
    subset_matches = sum(
        1 for matches in subset.values() for match in matches if not _is_context_item(match)
    )
    omitted_files_footer = (
        f"\n... and {len(by_file) - 15} more files." if len(by_file) > 15 else None
    )
    pass1_omission = (
        f"\n... output truncated; omitted {max(0, total_matches - subset_matches)} matches."
        if total_matches > subset_matches
        else None
    )
    worst_omission = (
        f"\n... output truncated; omitted {total_matches} matches." if total_matches > 0 else None
    )
    rendered, _, _ = _render_plain(
        output,
        subset,
        reserved_bytes=_plain_footer_reserved_bytes(
            omission_footer=pass1_omission,
            scan_capped_footer=omitted_files_footer,
        ),
        capped_reserved_bytes=_plain_footer_reserved_bytes(
            omission_footer=worst_omission,
            scan_capped_footer=omitted_files_footer,
        ),
    )
    omitted = max(0, total_matches - rendered)
    if omitted:
        output.append(f"\n... output truncated; omitted {omitted} matches.")
    if len(by_file) > 15:
        output.append(f"\n... and {len(by_file) - 15} more files.")


def _hit_rendering_ceiling(max_results: int | None, all_results: Any) -> bool:
    """True when the caller asked for more rows than the fixed ceiling AND more exist."""
    return (
        max_results is not None
        and max_results > _MCP_MAX_RENDERED_ROWS
        and all_results.total_matches > _MCP_MAX_RENDERED_ROWS
    )


def _cap_output_lines_with_status(
    lines: list[str], *, trailing_reason: str | None = None
) -> tuple[list[str], bool]:
    """Cumulative byte budget for the plain-text branches (UTF-8 bytes + 1 per newline); returns
    ``(capped_lines, was_capped)`` while keeping any AST omission summary and trailing incomplete
    reason within the budget."""
    omission_line = next(
        (line for line in reversed(lines) if line.startswith("\n... output truncated; omitted ")),
        None,
    )
    reason_cost = (len(trailing_reason.encode("utf-8")) + 1) if trailing_reason is not None else 0
    total_bytes = sum(len(line.encode("utf-8")) + 1 for line in lines) + reason_cost
    if total_bytes <= _MCP_MATCHES_MAX_BYTES:
        return ([*lines, trailing_reason] if trailing_reason is not None else lines), False

    was_context_stripped = False
    active_lines = lines
    if any(_is_plain_context_line(line) for line in lines):
        was_context_stripped = True
        context_free = [
            line
            for line in lines
            if not _is_plain_context_line(line) and line != _MCP_OUTPUT_TRUNCATED_NOTICE
        ]
        footer_start = len(context_free)
        while footer_start > 0 and context_free[footer_start - 1].startswith((
            "\n... output truncated",
            "\nScan capped at ",
            "\n... and ",
        )):
            footer_start -= 1
        with_notice = [
            *context_free[:footer_start],
            _MCP_OUTPUT_TRUNCATED_NOTICE,
            *context_free[footer_start:],
        ]
        if (
            sum(len(line.encode("utf-8")) + 1 for line in with_notice) + reason_cost
            <= _MCP_MATCHES_MAX_BYTES
        ):
            return (
                [*with_notice, trailing_reason] if trailing_reason is not None else with_notice,
                True,
            )
        active_lines = context_free

    notice_cost = len(_MCP_OUTPUT_TRUNCATED_NOTICE.encode("utf-8")) + 1
    reserved = (
        notice_cost
        + (len(omission_line.encode("utf-8")) + 16 if omission_line is not None else 0)
        + reason_cost
    )
    extra_notice_cost = notice_cost if was_context_stripped else 0
    used = 0
    for index, line in enumerate(active_lines):
        line_cost = len(line.encode("utf-8")) + 1
        if used + line_cost + extra_notice_cost + reason_cost > _MCP_MATCHES_MAX_BYTES:
            cut = index
            while cut > 0 and used + reserved > _MCP_MATCHES_MAX_BYTES:
                cut -= 1
                used -= len(active_lines[cut].encode("utf-8")) + 1
            capped = [*active_lines[:cut], _MCP_OUTPUT_TRUNCATED_NOTICE]
            if omission_line is not None:
                try:
                    base_omitted = int(omission_line.rsplit(" ", 2)[1])
                except (IndexError, ValueError):
                    base_omitted = 0
                extra_dropped = sum(
                    1
                    for dropped in active_lines[cut:]
                    if dropped.startswith("  ") and ": " in dropped
                )
                capped.append(
                    f"\n... output truncated; omitted {base_omitted + extra_dropped} matches."
                )
            if trailing_reason is not None:
                capped.append(trailing_reason)
            return capped, True
        used += line_cost
    return (
        [*active_lines, trailing_reason] if trailing_reason is not None else active_lines
    ), False


def _cap_output_lines(lines: list[str], *, trailing_reason: str | None = None) -> list[str]:
    capped_lines, _ = _cap_output_lines_with_status(lines, trailing_reason=trailing_reason)
    return capped_lines


# --- FINAL response budget (the whole serialized envelope, not just matches[]) -----------------
_MCP_ECHO_MAX_CHARS = 1024
_MCP_RESPONSE_MAX_BYTES = _MCP_MATCHES_MAX_BYTES + 8192  # + envelope allowance (counts, notice)
_MCP_LINE_MAX_CHARS = 2048


def _json_size(doc: dict[str, Any]) -> int:
    return len(json.dumps(doc, indent=2).encode("utf-8"))


def _clip_strings(node: dict[str, Any], *, skip: frozenset[str] = frozenset()) -> bool:
    """Truncate every over-long string value (echoed ``pattern`` / ``path`` / ``query``, long
    error messages, ...) in ``node`` and its nested dicts, flagging each ``<key>_truncated``."""
    changed = False
    for key, value in list(node.items()):
        if key in skip:
            continue
        if isinstance(value, str) and len(value) > _MCP_ECHO_MAX_CHARS:
            node[key] = value[:_MCP_ECHO_MAX_CHARS]
            node[f"{key}_truncated"] = True
            changed = True
        elif isinstance(value, dict):
            changed = _clip_strings(value) or changed
    return changed


def _set_rows(doc: dict[str, Any], rows: list[Any], total_rows: int) -> None:
    """Install ``rows`` and recompute every counter that describes them from the retained actual
    match rows and the ORIGINAL totals (``total_matches`` / ``total_files`` are never changed), so a
    trim here cannot leave a count from an earlier, larger render behind."""
    doc["matches"] = rows
    actual_rows = _actual_match_rows(rows)
    actual_count = len(actual_rows)
    files = {row.get("file") for row in actual_rows}
    if isinstance(doc.get("rendered_match_count"), int):
        doc["rendered_match_count"] = actual_count
    if isinstance(doc.get("rendered_file_count"), int):
        doc["rendered_file_count"] = len(files)
    if isinstance(doc.get("total_matches"), int) and isinstance(doc.get("omitted_matches"), int):
        doc["omitted_matches"] = max(0, doc["total_matches"] - actual_count)
    if isinstance(doc.get("total_files"), int) and isinstance(doc.get("omitted_files"), int):
        doc["omitted_files"] = max(0, doc["total_files"] - len(files))
    if len(rows) < total_rows:
        doc["truncated"] = True
    if isinstance(doc.get("incomplete"), dict):
        # The completeness envelope was stamped BEFORE this trim: re-derive it with the very
        # helper that stamps it (never hand-built), so the final response is self-consistent.
        doc["incomplete"] = unified_incomplete_envelope(doc)


def _citation_match_count(item: Any) -> int:
    if isinstance(item, dict):
        start = item.get("start_line")
        end = item.get("end_line", start)
        if (
            isinstance(start, int)
            and not isinstance(start, bool)
            and isinstance(end, int)
            and not isinstance(end, bool)
            and end >= start >= 1
        ):
            return end - start + 1
    return 1


def _set_citations(
    doc: dict[str, Any],
    kept: list[Any],
    dropped: list[Any],
    initial_omitted: int,
    *,
    had_truncated: Any = None,
    citation_only: bool = False,
    initial_result_incomplete: bool = False,
    initial_incomplete_reason: str | None = None,
) -> None:
    """Install ``kept`` citations and reconcile ``omitted``/``truncated``/``incomplete`` metadata."""
    doc["citations"] = kept
    dropped_matches = sum(_citation_match_count(item) for item in dropped)
    doc["omitted"] = initial_omitted + dropped_matches
    if citation_only:
        if dropped:
            doc["result_incomplete"] = True
            doc["incomplete_reason"] = (
                initial_incomplete_reason
                or "MCP response byte budget exceeded; omitted lower-ranked citations."
            )
        else:
            doc["result_incomplete"] = initial_result_incomplete
            doc["incomplete_reason"] = initial_incomplete_reason
        return
    if dropped:
        doc["truncated"] = True
    elif had_truncated is None:
        doc.pop("truncated", None)
    else:
        doc["truncated"] = had_truncated
    if isinstance(doc.get("incomplete"), dict):
        doc["incomplete"] = unified_incomplete_envelope(doc)


def _bound_json_envelope(doc: dict[str, Any]) -> dict[str, Any] | None:
    """Bound ``doc`` in place when it exceeds the response budget; None when it already fits."""
    if _json_size(doc) <= _MCP_RESPONSE_MAX_BYTES:
        return None
    is_citation_only = (
        "citations" in doc and "matches" not in doc and not isinstance(doc.get("incomplete"), dict)
    )
    if is_citation_only:
        reason = doc.get("incomplete_reason")
        if isinstance(reason, str) and len(reason) > _MCP_ECHO_MAX_CHARS:
            doc["incomplete_reason"] = reason[:_MCP_ECHO_MAX_CHARS]
    else:
        _clip_strings(doc, skip=frozenset({"matches", "citations"}))
        doc["output_truncated"] = True  # present while measuring: it is part of the final size
    rows = doc.get("matches")
    if _json_size(doc) > _MCP_RESPONSE_MAX_BYTES and isinstance(rows, list) and rows:
        total_rows = len(rows)
        if any(_is_context_item(row) for row in rows):
            all_rows: list[Any] = _actual_match_rows(rows)
            _set_rows(doc, all_rows, total_rows)
            if _json_size(doc) <= _MCP_RESPONSE_MAX_BYTES:
                return doc
        else:
            all_rows = rows
        lo, hi = 0, len(all_rows)  # largest k whose FULL envelope fits (monotonic in k)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            _set_rows(doc, all_rows[:mid], total_rows)
            if _json_size(doc) <= _MCP_RESPONSE_MAX_BYTES:
                lo = mid
            else:
                hi = mid - 1
        _set_rows(doc, all_rows[:lo], total_rows)
    citations = doc.get("citations")
    if _json_size(doc) > _MCP_RESPONSE_MAX_BYTES and isinstance(citations, list) and citations:
        all_citations = citations
        total_citations = len(all_citations)
        raw_omitted = doc.get("omitted", 0)
        initial_omitted = (
            raw_omitted if isinstance(raw_omitted, int) and not isinstance(raw_omitted, bool) else 0
        )
        had_truncated = doc.get("truncated")
        initial_result_incomplete = bool(doc.get("result_incomplete", False))
        raw_reason = doc.get("incomplete_reason")
        initial_incomplete_reason = raw_reason if isinstance(raw_reason, str) else None
        lo, hi = 0, total_citations
        while lo < hi:
            mid = (lo + hi + 1) // 2
            _set_citations(
                doc,
                all_citations[:mid],
                all_citations[mid:],
                initial_omitted,
                had_truncated=had_truncated,
                citation_only=is_citation_only,
                initial_result_incomplete=initial_result_incomplete,
                initial_incomplete_reason=initial_incomplete_reason,
            )
            if _json_size(doc) <= _MCP_RESPONSE_MAX_BYTES:
                lo = mid
            else:
                hi = mid - 1
        _set_citations(
            doc,
            all_citations[:lo],
            all_citations[lo:],
            initial_omitted,
            had_truncated=had_truncated,
            citation_only=is_citation_only,
            initial_result_incomplete=initial_result_incomplete,
            initial_incomplete_reason=initial_incomplete_reason,
        )
    return doc


def bound_response(text: str) -> str:
    """Final-budget guard for a tool's serialized response (JSON or plain text)."""
    if (
        len(text) * 4 <= _MCP_RESPONSE_MAX_BYTES
        or len(text.encode("utf-8")) <= _MCP_RESPONSE_MAX_BYTES
    ):
        return text
    if text.lstrip().startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            bounded = _bound_json_envelope(doc)
            return text if bounded is None else json.dumps(bounded, indent=2)
    lines = [
        line if len(line) <= _MCP_LINE_MAX_CHARS else line[:_MCP_ECHO_MAX_CHARS] + "... [truncated]"
        for line in text.split("\n")
    ]
    bounded_text = "\n".join(_cap_output_lines(lines))
    if isinstance(text, _PlainSearchOutput):
        return _PlainSearchOutput(bounded_text, is_incomplete=True)
    return bounded_text


def bounded_response(fn: Any) -> Any:
    """Decorator: apply :func:`bound_response` to a tool function's string result."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        out = fn(*args, **kwargs)
        return bound_response(out) if isinstance(out, str) else out

    return wrapper
