"""Position helpers that need no ``lsprotocol``, so installs without ``[ast]`` can use them."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

SUPPORTED_POSITION_ENCODINGS = frozenset({"utf-16", "utf-8", "utf-32"})

_LSP_EOL_RE = re.compile(r"\r\n|\r|\n")


def _codepoint_col_to_utf16(line_text: str, cp_col: int) -> int:
    """Convert a codepoint (str index) column offset to UTF-16 units."""
    utf16_units = 0
    for ch in line_text[:cp_col]:
        ordinal = ord(ch)
        utf16_units += 2 if ordinal > 0xFFFF else 1
    return utf16_units


def _codepoint_col_to_utf8(line_text: str, cp_col: int) -> int:
    """Convert a codepoint (str index) column offset to UTF-8 byte units."""
    return len(line_text[:cp_col].encode("utf-8"))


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


def _mask_lines_strings_and_comments(lines: list[str], *, rust: bool = False) -> list[str]:
    """Mask string literals and comments across *lines* with spaces, preserving 1:1 columns."""
    masked_lines: list[str] = []
    in_block_comment = False
    for line_text in lines:
        out = list(line_text)
        n = len(line_text)
        i = 0
        while i < n:
            if in_block_comment:
                end = line_text.find("*/", i)
                stop = n if end == -1 else end + 2
                for k in range(i, stop):
                    out[k] = " "
                if end != -1:
                    in_block_comment = False
                i = stop
                continue
            ch = line_text[i]
            if ch == "/" and i + 1 < n and line_text[i + 1] == "/":
                for k in range(i, n):
                    out[k] = " "
                break
            if ch == "/" and i + 1 < n and line_text[i + 1] == "*":
                end = line_text.find("*/", i + 2)
                stop = n if end == -1 else end + 2
                for k in range(i, stop):
                    out[k] = " "
                if end == -1:
                    in_block_comment = True
                i = stop
                continue
            if (
                ch == "#"
                and (i == 0 or line_text[i - 1].isspace())
                and not line_text.startswith(
                    (
                        "#[",
                        "#![",
                        "#include",
                        "#define",
                        "#pragma",
                        "#if",
                        "#elif",
                        "#else",
                        "#endif",
                    ),
                    i,
                )
            ):
                for k in range(i, n):
                    out[k] = " "
                break
            if ch in ('"', "`"):
                out[i] = " "
                i += 1
                while i < n:
                    cur = line_text[i]
                    out[i] = " "
                    if cur == "\\":
                        i += 1
                        if i < n:
                            out[i] = " "
                            i += 1
                        continue
                    i += 1
                    if cur == ch:
                        break
                continue
            # In Rust, ' opens a literal only as 'x' or '\...'; otherwise it is a lifetime or label.
            # Same rule as the repo_map Rust cleaners.
            if ch == "'" and (
                not rust or line_text[i + 1 : i + 2] == "\\" or line_text[i + 2 : i + 3] == "'"
            ):
                j = i + 1
                closed = False
                while j < n:
                    cur = line_text[j]
                    if cur == "\\":
                        j += 2
                        continue
                    if cur == "'":
                        closed = True
                        j += 1
                        break
                    j += 1
                if closed:
                    for k in range(i, j):
                        out[k] = " "
                    i = j
                    continue
            i += 1
        masked_lines.append("".join(out))
    return masked_lines


def _mask_strings_and_comments(line_text: str, *, rust: bool = False) -> str:
    """Replace string literals and comments with equal-length spaces, preserving columns."""
    return _mask_lines_strings_and_comments([line_text], rust=rust)[0]


def _find_definition_name_span_in_masked(masked: str, name: str) -> tuple[int, int] | None:
    escaped = re.escape(name)
    keyword_pattern = (
        rf"\b(?:async\s+def|def|class|function\s*\*?|const|let|var|fn|struct|enum|trait|type|"
        rf"func(?:\s*\([^)]*\))?|interface|mod|namespace|protocol|actor|val|fun|record)\s+"
        rf"({escaped})(?![\w$])"
    )
    typed_pattern = (
        rf"(?:^|[;{{}}])\s*(?:(?:public|private|protected|internal|static|final|abstract|"
        rf"override|virtual|async|inline|extern|export|pub(?:\([^)]*\))?)\s+)*"
        rf"[A-Za-z_][\w<>\[\],.*&\s]*?\s+({escaped})\s*(?=\(|=|:|;|$)"
    )
    assign_pattern = rf"(?:^|[;{{}}])\s*({escaped})\s*(?::[^=;{{}}]+)?=(?!=)"
    for pattern in (keyword_pattern, typed_pattern, assign_pattern):
        match = re.search(pattern, masked)
        if match is not None:
            return match.span(1)
    fallback = re.search(rf"(?<![\w$]){escaped}(?![\w$])", masked)
    return None if fallback is None else fallback.span(0)


def find_definition_name_span(
    line_text: str, name: str, *, rust: bool = False
) -> tuple[int, int] | None:
    """Locate the declared identifier *name* on *line_text*, preferring declaration forms."""
    masked = _mask_strings_and_comments(line_text, rust=rust)
    return _find_definition_name_span_in_masked(masked, name)
