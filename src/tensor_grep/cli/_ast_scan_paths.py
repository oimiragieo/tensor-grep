"""Private helpers for mapping snapshot scan paths back to caller paths."""

from __future__ import annotations

import os
from bisect import bisect_right
from pathlib import Path
from typing import TYPE_CHECKING, cast

from tensor_grep.core.result import split_physical_lines

if TYPE_CHECKING:
    import re
    from collections.abc import Callable, Sequence

    from tensor_grep.cli.ast_taint_flow import TaintFlow


def normalize_source_path_map(source_path_map: dict[str, str] | None) -> dict[str, str]:
    return {
        os.path.abspath(snapshot): original
        for snapshot, original in (source_path_map or {}).items()
    }


def public_source_path(file_path: str, source_path_map: dict[str, str]) -> str:
    return source_path_map.get(os.path.abspath(file_path), file_path)


def public_file_paths(paths: list[str], source_path_map: dict[str, str]) -> list[str]:
    return [public_source_path(path, source_path_map) for path in paths]


def public_file_evidence(
    paths: list[str],
    match_counts: dict[str, int],
    snippets: dict[str, list[dict[str, object]]],
    *,
    include_snippets: bool,
    source_path_map: dict[str, str],
) -> list[dict[str, object]]:
    return [
        {
            "file": public_source_path(path, source_path_map),
            "match_count": match_counts.get(path, 0),
            **({"snippets": snippets.get(path, [])} if include_snippets else {}),
        }
        for path in paths
    ]


def baseline_source_paths(
    payload: dict[str, object], root_dir: Path
) -> tuple[dict[str, str], Path]:
    source_path_map = payload.pop("_source_path_map", {})
    if not isinstance(source_path_map, dict):
        source_path_map = {}
    return source_path_map, Path(source_path_map.get(str(root_dir), str(root_dir)))


def remap_public_paths(value: object, source_path_map: dict[str, str]) -> object:
    if isinstance(value, str):
        return public_source_path(value, source_path_map)
    if isinstance(value, list):
        return [remap_public_paths(item, source_path_map) for item in value]
    if isinstance(value, dict):
        return {key: remap_public_paths(item, source_path_map) for key, item in value.items()}
    return value


def remap_payload_paths(
    payload: dict[str, object], source_path_map: dict[str, str]
) -> dict[str, object]:
    if not source_path_map:
        return payload
    remapped = remap_public_paths(payload, source_path_map)
    if not isinstance(remapped, dict):
        raise TypeError("remapped scan payload must remain a mapping")
    return remapped


def attach_source_path_map(payload: dict[str, object], source_path_map: dict[str, str]) -> None:
    if source_path_map:
        payload["_source_path_map"] = source_path_map


def occurrence(file_path: str, line_number: int, match: object = None) -> dict[str, object]:
    """One raw match, located by the backend's byte offsets when it has them."""
    return {
        "file": file_path,
        "line": line_number,
        "start_byte": getattr(match, "start_byte", None),
        "end_byte": getattr(match, "end_byte", None),
    }


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def regex_occurrences(
    file_path: str,
    line_number: int,
    line_text: str,
    matches: Sequence[re.Match[str]],
    regions: bool = True,
) -> list[dict[str, object]]:
    """``finditer`` matches of one line, with 1-based columns in UTF-16 code units.

    The matches come in order, so each column is carried forward from the one before:
    the line is copied once, however many matches it has. Without ``regions`` the line
    needs only one entry.
    """
    if not regions:
        return [occurrence(file_path, line_number)]
    ascii_line = line_text.isascii()
    # A byte order mark is not a column.
    done, column = int(line_text.startswith("\ufeff")), 1

    def column_at(offset: int) -> int:
        nonlocal done, column
        if ascii_line:
            return offset + 1
        if offset > done:
            column += _utf16_length(line_text[done:offset])
            done = offset
        return column

    found = []
    for match in matches:
        start, end = column_at(match.start()), column_at(match.end())
        region = {"startColumn": start, "endLine": line_number, "endColumn": end}
        found.append(occurrence(file_path, line_number) | {"region": region})
    return found


def _byte_positions(data: bytes, offsets: set[int]) -> dict[int, tuple[int, int]]:
    """(line, UTF-16 column) of each byte offset, in one pass over ``data``."""
    line_starts = [0]
    while (newline := data.find(b"\n", line_starts[-1])) >= 0:
        line_starts.append(newline + 1)
    ascii_data = data.isascii()
    positions: dict[int, tuple[int, int]] = {}
    line, done, column = 0, 0, 1
    for offset in sorted(offsets):
        index = bisect_right(line_starts, offset) - 1
        start = line_starts[index]
        if index + 1 != line:
            line, done, column = index + 1, start, 1
            if start == 0 and data.startswith(b"\xef\xbb\xbf"):
                done = 3
        if ascii_data:
            column = offset - start + 1
        elif offset > done:
            column += _utf16_length(data[done:offset].decode("utf-8", "replace"))
            done = offset
        positions[offset] = (line, column)
    return positions


