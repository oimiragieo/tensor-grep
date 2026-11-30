"""Shared adapters for running MCP scan consumers on private source snapshots."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tensor_grep.cli._ast_scan_paths import normalize_source_path_map
from tensor_grep.cli.mcp.security import _confine_mcp_path, _mcp_root
from tensor_grep.cli.mcp_ruleset_snapshot import _ConfinedMcpSnapshot, confined_mcp_snapshot


@contextmanager
def confined_mcp_scan_snapshot(
    candidate: str,
    *,
    label: str = "path",
    include_search_ignore_controls: bool = False,
    expected_identity: tuple[int, ...] | None = None,
    expected_entry: tuple[Path, tuple[int, ...]] | None = None,
) -> Iterator[tuple[Path, _ConfinedMcpSnapshot]]:
    """Confine a caller path, capture it, and yield only its private scan copy.

    The returned first item is the public, confined source spelling. Consumers must pass
    ``snapshot.scan_path`` to path-based readers and remap result paths before returning.
    """
    root = _mcp_root()
    identity: tuple[int, ...]
    if expected_identity is None:
        source, identity = _confine_mcp_path(candidate, label=label, return_identity=True)
    else:
        # The caller already obtained this receipt. Do not resolve the name again: a
        # second name-based confinement can itself probe a moved-outside replacement.
        source = Path(os.path.abspath(Path(candidate).expanduser()))
        identity = expected_identity
    with confined_mcp_snapshot(
        root,
        source,
        identity,
        include_search_ignore_controls=include_search_ignore_controls,
        expected_entry=expected_entry,
    ) as snapshot:
        yield source, snapshot


def remap_mcp_snapshot_payload(
    payload: dict[str, object], snapshot: _ConfinedMcpSnapshot
) -> dict[str, object]:
    """Restore private path prefixes, including line anchors, to public source spellings."""
    source_map = normalize_source_path_map(snapshot.path_map)
    ordered = sorted(source_map.items(), key=lambda pair: len(pair[0]), reverse=True)

    def remap(value: object) -> object:
        if isinstance(value, str):
            exact = source_map.get(os.path.abspath(value))
            if exact is not None:
                return exact
            remapped_text = value
            for private, public in ordered:
                remapped_text = remapped_text.replace(private, public)
                remapped_text = remapped_text.replace(private.replace("\\", "/"), public)
            if remapped_text != value:
                return remapped_text
            normalized_value = os.path.normcase(os.path.abspath(value))
            for private, public in ordered:
                normalized_private = os.path.normcase(private)
                if normalized_value.startswith(normalized_private) and len(value) > len(private):
                    suffix = value[len(private) :]
                    if suffix[0] in ("\\", "/", "#"):
                        return public + suffix
            return value
        if isinstance(value, list):
            return [remap(item) for item in value]
        if isinstance(value, dict):
            return {key: remap(item) for key, item in value.items()}
        return value

    remapped = remap(payload)
    if not isinstance(remapped, dict):
        raise TypeError("remapped MCP payload must remain a mapping")
    return remapped


def remap_mcp_snapshot_citations(
    payload: dict[str, object], snapshot: _ConfinedMcpSnapshot
) -> dict[str, object]:
    """Restore repository-relative citation paths without reopening public source files."""
    citations = payload.get("citations")
    if not isinstance(citations, list):
        return payload

    source_map = normalize_source_path_map(snapshot.path_map)
    snapshot_base = snapshot.scan_path if snapshot.is_directory else snapshot.scan_path.parent
    public_root = Path(os.path.abspath(_mcp_root()))
    restored: list[dict[str, object]] = []
    omitted = 0
    for item in citations:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        candidate = Path(item["path"])
        private_path = candidate if candidate.is_absolute() else snapshot_base / candidate
        source_path = source_map.get(os.path.abspath(private_path))
        if source_path is None:
            omitted += 1
            continue
        try:
            relative = Path(os.path.abspath(source_path)).relative_to(public_root)
        except ValueError:
            omitted += 1
            continue
        restored.append({**item, "path": relative.as_posix()})

    result = dict(payload)
    result["citations"] = restored
    omitted_value = result.get("omitted", 0)
    result["omitted"] = (omitted_value if type(omitted_value) is int else 0) + omitted
    return result
