"""Symbols that a diff removes: they exist only in the old version of a file."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry, repo_map

_NAME_RE = re.compile(r"[^\W\d]\w*")


class DiffHunks(dict[Path, list[tuple[int, int]]]):
    """Parsed diff ranges per file, plus explicit identity sets for rangeless entries.

    A plain dict subclass so existing callers and equality checks keep working. Several kinds of
    entry have an empty range list, so "no ranges" never means "deleted": identity is explicit.
    `deleted_paths` comes only from `deleted file mode`; `binary_files` from `Binary files ...
    differ` outside a deletion; `mode_changed_files` from `old mode`/`new mode`; `submodule_changed_files` from a 160000
    (gitlink) mode, whose `Subproject commit` hunk is not source and carries no ranges.
    """

    binary_files: set[Path]
    deleted_paths: set[Path]
    mode_changed_files: set[Path]
    submodule_changed_files: set[Path]
    new_oids: dict[Path, str]
    old_oids: dict[Path, str]
    symlink_paths: set[Path]
    removed_lines: dict[Path, dict[int, str]]
    added_names: dict[Path, set[str]]

    def __init__(self) -> None:
        super().__init__()
        self.binary_files = set()
        self.deleted_paths = set()
        self.mode_changed_files = set()
        self.submodule_changed_files = set()
        self.new_oids = {}
        self.old_oids = {}
        self.symlink_paths = set()
        self.removed_lines = {}
        self.added_names = {}

    def note_body_line(self, path: Path, line: str, old_line: int) -> int:
        """Record one line of a hunk; returns the old-side number of the next line."""
        if line.startswith("-"):
            self.removed_lines.setdefault(path, {})[old_line] = line[1:]
        elif line.startswith("+"):
            self.added_names.setdefault(path, set()).update(_NAME_RE.findall(line))
        return old_line + line.startswith(("-", " "))


def _is_gone(
    symbol: dict[str, Any], removed_lines: dict[int, str], added: set[str], still_there: set[str]
) -> bool:
    """Whether the diff removes this old definition, not just a line inside it."""
    names = set(_NAME_RE.findall(symbol["name"]))
    start = int(symbol.get("start_line", symbol.get("line", 1)))
    end = int(symbol.get("end_line", start))
    return (symbol["name"] not in still_there or not names <= added) and any(
        start <= number <= end and names <= set(_NAME_RE.findall(text))
        for number, text in removed_lines.items()
    )


def removed_symbols(
    changed: dict[Path, list[tuple[int, int]]],
    changed_symbols: list[dict[str, Any]],
    repo_map_payload: dict[str, Any],
    root: Path,
    content_mode: str,
    deadline_monotonic: float | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Functions and classes the diff removes, and whether every removed definition is known.

    The old version of a file is read only when its removed lines hold a name that its added lines
    do not, so an ordinary edit costs no git process."""
    from tensor_grep.cli import diff_impact as _di

    if not isinstance(changed, DiffHunks) or content_mode == "unverified":
        return [], not getattr(changed, "deleted_paths", None)
    complete = changed.deleted_paths <= changed.old_oids.keys()
    skip = changed.submodule_changed_files | changed.binary_files | changed.symlink_paths
    to_read: list[Path] = []
    for path in changed.old_oids:
        if path in skip or lang_registry.spec_for_path(path) is None:
            complete = complete and path not in changed.deleted_paths
        elif any(
            not changed.added_names.get(path, set()).issuperset(_NAME_RE.findall(text))
            for text in changed.removed_lines.get(path, {}).values()
        ):
            to_read.append(path)
    if not to_read:
        return [], complete
    there: dict[str, set[str]] = {}
    for symbol in repo_map_payload["symbols"]:
        there.setdefault(str(symbol["file"]), set()).add(symbol["name"])
    known = {(symbol["file"], symbol["name"]) for symbol in changed_symbols}
    removed: list[dict[str, Any]] = []
    unreadable: tuple[type[BaseException], ...] = (
        _di._BlobOverCap,
        _di._BlobDeadline,
        _di._BlobUnavailable,
        *_di._extraction_errors(),
    )
    with _di._content_sessions(root, deadline_monotonic):
        for path in to_read:
            try:
                data = _di._read_blob(root, changed.old_oids[path], repo_map._max_parse_bytes())
                old = _di._symbols_from_bytes(data, path.suffix)
            except unreadable:
                complete = False
                continue
            for symbol in old:
                if (path.as_posix(), symbol["name"]) in known or not _is_gone(
                    symbol,
                    changed.removed_lines[path],
                    changed.added_names.get(path, set()),
                    there.get(str(root / path), set()),
                ):
                    continue
                if symbol.get("kind") == "constant":
                    complete = False  # shortcut: uses of a removed constant are not looked up
                else:
                    removed.append({**symbol, "file": path.as_posix(), "removed": True})
    return removed, complete


def with_old_definitions(
    repo_map_payload: dict[str, Any], removed: list[dict[str, Any]], root: Path
) -> dict[str, Any]:
    """The map with the removed definitions back in place, so that their callers can be found."""
    rows = [{**symbol, "file": str(root / symbol["file"])} for symbol in removed]
    return {**repo_map_payload, "symbols": [*repo_map_payload["symbols"], *rows]}
