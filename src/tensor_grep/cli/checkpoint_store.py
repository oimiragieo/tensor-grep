from __future__ import annotations

import json
import logging
import os
import shlex
import shutil  # noqa: F401 -- retained for test_checkpoint_undo_identity
import stat
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime  # noqa: F401 -- checkpoint_create uses these too
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4  # noqa: F401 -- checkpoint_create uses this facade for test seams

import tensor_grep.cli.checkpoint_labels as checkpoint_labels
from tensor_grep.cli import signal_cleanup
from tensor_grep.cli._index_lock import (
    atomic_write_bytes_confined,
    atomic_write_json,
    dir_identity,
)
from tensor_grep.cli._index_lock import (
    index_lock as index_lock,
)

# The creation helper reads these through this module so existing monkeypatch seams remain live.
from tensor_grep.cli.checkpoint_create import (
    DISCOVERY_IGNORED_DIRS,
    build_output_check,
    filesystem_snapshot_entries,
    has_build_name,
)
from tensor_grep.cli.checkpoint_retention import (
    _check_checkpoint_disk_budget,  # noqa: F401
    _created_at_sort_key,
    _select_retained_checkpoints,  # noqa: F401 -- retained module attribute used by tests
    commit_rebuilt_index,
    is_confined_metadata_entry,
    load_evicted_checkpoint_ids,
    rebuild_missing_indexes_from_metadata,
    resolve_latest_checkpoint_impl,
    validate_checkpoint_storage_confined,
)
from tensor_grep.cli.checkpoint_scope import (
    SavedCopies,
    linked_parent,
    matches_scoped_paths,
    paths_added_since,
    prune_emptied_folders,
    resolved_rel_within,  # noqa: F401 -- used by checkpoint_create through this facade
    save_current,
    scope_violation,
    unsaved_paths,
    validate_scoped_paths,
)
from tensor_grep.cli.checkpoint_scope import (
    paths_modified_since_checkpoint as _paths_modified_since_checkpoint,
)
from tensor_grep.cli.checkpoint_undo_io import (
    PriorContent,
    drop_unchanged,
    make_parents,
    publish_restored_file,
    publish_restored_symlink,
    read_for_rollback,
    remove_empty_directories,
    rollback_overwrites,
    rollback_removes,
    save_unrestored,
    stage_snapshot_entry,
    still_ours,
    unchanged_check,
    unlink_with_pinned_parent,
)
from tensor_grep.cli.diff_impact_git import git_cmd, git_env
from tensor_grep.cli.subprocess_policy import configured_git_timeout_seconds, run_subprocess
from tensor_grep.io.project_path import join_project_path

_LOGGER = logging.getLogger(__name__)

_CHECKPOINT_VERSION = 1
_CHECKPOINT_DIRNAME = ".tensor-grep"
_CHECKPOINTS_SUBDIR = "checkpoints"
_INDEX_FILE = "index.json"
_SNAPSHOT_SUBDIR = "snapshot"
_METADATA_FILE = "metadata.json"
_DISCOVERY_CACHE_FILE = "checkpoint-discovery-cache.json"
_DISCOVERY_CACHE_VERSION = 2
_DISCOVERY_MAX_DEPTH = 6
_DISCOVERY_MAX_DIRECTORIES = 10_000
_DISCOVERY_CACHE_TTL_SECONDS = 300.0
# round-4 DoS: bound on-disk checkpoint retention. Each checkpoint copies the WHOLE scope into a
# new snapshot dir, so an uncapped store grows without limit. Keep only the newest N.
_CHECKPOINT_MAX_ENV = "TG_CHECKPOINT_MAX"
_DEFAULT_CHECKPOINT_MAX = 64
# audit H4: create_checkpoint() copied every entry with no per-file cap, no cumulative-size
# budget, and no free-space check, so a single huge file (or a large scope) could exhaust disk
# in one `tg checkpoint create` -- reachable from the CLI, the MCP tg_checkpoint_create tool, and
# tg_rewrite_apply(checkpoint=true). All three knobs are env-configurable so a repo with
# legitimately large tracked assets is not permanently blocked.
_CHECKPOINT_MAX_FILE_BYTES_ENV = "TG_CHECKPOINT_MAX_FILE_BYTES"
_DEFAULT_CHECKPOINT_MAX_FILE_BYTES = 512 * 1024 * 1024  # 512 MiB per file
_CHECKPOINT_MAX_TOTAL_BYTES_ENV = "TG_CHECKPOINT_MAX_TOTAL_BYTES"
_DEFAULT_CHECKPOINT_MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB per checkpoint
_CHECKPOINT_FREE_SPACE_MARGIN_BYTES_ENV = "TG_CHECKPOINT_FREE_SPACE_MARGIN_BYTES"
_DEFAULT_CHECKPOINT_FREE_SPACE_MARGIN_BYTES = 256 * 1024 * 1024  # keep >=256 MiB free after copy


def _is_tg_cache_part(name: str) -> bool:
    return name.lower() == ".tg_cache" if os.name == "nt" else name == ".tg_cache"


class CheckpointNotFoundError(FileNotFoundError):
    """Raised only when checkpoint record resolution establishes absence."""


class CheckpointCorruptError(RuntimeError):
    """Raised when a checkpoint snapshot is missing or unreadable.

    Distinct from ``FileNotFoundError`` (checkpoint metadata not found) so
    callers can tell "the checkpoint record doesn't exist" apart from "the
    checkpoint record exists but one or more snapshot blobs are corrupt /
    missing, so undo was aborted before touching any working-tree file".

    The ``message`` attribute is always a clean, human-readable string with
    no raw OS error text (e.g. no ``[WinError 2]``).  If multiple files are
    corrupt the first one is reported; ``missing_files`` carries the full list.
    """

    def __init__(self, message: str, missing_files: list[str] | None = None) -> None:
        super().__init__(message)
        self.missing_files: list[str] = missing_files or []


class CheckpointUndoUnsafeError(RuntimeError):
    """Raised when undo would have to destroy a working-tree file it cannot revert (task #297).

    Distinct from ``CheckpointCorruptError``: there the SNAPSHOT is unusable, here the snapshot
    is fine and the WORKING TREE holds a file that cannot be read. The commit phase must capture
    a file's bytes before unlinking or overwriting it, because that copy is the only thing the
    revert path can restore from. If the read fails, proceeding would delete content that nothing
    can bring back -- so undo aborts instead, and the revert rolls back whatever it had already
    applied.

    ``path`` is the offending working-tree file.
    """

    def __init__(self, message: str, path: str) -> None:
        super().__init__(message)
        self.path: str = path


