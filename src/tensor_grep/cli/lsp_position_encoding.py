"""Pure position-encoding and line/offset helpers for the LSP server."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from lsprotocol.types import (
    DocumentSymbol,
    Location,
    Position,
    PrepareRenameDefaultBehavior,
    PrepareRenamePlaceholder,
    Range,
    SymbolInformation,
    SymbolKind,
)

SUPPORTED_POSITION_ENCODINGS = frozenset({"utf-16", "utf-8", "utf-32"})
_SYMBOL_KIND_BY_VALUE: dict[int, SymbolKind] = {member.value: member for member in SymbolKind}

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


def _default_uri_canonicalizer(uri: str) -> str:
    if not uri:
        return uri
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "file":
        return uri
    path = unquote(parsed.path)
    if parsed.netloc:
        path = f"//{parsed.netloc}{path}"
    if os.name == "nt" and len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return f"file:{os.path.normcase(os.path.normpath(path))}"


def _parse_file_op_options(entry: Mapping[str, Any]) -> tuple[bool, bool] | None:
    options = entry.get("options")
    if options is None:
        return (False, False)
    if not isinstance(options, Mapping):
        return None
    overwrite = options.get("overwrite", False)
    ignore_if_exists = options.get("ignoreIfExists", False)
    if not isinstance(overwrite, bool) or not isinstance(ignore_if_exists, bool):
        return None
    return (overwrite, ignore_if_exists)


def _parse_delete_file_options(entry: Mapping[str, Any]) -> tuple[bool, bool] | None:
    options = entry.get("options")
    if options is None:
        return (False, False)
    if not isinstance(options, Mapping):
        return None
    recursive = options.get("recursive", False)
    ignore_if_not_exists = options.get("ignoreIfNotExists", False)
    if not isinstance(recursive, bool) or not isinstance(ignore_if_not_exists, bool):
        return None
    return (recursive, ignore_if_not_exists)


def _is_under_dir_prefixes(key: str, dir_prefixes: set[str]) -> bool:
    return any(
        key == prefix or key.startswith(prefix + "/") or key.startswith(prefix + "\\")
        for prefix in dir_prefixes
    )


def _invalidate_deleted_dir(
    dir_key: str,
    virtual_texts: dict[str, str | None],
    virtual_kinds: dict[str, str],
    deleted_dir_prefixes: set[str],
) -> None:
    prefix = dir_key.rstrip("/\\")
    deleted_dir_prefixes.add(prefix)
    for existing_key in [
        k for k in set(virtual_texts) | set(virtual_kinds) if _is_under_dir_prefixes(k, {prefix})
    ]:
        virtual_texts.pop(existing_key, None)
        virtual_kinds.pop(existing_key, None)
    virtual_texts[dir_key] = None
    virtual_kinds[dir_key] = "missing"


def _apply_resource_op(
    entry: Mapping[str, Any],
    virtual_texts: dict[str, str | None],
    virtual_kinds: dict[str, str],
    deleted_dir_prefixes: set[str],
    text_for: Callable[[str], str | None],
    kind_for: Callable[[str], str],
    canonicalize: Callable[[str], str],
) -> bool:
    kind = entry.get("kind")
    if kind == "create":
        uri = entry.get("uri")
        opts = _parse_file_op_options(entry)
        if not isinstance(uri, str) or not uri or opts is None:
            return False
        overwrite, ignore_if_exists = opts
        target_kind = kind_for(uri)
        if target_kind in {"dir", "unreadable"}:
            return False
        key = canonicalize(uri)
        if target_kind == "missing" or overwrite:
            virtual_texts[key] = ""
            virtual_kinds[key] = "file"
            return True
        return ignore_if_exists
    if kind == "rename":
        old_uri = entry.get("oldUri")
        new_uri = entry.get("newUri")
        opts = _parse_file_op_options(entry)
        if (
            not isinstance(old_uri, str)
            or not old_uri
            or not isinstance(new_uri, str)
            or not new_uri
            or opts is None
        ):
            return False
        overwrite, ignore_if_exists = opts
        if kind_for(old_uri) != "file":
            return False
        old_text = text_for(old_uri)
        if old_text is None:
            return False
        old_key = canonicalize(old_uri)
        new_key = canonicalize(new_uri)
        if new_key != old_key:
            new_kind = kind_for(new_uri)
            if new_kind in {"dir", "unreadable"}:
                return False
            if new_kind == "file" and not overwrite:
                return ignore_if_exists
        virtual_texts[new_key] = old_text
        virtual_kinds[new_key] = "file"
        if new_key != old_key:
            virtual_texts[old_key] = None
            virtual_kinds[old_key] = "missing"
        return True
    if kind == "delete":
        uri = entry.get("uri")
        opts = _parse_delete_file_options(entry)
        if not isinstance(uri, str) or not uri or opts is None:
            return False
        recursive, ignore_if_not_exists = opts
        target_kind = kind_for(uri)
        if target_kind == "unreadable":
            return False
        key = canonicalize(uri)
        if target_kind == "missing":
            if not ignore_if_not_exists:
                return False
            if recursive:
                _invalidate_deleted_dir(key, virtual_texts, virtual_kinds, deleted_dir_prefixes)
            return True
        if target_kind == "dir":
            if not recursive:
                return False
            _invalidate_deleted_dir(key, virtual_texts, virtual_kinds, deleted_dir_prefixes)
            return True
        virtual_texts[key] = None
        virtual_kinds[key] = "missing"
        return True
    return False


def _apply_source_edits(text: str, edits: Any, *, src_encoding: str) -> str | None:
    if not isinstance(edits, list):
        return None
    lines = split_lsp_lines(text)
    starts = [0]
    starts.extend(m.end() for m in _LSP_EOL_RE.finditer(text))
    spans: list[tuple[int, int, str]] = []
    for edit in edits:
        if not isinstance(edit, Mapping):
            return None
        new_text = edit.get("newText")
        rng = edit.get("range")
        if not isinstance(new_text, str) or not isinstance(rng, Mapping):
            return None
        start = rng.get("start")
        end = rng.get("end")
        if not isinstance(start, Mapping) or not isinstance(end, Mapping):
            return None
        s_line, s_char = start.get("line"), start.get("character")
        e_line, e_char = end.get("line"), end.get("character")
        if (
            isinstance(s_line, bool)
            or not isinstance(s_line, int)
            or isinstance(e_line, bool)
            or not isinstance(e_line, int)
            or not (0 <= s_line < len(lines))
            or not (0 <= e_line < len(lines))
        ):
            return None
        s_cp = strict_col_to_codepoint(src_encoding, lines[s_line], s_char)  # type: ignore[arg-type]
        e_cp = strict_col_to_codepoint(src_encoding, lines[e_line], e_char)  # type: ignore[arg-type]
        if s_cp is None or e_cp is None:
            return None
        s_off = starts[s_line] + s_cp
        e_off = starts[e_line] + e_cp
        if s_off > e_off:
            return None
        spans.append((s_off, e_off, new_text))
    ordered = sorted(spans, key=lambda item: (item[0], item[1]))
    for idx in range(len(ordered) - 1):
        if ordered[idx][1] > ordered[idx + 1][0]:
            return None
    updated = text
    for s_off, e_off, new_text in reversed(ordered):
        updated = updated[:s_off] + new_text + updated[e_off:]
    return updated


def translate_workspace_edit(
    result: Mapping[str, Any],
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None],
    uri_canonicalizer: Callable[[str], str] | None = None,
    resource_kind_loader: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Translate and validate all TextEdit ranges in a WorkspaceEdit."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
    ):
        return None
    canonicalize = uri_canonicalizer or _default_uri_canonicalizer
    virtual_texts: dict[str, str | None] = {}
    virtual_kinds: dict[str, str] = {}
    deleted_dir_prefixes: set[str] = set()

    def _text_for(target_uri: str) -> str | None:
        key = canonicalize(target_uri)
        if key in virtual_texts:
            return virtual_texts[key]
        if key in virtual_kinds and virtual_kinds[key] != "file":
            virtual_texts[key] = None
            return None
        if _is_under_dir_prefixes(key, deleted_dir_prefixes):
            virtual_kinds[key] = "missing"
            virtual_texts[key] = None
            return None
        loaded = load_text(target_uri)
        virtual_texts[key] = loaded
        if key not in virtual_kinds and resource_kind_loader is None:
            virtual_kinds[key] = "file" if loaded is not None else "missing"
        return loaded

    def _kind_for(target_uri: str) -> str:
        key = canonicalize(target_uri)
        if key in virtual_kinds:
            return virtual_kinds[key]
        if _is_under_dir_prefixes(key, deleted_dir_prefixes):
            virtual_kinds[key] = "missing"
            virtual_texts[key] = None
            return "missing"
        if resource_kind_loader is not None:
            kind = resource_kind_loader(target_uri)
            if kind not in {"file", "dir", "missing", "unreadable"}:
                kind = "unreadable"
        else:
            kind = "file" if _text_for(target_uri) is not None else "missing"
        virtual_kinds[key] = kind
        return kind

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
                if not _apply_resource_op(
                    entry,
                    virtual_texts,
                    virtual_kinds,
                    deleted_dir_prefixes,
                    _text_for,
                    _kind_for,
                    canonicalize,
                ):
                    return None
                new_doc_changes.append(dict(entry))
                continue
            text_doc = entry.get("textDocument")
            if not isinstance(text_doc, Mapping) or not isinstance(text_doc.get("uri"), str):
                return None
            target_uri = text_doc["uri"]
            translated_edits = _translate_text_edits(
                entry.get("edits"),
                target_uri,
                src_encoding=src_encoding,
                dst_encoding=dst_encoding,
                text_for=_text_for,
            )
            if translated_edits is None:
                return None
            current_text = _text_for(target_uri)
            if current_text is None:
                return None
            updated_text = _apply_source_edits(
                current_text, entry.get("edits"), src_encoding=src_encoding
            )
            if updated_text is None:
                return None
            key = canonicalize(target_uri)
            virtual_texts[key] = updated_text
            virtual_kinds[key] = "file"
            new_entry = dict(entry)
            new_entry["edits"] = translated_edits
            new_doc_changes.append(new_entry)
        translated["documentChanges"] = new_doc_changes
    return translated


def _range_from_dict(payload: Mapping[str, Any]) -> Range:
    start = payload["start"]
    end = payload["end"]
    return Range(
        start=Position(line=start["line"], character=start["character"]),
        end=Position(line=end["line"], character=end["character"]),
    )


def _range_contains(outer: Mapping[str, Any], inner: Mapping[str, Any]) -> bool:
    outer_start = (outer["start"]["line"], outer["start"]["character"])
    outer_end = (outer["end"]["line"], outer["end"]["character"])
    inner_start = (inner["start"]["line"], inner["start"]["character"])
    inner_end = (inner["end"]["line"], inner["end"]["character"])
    return bool(outer_start <= inner_start and inner_end <= outer_end)


def parse_external_symbol_kind(raw_kind: Any) -> SymbolKind | None:
    """Validate an external numeric LSP ``SymbolKind`` (1..26), or return ``None``."""
    if isinstance(raw_kind, bool) or not isinstance(raw_kind, int):
        return None
    return _SYMBOL_KIND_BY_VALUE.get(raw_kind)


def translate_prepare_rename_result(
    result: Any,
    text: str,
    *,
    src_encoding: str,
    dst_encoding: str,
) -> Range | PrepareRenamePlaceholder | PrepareRenameDefaultBehavior | None:
    """Validate and translate an external ``textDocument/prepareRename`` response."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
    ):
        return None
    if not isinstance(result, Mapping):
        return None
    if "defaultBehavior" in result:
        if any(key in result for key in ("range", "placeholder", "start", "end")):
            return None
        default_behavior = result["defaultBehavior"]
        if not isinstance(default_behavior, bool):
            return None
        return PrepareRenameDefaultBehavior(default_behavior=True) if default_behavior else None
    if "range" in result and "placeholder" in result:
        if any(key in result for key in ("defaultBehavior", "start", "end")):
            return None
        placeholder = result["placeholder"]
        if not isinstance(placeholder, str):
            return None
        translated_range = translate_range_dict(
            result["range"], text, src_encoding=src_encoding, dst_encoding=dst_encoding
        )
        if translated_range is None:
            return None
        return PrepareRenamePlaceholder(
            range=_range_from_dict(translated_range),
            placeholder=placeholder,
        )
    if "start" in result and "end" in result:
        if any(key in result for key in ("defaultBehavior", "range", "placeholder")):
            return None
        translated_range = translate_range_dict(
            result, text, src_encoding=src_encoding, dst_encoding=dst_encoding
        )
        if translated_range is None:
            return None
        return _range_from_dict(translated_range)
    return None


