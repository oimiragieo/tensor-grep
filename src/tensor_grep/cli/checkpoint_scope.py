"""Scoped-checkpoint (`tg checkpoint create --paths`) path confinement helpers.

Split out of ``checkpoint_store.py`` (file-size ratchet), mirroring ``checkpoint_retention.py``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any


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


def unsaved_paths(
    root: Path, snapshot_dir: Path, metadata: Mapping[str, Any], new_paths: Iterable[str]
) -> list[str]:
    """Those of ``new_paths`` that may be older than the checkpoint, which saved no copy.

    Changed ignore rules make a file look new that was ignored at create time. A checkpoint
    without that record cannot tell the two apart, so then every new path counts.
    """
    ignored = metadata.get("ignored_paths")
    if isinstance(ignored, list):
        known = {item for item in ignored if isinstance(item, str)}
        return sorted(
            path
            for path in new_paths
            if path in known or any(f"{p}/" in known for p in PurePosixPath(path).parents)
        )

    def content(path: Path) -> bytes | None:
        return path.read_bytes() if path.is_file() else None

    rules = [p for p in {*metadata["entries"], *new_paths} if p.split("/")[-1] == ".gitignore"]
    changed = any(content(root / p) != content(snapshot_dir / p) for p in rules)
    return sorted(new_paths) if changed else []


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
