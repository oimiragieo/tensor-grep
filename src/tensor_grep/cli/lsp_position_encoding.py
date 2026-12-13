"""Pure position-encoding and line/offset helpers for the LSP server."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

SUPPORTED_POSITION_ENCODINGS = frozenset({"utf-16", "utf-8", "utf-32"})

_LSP_EOL_RE = re.compile(r"\r\n|\r|\n")


# audit B13: position encoding conversion helpers.
def _utf16_col_to_codepoint(line_text: str, utf16_col: int) -> int:
    """Convert a UTF-16 column offset to a Unicode codepoint (str index) offset.

    The LSP specification §3.17 defaults to UTF-16 for ``character`` fields.
    Python strings are codepoint-indexed, so when the client sends UTF-16
    offsets we must convert before indexing into the line.
    """
    cp = 0
    utf16_units = 0
    for ch in line_text:
        if utf16_units >= utf16_col:
            break
        ordinal = ord(ch)
        utf16_units += 2 if ordinal > 0xFFFF else 1
        cp += 1
    return cp


def _codepoint_col_to_utf16(line_text: str, cp_col: int) -> int:
    """Convert a codepoint (str index) column offset to UTF-16 units."""
    utf16_units = 0
    for ch in line_text[:cp_col]:
        ordinal = ord(ch)
        utf16_units += 2 if ordinal > 0xFFFF else 1
    return utf16_units


def _utf8_col_to_codepoint(line_text: str, utf8_col: int) -> int:
    """Convert a UTF-8 byte-offset column to a Unicode codepoint (str index) offset.

    audit B13: a client that negotiates ``positionEncoding: "utf-8"`` sends
    ``character`` as a count of UTF-8 code *units* (bytes) — a single codepoint
    is 1-4 UTF-8 bytes, so (unlike UTF-32) a UTF-8 offset is NOT already a
    codepoint index and needs the same kind of conversion as UTF-16.
    """
    cp = 0
    utf8_units = 0
    for ch in line_text:
        if utf8_units >= utf8_col:
            break
        utf8_units += len(ch.encode("utf-8"))
        cp += 1
    return cp


def _codepoint_col_to_utf8(line_text: str, cp_col: int) -> int:
    """Convert a codepoint (str index) column offset to UTF-8 byte units."""
    return len(line_text[:cp_col].encode("utf-8"))


def col_to_codepoint(encoding: str, line_text: str, col: int) -> int:
    """Convert *col* from the client's position encoding to a codepoint index."""
    if encoding == "utf-16":
        return _utf16_col_to_codepoint(line_text, col)
    if encoding == "utf-8":
        return _utf8_col_to_codepoint(line_text, col)
    # "utf-32" — already a codepoint count; Python str indexing is correct as-is.
    return col


def codepoint_to_col(encoding: str, line_text: str, cp_col: int) -> int:
    """Convert a codepoint column index to the client's position encoding."""
    if encoding == "utf-16":
        return _codepoint_col_to_utf16(line_text, cp_col)
    if encoding == "utf-8":
        return _codepoint_col_to_utf8(line_text, cp_col)
    return cp_col


def split_lsp_lines(text: str) -> list[str]:
    """Split *text* strictly on LSP §3.17 line breaks (``\\r\\n``, ``\\r``, ``\\n``)."""
    return _LSP_EOL_RE.split(text)


def position_to_offset(encoding: str, text: str, position: Any) -> int:
    """Convert an LSP Position in *encoding* coordinates to a Python str offset."""
    starts = [0]
    starts.extend(m.end() for m in _LSP_EOL_RE.finditer(text))
    line = max(0, int(position.line))
    if line >= len(starts):
        return len(text)
    end = starts[line + 1] if line + 1 < len(starts) else len(text)
    body = text[starts[line] : end].rstrip("\r\n")
    col = min(col_to_codepoint(encoding, body, max(0, int(position.character))), len(body))
    return starts[line] + col


def provider_position_encoding(client: Any) -> str | None:
    """Return a validated provider position encoding, or ``None`` if unsupported."""
    raw_encoding = getattr(client, "position_encoding", None)
    if raw_encoding is not None:
        if not isinstance(raw_encoding, str):
            return None
        normalized = raw_encoding.strip().lower()
        return normalized if normalized in SUPPORTED_POSITION_ENCODINGS else None
    capabilities = getattr(client, "capabilities", None)
    if isinstance(capabilities, Mapping) and "positionEncoding" in capabilities:
        raw_cap = capabilities.get("positionEncoding")
        if raw_cap is None or (isinstance(raw_cap, str) and not raw_cap.strip()):
            return "utf-16"
        if not isinstance(raw_cap, str):
            return None
        normalized = raw_cap.strip().lower()
        return normalized if normalized in SUPPORTED_POSITION_ENCODINGS else None
    return "utf-16"


def strict_col_to_codepoint(encoding: str, line_text: str, col: int) -> int | None:
    """Strictly convert a code-unit column in *encoding* to a codepoint index, or ``None``."""
    if encoding not in SUPPORTED_POSITION_ENCODINGS:
        return None
    if isinstance(col, bool) or not isinstance(col, int) or col < 0:
        return None
    try:
        line_text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if encoding == "utf-32":
        return col if col <= len(line_text) else None
    cp = 0
    units = 0
    for ch in line_text:
        if units == col:
            return cp
        if units > col:
            return None
        if encoding == "utf-16":
            units += 2 if ord(ch) > 0xFFFF else 1
        else:
            units += len(ch.encode("utf-8"))
        cp += 1
    return cp if units == col else None


