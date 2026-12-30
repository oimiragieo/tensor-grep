"""Checkpoint retention and disk-budget helpers split from `checkpoint_store.py`."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import stat
from collections.abc import Iterable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.core.config import configured_positive_int
from tensor_grep.io.project_path import join_project_path

if TYPE_CHECKING:
    from tensor_grep.cli.checkpoint_store import CheckpointRecord

_LOGGER = logging.getLogger(__name__)
_EVICTED_TOMBSTONE_FILE = ".evicted.json"
_MAX_TOMBSTONE_BYTES = 1024 * 1024
_EPOCH_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")


def _created_at_sort_key(created_at: str) -> tuple[int, float, str]:
    """Return a UTC chronological sort key for Unix epoch and ISO-8601/RFC-3339 strings."""
    raw = str(created_at).strip()
    if _EPOCH_NUMBER_RE.fullmatch(raw):
        try:
            epoch = float(raw)
        except ValueError:
            return (0, 0.0, raw)
        if math.isfinite(epoch):
            return (1, epoch, raw)
        return (0, 0.0, raw)
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return (0, 0.0, raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        return (1, parsed.astimezone(UTC).timestamp(), raw)
    except (OSError, OverflowError, ValueError):
        return (0, 0.0, raw)


def _configured_checkpoint_max() -> int:
    from tensor_grep.cli.checkpoint_store import _CHECKPOINT_MAX_ENV, _DEFAULT_CHECKPOINT_MAX

    raw = os.environ.get(_CHECKPOINT_MAX_ENV)
    if raw is None:
        return _DEFAULT_CHECKPOINT_MAX
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_CHECKPOINT_MAX
    return value if value > 0 else _DEFAULT_CHECKPOINT_MAX


def _select_retained_checkpoints(
    root: Path,
    records: list[CheckpointRecord],
    *,
    max_records: int | None = None,
    preserve_id: str | None = None,
) -> tuple[list[CheckpointRecord], list[Path]]:
    """Bound records, retaining an optional current writer before newest ``created_at`` records.

    Shared-index paths do not prove directory cleanup ownership; preserve the empty second result.
    """
    limit = _configured_checkpoint_max() if max_records is None else max(1, int(max_records))
    if len(records) <= limit:
        return records, []
    ordered = sorted(
        records,
        key=lambda record: (
            preserve_id is not None and record.checkpoint_id == preserve_id,
            _created_at_sort_key(record.created_at),
        ),
        reverse=True,
    )
    retained = ordered[:limit]
    if preserve_id is not None:
        retained.sort(key=lambda record: _created_at_sort_key(record.created_at), reverse=True)
    _LOGGER.warning(
        "checkpoint retention selected %d index record(s) outside the retention limit; "
        "their directories are retained because the shared index cannot prove cleanup ownership",
        len(ordered) - limit,
    )
    return retained, []


def _prune_checkpoint_records(
    root: Path,
    records: list[CheckpointRecord],
    *,
    max_records: int | None = None,
) -> list[CheckpointRecord]:
    """Bound index records without deleting snapshot directories from untrusted paths."""
    retained, _dirs_to_delete = _select_retained_checkpoints(root, records, max_records=max_records)
    return retained


def normalized_root_key(root: Path) -> str:
    """Return a canonical root key (case-folded on Windows) for discovery deduplication."""
    try:
        resolved = root.resolve()
    except OSError:
        resolved = root
    return str(resolved).lower() if os.name == "nt" else str(resolved)


def _is_reparse_or_symlink(path: Path) -> bool:
    info = path.lstat()
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)


def validate_checkpoint_storage_confined(root: Path) -> bool:
    """Return True when the checkpoint storage prefix stays confined inside ``root``."""
    from tensor_grep.cli.checkpoint_store import (
        _CHECKPOINT_DIRNAME,
        _checkpoint_storage_dir,
        _index_path,
    )
    from tensor_grep.io.confined import validate_confined_parent_prefix

    checkpoint_dir = root / _CHECKPOINT_DIRNAME
    storage_dir = _checkpoint_storage_dir(root)
    index_path = _index_path(root)
    try:
        for candidate in (checkpoint_dir, storage_dir):
            if os.path.lexists(candidate) and _is_reparse_or_symlink(candidate):
                return False
        validate_confined_parent_prefix(root, index_path)
    except (OSError, ValueError):
        return False
    return True


def is_confined_metadata_entry(metadata_path: Path) -> bool:
    """Return True when a checkpoint directory and metadata file are not symlinks/junctions."""
    try:
        return not (
            metadata_path.parent.is_symlink()
            or metadata_path.is_symlink()
            or _is_reparse_or_symlink(metadata_path.parent)
            or _is_reparse_or_symlink(metadata_path)
        )
    except OSError:
        return False


def _read_metadata_dict_if_confined(root: Path, checkpoint_id: str) -> dict[str, Any] | None:
    """Read one checkpoint metadata JSON object if confined and non-symlinked."""
    from tensor_grep.cli.checkpoint_store import _metadata_path

    if not validate_checkpoint_storage_confined(root):
        return None
    try:
        metadata_path = _metadata_path(root, checkpoint_id)
        if not is_confined_metadata_entry(metadata_path):
            return None
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def select_latest_checkpoint_record(
    root: Path,
    records: list[CheckpointRecord],
    *,
    requested_path: Path,
    is_file_target: bool,
    expected_tree_mode: str,
) -> tuple[CheckpointRecord, str] | None:
    """Select the newest matching record for a file or tree target using persisted metadata."""
    if is_file_target:
        requested_key = normalized_root_key(requested_path)
        for record in records:
            metadata = _read_metadata_dict_if_confined(root, record.checkpoint_id)
            if metadata is None:
                continue
            if metadata.get("scope") != "file":
                continue
            raw_original = metadata.get("original_path")
            if not isinstance(raw_original, str) or not raw_original:
                continue
            if join_project_path(root, raw_original) is None:
                continue
            if normalized_root_key(Path(raw_original)) != requested_key:
                continue
            return record, str(metadata.get("mode") or record.mode)
        return None

    fallback: tuple[CheckpointRecord, str] | None = None
    for record in records:
        metadata = _read_metadata_dict_if_confined(root, record.checkpoint_id)
        if metadata is None:
            if fallback is None and record.mode == expected_tree_mode:
                fallback = (record, record.mode)
            continue
        if metadata.get("scope", "tree") == "file":
            continue
        mode = str(metadata.get("mode") or record.mode)
        if mode == expected_tree_mode:
            return record, mode
    return fallback


def resolve_latest_checkpoint_impl(path: str = ".") -> Any:
    """Resolve the newest matching checkpoint for a file, directory, or unique child scope."""
    from tensor_grep.cli import checkpoint_store as store

    resolved = Path(path).expanduser().resolve()
    is_file_target = resolved.is_file() or (not resolved.exists() and resolved.parent.is_dir())
    if is_file_target:
        records = store._load_index(resolved.parent)
        matched = select_latest_checkpoint_record(
            resolved.parent,
            records,
            requested_path=resolved,
            is_file_target=True,
            expected_tree_mode="filesystem-snapshot",
        )
        if matched is not None:
            record, matched_mode = matched
            return store.CheckpointLatestResult(
                checkpoint_id=record.checkpoint_id,
                root=str(resolved.parent),
                mode=matched_mode,
                target_path=str(resolved),
            )
        raise store.CheckpointNotFoundError(f"No checkpoints found for {resolved}.")

    scope = store.describe_checkpoint_scope(path)
    if scope.checkpoints:
        matched = select_latest_checkpoint_record(
            Path(scope.root),
            scope.checkpoints,
            requested_path=resolved,
            is_file_target=False,
            expected_tree_mode=scope.mode,
        )
        if matched is not None:
            record, matched_mode = matched
            return store.CheckpointLatestResult(
                checkpoint_id=record.checkpoint_id,
                root=scope.root,
                mode=matched_mode,
                target_path=str(resolved),
            )

    search_root = resolved if resolved.is_dir() else resolved.parent
    discovered = [
        child_scope
        for child_scope in [
            *store.discover_nearby_checkpoint_scopes(path),
            *store.discover_cached_checkpoint_scopes(path),
        ]
        if child_scope.checkpoints
        and store._path_is_relative_to(Path(child_scope.root).expanduser().resolve(), search_root)
    ]
    deduped = []
    seen_roots: set[str] = set()
    for child_scope in discovered:
        key = child_scope.root.lower() if os.name == "nt" else child_scope.root
        if key in seen_roots:
            continue
        seen_roots.add(key)
        deduped.append(child_scope)
    discovered = deduped
    if not discovered:
        raise store.CheckpointNotFoundError(f"No checkpoints found under {resolved}.")
    if len(discovered) > 1:
        roots = ", ".join(item.root for item in discovered[:5])
        suffix = "" if len(discovered) <= 5 else f", ... ({len(discovered)} total)"
        raise ValueError(
            "Multiple checkpoint scopes found under "
            f"{Path(path).expanduser().resolve()}; pass a narrower PATH or explicit checkpoint id. "
            f"Scopes: {roots}{suffix}"
        )

    child_scope = discovered[0]
    child_root = Path(child_scope.root)
    matched = select_latest_checkpoint_record(
        child_root,
        child_scope.checkpoints,
        requested_path=child_root,
        is_file_target=False,
        expected_tree_mode=child_scope.mode,
    )
    if matched is None:
        tree_root, tree_mode = store._detect_checkpoint_root(child_root)
        matched = select_latest_checkpoint_record(
            tree_root,
            child_scope.checkpoints,
            requested_path=child_root,
            is_file_target=False,
            expected_tree_mode=tree_mode,
        )
    if matched is None:
        raise store.CheckpointNotFoundError(f"No checkpoints found under {resolved}.")
    record, matched_mode = matched
    return store.CheckpointLatestResult(
        checkpoint_id=record.checkpoint_id,
        root=child_scope.root,
        mode=matched_mode,
        target_path=child_scope.root,
    )


def load_evicted_checkpoint_ids(root: Path, *, parent_fd: int | None = None) -> set[str]:
    """Load durable evicted checkpoint IDs via confined no-follow I/O; fail closed on errors."""
    from tensor_grep.cli.checkpoint_store import CheckpointCorruptError, _checkpoint_storage_dir
    from tensor_grep.io.confined import read_confined

    if not validate_checkpoint_storage_confined(root):
        raise CheckpointCorruptError(f"checkpoint storage is not confined under {root}")
    tombstone_path = _checkpoint_storage_dir(root) / _EVICTED_TOMBSTONE_FILE
    try:
        raw = read_confined(root, tombstone_path, _MAX_TOMBSTONE_BYTES, parent_fd=parent_fd)
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise CheckpointCorruptError(
            f"eviction tombstone could not be read safely: {tombstone_path} ({exc})"
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CheckpointCorruptError(
            f"eviction tombstone is not valid JSON: {tombstone_path} ({exc})"
        ) from exc
    if not isinstance(payload, list) or not all(isinstance(item, str) and item for item in payload):
        raise CheckpointCorruptError(f"eviction tombstone has invalid structure: {tombstone_path}")
    return set(payload)


def record_evicted_checkpoint_ids(
    root: Path,
    evicted_ids: Iterable[str],
    *,
    parent_fd: int | None = None,
) -> None:
    """Persist evicted checkpoint IDs into a confined tombstone file."""
    from tensor_grep.cli._index_lock import atomic_write_bytes_confined
    from tensor_grep.cli.checkpoint_store import CheckpointCorruptError, _checkpoint_storage_dir

    new_ids = {item for item in evicted_ids if isinstance(item, str) and item}
    if not new_ids:
        return
    if not validate_checkpoint_storage_confined(root):
        raise OSError(f"checkpoint storage is not confined under {root}")
    merged = sorted(load_evicted_checkpoint_ids(root, parent_fd=parent_fd) | new_ids)
    tombstone_path = _checkpoint_storage_dir(root) / _EVICTED_TOMBSTONE_FILE
    data = json.dumps(merged, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > _MAX_TOMBSTONE_BYTES:
        raise CheckpointCorruptError(
            f"eviction tombstone exceeds {_MAX_TOMBSTONE_BYTES}-byte limit"
        )
    atomic_write_bytes_confined(root, tombstone_path, data, parent_fd=parent_fd)


def commit_rebuilt_index(root: Path, records: list[CheckpointRecord]) -> Path | None:
    """Write a rebuilt index under lock only if index.json is still absent, applying retention."""
    from tensor_grep.cli._index_lock import atomic_write_bytes_confined
    from tensor_grep.cli.checkpoint_store import CheckpointCorruptError, _index_path, index_lock

    index_path = _index_path(root)
    with index_lock(index_path, root=root) as parent_fd:
        if os.path.lexists(index_path) and _is_reparse_or_symlink(index_path):
            return None
        if index_path.exists():
            return index_path
        try:
            evicted_before = load_evicted_checkpoint_ids(root, parent_fd=parent_fd)
        except CheckpointCorruptError:
            return None
        live_records = [record for record in records if record.checkpoint_id not in evicted_before]
        if not live_records:
            return None
        retained = _prune_checkpoint_records(root, live_records)
        retained_ids = {record.checkpoint_id for record in retained}
        evicted_ids = [
            record.checkpoint_id
            for record in live_records
            if record.checkpoint_id not in retained_ids
        ]
        if evicted_ids:
            record_evicted_checkpoint_ids(root, evicted_ids, parent_fd=parent_fd)
        atomic_write_bytes_confined(
            root,
            index_path,
            json.dumps([asdict(record) for record in retained], indent=2).encode("utf-8"),
            parent_fd=parent_fd,
        )
    return index_path


def rebuild_missing_indexes_from_metadata(search_root: Path, index_paths: set[Path]) -> None:
    """Rebuild missing index.json files for discovered roots without touching existing indexes."""
    from tensor_grep.cli.checkpoint_store import (
        _CHECKPOINT_DIRNAME,
        _CHECKPOINTS_SUBDIR,
        _METADATA_FILE,
        _index_path,
        _rebuild_index_from_checkpoint_metadata,
    )

    indexed_roots = {
        normalized_root_key(candidate.parent.parent.parent) for candidate in index_paths
    }
    seen_roots: set[str] = set()
    try:
        for metadata_path in search_root.rglob(_METADATA_FILE):
            if (
                metadata_path.parent.parent.name != _CHECKPOINTS_SUBDIR
                or metadata_path.parent.parent.parent.name != _CHECKPOINT_DIRNAME
            ):
                continue
            root = metadata_path.parent.parent.parent.parent
            root_key = normalized_root_key(root)
            if root_key in seen_roots or root_key in indexed_roots:
                continue
            seen_roots.add(root_key)
            if not validate_checkpoint_storage_confined(root):
                continue
            candidate_index = _index_path(root)
            if os.path.lexists(candidate_index) and _is_reparse_or_symlink(candidate_index):
                continue
            if candidate_index.exists():
                indexed_roots.add(root_key)
                index_paths.add(candidate_index)
                continue
            rebuilt = _rebuild_index_from_checkpoint_metadata(root)
            if rebuilt is not None:
                indexed_roots.add(root_key)
                index_paths.add(rebuilt)
    except OSError:
        pass


_configured_positive_int = configured_positive_int


def _configured_checkpoint_max_file_bytes() -> int:
    from tensor_grep.cli.checkpoint_store import (
        _CHECKPOINT_MAX_FILE_BYTES_ENV,
        _DEFAULT_CHECKPOINT_MAX_FILE_BYTES,
    )

    return _configured_positive_int(
        _CHECKPOINT_MAX_FILE_BYTES_ENV, _DEFAULT_CHECKPOINT_MAX_FILE_BYTES
    )


def _configured_checkpoint_max_total_bytes() -> int:
    from tensor_grep.cli.checkpoint_store import (
        _CHECKPOINT_MAX_TOTAL_BYTES_ENV,
        _DEFAULT_CHECKPOINT_MAX_TOTAL_BYTES,
    )

    return _configured_positive_int(
        _CHECKPOINT_MAX_TOTAL_BYTES_ENV, _DEFAULT_CHECKPOINT_MAX_TOTAL_BYTES
    )


def _configured_checkpoint_free_space_margin_bytes() -> int:
    from tensor_grep.cli.checkpoint_store import (
        _CHECKPOINT_FREE_SPACE_MARGIN_BYTES_ENV,
        _DEFAULT_CHECKPOINT_FREE_SPACE_MARGIN_BYTES,
    )

    return _configured_positive_int(
        _CHECKPOINT_FREE_SPACE_MARGIN_BYTES_ENV, _DEFAULT_CHECKPOINT_FREE_SPACE_MARGIN_BYTES
    )


def _check_checkpoint_disk_budget(root: Path, entries: dict[str, bool]) -> None:
    """Pre-flight disk-usage budget for create_checkpoint (audit H4).

    Stats every entry that will be copied (cheap; no copying yet) and refuses BEFORE any
    snapshot directory is created if a single file exceeds the per-file cap, the cumulative
    snapshot size exceeds the total-per-checkpoint cap, or performing the copy would leave
    less than the configured free-space margin on the destination filesystem. All three caps
    are env-configurable (sane defaults) so a repo with legitimately large tracked assets can
    raise the limit instead of being permanently blocked.
    """
    from tensor_grep.cli.checkpoint_store import (
        _CHECKPOINT_FREE_SPACE_MARGIN_BYTES_ENV,
        _CHECKPOINT_MAX_FILE_BYTES_ENV,
        _CHECKPOINT_MAX_TOTAL_BYTES_ENV,
        CheckpointBudgetExceededError,
    )

    max_file_bytes = _configured_checkpoint_max_file_bytes()
    max_total_bytes = _configured_checkpoint_max_total_bytes()
    free_margin_bytes = _configured_checkpoint_free_space_margin_bytes()

    total_bytes = 0
    for rel_path, exists in entries.items():
        if not exists:
            continue
        try:
            info = (root / rel_path).lstat()
        except OSError:
            # A vanished/unreadable source is reported by the copy loop itself; the budget
            # pre-flight only needs a best-effort size estimate, not definitive readability.
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        size = info.st_size
        if size > max_file_bytes:
            raise CheckpointBudgetExceededError(
                f"Checkpoint refused: {rel_path!r} is {size} bytes, over the per-file limit "
                f"of {max_file_bytes} bytes (raise {_CHECKPOINT_MAX_FILE_BYTES_ENV} to allow "
                "larger files)."
            )
        total_bytes += size
        if total_bytes > max_total_bytes:
            raise CheckpointBudgetExceededError(
                "Checkpoint refused: snapshot size exceeds the per-checkpoint limit of "
                f"{max_total_bytes} bytes (raise {_CHECKPOINT_MAX_TOTAL_BYTES_ENV} to allow a "
                "larger checkpoint)."
            )

    try:
        free_bytes = shutil.disk_usage(root).free
    except OSError:
        # Cannot introspect free space on this filesystem; do not block the checkpoint on a
        # diagnostic we could not compute -- the per-file/total-bytes caps above still apply.
        return
    required_bytes = total_bytes + free_margin_bytes
    if free_bytes < required_bytes:
        raise CheckpointBudgetExceededError(
            f"Checkpoint refused: only {free_bytes} bytes free, but this checkpoint needs "
            f"{total_bytes} bytes plus a {free_margin_bytes}-byte safety margin (lower "
            f"{_CHECKPOINT_FREE_SPACE_MARGIN_BYTES_ENV} to change the margin)."
        )