def _bytes_or_abort_undo(path: Path, checkpoint_id: str) -> bytes:
    """Read ``path`` for the revert log, or abort the undo.

    The commit phase is only crash-safe because every destructive step records the bytes it is
    about to destroy. A file we cannot read has no such record, so destroying it is irreversible
    -- the one outcome undo exists to prevent.
    """
    try:
        return path.read_bytes()
    except OSError as exc:
        raise CheckpointUndoUnsafeError(
            f"Undo of checkpoint {checkpoint_id!r} was aborted: the working-tree file "
            f"{str(path)!r} could not be read, so its current content could not be saved for "
            "rollback and removing it would lose that content permanently. Changes already "
            "applied by this undo have been rolled back. Make the file readable (or move it "
            "aside) and re-run.",
            path=str(path),
        ) from exc


class CheckpointBudgetExceededError(RuntimeError):
    """Raised when create_checkpoint() would exceed a configured disk-usage budget (audit H4).

    Guards against unbounded disk exhaustion: the copy loop previously had no per-file cap,
    no cumulative-size cap, and no free-space check, so a single ``tg checkpoint create`` could
    fill the disk. Always raised BEFORE the copy loop creates a snapshot directory (the
    per-file/total-bytes/free-space pre-flight); a mid-copy failure of any kind (this error or
    an ordinary OSError) also removes the partial snapshot directory before re-raising, so a
    refused or interrupted checkpoint never leaves partial state on disk.
    """


def _is_generated_discovery_dir(path: Path) -> bool:
    return path.name in DISCOVERY_IGNORED_DIRS or path.name.startswith(".tmp")


def _write_json_atomic(
    path: Path, payload: Any, *, root: Path | None = None, owner: Any | None = None
) -> None:
    """Write ``payload`` as pretty JSON to ``path`` atomically, refusing a pre-existing symlink.

    Thin wrapper over the shared C4/#659 hardening baseline (`_index_lock.atomic_write_json`).
    This module's own copy of the atomic-write pattern predated the C4 fix and never gained the
    `is_symlink()` precheck `session_store`/`evidence_signing` already carry (task #211 residual)
    -- routing through the shared helper closes that gap uniformly instead of re-patching a third
    copy of the same pattern in place.
    """
    if owner is None:
        atomic_write_json(path, payload)
    else:
        if root is None:
            raise ValueError("anchored checkpoint writes require their scope root")
        owner.write_json(
            root,
            path,
            payload,
            atomic_write_json=atomic_write_json,
            atomic_write_bytes_confined=atomic_write_bytes_confined,
        )


def _resolve_within_root(root: Path, root_resolved: Path, rel_path: str) -> Path:
    """Resolve a checkpoint metadata entry key under ``root`` and assert containment.

    Checkpoint metadata is read from disk and the undo path is reachable from the MCP
    ``tg_checkpoint_undo`` tool, the CLI, and policy rollback, so the entry keys are
    attacker-influenceable. Refuse absolute paths, ``..`` traversal, and symlink
    escapes before any unlink/copy, so a tampered manifest can never write to or delete
    a file outside the checkpoint root (audit S1).
    """
    candidate = Path(rel_path)
    # `anchor`, not `is_absolute()`: `Z:name` is relative and still leaves the root's drive.
    if candidate.anchor or any(part == ".." for part in candidate.parts):
        raise ValueError(f"Refusing checkpoint entry outside root: {rel_path!r}")
    resolved = (root / candidate).resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise ValueError(f"Refusing checkpoint entry outside root: {rel_path!r}")
    return resolved


def _resolve_parent_within_root(
    root: Path, root_resolved: Path, rel_path: str, *, require_exists: bool = True
) -> tuple[Path, str]:
    """Resolve ONLY the parent chain of ``root / rel_path`` and assert containment.

    Create-side twin of the undo-side snapshot-source guard in ``_resolve_within_root``
    (audit H3, A27/A39 class-crossing): the create-side copy loop copies with
    ``follow_symlinks=False``, which refuses only a link AT THE LEAF. A symlinked or
    (Windows) junctioned ANCESTOR directory under root is traversed transparently by
    the OS, so ``shutil.copy2(root/a/b.txt, ...)`` would copy OUT-OF-ROOT file content
    into the checkpoint snapshot (create-side disclosure). Resolve and assert ONLY the
    parent chain; return ``(resolved_parent, leaf_name)`` so the caller composes the
    source from the RESOLVED parent plus the RAW leaf name and copies it with
    ``follow_symlinks=False`` -- a legitimately tracked out-of-root-pointing LEAF
    symlink is never followed and not refused here (law A38; this
    helper must NOT copy ``_resolve_within_root``'s leaf-following ``resolve()``).
    """
    candidate = Path(rel_path)
    if candidate.anchor or not candidate.name or any(part == ".." for part in candidate.parts):
        raise ValueError(f"Refusing checkpoint entry outside root: {rel_path!r}")
    parent_resolved = (root / candidate).parent.resolve()
    if parent_resolved != root_resolved and root_resolved not in parent_resolved.parents:
        raise ValueError(
            "Refusing checkpoint entry outside root: "
            f"{rel_path!r} (its ancestor directory {str((root / candidate).parent)!r} "
            "resolves outside the checkpoint root)"
        )
    leaf = candidate.name
    if require_exists:
        # lstat the leaf: a symlink at the leaf is SEEN as a link here and never followed;
        # a vanished leaf is an honest missing-source OSError (the copy below would fail too).
        os.lstat(parent_resolved / leaf)
    return parent_resolved, leaf


def _resolve_leaf_under_confined_parent(root: Path, root_resolved: Path, rel_path: str) -> Path:
    parent_resolved, leaf = _resolve_parent_within_root(
        root, root_resolved, rel_path, require_exists=False
    )
    return parent_resolved / leaf


@dataclass
class CheckpointRecord:
    version: int
    checkpoint_id: str
    mode: str
    root: str
    created_at: str
    file_count: int
    label: str | None = None


@dataclass
class CheckpointCreateResult:
    checkpoint_id: str
    mode: str
    root: str
    created_at: str
    file_count: int
    undo_argv: list[str]
    undo_command: str
    # audit #130d: paths skipped because they are a nested repo (a git submodule / embedded
    # repo tracked as a gitlink, mode 160000) rather than a plain tracked file. Additive
    # field, default-empty, so every existing caller/serializer stays backward-compatible.
    skipped_nested_repos: list[str] = field(default_factory=list)
    scoped_paths: list[str] | None = None
    label: str | None = None
    unmatched_paths: list[str] = field(default_factory=list)


@dataclass
class CheckpointScopeResult:
    root: str
    mode: str
    checkpoint_count: int
    checkpoints: list[CheckpointRecord]


@dataclass
class CheckpointDiscoveryResult:
    scopes: list[CheckpointScopeResult]
    truncated: bool = False


