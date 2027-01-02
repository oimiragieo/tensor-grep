"""Scoped-checkpoint (`tg checkpoint create --paths`) path confinement helpers.

Split out of ``checkpoint_store.py`` (file-size ratchet), mirroring ``checkpoint_retention.py``.
"""

from __future__ import annotations

import hashlib
import math
import os
import stat
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from tensor_grep.cli.checkpoint_retention import _created_at_sort_key


def resolved_rel_within(root_resolved: Path, target: Path) -> str | None:
    """POSIX path of ``target`` (symlinks resolved) relative to the root, or None if it escapes."""
    resolved = target.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        return None
    return resolved.relative_to(root_resolved).as_posix()


def matches_scoped_paths(rel_entry: str, scoped_list: list[str]) -> bool:
    """Return True if rel_entry matches or is contained within any of scoped_list."""
    norm_entry = Path(rel_entry).as_posix()
    for s in scoped_list:
        norm_s = Path(s).as_posix()
        if norm_s in (".", ""):
            return True
        if norm_entry == norm_s or norm_entry.startswith(norm_s.rstrip("/") + "/"):
            return True
    return False


def scope_violation(
    root_resolved: Path, target: Path, rel: str, scoped: list[str], what: str
) -> str | None:
    """Scoped undo pre-flight. ``target`` must resolve inside the root AND inside ``scoped``, so an
    in-scope symlink/junction cannot redirect a restore or delete onto an unselected file.
    Returns the refusal message, or None when the target is confined."""
    resolved_rel = resolved_rel_within(root_resolved, target)
    if resolved_rel is None:
        return f"{what} {rel!r} escapes checkpoint root: {target.resolve()}"
    if not matches_scoped_paths(resolved_rel, scoped):
        return (
            f"{what} {rel!r} resolves to {resolved_rel!r}, which escapes the scoped paths: {scoped}"
        )
    return None


def undo_prune_candidates(root: Path, removed: list[Path]) -> list[Path]:
    """Directories undo itself may have emptied: the ancestors (below ``root``) of files it
    removed, deepest first. A pre-existing empty directory undo never touched is not a candidate
    (F-04)."""
    found: set[Path] = set()
    for removed_path in removed:
        for parent in removed_path.parents:
            if parent == root or root not in parent.parents:
                break
            found.add(parent)
    return sorted(found, key=lambda d: len(d.parts), reverse=True)


def paths_added_since(entries: Mapping[str, bool], current: Iterable[str]) -> set[str]:
    """Current paths without an entry. A saved file under a new case is no new file on Windows."""
    saved_names = {os.path.normcase(path) for path, exists in entries.items() if exists}
    return {p for p in current if p not in entries and os.path.normcase(p) not in saved_names}


def refuse_links_undo_cannot_restore(root: Path, entries: Mapping[str, bool]) -> None:
    """Refuse at create time what undo refuses later: a link whose target, read from the
    snapshot copy, is outside the snapshot. Undo then restores no file at all."""
    refused = []
    for rel, exists in entries.items():
        if exists and (root / rel).is_symlink():
            target = os.readlink(root / rel)
            reached = os.path.normpath(os.path.join(os.path.dirname(rel), target))
            # `anchor`: absolute, rooted or drive-relative.
            if Path(target).anchor or Path(reached).parts[:1] == ("..",):
                refused.append(rel)
    if refused:
        shown = ", ".join(repr(rel) for rel in refused[:5])
        more = f" (+{len(refused) - 5} more)" if len(refused) > 5 else ""
        raise ValueError(
            f"Checkpoint refused: undo could not restore these symlinks: {shown}{more}. "
            "Each target is absolute or outside the checkpoint root. Make the link relative "
            "and inside the root, remove it, or leave it out with --paths."
        )


def _content_digest(path: Path) -> bytes:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").digest()


def unsaved_paths(
    root: Path, snapshot_dir: Path, metadata: Mapping[str, Any], new_paths: Iterable[str]
) -> list[str]:
    """Those of ``new_paths`` that may be older than the checkpoint, which saved no copy.

    A file that git ignored at create time looks new once the rules change or it is added or
    renamed. Kept is what the checkpoint recorded as ignored or as a nested repository, and
    what has an older file time, unless it is a saved file under a new name. A checkpoint
    without the record keeps every new path when an ignore file differs.
    """
    entries: dict[str, bool] = metadata["entries"]
    saved = {path for path, exists in entries.items() if exists}
    # Git also lists a staged file that is gone.
    new_paths = {path for path in new_paths if os.path.lexists(root / path)}
    ignored = metadata.get("ignored_paths")
    nested = metadata.get("skipped_nested_repos")
    known = {f"{item.rstrip('/')}/" for item in nested or [] if isinstance(item, str)}
    if isinstance(ignored, list):
        known.update(item for item in ignored if isinstance(item, str))
    known = {os.path.normcase(item) for item in known}

    def recorded(path: str) -> bool:
        parents = PurePosixPath(path).parents
        return any(os.path.normcase(name) in known for name in (path, *(f"{p}/" for p in parents)))

    def content(path: Path) -> str | bytes | None:  # never reads through a link
        if path.is_symlink():
            return os.readlink(path)
        return _content_digest(path) if path.is_file() else None

    rules = [p for p in {*entries, *new_paths} if p.split("/")[-1] == ".gitignore"]
    # Only a Git snapshot leaves files out by ignore rule.
    if (
        metadata.get("mode") != "filesystem-snapshot"
        and not isinstance(ignored, list)
        and any(content(root / p) != content(snapshot_dir / p) for p in rules)
    ):
        kept = new_paths
    else:
        time_known, created, raw_time = _created_at_sort_key(str(metadata.get("created_at")))
        # A native checkpoint stores whole seconds.
        created = created + raw_time.isdigit() if time_known else math.inf
        missing: dict[int, list[Path]] = defaultdict(list)
        for path in saved:
            copy = snapshot_dir / path
            if not os.path.lexists(root / path) and copy.is_file() and not copy.is_symlink():
                missing[copy.stat().st_size].append(copy)
        digests: dict[int, set[bytes]] = {}

        def older(path: str) -> bool:
            info = (root / path).lstat()
            if min(info.st_mtime, info.st_ctime) >= created:  # Windows: st_ctime is the creation
                return False
            size = info.st_size
            if size not in missing or not stat.S_ISREG(info.st_mode):
                return True
            if size not in digests:
                digests[size] = {_content_digest(copy) for copy in missing[size]}
            return _content_digest(root / path) not in digests[size]

        kept = {path for path in new_paths if recorded(path) or older(path)}
    folders = {os.path.normcase(str(p)) for path in saved for p in PurePosixPath(path).parents}
    for path in kept:
        if os.path.normcase(path) in folders:
            raise FileExistsError(
                f"undo needs the folder {path!r}, but a file has that name now and this "
                "checkpoint did not save it; move the file and try again. No files were modified."
            )
    return sorted(kept)


def validate_scoped_paths(
    metadata: Mapping[str, object],
    metadata_path: Path,
    error_cls: type[Exception] = ValueError,
) -> list[str] | None:
    """Validate optional ``scoped_paths`` metadata as ``None`` or ``list[str]``."""
    if "scoped_paths" not in metadata:
        return None
    raw_scoped_paths = metadata["scoped_paths"]
    if isinstance(raw_scoped_paths, list) and all(
        isinstance(item, str) for item in raw_scoped_paths
    ):
        return raw_scoped_paths
    raise error_cls(f"checkpoint metadata is malformed: {metadata_path}")
