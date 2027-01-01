"""Symbols that a diff removes: they exist only in the old version of a file."""

from __future__ import annotations

import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry, repo_map

_NAME_RE = re.compile(r"[^\W\d]\w*")
_DEFAULT_EXPORT_RE = re.compile(r"export default|\bas default\b|module\.exports")


def _hunk_new_range(match: re.Match[str]) -> tuple[int, int]:
    """The new-side changed line range of a parsed hunk header (shared by parser and validator)."""
    start = int(match.group("new_start"))
    count_str = match.group("new_count")
    count = int(count_str) if count_str is not None else 1
    if count == 0:
        # Pure deletion at line `start`, changed point is line start
        line_start = max(1, start)
        return line_start, line_start
    return start, start + count - 1


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Sort and merge adjacent or overlapping inclusive ranges."""
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged: list[tuple[int, int]] = [ordered[0]]
    for r_start, r_end in ordered[1:]:
        last_start, last_end = merged[-1]
        if r_start <= last_end + 1:
            merged[-1] = (last_start, max(last_end, r_end))
        else:
            merged.append((r_start, r_end))
    return merged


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
    deleted_symlinks: set[Path]
    removed_lines: dict[Path, dict[int, str]]
    added_default_exports: set[Path]

    def __init__(self) -> None:
        super().__init__()
        self.binary_files = set()
        self.deleted_paths = set()
        self.mode_changed_files = set()
        self.submodule_changed_files = set()
        self.new_oids = {}
        self.old_oids = {}
        self.symlink_paths = set()
        self.deleted_symlinks = set()
        self.removed_lines = {}
        self.added_default_exports = set()

    def note_body_line(self, path: Path, line: str, old_line: int) -> int:
        """Record one line of a hunk; returns the old-side number of the next line."""
        if line.startswith("-") and path.suffix.lower() in lang_registry.graph_suffixes():
            self.removed_lines.setdefault(path, {})[old_line] = line[1:]
        elif line.startswith("+") and _DEFAULT_EXPORT_RE.search(line):
            self.added_default_exports.add(path)
        return old_line + line.startswith(("-", " "))


def _may_remove_a_definition(text: str) -> bool:
    """False for a line such as `return 1`, so that the most common edit costs no git process."""
    return not set(_NAME_RE.findall(text)) <= {"return"}


def _is_removed_here(symbol: dict[str, Any], removed_lines: dict[int, str]) -> bool:
    """Whether a removed line inside the old definition holds its name."""
    names = set(_NAME_RE.findall(symbol["name"]))
    start = int(symbol.get("start_line", symbol.get("line", 1)))
    end = int(symbol.get("end_line", start))
    return any(
        names <= set(_NAME_RE.findall(removed_lines.get(number, "")))
        for number in range(start, end + 1)
    )


def removed_symbols(
    changed: dict[Path, list[tuple[int, int]]],
    changed_symbols: list[dict[str, Any]],
    repo_map_payload: dict[str, Any],
    root: Path,
    content_mode: str,
    deadline_monotonic: float | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Definitions the diff removes, and why some may be missing (`unread`, `deadline` or None)."""
    from tensor_grep.cli import diff_impact as _di

    if not isinstance(changed, DiffHunks) or content_mode == "unverified":
        return [], "unread" if getattr(changed, "deleted_paths", None) else None
    skip = changed.submodule_changed_files | changed.binary_files | changed.symlink_paths
    to_read = {
        path: lines
        for path, lines in changed.removed_lines.items()
        if path not in skip and any(map(_may_remove_a_definition, lines.values()))
    }
    if not to_read:
        return [], None
    there: dict[str, Counter[str]] = {}
    for symbol in repo_map_payload["symbols"]:
        there.setdefault(str(symbol["file"]), Counter())[symbol["name"]] += 1
    known = {(symbol["file"], symbol["name"]) for symbol in changed_symbols}
    removed: list[dict[str, Any]] = []
    problem: str | None = None
    unreadable: tuple[type[BaseException], ...] = (
        _di._BlobOverCap,
        _di._BlobUnavailable,
        KeyError,
        *_di._extraction_errors(),
    )

    def definitions(path: Path, oid: str) -> list[dict[str, Any]]:
        data = _di._read_blob(root, oid, repo_map._max_parse_bytes())
        return _di._symbols_from_bytes(data, path.suffix)

    with _di._content_sessions(root, deadline_monotonic):
        for path, lines in to_read.items():
            try:
                old = definitions(path, changed.old_oids[path])
                if path in changed.deleted_paths:
                    new: Counter[str] = Counter()
                elif content_mode == "blob":  # the working tree can differ from the new version
                    new = Counter(s["name"] for s in definitions(path, changed.new_oids[path]))
                else:
                    new = there.get(str(root / path), Counter())
            except _di._BlobDeadline:
                return removed, "deadline"
            except unreadable:
                problem = "unread"
                continue
            count = Counter(symbol["name"] for symbol in old)
            gone = [
                {**symbol, "file": path.as_posix(), "removed": True}
                for symbol in old
                if count[symbol["name"]] > new[symbol["name"]]
                and (path.as_posix(), symbol["name"]) not in known
                and _is_removed_here(symbol, lines)
            ]
            removed += gone
            if (gone or path not in changed.added_default_exports) and any(
                map(_DEFAULT_EXPORT_RE.search, lines.values())
            ):
                problem = "unread"  # shortcut: importers of a default export choose their own name
    return removed, problem


def _names_in(file: str) -> set[str] | None:
    """Every name in the file, or None when it is too large or unreadable."""
    try:
        if Path(file).stat().st_size > repo_map._SYMBOL_LITERAL_SEED_MAX_BYTES:
            return None
        return set(_NAME_RE.findall(repo_map._read_source_cached(file).decode("utf-8", "replace")))
    except OSError:
        return None


def used_elsewhere(
    removed: list[dict[str, Any]],
    repo_map_payload: dict[str, Any],
    deadline_monotonic: float | None,
) -> list[dict[str, Any]]:
    """The removed symbols whose name occurs in a file that may mean them.

    One pass over the files, so that deleting hundreds of unused functions needs no search for each.
    Every script has its own `main`, so such a file counts only if it also names the other module."""
    wanted = {symbol["name"]: set(_NAME_RE.findall(symbol["name"])) for symbol in removed}
    modules: dict[str, set[str]] = {}
    for symbol in removed:
        path = Path(symbol["file"])
        modules.setdefault(symbol["name"], set()).update({path.stem, path.parent.name} - {""})
    own = {(str(symbol["file"]), symbol["name"]) for symbol in repo_map_payload["symbols"]}
    used: set[str] = set()
    for file in [*repo_map_payload["files"], *repo_map_payload["tests"]]:
        if len(used) == len(wanted):
            break
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return removed
        names = _names_in(str(file))
        if names is None:
            return removed  # it may use any of them, so look all of them up
        used.update(
            name
            for name, parts in wanted.items()
            if parts <= names
            and (name != "main" or (str(file), name) not in own or modules[name] & names)
        )
    return [symbol for symbol in removed if symbol["name"] in used]


def with_old_definitions(
    repo_map_payload: dict[str, Any], removed: list[dict[str, Any]], root: Path
) -> dict[str, Any]:
    """The map with the removed definitions back in place, so that their callers can be found."""
    rows = [{**symbol, "file": str(root / symbol["file"])} for symbol in removed]
    return {**repo_map_payload, "symbols": [*repo_map_payload["symbols"], *rows]}
