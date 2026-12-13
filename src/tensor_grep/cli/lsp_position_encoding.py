"""Pure position-encoding and line/offset helpers for the LSP server."""

from __future__ import annotations

import re
from typing import Any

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