@dataclass
class CheckpointUndoResult:
    checkpoint_id: str
    mode: str
    root: str
    restored_files: int
    removed_paths: int
    # Task #308. Paths whose working-tree copy was MODIFIED AFTER this checkpoint was taken and
    # whose post-checkpoint content undo then discarded. Defaults to an empty list so an ordinary
    # undo payload is unchanged; the CLI/JSON surface emits it only when non-empty.
    # Undo ALWAYS discards post-checkpoint work -- that is what it is for -- so this is not a
    # warning that something went wrong. It is the answer to "what did I just lose?", also for a
    # second agent whose edits are reverted by the same undo.
    diverged_paths: list[str] = field(default_factory=list)
    # Paths whose mtime could not be read, so divergence is UNKNOWN for them -- distinct from
    # "checked and unchanged". Empty by default; the CLI emits it only when non-empty.
    divergence_unchecked_paths: list[str] = field(default_factory=list)
    # Files undo left alone because git ignored them at create time, so no copy exists.
    kept_paths: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    # Copies of what undo overwrote or removed that differed from the checkpoint.
    saved_folder: str | None = None
    saved_files: list[str] = field(default_factory=list)


@dataclass
class CheckpointLatestResult:
    checkpoint_id: str
    root: str
    mode: str
    target_path: str | None = None


@dataclass(frozen=True)
class _CheckpointScope:
    root: Path
    mode: str
    original_path: Path
    target_relative: Path | None = None

    @property
    def scope_kind(self) -> str:
        return "file" if self.target_relative is not None else "tree"


def _is_leaf_directory_entry(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
    )


def _detect_checkpoint_scope(path: Path) -> _CheckpointScope:
    expanded = path.expanduser()
    if expanded.is_symlink():
        parent_resolved = expanded.parent.resolve()
        leaf_path = parent_resolved / expanded.name
        try:
            leaf_info: os.stat_result | None = leaf_path.lstat()
        except FileNotFoundError:
            leaf_info = None
        if not leaf_path.is_dir() and (
            leaf_info is None or not _is_leaf_directory_entry(leaf_info)
        ):
            return _CheckpointScope(
                root=parent_resolved,
                mode="filesystem-snapshot",
                original_path=leaf_path,
                target_relative=Path(expanded.name),
            )
    resolved = expanded.resolve()
    if resolved.is_file() or (not resolved.exists() and resolved.suffix):
        return _CheckpointScope(
            root=resolved.parent,
            mode="filesystem-snapshot",
            original_path=resolved,
            target_relative=Path(resolved.name),
        )

    probe_root = resolved if resolved.is_dir() else resolved.parent
    try:
        completed = run_subprocess(
            git_cmd("-C", str(probe_root), "rev-parse", "--show-toplevel"),
            env=git_env(),
            capture_output=True,
            text=False,
            check=True,
            timeout_seconds=configured_git_timeout_seconds(),
        )
    except (FileNotFoundError, subprocess.CalledProcessError, UnicodeDecodeError):
        return _CheckpointScope(
            root=resolved if resolved.is_dir() else resolved.parent,
            mode="filesystem-snapshot",
            original_path=resolved,
        )

    git_root = Path(os.fsdecode(completed.stdout).removesuffix("\n"))
    if resolved == git_root:
        return _CheckpointScope(
            root=git_root,
            mode="git-worktree-snapshot",
            original_path=resolved,
        )
    return _CheckpointScope(
        root=resolved if resolved.is_dir() else resolved.parent,
        mode="filesystem-snapshot",
        original_path=resolved,
    )


def _detect_checkpoint_root(path: Path) -> tuple[Path, str]:
    scope = _detect_checkpoint_scope(path)
    return scope.root, scope.mode


def _checkpoint_storage_dir(root: Path) -> Path:
    return root / _CHECKPOINT_DIRNAME / _CHECKPOINTS_SUBDIR


def _display_command(argv: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _undo_argv(scope: _CheckpointScope, checkpoint_id: str) -> list[str]:
    undo_path = scope.original_path if scope.scope_kind == "file" else scope.root
    return ["tg", "checkpoint", "undo", checkpoint_id, str(undo_path)]


def _index_path(root: Path) -> Path:
    return _checkpoint_storage_dir(root) / _INDEX_FILE


def _discovery_cache_path(search_root: Path) -> Path:
    return search_root / _CHECKPOINT_DIRNAME / _DISCOVERY_CACHE_FILE


def _discovery_cache_key(*, full: bool, max_depth: int) -> str:
    return f"{'full' if full else 'bounded'}:{max_depth}"


def _fingerprint_index_path(index_path: Path) -> dict[str, Any] | None:
    try:
        stat = index_path.stat()
    except OSError:
        return None
    return {
        "path": str(index_path),
        "mtime_ns": stat.st_mtime_ns,
        "size": stat.st_size,
    }


def _read_cached_checkpoint_index_paths(
    search_root: Path,
    *,
    full: bool,
    max_depth: int,
) -> tuple[set[Path], bool] | None:
    cache_path = _discovery_cache_path(search_root)
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != _DISCOVERY_CACHE_VERSION:
        return None
    entries_by_key = payload.get("entries")
    if not isinstance(entries_by_key, dict):
        return None
    entry = entries_by_key.get(_discovery_cache_key(full=full, max_depth=max_depth))
    if not isinstance(entry, dict):
        return None
    created_at = entry.get("created_at_epoch_s")
    if not isinstance(created_at, (int, float)):
        return None
    if time.time() - float(created_at) > _DISCOVERY_CACHE_TTL_SECONDS:
        return None
    fingerprints = entry.get("index_paths")
    if not isinstance(fingerprints, list):
        return None

    index_paths: set[Path] = set()
    for fingerprint in fingerprints:
        if not isinstance(fingerprint, dict):
            return None
        raw_path = fingerprint.get("path")
        if not isinstance(raw_path, str):
            return None
        index_path = join_project_path(search_root, raw_path)
        if index_path is None:
            return None
        current = _fingerprint_index_path(index_path)
        if current is None:
            return None
        if current.get("mtime_ns") != fingerprint.get("mtime_ns") or current.get(
            "size"
        ) != fingerprint.get("size"):
            return None
        index_paths.add(index_path)
    return index_paths, bool(entry.get("truncated", False))


def _write_cached_checkpoint_index_paths(
    search_root: Path,
    index_paths: set[Path],
    *,
    full: bool,
    max_depth: int,
    truncated: bool = False,
) -> None:
    cache_path = _discovery_cache_path(search_root)
    payload: dict[str, Any] = {"version": _DISCOVERY_CACHE_VERSION, "entries": {}}
    try:
        existing = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(existing, dict) and existing.get("version") == _DISCOVERY_CACHE_VERSION:
            payload = existing
            payload.setdefault("entries", {})
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    entries = payload.get("entries")
    if not isinstance(entries, dict):
        entries = {}
        payload["entries"] = entries
    entries[_discovery_cache_key(full=full, max_depth=max_depth)] = {
        "created_at_epoch_s": time.time(),
        "index_paths": [
            fingerprint
            for index_path in sorted(index_paths)
            if (fingerprint := _fingerprint_index_path(index_path)) is not None
        ],
        "truncated": bool(truncated),
    }
    _write_json_atomic(cache_path, payload)


def _cached_index_paths_in_entry(entry: Any, search_root: Path) -> set[Path]:
    if not isinstance(entry, dict):
        return set()
    fingerprints = entry.get("index_paths")
    if not isinstance(fingerprints, list):
        return set()

    index_paths: set[Path] = set()
    for fingerprint in fingerprints:
        if not isinstance(fingerprint, dict):
            continue
        raw_path = fingerprint.get("path")
        if not isinstance(raw_path, str):
            continue
        index_path = join_project_path(search_root, raw_path)
        if index_path and _fingerprint_index_path(index_path) is not None:
            index_paths.add(index_path)
    return index_paths


def _checkpoint_discovery_home_boundary() -> Path | None:
    try:
        return Path.home().expanduser().resolve()
    except OSError:
        return None


def _path_is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _bounded_discovery_cache_roots_for_checkpoint(root: Path) -> list[Path]:
    root = root.expanduser().resolve()
    cache_roots = [root]
    home_boundary = _checkpoint_discovery_home_boundary()
    root_is_under_home = home_boundary is not None and _path_is_relative_to(root, home_boundary)
    for candidate in root.parents:
        if candidate.parent == candidate:
            break
        if root_is_under_home and home_boundary is not None and candidate == home_boundary.parent:
            break
        try:
            distance = len(root.relative_to(candidate).parts)
        except ValueError:
            continue
        if distance > _DISCOVERY_MAX_DEPTH:
            break
        cache_roots.append(candidate)
    return cache_roots


def _checkpoint_index_has_records(index_path: Path) -> bool:
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return False
    return isinstance(payload, list) and bool(payload)


def _refresh_bounded_discovery_caches_for_root(root: Path) -> None:
    index_path = _index_path(root)
    key = _discovery_cache_key(full=False, max_depth=_DISCOVERY_MAX_DEPTH)
    for search_root in _bounded_discovery_cache_roots_for_checkpoint(root):
        cache_path = _discovery_cache_path(search_root)
        payload: dict[str, Any] = {"version": _DISCOVERY_CACHE_VERSION, "entries": {}}
        try:
            existing = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict) and existing.get("version") == _DISCOVERY_CACHE_VERSION:
                payload = existing
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            pass

        entries = payload.get("entries")
        if not isinstance(entries, dict):
            entries = {}
            payload["entries"] = entries

        index_paths = {
            current
            for current in _cached_index_paths_in_entry(entries.get(key), search_root)
            if _checkpoint_index_has_records(current)
        }
        if _checkpoint_index_has_records(index_path):
            index_paths.add(index_path)
        else:
            index_paths.discard(index_path)
        previous_entry = entries.get(key)
        truncated = (
            bool(previous_entry.get("truncated", False))
            if isinstance(previous_entry, dict)
            else False
        )
        entries[key] = {
            "created_at_epoch_s": time.time(),
            "index_paths": [
                fingerprint
                for cached_index_path in sorted(index_paths)
                if (fingerprint := _fingerprint_index_path(cached_index_path)) is not None
            ],
            "truncated": truncated,
        }
        for entry_key in list(entries):
            if isinstance(entry_key, str) and entry_key.startswith("full:"):
                del entries[entry_key]
        try:
            _write_json_atomic(cache_path, payload)
        except OSError:
            continue


