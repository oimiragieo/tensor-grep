"""Owner-anchored checkpoint snapshot publication."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from functools import cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, NoReturn, cast

from tensor_grep.cli import signal_cleanup
from tensor_grep.cli.checkpoint_scope import scope_violation
from tensor_grep.cli.git_project_config import GitRefused

if TYPE_CHECKING:
    from tensor_grep.cli.checkpoint_store import CheckpointCreateResult, _CheckpointScope


_IGNORED_DIRS = frozenset(
    ".git .hg .svn .venv node_modules __pycache__ .pytest_cache "
    ".mypy_cache .ruff_cache .tensor-grep .tg_cache".split()
)
_BUILD_DIRS = frozenset({"artifacts", "build", "dist", "site", "target"})
DISCOVERY_IGNORED_DIRS = _IGNORED_DIRS | (_BUILD_DIRS - {"artifacts"})
_JUNCTION = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT
_CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"  # https://bford.info/cachedir/


def has_build_name(path: Path) -> bool:
    return os.path.normcase(path.name) in _BUILD_DIRS


def _raise_walk_error(exc: OSError) -> NoReturn:
    raise exc


def filesystem_snapshot_entries(
    root: Path,
    *,
    is_build_output: Callable[[Path], bool],
    walk_fn: Callable[..., Iterable[tuple[str, list[str], list[str]]]] = os.walk,
) -> dict[str, bool]:
    entries: dict[str, bool] = {}
    # Audit HIGH (symlink disclosure): os.walk with followlinks=False (the default) does NOT
    # descend symlinked directories, so a symlink pointing OUTSIDE the checkpoint root cannot pull
    # out-of-root file CONTENT into the snapshot. Symlinked files are skipped too — a checkpoint
    # restores content, and copying a link's target would disclose out-of-root data (and could
    # re-materialize it into the tree on undo). rglob previously followed symlinked dirs.
    # C4-F1: pass onerror=_raise_walk_error so unreadable subdirectories fail closed instead of
    # being silently omitted from create/undo snapshots.
    for dirpath, dirnames, filenames in walk_fn(root, followlinks=False, onerror=_raise_walk_error):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if os.path.normcase(name) not in _IGNORED_DIRS
            and not is_build_output(Path(dirpath) / name)
        )
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink():
                continue
            try:
                relative = full.relative_to(root)
            except ValueError:
                continue
            if os.path.normcase(filename) in _IGNORED_DIRS or is_build_output(full):
                continue
            entries[relative.as_posix()] = True
    return dict(sorted(entries.items()))


def build_output_check(git_ls_files: Callable[..., list[str]]) -> Callable[[Path], bool]:
    """Tell a folder of build output from source in a folder of that name.

    Output is what the nearest repository ignores or what carries the cache tag that Cargo and
    others write. Links and junctions are not followed.
    """

    @cache
    def ignored(repository: Path) -> frozenset[str]:
        # Asked at the top: git fails for a folder deep inside an ignored one.
        try:
            listed = git_ls_files(
                repository, "--others", "--ignored", "--exclude-standard", "--directory"
            )
        except (FileNotFoundError, GitRefused, subprocess.SubprocessError):
            return frozenset()  # no answer from git: save the folder
        return frozenset(listed)

    def is_build_output(directory: Path) -> bool:
        if not has_build_name(directory):
            return False
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _JUNCTION:
            return True
        if not stat.S_ISDIR(info.st_mode):
            return False
        for repository in directory.parents:
            if os.path.lexists(repository / ".git"):
                relative = PurePosixPath(directory.relative_to(repository).as_posix())
                if any(f"{p}/" in ignored(repository) for p in (relative, *relative.parents)):
                    return True
                break
        tag = directory / "CACHEDIR.TAG"
        if not tag.is_file() or tag.is_symlink():
            return False
        with tag.open("rb") as handle:
            return handle.read(len(_CACHE_TAG)) == _CACHE_TAG

    return is_build_output


def _refuse_links_undo_cannot_restore(snapshot_dir: Path, links: Iterable[str]) -> None:
    """Run undo's own check on the copied links: where it refuses one, undo restores no file."""
    from tensor_grep.cli.checkpoint_undo_io import stage_snapshot_entry

    resolved = snapshot_dir.resolve()
    refused = []
    with tempfile.TemporaryDirectory(prefix="tg-link-check-") as staging:
        for number, rel in enumerate(links):
            staged = Path(staging) / str(number)
            try:
                stage_snapshot_entry(snapshot_dir, resolved, snapshot_dir / rel, staged, rel)
            except (ValueError, RuntimeError):  # RuntimeError: a symlink loop
                refused.append(rel)
    if refused:
        shown = ", ".join(repr(rel) for rel in refused[:5])
        more = f" (+{len(refused) - 5} more)" if len(refused) > 5 else ""
        raise ValueError(
            f"Checkpoint refused: undo could not restore these symlinks: {shown}{more}. "
            "Each target is absolute or outside the checkpoint root. Make the link relative "
            "and inside the root, remove it, or leave it out with --paths."
        )