def location_from_external_payload(
    entry: Any,
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None] | None,
) -> Location | None:
    """Validate and translate an external ``Location`` or ``LocationLink`` payload."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
        or load_text is None
        or not isinstance(entry, Mapping)
    ):
        return None
    has_location_keys = "uri" in entry or "range" in entry
    has_link_keys = any(
        key in entry
        for key in ("targetUri", "targetRange", "targetSelectionRange", "originSelectionRange")
    )
    if has_location_keys and has_link_keys:
        return None
    if has_location_keys:
        uri = entry.get("uri")
        raw_range = entry.get("range")
        if not isinstance(uri, str) or not isinstance(raw_range, Mapping):
            return None
        text = load_text(uri)
        if text is None:
            return None
        translated = translate_range_dict(
            raw_range, text, src_encoding=src_encoding, dst_encoding=dst_encoding
        )
        if translated is None:
            return None
        return Location(uri=uri, range=_range_from_dict(translated))
    if has_link_keys:
        target_uri = entry.get("targetUri")
        target_range = entry.get("targetRange")
        target_selection_range = entry.get("targetSelectionRange")
        if (
            not isinstance(target_uri, str)
            or not isinstance(target_range, Mapping)
            or not isinstance(target_selection_range, Mapping)
        ):
            return None
        text = load_text(target_uri)
        if text is None:
            return None
        translated_target = translate_range_dict(
            target_range, text, src_encoding=src_encoding, dst_encoding=dst_encoding
        )
        translated_selection = translate_range_dict(
            target_selection_range, text, src_encoding=src_encoding, dst_encoding=dst_encoding
        )
        if translated_target is None or translated_selection is None:
            return None
        if not _range_contains(translated_target, translated_selection):
            return None
        return Location(uri=target_uri, range=_range_from_dict(translated_selection))
    return None


def locations_from_external_payload(
    result: Any,
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None] | None,
) -> list[Location] | None:
    """Atomically convert an external ``Location | Location[] | LocationLink[] | null`` payload."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
        or load_text is None
    ):
        return None
    if result is None:
        return []
    if isinstance(result, Mapping):
        loc = location_from_external_payload(
            result, src_encoding=src_encoding, dst_encoding=dst_encoding, load_text=load_text
        )
        return None if loc is None else [loc]
    if not isinstance(result, list):
        return None
    locations: list[Location] = []
    for item in result:
        loc = location_from_external_payload(
            item, src_encoding=src_encoding, dst_encoding=dst_encoding, load_text=load_text
        )
        if loc is None:
            return None
        locations.append(loc)
    return locations


