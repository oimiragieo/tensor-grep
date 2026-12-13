"""Pure position-encoding and line/offset helpers for the LSP server."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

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


def translate_workspace_edit(
    result: Mapping[str, Any],
    *,
    src_encoding: str,
    dst_encoding: str,
    load_text: Callable[[str], str | None],
) -> dict[str, Any] | None:
    """Translate and validate all TextEdit ranges in a WorkspaceEdit."""
    if (
        src_encoding not in SUPPORTED_POSITION_ENCODINGS
        or dst_encoding not in SUPPORTED_POSITION_ENCODINGS
    ):
        return None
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
