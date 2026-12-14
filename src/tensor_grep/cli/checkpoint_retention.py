"""Checkpoint retention and disk-budget helpers split from `checkpoint_store.py`."""

from __future__ import annotations

import logging
import os
import shutil
from typing import TYPE_CHECKING

from tensor_grep.core.config import configured_positive_int

if TYPE_CHECKING:
    from pathlib import Path

    from tensor_grep.cli.checkpoint_store import CheckpointRecord

_LOGGER = logging.getLogger(__name__)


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
            record.created_at,
        ),
        reverse=True,
    )
    retained = ordered[:limit]
    if preserve_id is not None:
        retained.sort(key=lambda record: record.created_at, reverse=True)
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


def commit_rebuilt_index(root: Path, records: list[CheckpointRecord]) -> Path:
    """Write a rebuilt index under lock only if index.json is still absent, applying retention."""
    from tensor_grep.cli.checkpoint_store import _index_path, _write_index, index_lock

    index_path = _index_path(root)
    with index_lock(index_path):
        if index_path.exists():
            return index_path
        retained = _prune_checkpoint_records(root, records)
        _write_index(root, retained)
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
            candidate_index = _index_path(root)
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
            size = (root / rel_path).stat().st_size
        except OSError:
            # A vanished/unreadable source is reported by the copy loop itself; the budget
            # pre-flight only needs a best-effort size estimate, not definitive readability.
            continue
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