def _prime_bounded_discovery_caches_for_root(root: Path) -> None:
    _refresh_bounded_discovery_caches_for_root(root)


def _load_index(root: Path) -> list[CheckpointRecord]:
    index_path = _index_path(root)
    if not index_path.exists():
        return []
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(payload, list) or not all(isinstance(entry, dict) for entry in payload):
        raise ValueError(f"Checkpoint index has invalid entry shape: {index_path}")
    return checkpoint_labels.records_from_entries_with_labels(CheckpointRecord, payload)


def _rebuild_index_from_checkpoint_metadata(root: Path) -> Path | None:
    if not validate_checkpoint_storage_confined(root):
        return None
    index_path = _index_path(root)
    if index_path.is_symlink():
        return None
    if index_path.exists():
        return index_path
    storage_dir = _checkpoint_storage_dir(root)
    if not storage_dir.exists():
        return None
    try:
        evicted_ids = load_evicted_checkpoint_ids(root)
    except CheckpointCorruptError:
        return None
    records: list[CheckpointRecord] = []
    for metadata_path in sorted(storage_dir.glob(f"*/{_METADATA_FILE}")):
        if not is_confined_metadata_entry(metadata_path):
            continue
        try:
            payload = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or payload.get("active", True) is False:
                continue
            raw_version = payload.get("version")
            raw_file_count = payload.get("file_count")
            if isinstance(raw_version, bool) or isinstance(raw_file_count, bool):
                continue
            version = _CHECKPOINT_VERSION if raw_version is None else int(raw_version)
            file_count = 0 if raw_file_count is None else int(raw_file_count)
            if version < 1 or file_count < 0:
                continue
        except (OSError, json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError):
            continue
        checkpoint_id = str(payload.get("checkpoint_id") or metadata_path.parent.name)
        created_at = str(payload.get("created_at") or "")
        if not checkpoint_id or not created_at or checkpoint_id in evicted_ids:
            continue
        recorded = join_project_path(root, str(payload.get("root") or root)) or root
        records.append(
            CheckpointRecord(
                version=version,
                checkpoint_id=checkpoint_id,
                mode=str(payload.get("mode") or "filesystem-snapshot"),
                root=str(recorded.expanduser().resolve()),
                created_at=created_at,
                file_count=file_count,
                label=checkpoint_labels.stored_checkpoint_label(payload.get("label")),
            )
        )
    records.sort(key=lambda record: _created_at_sort_key(record.created_at), reverse=True)
    if not records:
        return None
    return commit_rebuilt_index(root, records)


def _write_index(root: Path, records: list[CheckpointRecord], *, owner: Any | None = None) -> None:
    index_path = _index_path(root)
    _write_json_atomic(index_path, [asdict(record) for record in records], root=root, owner=owner)


def _git_ls_files(root: Path, *options: str) -> list[str]:
    listing = run_subprocess(
        git_cmd("-C", str(root), "ls-files", *options, "-z"),
        env=git_env(),
        capture_output=True,
        text=False,
        check=True,
        timeout_seconds=configured_git_timeout_seconds(),
    ).stdout
    return [p.decode("utf-8", errors="surrogateescape") for p in listing.split(b"\x00") if p]