def _symbol_information_from_external_payload(
    item: Any,
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None],
) -> SymbolInformation | None:
    if not isinstance(item, Mapping):
        return None
    if any(key in item for key in ("range", "selectionRange", "children")):
        return None
    name = item.get("name")
    kind = parse_external_symbol_kind(item.get("kind"))
    container_name = item.get("containerName")
    if (
        not isinstance(name, str)
        or kind is None
        or (container_name is not None and not isinstance(container_name, str))
    ):
        return None
    location_payload = item.get("location")
    # SymbolInformation.location must be a standard Location (not LocationLink).
    if not isinstance(location_payload, Mapping) or "targetUri" in location_payload:
        return None
    resolved = location_from_external_payload(
        location_payload,
        src_encoding=src_encoding,
        dst_encoding=dst_encoding,
        load_text=load_text,
    )
    if resolved is None:
        return None
    return SymbolInformation(
        name=name,
        kind=kind,
        location=resolved,
        container_name=container_name or None,
    )


def _document_symbol_from_external_payload(
    item: Any,
    *,
    text: str,
    src_encoding: str,
    dst_encoding: str,
) -> DocumentSymbol | None:
    if not isinstance(item, Mapping) or "location" in item:
        return None
    name = item.get("name")
    kind = parse_external_symbol_kind(item.get("kind"))
    detail = item.get("detail")
    raw_range = item.get("range")
    raw_selection = item.get("selectionRange")
    if (
        not isinstance(name, str)
        or kind is None
        or (detail is not None and not isinstance(detail, str))
        or not isinstance(raw_range, Mapping)
        or not isinstance(raw_selection, Mapping)
    ):
        return None
    translated_range = translate_range_dict(
        raw_range, text, src_encoding=src_encoding, dst_encoding=dst_encoding
    )
    translated_selection = translate_range_dict(
        raw_selection, text, src_encoding=src_encoding, dst_encoding=dst_encoding
    )
    if translated_range is None or translated_selection is None:
        return None
    if not _range_contains(translated_range, translated_selection):
        return None
    children: list[DocumentSymbol] | None = None
    if "children" in item and item["children"] is not None:
        raw_children = item["children"]
        if not isinstance(raw_children, list):
            return None
        converted_children: list[DocumentSymbol] = []
        for child in raw_children:
            converted = _document_symbol_from_external_payload(
                child,
                text=text,
                src_encoding=src_encoding,
                dst_encoding=dst_encoding,
            )
            if converted is None:
                return None
            converted_children.append(converted)
        children = converted_children or None
    return DocumentSymbol(
        name=name,
        kind=kind,
        range=_range_from_dict(translated_range),
        selection_range=_range_from_dict(translated_selection),
        detail=detail or None,
        children=children,
    )


