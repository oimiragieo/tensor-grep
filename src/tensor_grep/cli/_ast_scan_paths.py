"""Private helpers for mapping snapshot scan paths back to caller paths."""

from __future__ import annotations

import os
from pathlib import Path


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