def _git_snapshot_entries(root: Path) -> tuple[dict[str, bool], list[str]]:
    """Return (entries, skipped_nested_repos) for a git-worktree-snapshot checkpoint scope.

    audit #130d: `git ls-files` reports a submodule / embedded repo (any path tracked as a
    gitlink, mode 160000 -- e.g. `benchmarks/external_repos/chalk`) as ONE path; it is never
    expanded into the nested repo's own tracked files. That path is a real DIRECTORY on disk,
    so treating it like an ordinary file entry marks a directory as an existing entry, and
    `create_checkpoint`'s copy loop then calls `shutil.copy2()` on a directory and crashes
    (`IsADirectoryError` on POSIX, `PermissionError` on Windows). Skip any entry that is a
    real directory on disk -- it can never be a plain tracked file -- and report it separately
    so the gap is DISCLOSED (never a silent under-cover).

    The directory check excludes symlinks: a tracked SYMLINK to a directory is a normal file
    entry (mode 120000, not a gitlink), and the copy loop's `follow_symlinks=False` copies
    the link itself. Skipping it would silently drop a legitimately tracked path.
    """
    tracked = _git_ls_files(root)
    untracked = _git_ls_files(root, "--others", "--exclude-standard")

    entries: dict[str, bool] = {}
    skipped_nested_repos: list[str] = []
    for rel in [*tracked, *untracked]:
        parts = Path(rel).parts
        if _CHECKPOINT_DIRNAME in parts or any(_is_tg_cache_part(part) for part in parts):
            continue
        candidate = root / rel
        if candidate.is_dir() and not candidate.is_symlink():
            skipped_nested_repos.append(rel)
            continue
        entries[rel] = os.path.lexists(candidate)
    return dict(sorted(entries.items())), sorted(skipped_nested_repos)


def _filesystem_snapshot_entries(root: Path) -> dict[str, bool]:
    """What undo may remove: nothing with a build name, which older checkpoints never saved."""
    return filesystem_snapshot_entries(root, is_build_output=has_build_name, walk_fn=os.walk)


def _snapshot_entries(scope: _CheckpointScope) -> tuple[dict[str, bool], list[str]]:
    """Return (entries, skipped_nested_repos) for the given checkpoint scope.

    Only the git-worktree-snapshot path can produce a nonempty ``skipped_nested_repos``
    (audit #130d) -- a single-file scope has nothing to skip, and the filesystem-snapshot
    walk (`os.walk`, non-git-toplevel scopes) only ever adds filenames, never a gitlink-shaped
    directory entry, so it has no equivalent hazard.
    """
    if scope.target_relative is not None:
        return {
            scope.target_relative.as_posix(): os.path.lexists(scope.root / scope.target_relative)
        }, []
    if scope.mode == "git-worktree-snapshot":
        return _git_snapshot_entries(scope.root)
    return filesystem_snapshot_entries(
        scope.root,
        is_build_output=build_output_check(_git_ls_files),
        walk_fn=os.walk,
    ), []


def _checkpoint_dir(root: Path, checkpoint_id: str) -> Path:
    # Audit HIGH (path traversal): checkpoint_id reaches here from the CLI, the MCP
    # tg_checkpoint_undo tool, and policy rollback. An absolute or `..`-shaped id would
    # escape the checkpoint store — arbitrary metadata.json read (load_checkpoint_metadata)
    # and, on undo, an attacker-controlled snapshot SOURCE dir. Reuse the entry-key
    # containment guard so the id can never leave the store. Generated ids
    # (`ckpt-<ts>-<hex>`) are plain segments and always pass.
    storage_dir = _checkpoint_storage_dir(root)
    return _resolve_within_root(storage_dir, storage_dir.resolve(), checkpoint_id)


def _snapshot_path(root: Path, checkpoint_id: str) -> Path:
    return _checkpoint_dir(root, checkpoint_id) / _SNAPSHOT_SUBDIR


def _metadata_path(root: Path, checkpoint_id: str) -> Path:
    return _checkpoint_dir(root, checkpoint_id) / _METADATA_FILE


def _existing_metadata_path(root: Path, checkpoint_id: str) -> Path:
    metadata_path = _metadata_path(root, checkpoint_id)
    try:
        metadata_path.lstat()
    except FileNotFoundError as exc:
        raise CheckpointNotFoundError(f"Checkpoint not found: {checkpoint_id}") from exc
    return metadata_path


def _write_checkpoint_metadata(
    root: Path,
    result: CheckpointCreateResult,
    entries: dict[str, bool],
    *,
    scope_kind: str,
    original_path: Path,
    scoped_paths: list[str] | None = None,
    ignored_paths: list[str] | None = None,
    owner: Any | None = None,
) -> None:
    payload: dict[str, Any] = {
        "version": _CHECKPOINT_VERSION,
        "checkpoint_id": result.checkpoint_id,
        "mode": result.mode,
        "root": result.root,
        "scope": scope_kind,
        "original_path": str(original_path),
        "created_at": result.created_at,
        "file_count": result.file_count,
        "label": result.label,
        "entries": entries,
        # audit #130d: disclose what create_checkpoint skipped (nested repos / submodules)
        # so `tg checkpoint create --json` and a later `load_checkpoint_metadata` never
        # silently under-cover -- mirrors the honesty culture of resolution_gaps /
        # deadline_limit / possibly_truncated elsewhere in this codebase.
        "skipped_nested_repos": result.skipped_nested_repos,
        "active": True,
    }
    if scoped_paths is not None:
        payload["scoped_paths"] = scoped_paths
    if ignored_paths is not None:
        payload["ignored_paths"] = ignored_paths
    _write_json_atomic(_metadata_path(root, result.checkpoint_id), payload, root=root, owner=owner)


def create_checkpoint(
    path: str = ".", paths: list[str] | None = None, *, label: str | None = None
) -> CheckpointCreateResult:
    from tensor_grep.io.checkpoint_directory import CheckpointDirectoryOwner, require_supported

    normalized_label = checkpoint_labels.normalize_checkpoint_label(label)
    # Keep the caller's normalized lexical path until its directory chain is pinned. Resolving
    # first would erase a junction/reparse ancestor (including one swapped in after MCP path
    # confinement) and make the owner pin the redirected destination instead of refusing it.
    target = Path(path).expanduser().absolute()
    # A missing SUFFIXED path under an existing directory is deliberately file-scoped (undo of a
    # to-be-created file, see _detect_checkpoint_scope); anything else is a typo, not a scope.
    if not os.path.lexists(target) and not (target.suffix and target.parent.is_dir()):
        raise FileNotFoundError(f"Path not found: {path}")
    require_supported()
    owner = CheckpointDirectoryOwner(target.parent)
    try:
        try:
            target_info: os.stat_result | None = target.lstat()
        except FileNotFoundError:
            target_info = None
        if target.is_dir() or (target_info is not None and _is_leaf_directory_entry(target_info)):
            # Pin an explicit directory operand after its parents. This rejects a directory
            # symlink/junction (live or dangling) at the leaf instead of silently treating its
            # resolved destination or link entry as the caller's scope.
            owner.open_existing(target)
        scope = _detect_checkpoint_scope(target)
        owner.assert_pinned(scope.root)
        from tensor_grep.cli.checkpoint_create import create_checkpoint_with_owner
        from tensor_grep.cli.git_exclude_hygiene import ensure_git_info_exclude

        result = create_checkpoint_with_owner(scope, paths, normalized_label, owner)
        ensure_git_info_exclude(scope.root)
        return result
    finally:
        owner.close()


def list_checkpoints(path: str = ".") -> list[CheckpointRecord]:
    root, _mode = _detect_checkpoint_root(Path(path))
    return _load_index(root)