def document_symbols_from_external_payload(
    result: Any,
    *,
    uri: str,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None] | None,
) -> list[DocumentSymbol | SymbolInformation] | None:
    """Atomically convert external ``DocumentSymbol[]`` / ``SymbolInformation[]`` responses."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
        or load_text is None
    ):
        return None
    if result is None:
        return []
    if not isinstance(result, list):
        return None
    if not result:
        return []
    loaded_texts: dict[str, str | None] = {}

    def _cached_load(target_uri: str) -> str | None:
        if target_uri not in loaded_texts:
            loaded_texts[target_uri] = load_text(target_uri)
        return loaded_texts[target_uri]

    symbols: list[DocumentSymbol | SymbolInformation] = []
    for item in result:
        if not isinstance(item, Mapping):
            return None
        if "location" in item:
            flat_symbol = _symbol_information_from_external_payload(
                item,
                src_encoding=src_encoding,
                dst_encoding=dst_encoding,
                load_text=_cached_load,
            )
            if flat_symbol is None:
                return None
            symbols.append(flat_symbol)
        else:
            doc_text = _cached_load(uri)
            if doc_text is None:
                return None
            hier_symbol = _document_symbol_from_external_payload(
                item,
                text=doc_text,
                src_encoding=src_encoding,
                dst_encoding=dst_encoding,
            )
            if hier_symbol is None:
                return None
            symbols.append(hier_symbol)
    return symbols


def workspace_symbols_from_external_payload(
    result: Any,
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None] | None,
) -> list[SymbolInformation] | None:
    """Atomically convert external ``workspace/symbol`` ``SymbolInformation[]`` responses."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
        or load_text is None
    ):
        return None
    if result is None:
        return []
    if not isinstance(result, list):
        return None
    loaded_texts: dict[str, str | None] = {}

    def _cached_load(target_uri: str) -> str | None:
        if target_uri not in loaded_texts:
            loaded_texts[target_uri] = load_text(target_uri)
        return loaded_texts[target_uri]

    symbols: list[SymbolInformation] = []
    for item in result:
        converted = _symbol_information_from_external_payload(
            item,
            src_encoding=src_encoding,
            dst_encoding=dst_encoding,
            load_text=_cached_load,
        )
        if converted is None:
            return None
        symbols.append(converted)
    return symbols