def create_checkpoint_with_owner(
    scope: _CheckpointScope,
    paths: list[str] | None,
    normalized_label: str | None,
    owner: Any,
) -> CheckpointCreateResult:
    # Import the store lazily so it remains the single source of checkpoint contracts and
    # test seams while avoiding a module import cycle during normal store initialization.
    from tensor_grep.cli import checkpoint_store
    from tensor_grep.cli.checkpoint_retention import (
        _configured_checkpoint_max_file_bytes,
        _configured_checkpoint_max_total_bytes,
        record_evicted_checkpoint_ids,
    )
    from tensor_grep.io.checkpoint_directory import _SnapshotCopyLimitExceededError

    store: Any = checkpoint_store

    root = scope.root
    mode = scope.mode
    root_resolved = root.resolve()
    storage_dir = store._checkpoint_storage_dir(root)
    owner.pin_existing_storage(root, storage_dir)

    scoped_paths: list[str] | None = None
    if paths is not None:
        if scope.scope_kind == "file":
            raise ValueError("Cannot specify both a single-file path and --paths")
        scoped_rel_paths: set[str] = set()
        for path in paths:
            candidate = Path(path) if Path(path).is_absolute() else root / path
            relative = store.resolved_rel_within(root_resolved, candidate)
            if relative is None:
                raise ValueError(f"Path outside checkpoint root: {path!r}")
            store._resolve_within_root(root, root_resolved, relative)
            scoped_rel_paths.add(relative)
        scoped_paths = sorted(scoped_rel_paths)

    now = store.datetime.now(store.UTC)
    created_at = now.isoformat()
    checkpoint_id = f"ckpt-{now.strftime('%Y%m%d%H%M%S')}-{store.uuid4().hex[:8]}"
    entries, skipped_nested_repos = store._snapshot_entries(scope)
    ignored_paths: list[str] | None = None
    if mode == "git-worktree-snapshot" and scope.scope_kind != "file":
        listed = store._git_ls_files(
            root, "--others", "--ignored", "--exclude-standard", "--directory"
        )
        # An untracked folder is listed too when all it holds is ignored; its content follows.
        ignored_paths = [
            item
            for item, following in zip(listed, [*listed, ""][1:], strict=True)
            if not (item.endswith("/") and following.startswith(item))
        ]

    if scoped_paths is not None:
        entries = {
            key: value
            for key, value in entries.items()
            if store.matches_scoped_paths(key, scoped_paths)
        }
        # Undo applies the same rule to every entry of a scoped checkpoint.
        for rel in entries:
            if message := scope_violation(
                root_resolved, root / rel, rel, scoped_paths, "Target path"
            ):
                raise ValueError(
                    f"Checkpoint refused, undo would refuse it: {message}. "
                    "Add the link target to --paths, or leave the link out."
                )

    unmatched_paths = [
        scoped
        for scoped in scoped_paths or []
        if not any(store.matches_scoped_paths(key, [scoped]) for key in entries)
    ]

    # Check budgets before creating any snapshot directories.
    store._check_checkpoint_disk_budget(root, entries)
    owner.set_snapshot_byte_limits(
        _configured_checkpoint_max_file_bytes(), _configured_checkpoint_max_total_bytes()
    )

    created: Path | None = None
    try:
        owner.ensure_storage(root, storage_dir)
        checkpoint_dir = storage_dir / checkpoint_id
        owner.create_directory(checkpoint_dir, owner_only=True)
        created = checkpoint_dir
        snapshot_dir = checkpoint_dir / store._SNAPSHOT_SUBDIR
        owner.create_directory(snapshot_dir)

        # Links first: a refused link then leaves no copy of any file behind.
        saved = [rel for rel, exists in entries.items() if exists]
        links = {rel for rel in saved if (root / rel).is_symlink()}
        for batch in (sorted(links), [rel for rel in saved if rel not in links]):
            for relative_path in batch:
                try:
                    owner.copy_snapshot_file(root, snapshot_dir, relative_path)
                except _SnapshotCopyLimitExceededError as exc:
                    raise store.CheckpointBudgetExceededError(
                        f"Checkpoint refused: {relative_path!r} {exc.strerror} (raise "
                        f"{store._CHECKPOINT_MAX_FILE_BYTES_ENV} or "
                        f"{store._CHECKPOINT_MAX_TOTAL_BYTES_ENV} to allow a larger snapshot)."
                    ) from exc
                except OSError as exc:
                    if "refuses a reparse point" in str(exc) or "is not a real directory" in str(
                        exc
                    ):
                        store._resolve_parent_within_root(root, root_resolved, relative_path)
                    raise
            if links.issuperset(batch):
                _refuse_links_undo_cannot_restore(snapshot_dir, batch)

        result = store.CheckpointCreateResult(
            checkpoint_id=checkpoint_id,
            mode=mode,
            root=str(root),
            created_at=created_at,
            file_count=len(entries),
            undo_argv=store._undo_argv(scope, checkpoint_id),
            undo_command=store._display_command(store._undo_argv(scope, checkpoint_id)),
            skipped_nested_repos=skipped_nested_repos,
            scoped_paths=scoped_paths,
            label=normalized_label,
            unmatched_paths=unmatched_paths,
        )
        store._write_checkpoint_metadata(
            root,
            result,
            entries,
            scope_kind=scope.scope_kind,
            original_path=scope.original_path,
            scoped_paths=scoped_paths,
            ignored_paths=ignored_paths,
            owner=owner,
        )

        # Keep metadata and index publication in the same failure boundary as snapshot copying.
        with store.index_lock(store._index_path(root), root=root) as parent_fd:
            records = [r for r in store._load_index(root) if r.checkpoint_id != checkpoint_id]
            records.insert(
                0,
                store.CheckpointRecord(
                    version=store._CHECKPOINT_VERSION,
                    checkpoint_id=checkpoint_id,
                    mode=mode,
                    root=str(root),
                    created_at=created_at,
                    file_count=len(entries),
                    label=normalized_label,
                ),
            )
            all_records = list(records)
            records, dropped_dirs = store._select_retained_checkpoints(
                root, records, preserve_id=checkpoint_id
            )
            retained_ids = {r.checkpoint_id for r in records}
            evicted_ids = [
                r.checkpoint_id for r in all_records if r.checkpoint_id not in retained_ids
            ]
            if evicted_ids:
                record_evicted_checkpoint_ids(root, evicted_ids, parent_fd=parent_fd)
            store._write_index(root, records, owner=owner)
    except BaseException as exc:
        if signal_cleanup.signalled() and created is not None:
            # Only this run's folder, and only while the index does not list it.
            with signal_cleanup.restoring(finish=True):
                listed = {record.checkpoint_id for record in store._load_index(root)}
                if checkpoint_id not in listed:
                    owner.close()  # Windows cannot remove a folder that is held open
                    shutil.rmtree(created, ignore_errors=True)
        if owner.created_paths and (created is None or created.exists()):
            retained = owner.created_paths[0]
            reason = (
                f"checkpoint directory tree retained under {retained}; inspect "
                f"{store._index_path(root)} to determine whether the checkpoint was published"
            )
            if hasattr(exc, "add_note"):
                exc.add_note(reason)
            store._LOGGER.warning(reason)
        raise

    for directory in dropped_dirs:
        shutil.rmtree(directory, ignore_errors=True)
    store._prime_bounded_discovery_caches_for_root(root)
    return cast("CheckpointCreateResult", result)