def describe_checkpoint_scope(path: str = ".") -> CheckpointScopeResult:
    root, mode = _detect_checkpoint_root(Path(path))
    records = _load_index(root)
    return CheckpointScopeResult(
        root=str(root),
        mode=mode,
        checkpoint_count=len(records),
        checkpoints=records,
    )


def _bounded_checkpoint_index_paths(
    search_root: Path,
    *,
    include_generated: bool,
    max_depth: int = _DISCOVERY_MAX_DEPTH,
) -> tuple[set[Path], bool]:
    truncated = False
    index_paths: set[Path] = set()
    stack: list[tuple[Path, int]] = [(search_root, 0)]
    visited_directories = 0
    while stack:
        current, depth = stack.pop()
        visited_directories += 1
        if visited_directories > _DISCOVERY_MAX_DIRECTORIES:
            truncated = True
            break
        index_path = _index_path(current)
        if not index_path.exists():
            rebuilt = _rebuild_index_from_checkpoint_metadata(current)
            if rebuilt is not None:
                index_path = rebuilt
        if index_path.exists():
            index_paths.add(index_path)

        if depth >= max_depth:
            continue

        child_dirs: list[Path] = []
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    if entry.name == _CHECKPOINT_DIRNAME:
                        continue
                    child = Path(entry.path)
                    if not include_generated and _is_generated_discovery_dir(child):
                        continue
                    child_dirs.append(child)
        except OSError:
            continue
        for child in reversed(child_dirs):
            stack.append((child, depth + 1))
    return index_paths, truncated


def _nearby_checkpoint_index_paths(search_root: Path) -> set[Path]:
    candidates: list[Path] = [search_root]
    candidates.extend(parent for parent in search_root.parents if parent != search_root)
    try:
        candidates.extend(
            child
            for child in sorted(search_root.iterdir(), key=lambda candidate: candidate.name)
            if child.is_dir() and not _is_generated_discovery_dir(child)
        )
    except OSError:
        pass

    index_paths: set[Path] = set()
    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        key = str(resolved).lower() if os.name == "nt" else str(resolved)
        if key in seen:
            continue
        seen.add(key)
        index_path = _index_path(resolved)
        if index_path.exists():
            index_paths.add(index_path)
    return index_paths


def _full_checkpoint_index_paths(search_root: Path) -> set[Path]:
    index_paths: set[Path] = set()
    own_index = _index_path(search_root)
    if not own_index.exists():
        rebuilt = _rebuild_index_from_checkpoint_metadata(search_root)
        if rebuilt is not None:
            own_index = rebuilt
    if own_index.exists():
        index_paths.add(own_index)
    try:
        index_paths.update(
            candidate
            for candidate in search_root.rglob(_INDEX_FILE)
            if candidate.parent.name == _CHECKPOINTS_SUBDIR
            and candidate.parent.parent.name == _CHECKPOINT_DIRNAME
        )
    except OSError:
        pass
    rebuild_missing_indexes_from_metadata(search_root, index_paths)
    return index_paths


def _scopes_from_index_paths(index_paths: set[Path]) -> list[CheckpointScopeResult]:
    scopes: list[CheckpointScopeResult] = []
    seen_roots: set[Path] = set()
    for index_path in sorted(index_paths):
        root = index_path.parent.parent.parent
        if root in seen_roots:
            continue
        seen_roots.add(root)
        try:
            records = _load_index(root)
        except (OSError, json.JSONDecodeError, ValueError, TypeError, AttributeError):
            continue
        if not records:
            continue
        mode = records[0].mode if records else "filesystem-snapshot"
        scopes.append(
            CheckpointScopeResult(
                root=str(root),
                mode=mode,
                checkpoint_count=len(records),
                checkpoints=records,
            )
        )
    return scopes


def discover_checkpoint_scopes(
    path: str = ".",
    *,
    full: bool = False,
) -> list[CheckpointScopeResult]:
    return discover_checkpoint_scopes_result(path, full=full).scopes


def discover_checkpoint_scopes_result(
    path: str = ".",
    *,
    full: bool = False,
) -> CheckpointDiscoveryResult:
    resolved = Path(path).expanduser().resolve()
    search_root = resolved if resolved.is_dir() else resolved.parent
    max_depth = 2**31 - 1 if full else _DISCOVERY_MAX_DEPTH
    truncated = False
    cached = _read_cached_checkpoint_index_paths(
        search_root,
        full=full,
        max_depth=max_depth,
    )
    if cached is None:
        if full:
            index_paths = _full_checkpoint_index_paths(search_root)
            truncated = False
        else:
            index_paths, truncated = _bounded_checkpoint_index_paths(
                search_root,
                include_generated=False,
            )
        _write_cached_checkpoint_index_paths(
            search_root,
            index_paths,
            full=full,
            max_depth=max_depth,
            truncated=truncated,
        )
    else:
        index_paths, truncated = cached
    return CheckpointDiscoveryResult(
        scopes=_scopes_from_index_paths(index_paths),
        truncated=truncated,
    )


def discover_nearby_checkpoint_scopes(path: str = ".") -> list[CheckpointScopeResult]:
    resolved = Path(path).expanduser().resolve()
    search_root = resolved if resolved.is_dir() else resolved.parent
    scopes = _scopes_from_index_paths(_nearby_checkpoint_index_paths(search_root))
    return [
        scope
        for scope in scopes
        if _path_is_relative_to(Path(scope.root).expanduser().resolve(), search_root)
    ]


def discover_cached_checkpoint_scopes(path: str = ".") -> list[CheckpointScopeResult]:
    resolved = Path(path).expanduser().resolve()
    search_root = resolved if resolved.is_dir() else resolved.parent
    cached = _read_cached_checkpoint_index_paths(
        search_root,
        full=False,
        max_depth=_DISCOVERY_MAX_DEPTH,
    )
    if cached is None:
        return []
    index_paths, _truncated = cached
    return _scopes_from_index_paths(index_paths)


def resolve_latest_checkpoint(path: str = ".") -> CheckpointLatestResult:
    from typing import cast

    return cast(CheckpointLatestResult, resolve_latest_checkpoint_impl(path))


def load_checkpoint_metadata(checkpoint_id: str, path: str = ".") -> dict[str, Any]:
    root, _mode = _detect_checkpoint_root(Path(path))
    metadata_path = _existing_metadata_path(root, checkpoint_id)

    payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Checkpoint metadata must be a JSON object.")
    return {**payload, "label": checkpoint_labels.stored_checkpoint_label(payload.get("label"))}