def location_key(loc: Location) -> tuple[str, int, int, int, int]:
    """Return a hashable ``(uri, start_line, start_char, end_line, end_char)`` tuple."""
    return (
        loc.uri,
        int(loc.range.start.line),
        int(loc.range.start.character),
        int(loc.range.end.line),
        int(loc.range.end.character),
    )


def apply_include_declaration_to_native_refs(
    ref_locations: list[Location],
    def_locations: list[Location],
    *,
    include_declaration: bool,
) -> list[Location]:
    """Include or exclude native declaration locations by exact occurrence key."""
    if include_declaration:
        combined = list(ref_locations)
        seen = {location_key(loc) for loc in combined}
        for loc in def_locations:
            key = location_key(loc)
            if key not in seen:
                combined.append(loc)
                seen.add(key)
        return combined
    def_keys = {location_key(loc) for loc in def_locations}
    return [loc for loc in ref_locations if location_key(loc) not in def_keys]


def entry_explicit_col_span(entry: Mapping[str, Any], name: str) -> tuple[int, int] | None:
    """Return parser-supplied ``(start_cp, end_cp)`` span from *entry* if present."""
    for key in ("start_col", "name_col", "column"):
        raw_start = entry.get(key)
        if isinstance(raw_start, int) and not isinstance(raw_start, bool) and raw_start >= 0:
            raw_end = entry.get("end_col")
            if isinstance(raw_end, int) and not isinstance(raw_end, bool) and raw_end > raw_start:
                return (raw_start, raw_end)
            return (raw_start, raw_start + max(1, len(name)))
    return None


def _mask_lines_strings_and_comments(lines: list[str]) -> list[str]:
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
            if ch == "'":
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


def _mask_strings_and_comments(line_text: str) -> str:
    """Replace string literals and comments with equal-length spaces, preserving columns."""
    return _mask_lines_strings_and_comments([line_text])[0]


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