def strict_codepoint_to_col(encoding: str, line_text: str, cp_col: int) -> int | None:
    """Strictly convert a codepoint column to code units in *encoding*, or ``None``."""
    if encoding not in SUPPORTED_POSITION_ENCODINGS:
        return None
    if (
        isinstance(cp_col, bool)
        or not isinstance(cp_col, int)
        or cp_col < 0
        or cp_col > len(line_text)
    ):
        return None
    try:
        line_text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if encoding == "utf-32":
        return cp_col
    prefix = line_text[:cp_col]
    if encoding == "utf-8":
        return len(prefix.encode("utf-8"))
    return len(prefix.encode("utf-16-le")) // 2


def translate_position(
    text: str,
    line: Any,
    character: Any,
    *,
    src_encoding: str,
    dst_encoding: str,
) -> tuple[int, int] | None:
    """Translate ``(line, character)`` from *src_encoding* to *dst_encoding*, or ``None``."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
    ):
        return None
    if (
        isinstance(line, bool)
        or not isinstance(line, int)
        or isinstance(character, bool)
        or not isinstance(character, int)
    ):
        return None
    lines = split_lsp_lines(text)
    if line < 0 or line >= len(lines):
        return None
    line_text = lines[line]
    cp = strict_col_to_codepoint(src_encoding, line_text, character)
    if cp is None:
        return None
    dst_col = strict_codepoint_to_col(dst_encoding, line_text, cp)
    return None if dst_col is None else (line, dst_col)


def translate_range_dict(
    range_payload: Any,
    text: str,
    *,
    src_encoding: str,
    dst_encoding: str,
) -> dict[str, Any] | None:
    """Translate an LSP ``Range`` mapping from *src_encoding* to *dst_encoding*, or ``None``."""
    if not isinstance(range_payload, Mapping):
        return None
    start = range_payload.get("start")
    end = range_payload.get("end")
    if not isinstance(start, Mapping) or not isinstance(end, Mapping):
        return None
    dst_start = translate_position(
        text,
        start.get("line"),
        start.get("character"),
        src_encoding=src_encoding,
        dst_encoding=dst_encoding,
    )
    dst_end = translate_position(
        text,
        end.get("line"),
        end.get("character"),
        src_encoding=src_encoding,
        dst_encoding=dst_encoding,
    )
    if dst_start is None or dst_end is None or dst_start > dst_end:
        return None
    translated = dict(range_payload)
    translated["start"] = {"line": dst_start[0], "character": dst_start[1]}
    translated["end"] = {"line": dst_end[0], "character": dst_end[1]}
    return translated


def _translate_text_edits(
    edits: Any,
    uri: str,
    *,
    src_encoding: str,
    dst_encoding: str,
    text_for: Callable[[str], str | None],
) -> list[dict[str, Any]] | None:
    if not isinstance(edits, list):
        return None
    text = text_for(uri)
    if text is None:
        return None
    translated_edits: list[dict[str, Any]] = []
    for edit in edits:
        if not isinstance(edit, Mapping):
            return None
        new_range = translate_range_dict(
            edit.get("range"),
            text,
            src_encoding=src_encoding,
            dst_encoding=dst_encoding,
        )
        if new_range is None:
            return None
        new_edit = dict(edit)
        new_edit["range"] = new_range
        translated_edits.append(new_edit)
    return translated_edits


def translate_workspace_edit(
    result: Mapping[str, Any],
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None],
) -> dict[str, Any] | None:
    """Translate all TextEdit ranges in a WorkspaceEdit from *src_encoding* to *dst_encoding*."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
    ):
        return None
    if src_encoding == dst_encoding:
        return dict(result)
    loaded_texts: dict[str, str | None] = {}

    def _text_for(target_uri: str) -> str | None:
        if target_uri not in loaded_texts:
            loaded_texts[target_uri] = load_text(target_uri)
        return loaded_texts[target_uri]

    translated = dict(result)
    raw_changes = result.get("changes")
    if raw_changes is not None:
        if not isinstance(raw_changes, Mapping):
            return None
        new_changes: dict[str, list[dict[str, Any]]] = {}
        for target_uri, edits in raw_changes.items():
            if not isinstance(target_uri, str):
                return None
            translated_edits = _translate_text_edits(
                edits,
                target_uri,
                src_encoding=src_encoding,
                dst_encoding=dst_encoding,
                text_for=_text_for,
            )
            if translated_edits is None:
                return None
            new_changes[target_uri] = translated_edits
        translated["changes"] = new_changes
    raw_doc_changes = result.get("documentChanges")
    if raw_doc_changes is not None:
        if not isinstance(raw_doc_changes, list):
            return None
        new_doc_changes: list[dict[str, Any]] = []
        for entry in raw_doc_changes:
            if not isinstance(entry, Mapping):
                return None
            if "kind" in entry:
                new_doc_changes.append(dict(entry))
                continue
            text_doc = entry.get("textDocument")
            if not isinstance(text_doc, Mapping) or not isinstance(text_doc.get("uri"), str):
                return None
            translated_edits = _translate_text_edits(
                entry.get("edits"),
                text_doc["uri"],
                src_encoding=src_encoding,
                dst_encoding=dst_encoding,
                text_for=_text_for,
            )
            if translated_edits is None:
                return None
            new_entry = dict(entry)
            new_entry["edits"] = translated_edits
            new_doc_changes.append(new_entry)
        translated["documentChanges"] = new_doc_changes
    return translated