def span_regions(
    spans: list[dict[str, object]], read: Callable[[str], bytes | None]
) -> list[dict[str, int]]:
    """Columns and end line for each byte span; empty when they cannot be known."""
    offsets: dict[str, set[int]] = {}
    for span in spans:
        start, end = span["start_byte"], span["end_byte"]
        if isinstance(start, int) and isinstance(end, int) and 0 <= start <= end:
            offsets.setdefault(cast(str, span["file"]), set()).update((start, end))
    positions: dict[str, dict[int, tuple[int, int]]] = {}
    for file_path, wanted in offsets.items():
        try:
            data = read(file_path)
            if data is None:
                continue
            data.decode("utf-8")  # offsets into a lossy decode would not match the file
        except (OSError, UnicodeDecodeError):
            continue
        positions[file_path] = _byte_positions(data, {o for o in wanted if o <= len(data)})

    regions: list[dict[str, int]] = []
    for span in spans:
        known = positions.get(cast(str, span["file"]), {})
        first = known.get(cast(int, span["start_byte"]))
        last = known.get(cast(int, span["end_byte"]))
        # Another start line: the file changed, or the offsets count something else.
        if first is None or last is None or first[0] != span["line"]:
            regions.append({})
        else:
            regions.append({"startColumn": first[1], "endLine": last[0], "endColumn": last[1]})
    return regions


def annotate_taint(
    rows: list[dict[str, object]],
    flows: Sequence[TaintFlow],
    root_dir: Path,
    is_suppressed: Callable[..., bool],
    read: Callable[[str], bytes],
) -> None:
    """SARIF-only keys on taint rows: the sink's region and its inline ``tg-ignore``.

    ``read`` is the taint scan's confined reader. A file it refuses now, because it grew
    or was replaced since the scan, gets neither.
    """
    spans: list[dict[str, object]] = []
    for flow in flows:
        start_byte, end_byte = flow.sink_span or (None, None)
        spans.append({
            "file": flow.file,
            "line": flow.sink_line,
            "start_byte": start_byte,
            "end_byte": end_byte,
        })
    sources: dict[str, bytes | None] = {}
    for flow in flows:
        if flow.file not in sources:
            try:
                sources[flow.file] = read(flow.file)
            except (OSError, ValueError):
                sources[flow.file] = None
    # The check reads a file only when it is not in this cache.
    lines: dict[str, list[str]] = {}
    for row, flow, region in zip(rows, flows, span_regions(spans, sources.get), strict=True):
        row["sarif_region"] = region
        path, data = os.path.abspath(root_dir / flow.file), sources[flow.file]
        if data is not None and path not in lines:
            lines[path] = split_physical_lines(data.decode("utf-8", "replace"))
        suppressed = data is not None and is_suppressed(
            occurrence_file=path,
            occurrence_line=flow.sink_line,
            rule_id=flow.rule_id,
            language=flow.language,
            root_dir=root_dir,
            source_cache=lines,
        )
        row["sarif_status"] = "inline-suppressed" if suppressed else "new"


def group_occurrences(
    occurrences: list[dict[str, object]], *, sarif_root: Path | None
) -> list[dict[str, object]]:
    """One row per (file, line), the unit baselines and suppressions work on.

    For SARIF (``sarif_root`` set) each row also lists every distinct match on that line
    as ``sarif_matches``: its columns and end line, never its text.
    """
    rows: dict[tuple[str, int], dict[tuple[int, int, int, int], dict[str, int]]] = {}
    if sarif_root is not None:
        pending = [item for item in occurrences if "region" not in item]
        regions = span_regions(pending, lambda path: (sarif_root / path).read_bytes())
        for item, found in zip(pending, regions, strict=True):
            item["region"] = found
    for item in occurrences:
        file_path, line = cast(str, item["file"]), cast(int, item["line"])
        matches = rows.setdefault((file_path, line), {})
        if sarif_root is None:
            continue
        start_byte, end_byte = item.get("start_byte"), item.get("end_byte")
        region = cast("dict[str, int]", item["region"])
        key = (
            region.get("startColumn", 0),
            region.get("endColumn", 0),
            start_byte if isinstance(start_byte, int) else -1,
            end_byte if isinstance(end_byte, int) else -1,
        )
        matches[key] = region
    return [
        {
            "file": file_path,
            "line": line,
            **(
                {}
                if sarif_root is None
                else {"sarif_matches": [matches[key] for key in sorted(matches)]}
            ),
        }
        for (file_path, line), matches in sorted(rows.items())
    ]