def find_definition_name_span(line_text: str, name: str) -> tuple[int, int] | None:
    """Locate the declared identifier *name* on *line_text*, preferring declaration forms."""
    return _find_definition_name_span_in_masked(_mask_strings_and_comments(line_text), name)


def _find_reference_name_span_in_masked(
    masked: str,
    name: str,
    *,
    excluded_spans: set[tuple[int, int]] | None = None,
) -> tuple[int, int] | None:
    blocked = excluded_spans or set()
    for match in re.finditer(rf"(?<![\w$]){re.escape(name)}(?![\w$])", masked):
        span = (match.start(), match.end())
        if span not in blocked:
            return span
    return None


def find_reference_name_span(
    line_text: str,
    name: str,
    *,
    excluded_spans: set[tuple[int, int]] | None = None,
) -> tuple[int, int] | None:
    """Locate a non-declaration occurrence of *name* on *line_text*."""
    return _find_reference_name_span_in_masked(
        _mask_strings_and_comments(line_text), name, excluded_spans=excluded_spans
    )


def resolve_symbol_location_and_span(
    entry: Mapping[str, Any],
    fallback: Location,
    *,
    text: str | None,
    encoding: str,
    is_definition: bool,
    excluded_spans_by_line: Mapping[tuple[str, int], set[tuple[int, int]]] | None = None,
    ast_spans: tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]]
    | None = None,
) -> tuple[Location, tuple[int, int] | None]:
    """Refine *fallback* to an identifier-precise ``Location`` and codepoint span."""
    name = str(entry.get("name", ""))
    if not name:
        return fallback, None
    explicit = entry_explicit_col_span(entry, name)
    if text is None:
        return fallback, explicit
    lines = split_lsp_lines(text)
    line_idx = fallback.range.start.line
    if not (0 <= line_idx < len(lines)):
        return fallback, explicit
    line_text = lines[line_idx]
    cp_span: tuple[int, int] | None = explicit
    if cp_span is None and ast_spans is not None:
        def_spans, ref_spans = ast_spans
        if is_definition:
            spans = def_spans.get(line_idx)
            if spans:
                cp_span = spans[0]
        else:
            blocked = (excluded_spans_by_line or {}).get((fallback.uri, line_idx), set())
            line_ref_spans = ref_spans.get(line_idx, ())
            for span in line_ref_spans:
                if span not in blocked:
                    cp_span = span
                    break
            if cp_span is None and (line_ref_spans or def_spans.get(line_idx)):
                return fallback, None
    if cp_span is None:
        masked_line = _mask_lines_strings_and_comments(lines[: line_idx + 1])[line_idx]
        if is_definition:
            cp_span = _find_definition_name_span_in_masked(masked_line, name)
        else:
            fallback_blocked = (excluded_spans_by_line or {}).get((fallback.uri, line_idx))
            cp_span = _find_reference_name_span_in_masked(
                masked_line, name, excluded_spans=fallback_blocked
            )
    if cp_span is None:
        return fallback, None
    loc = Location(
        uri=fallback.uri,
        range=Range(
            start=Position(
                line=line_idx, character=codepoint_to_col(encoding, line_text, cp_span[0])
            ),
            end=Position(
                line=line_idx, character=codepoint_to_col(encoding, line_text, cp_span[1])
            ),
        ),
    )
    return loc, cp_span


def resolve_confined_disk_resource(
    target_path: Path,
    workspace_root: Path,
    *,
    within_root: Callable[[Path, Path], bool],
    read_confined: Callable[[Path, Path], Any],
) -> tuple[str, str | None]:
    """Classify an on-disk target as ``file``, ``dir``, ``missing``, or ``unreadable``."""
    try:
        if not within_root(target_path, workspace_root) or (
            target_path.is_symlink() and not target_path.exists()
        ):
            return ("unreadable", None)
        resolved_target = target_path.resolve()
        if not os.path.lexists(resolved_target):
            return ("missing", None)
        if os.path.isdir(resolved_target):
            return ("dir", None)
    except OSError:
        return ("unreadable", None)
    loaded = read_confined(target_path, workspace_root)
    return ("unreadable", None) if loaded is None else ("file", loaded.text)


