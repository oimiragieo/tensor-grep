"""Private helpers for mapping snapshot scan paths back to caller paths."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, cast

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


def _utf16_column(prefix: str) -> int:
    """1-based column after ``prefix``, in UTF-16 code units."""
    return len(prefix.encode("utf-16-le", "surrogatepass")) // 2 + 1


def regex_occurrence(
    file_path: str, line_number: int, line_text: str, match: re.Match[str]
) -> dict[str, object]:
    # A byte order mark is not a column.
    start, end = (
        _utf16_column(line_text[:offset].removeprefix("\ufeff"))
        for offset in (match.start(), match.end())
    )
    region = {"startColumn": start, "endLine": line_number, "endColumn": end}
    return occurrence(file_path, line_number) | {"region": region}


def span_region(
    path: Path,
    line_number: int,
    start_byte: object,
    end_byte: object,
    cache: dict[Path, bytes | None],
) -> dict[str, int]:
    """Columns and end line for a byte span; empty when they cannot be known."""
    if not isinstance(start_byte, int) or not isinstance(end_byte, int):
        return {}
    if path not in cache:
        try:
            data = path.read_bytes()
            data.decode("utf-8")  # offsets into a lossy decode would not match the file
        except (OSError, UnicodeDecodeError):
            cache[path] = None
        else:
            cache[path] = data
    data_or_none = cache[path]
    if data_or_none is None or not 0 <= start_byte <= end_byte <= len(data_or_none):
        return {}

    def position(offset: int) -> tuple[int, int]:
        line_start = data_or_none.rfind(b"\n", 0, offset) + 1
        prefix = data_or_none[line_start:offset].decode("utf-8", "replace")
        if line_start == 0:
            prefix = prefix.removeprefix("\ufeff")
        return data_or_none.count(b"\n", 0, line_start) + 1, _utf16_column(prefix)

    start_line, start_column = position(start_byte)
    if start_line != line_number:  # the file changed, or the offsets count something else
        return {}
    end_line, end_column = position(end_byte)
    return {"startColumn": start_column, "endLine": end_line, "endColumn": end_column}


def annotate_taint(
    rows: list[dict[str, object]],
    flows: Sequence[TaintFlow],
    root_dir: Path,
    is_suppressed: Callable[..., bool],
) -> None:
    """SARIF-only keys on taint rows: the sink's region and its inline ``tg-ignore``."""
    files: dict[Path, bytes | None] = {}
    lines: dict[str, list[str]] = {}
    for row, flow in zip(rows, flows, strict=True):
        start_byte, end_byte = flow.sink_span or (None, None)
        row["sarif_region"] = span_region(
            root_dir / flow.file, flow.sink_line, start_byte, end_byte, files
        )
        suppressed = is_suppressed(
            occurrence_file=flow.file,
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
    rows: dict[tuple[str, int], dict[tuple[int, int, int], dict[str, int]]] = {}
    files: dict[Path, bytes | None] = {}
    for item in occurrences:
        file_path, line = cast(str, item["file"]), cast(int, item["line"])
        matches = rows.setdefault((file_path, line), {})
        if sarif_root is None:
            continue
        start_byte, end_byte = item.get("start_byte"), item.get("end_byte")
        region = cast("dict[str, int] | None", item.get("region"))
        if region is None:
            region = span_region(sarif_root / file_path, line, start_byte, end_byte, files)
        key = (
            region.get("startColumn", 0),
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