@signal_cleanup.restoring()  # ends the hold of a failed commit
def undo_checkpoint(
    checkpoint_id: str,
    path: str = ".",
    *,
    _resolved_scope: tuple[Path, str] | None = None,
    only_rewritten: bool | dict[str, bytes] = False,
) -> CheckpointUndoResult:
    root, mode = (
        _resolved_scope if _resolved_scope is not None else _detect_checkpoint_root(Path(path))
    )
    metadata_path = _existing_metadata_path(root, checkpoint_id)

    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    raw_entries = metadata.get("entries") if isinstance(metadata, dict) else None
    if not isinstance(raw_entries, dict) or not all(
        isinstance(k, str) and isinstance(v, bool) for k, v in raw_entries.items()
    ):
        raise CheckpointCorruptError(f"checkpoint metadata is malformed: {metadata_path}")
    recorded_mode = metadata.get("mode")
    if recorded_mode is not None and recorded_mode != mode:
        raise CheckpointCorruptError(
            f"checkpoint was created in {recorded_mode!r} mode but this tree detects "
            f"{mode!r}; no files were modified"
        )
    entries: dict[str, bool] = raw_entries
    scoped_paths = validate_scoped_paths(metadata, metadata_path, CheckpointCorruptError)
    snapshot_dir = _snapshot_path(root, checkpoint_id)
    root_resolved = root.resolve()
    snapshot_dir_resolved = snapshot_dir.resolve()

    # --- PRE-FLIGHT PHASE (read-only; abort before touching any working-tree file) ---

    # 1. Pre-flight target and snapshot source containment (including symlinked/junctioned
    #    ancestors, audit H3) before touching any working-tree file.
    resolved_targets = {
        rel_path: _resolve_leaf_under_confined_parent(root, root_resolved, rel_path)
        for rel_path in entries
    }
    resolved_sources = {
        rel_path: _resolve_leaf_under_confined_parent(snapshot_dir, snapshot_dir_resolved, rel_path)
        for rel_path in entries
    }

    if scoped_paths is not None:
        for rel_path, target in resolved_targets.items():
            if msg := scope_violation(root_resolved, target, rel_path, scoped_paths, "Target path"):
                raise CheckpointCorruptError(msg)

    # Task #308: sample divergence NOW, while this is still read-only. Computing it after the
    # commit phase would read the mtimes undo itself just wrote and report nothing every time --
    # a field that cannot fire.
    diverged_paths, divergence_unchecked_paths = _paths_modified_since_checkpoint(
        str(metadata.get("created_at") or ""), resolved_targets
    )

    # --- STAGING PHASE (validate + copy under pinned parent handles, no tree mutations yet) ---
    # Stage every snapshot before attempting working-tree mutations; commit rollback is best effort.

    scope_kind = str(metadata.get("scope", "tree"))
    if scope_kind == "file":
        current_entries: dict[str, bool] = {}
    elif mode == "git-worktree-snapshot":
        # audit #130d: the is_dir() gitlink skip lives inside _git_snapshot_entries itself
        # (not just the create-time copy loop), so a nested-repo directory is excluded from
        # this re-scan too -- otherwise it would show up as "in the tree but not in the
        # snapshot" below and the removal branch would try to unlink() a directory.
        current_entries, _skipped_nested_repos_now = _git_snapshot_entries(root)
    else:
        current_entries = _filesystem_snapshot_entries(root)

    if scoped_paths is not None:
        current_entries = {
            k: v for k, v in current_entries.items() if matches_scoped_paths(k, scoped_paths)
        }
        for rel_p in current_entries:
            what = "Current tree path"
            if msg := scope_violation(root_resolved, root / rel_p, rel_p, scoped_paths, what):
                raise CheckpointCorruptError(msg)
    new_paths = paths_added_since(entries, current_entries)
    kept_paths: list[str] = []
    if only_rewritten is False:
        kept_paths = unsaved_paths(root, snapshot_dir, metadata, new_paths)

    staging_pairs: list[tuple[Path, Path, bool]] = []  # staged, target, is_dir_symlink
    staging_dir_obj = tempfile.TemporaryDirectory(
        prefix="tg-undo-staging-",
        ignore_cleanup_errors=True,  # must not hide how undo ended
    )
    try:
        staging_root = Path(staging_dir_obj.name)

        missing: list[str] = []
        unchanged = unchanged_check()
        for rel_path, exists in entries.items():
            target = resolved_targets[rel_path]
            if exists:
                source = resolved_sources[rel_path]
                # Not even staged. Links are staged, which checks where they point.
                if not isinstance(only_rewritten, dict) and not source.is_symlink():
                    if unchanged(source, target):
                        continue
                staged = staging_root / Path(rel_path)
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged_ok, is_dir_symlink = stage_snapshot_entry(
                    snapshot_dir, snapshot_dir_resolved, source, staged, rel_path
                )
                if not staged_ok:
                    missing.append(rel_path)
                    continue
                staging_pairs.append((staged, target, is_dir_symlink))

        if missing:
            raise CheckpointCorruptError(
                f"Checkpoint {checkpoint_id!r} is corrupt: "
                f"{len(missing)} snapshot file(s) are missing or unreadable "
                f"(first: {missing[0]!r}). "
                "No working-tree files were modified.",
                missing_files=missing,
            )
        staging_pairs = drop_unchanged(staging_pairs, only_rewritten)
        # `.tg-saved-`: see save_unrestored.
        added = sorted(new_paths.difference(kept_paths), reverse=True)
        removals = [(rel, root / rel) for rel in added if ".tg-saved-" not in rel] + [
            (rel, resolved_targets[rel]) for rel, exists in entries.items() if not exists
        ]
        removals = [] if only_rewritten is not False else removals
        writes = [(s.relative_to(staging_root).as_posix(), t, s) for s, t, _ in staging_pairs]
        touched = [rel for rel, *_ in writes] + [rel for rel, _ in removals]
        diverged_paths = sorted(set(diverged_paths).intersection(touched))
        # A rollback writes only its own files, so a link elsewhere is none of its business.
        checked = [*entries, *touched] if only_rewritten is False else touched
        if folder := linked_parent(root, checked):
            raise CheckpointUndoUnsafeError(
                f"Undo was refused: {folder!r} is now a symlink or junction, so restoring would "
                "change files elsewhere. Move it away and retry. No files were modified.",
                path=str(root / folder),
            )
        # With a mapping, only bytes that the caller wrote itself are ever overwritten.
        saved = SavedCopies()
        if not isinstance(only_rewritten, dict):
            doomed = writes + [(rel, path, None) for rel, path in removals]
            try:
                saved = save_current(root, _checkpoint_storage_dir(root), doomed)
            except (OSError, ValueError) as exc:
                refused = CheckpointUndoUnsafeError(
                    f"Undo was refused: a copy of the current files could not be kept ({exc}). "
                    "No files were modified.",
                    path=str(getattr(exc, "filename", None) or root),
                )
                for note in getattr(exc, "__notes__", ()):
                    refused.add_note(note)
                raise refused from exc

        # --- COMMIT PHASE (mutate working tree only after all copies succeed) ---
        # At this point every file to be restored lives in the staging dir.
        # Now we perform the actual working-tree mutations.  If any step fails
        # here we attempt a best-effort revert of already-committed changes.

        current = root
        created_folders: dict[Path, tuple[int, int]] = {}
        # round-7 rank-6: store (path, prior_content) -- NOT just the path -- so a commit-phase
        # failure can recreate a file it already unlinked. Previously the revert had only the path
        # and permanently lost the content.
        committed_removes: list[tuple[Path, PriorContent, os.stat_result, tuple[int, int]]] = []
        restored_removes: dict[Path, list[tuple[int, int] | None]] = {}
        committed_overwrites: list[
            tuple[
                Path,
                PriorContent | None,
                os.stat_result | None,
                tuple[int, int],
                list[tuple[int, int] | None],
                list[bool],
            ]
        ] = []

        try:
            for _, remove_path in removals:
                current = remove_path
                if os.path.lexists(remove_path):
                    # Task #297: fail CLOSED if rollback capture fails, rolling back already
                    # applied mutations so no file is permanently lost.
                    removed_info = remove_path.lstat()
                    removed_bytes, removed_parent, removed_leaf = read_for_rollback(
                        root, remove_path, checkpoint_id, _bytes_or_abort_undo
                    )
                    if (removed_info.st_dev, removed_info.st_ino) != removed_leaf:
                        raise OSError("checkpoint removal target changed during rollback read")
                    saved.check(remove_path, removed_bytes)
                    committed_removes.append((
                        remove_path,
                        removed_bytes,
                        removed_info,
                        removed_parent,
                    ))
                    unlink_with_pinned_parent(
                        root,
                        remove_path,
                        removed_parent,
                        removed_leaf,
                        allow_reparse_leaf=stat.S_ISLNK(removed_info.st_mode),
                    )

            # Swap staged copies into the working tree.
            for staged, target, is_dir_symlink in staging_pairs:
                current = target  # Record pre-existing content for revert.
                make_parents(target.parent, created_folders)
                parent_identity = dir_identity(target.parent)
                prior_bytes: PriorContent | None = None
                prior_info: os.stat_result | None = None
                prior_leaf_identity: tuple[int, int] | None = None
                if os.path.lexists(target):
                    # Task #297: an unreadable target used to be OVERWRITTEN with `prior_bytes = None`,
                    # so the revert could not bring its content back.
                    prior_info = target.lstat()
                    prior_bytes, parent_identity, prior_leaf_identity = read_for_rollback(
                        root, target, checkpoint_id, _bytes_or_abort_undo
                    )
                    if (prior_info.st_dev, prior_info.st_ino) != prior_leaf_identity:
                        raise OSError("checkpoint restore target changed during rollback read")
                if not still_ours(only_rewritten, target, prior_bytes):
                    continue
                saved.check(target, prior_bytes)
                published_identity: list[tuple[int, int] | None] = [None, None]
                publication_state = [False]
                committed_overwrites.append((
                    target,
                    prior_bytes,
                    prior_info,
                    parent_identity,
                    published_identity,
                    publication_state,
                ))

                record_published_identity = partial(published_identity.__setitem__, 0)
                mark_publication = partial(publication_state.__setitem__, 0, True)

                staged_info = staged.lstat()
                if stat.S_ISLNK(staged_info.st_mode):
                    publish_restored_symlink(
                        root,
                        target,
                        os.readlink(staged),
                        target_is_directory=is_dir_symlink,
                        expected_parent_identity=parent_identity,
                        expected_file_identity=prior_leaf_identity,
                        expect_absent=prior_info is None,
                        on_new_file_identity=record_published_identity,
                        on_publication=mark_publication,
                    )
                else:
                    publish_restored_file(
                        root,
                        target,
                        staged.read_bytes(),
                        staged_info,
                        expected_parent_identity=parent_identity,
                        expected_file_identity=prior_leaf_identity,
                        expect_absent=prior_info is None,
                        on_new_file_identity=record_published_identity,
                        on_publication=mark_publication,
                    )
            signal_cleanup.hold()  # all files are written: finish the tidying
        except BaseException as original_error:
            try:  # a signal from a call that failed is delivered at this one
                signal_cleanup.hold()  # a signal must not cut the rollback or replace its result
            except (KeyboardInterrupt, SystemExit):
                pass  # noted; later ones are ignored
            rollback_interruptions: list[BaseException] = []
            phase_interruption: BaseException | None = None
            while True:
                rollback_failures: list[Path] = []
                overwrite_error: BaseException | None = None
                try:
                    try:
                        rollback_failures.extend(
                            rollback_overwrites(
                                root, committed_overwrites, interruptions=rollback_interruptions
                            )
                        )
                    except (KeyboardInterrupt, SystemExit):
                        raise
                    except BaseException as exc:
                        overwrite_error = exc
                    finally:
                        # First, because a removed file can have the name of a folder made here.
                        remove_empty_directories(root, created_folders, committed_overwrites)
                        rollback_failures.extend(
                            rollback_removes(
                                root,
                                committed_removes,
                                restored_removes,
                                interruptions=rollback_interruptions,
                            )
                        )
                    break
                except (KeyboardInterrupt, SystemExit) as interruption:
                    if phase_interruption is None:
                        phase_interruption = interruption
            while phase_interruption is not None and not rollback_interruptions:
                try:
                    rollback_interruptions.append(phase_interruption)
                except (KeyboardInterrupt, SystemExit):
                    continue
            saved.name_in(original_error, overwrite_error, *rollback_interruptions)
            if rollback_failures:
                failed_path = rollback_failures[0]
                cause = overwrite_error if overwrite_error is not None else original_error
                incomplete = CheckpointUndoUnsafeError(
                    "Checkpoint undo rollback is incomplete. Original files could not all be "
                    f"restored safely; check {failed_path} before retrying."
                    + save_unrestored(
                        root, rollback_failures, committed_removes, committed_overwrites
                    ),
                    path=str(failed_path),
                )
                saved.name_in(incomplete)
                raise incomplete from cause
            if overwrite_error is not None:
                raise overwrite_error from original_error
            if rollback_interruptions:
                raise rollback_interruptions[0] from original_error
            if isinstance(original_error, OSError):
                original_error.add_note(
                    f"(the undo stopped at {current}; the contents of files it had changed were put back)"
                )
            raise
        finally:
            remove_empty_directories(root, created_folders, [])

    finally:
        staging_dir_obj.cleanup()

    if scope_kind != "file" and mode != "git-worktree-snapshot":
        removed = [entry[0] for entry in committed_removes]
        prune_emptied_folders(root, removed, _checkpoint_storage_dir(root).parent, scoped_paths)

    _refresh_bounded_discovery_caches_for_root(root)

    return CheckpointUndoResult(
        checkpoint_id=checkpoint_id,
        mode=mode,
        root=str(root),
        restored_files=len(committed_overwrites),
        removed_paths=len(committed_removes),
        removed_files=sorted(p.relative_to(root).as_posix() for p, *_ in committed_removes),
        diverged_paths=diverged_paths,
        divergence_unchecked_paths=divergence_unchecked_paths,
        kept_paths=kept_paths,
        saved_folder=str(saved.folder) if saved.folder else None,
        saved_files=saved.files,
    )