def build_native_reference_locations(
    def_entries: list[dict[str, Any]],
    ref_entries: list[dict[str, Any]],
    *,
    fallback_for_entry: Callable[[dict[str, Any]], Location],
    text_for_uri: Callable[[str], str | None],
    encoding: str,
    include_declaration: bool,
    ast_spans_for_entry: Callable[
        [dict[str, Any], str, str],
        tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]] | None,
    ]
    | None = None,
) -> list[Location]:
    """Build symbol-precise native reference locations honoring *include_declaration*."""
    ast_cache: dict[tuple[str, str], Any] = {}

    def _ast_spans(
        entry: dict[str, Any], uri: str, text: str | None
    ) -> tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]] | None:
        if ast_spans_for_entry is None or text is None:
            return None
        name = str(entry.get("name", ""))
        cache_key = (uri, name)
        if cache_key not in ast_cache:
            ast_cache[cache_key] = ast_spans_for_entry(entry, uri, text)
        return ast_cache[cache_key]  # type: ignore[no-any-return]

    def_locations: list[Location] = []
    excluded_spans_by_line: dict[tuple[str, int], set[tuple[int, int]]] = {}
    for entry in def_entries:
        fallback = fallback_for_entry(entry)
        text = text_for_uri(fallback.uri)
        def_loc, def_cp_span = resolve_symbol_location_and_span(
            entry,
            fallback,
            text=text,
            encoding=encoding,
            is_definition=True,
            ast_spans=_ast_spans(entry, fallback.uri, text),
        )
        def_locations.append(def_loc)
        if def_cp_span is not None:
            excluded_spans_by_line.setdefault(
                (def_loc.uri, int(def_loc.range.start.line)), set()
            ).add(def_cp_span)
    ref_locations: list[Location] = []
    for entry in ref_entries:
        fallback = fallback_for_entry(entry)
        text = text_for_uri(fallback.uri)
        ast_spans = _ast_spans(entry, fallback.uri, text)
        if entry_explicit_col_span(entry, str(entry.get("name", ""))) is not None:
            ref_loc, ref_cp_span = resolve_symbol_location_and_span(
                entry,
                fallback,
                text=text,
                encoding=encoding,
                is_definition=False,
                excluded_spans_by_line=excluded_spans_by_line,
                ast_spans=ast_spans,
            )
            ref_locations.append(ref_loc)
            if ref_cp_span is not None:
                excluded_spans_by_line.setdefault(
                    (ref_loc.uri, int(ref_loc.range.start.line)), set()
                ).add(ref_cp_span)
            continue
        emitted = 0
        while True:
            ref_loc, ref_cp_span = resolve_symbol_location_and_span(
                entry,
                fallback,
                text=text,
                encoding=encoding,
                is_definition=False,
                excluded_spans_by_line=excluded_spans_by_line,
                ast_spans=ast_spans,
            )
            if ref_cp_span is None:
                if emitted == 0 and not excluded_spans_by_line.get((
                    fallback.uri,
                    int(fallback.range.start.line),
                )):
                    ref_locations.append(ref_loc)
                break
            ref_locations.append(ref_loc)
            emitted += 1
            excluded_spans_by_line.setdefault(
                (ref_loc.uri, int(ref_loc.range.start.line)), set()
            ).add(ref_cp_span)
    return apply_include_declaration_to_native_refs(
        ref_locations, def_locations, include_declaration=include_declaration
    )


def make_confined_resource_loaders(
    *,
    direct_text: Callable[[str], str | None],
    uri_to_path: Callable[[str], Path],
    workspace_root: Path | None,
    open_buffers: dict[str, Any] | None,
    merged_buffers: Callable[[], list[tuple[str, str]]],
    collect_buffers: Callable[[list[tuple[str, str]], Callable[[str], Path], Path], dict[str, Any]],
    within_root: Callable[[Path, Path], bool],
    read_confined: Callable[[Path, Path], Any],
) -> tuple[Callable[[str], str | None], Callable[[str], str]]:
    """Build memoized ``(load_text, load_kind)`` callbacks for confined LSP workspace ops."""
    resource_cache: dict[str, tuple[str, str | None]] = {}
    resolved_buffers = open_buffers

    def _resolve(target_uri: str) -> tuple[str, str | None]:
        nonlocal resolved_buffers
        if target_uri in resource_cache:
            return resource_cache[target_uri]
        direct = direct_text(target_uri)
        if direct is not None:
            return resource_cache.setdefault(target_uri, ("file", direct))
        try:
            target_path = uri_to_path(target_uri)
        except (OSError, ValueError):
            return resource_cache.setdefault(target_uri, ("unreadable", None))
        if workspace_root is None:
            return resource_cache.setdefault(target_uri, ("unreadable", None))
        if resolved_buffers is None:
            resolved_buffers = collect_buffers(merged_buffers(), uri_to_path, workspace_root)
        target_probe = collect_buffers([(target_uri, "")], uri_to_path, workspace_root)
        target_key = next(iter(target_probe), None)
        if target_key is not None and target_key in resolved_buffers:
            return resource_cache.setdefault(
                target_uri, ("file", resolved_buffers[target_key].text)
            )
        disk_res = resolve_confined_disk_resource(
            target_path, workspace_root, within_root=within_root, read_confined=read_confined
        )
        return resource_cache.setdefault(target_uri, disk_res)

    return (lambda u: _resolve(u)[1], lambda u: _resolve(u)[0])


def _append_unique_uri(out: list[str], seen: set[str], raw: Any) -> None:
    if isinstance(raw, str):
        candidate = raw.strip()
        if candidate and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)


def resolve_initialized_workspace_paths(params: Any) -> list[str]:
    """Extract ordered workspace folder/root URIs or paths from InitializeParams."""
    out: list[str] = []
    seen: set[str] = set()
    for folder in getattr(params, "workspace_folders", None) or ():
        _append_unique_uri(out, seen, getattr(folder, "uri", None))
    _append_unique_uri(out, seen, getattr(params, "root_uri", None))
    _append_unique_uri(out, seen, getattr(params, "root_path", None))
    return out


def resolve_initialized_workspace_uris(ls: Any) -> list[str]:
    """Return initialized workspace URIs/paths stored on *ls* or its pygls workspace."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in getattr(ls, "workspace_root_uris", None) or ():
        _append_unique_uri(out, seen, raw)
    try:
        workspace = ls.workspace
    except RuntimeError:
        return out
    folders = getattr(workspace, "folders", None)
    if isinstance(folders, Mapping):
        for key, folder in folders.items():
            _append_unique_uri(out, seen, getattr(folder, "uri", None) or key)
    _append_unique_uri(out, seen, getattr(workspace, "root_uri", None))
    _append_unique_uri(out, seen, getattr(workspace, "root_path", None))
    return out


def resolve_initialized_workspace_roots(
    ls: Any,
    *,
    uri_to_path: Callable[[str], Path],
    resolve_repo_root: Callable[[Path], Path],
) -> list[Path]:
    """Resolve and dedupe initialized workspace folder/root URIs to repository roots."""
    roots: list[Path] = []
    seen: set[Path] = set()
    for ws_uri in resolve_initialized_workspace_uris(ls):
        try:
            root = resolve_repo_root(uri_to_path(ws_uri))
        except (OSError, ValueError):
            continue
        if root not in seen:
            seen.add(root)
            roots.append(root)
    return roots


def dedupe_symbol_informations(symbols: list[SymbolInformation]) -> list[SymbolInformation]:
    """Deduplicate SymbolInformation results while preserving order."""
    deduped: list[SymbolInformation] = []
    seen: set[tuple[str, Any, tuple[str, int, int, int, int]]] = set()
    for sym in symbols:
        kind_val = getattr(sym.kind, "value", sym.kind)
        key = (sym.name, kind_val, location_key(sym.location))
        if key not in seen:
            seen.add(key)
            deduped.append(sym)
    return deduped


def collect_native_workspace_symbols(
    roots: list[Path],
    query: str,
    *,
    get_repo_map: Callable[[Path], dict[str, Any]],
    kind_to_symbol_kind: Callable[[str], SymbolKind],
    location_from_entry: Callable[[dict[str, Any]], Location],
) -> list[SymbolInformation]:
    """Search native repo maps across *roots*, sort, and dedupe matching symbols."""
    normalized_query = query.strip().lower()
    matches: list[dict[str, Any]] = []
    for repo_root in roots:
        current_repo_map = get_repo_map(repo_root)
        for current in current_repo_map.get("symbols", []):
            name = str(current.get("name", ""))
            if not normalized_query or normalized_query in name.lower():
                matches.append(dict(current))
    matches.sort(
        key=lambda item: (
            str(item.get("name", "")),
            str(item.get("file", "")),
            int(item.get("line", 0)),
        )
    )
    return dedupe_symbol_informations([
        SymbolInformation(
            name=str(current.get("name", "")),
            kind=kind_to_symbol_kind(str(current.get("kind", "symbol"))),
            location=location_from_entry(current),
            container_name=str(Path(str(current.get("file", ""))).name),
        )
        for current in matches
    ])
