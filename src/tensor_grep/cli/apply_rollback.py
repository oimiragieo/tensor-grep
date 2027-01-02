"""Undo a rewrite that failed part way, for a policy with ``on_failure: rollback``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tensor_grep.cli import checkpoint_store
from tensor_grep.cli.checkpoint_undo_io import is_unchanged
from tensor_grep.io import checkpoint_directory


def python_checkpoint_supported() -> bool:
    """Windows before 11 24H2 and Server 2025 cannot create a checkpoint from Python."""
    try:
        checkpoint_directory.require_supported()
    except OSError:
        return False
    return True


def checkpoint_ids(path: str) -> set[str]:
    try:
        return {record.checkpoint_id for record in checkpoint_store.list_checkpoints(path)}
    except (OSError, ValueError, RuntimeError):
        return set()


def _changed_files(checkpoint_id: str, path: str) -> list[str]:
    root, _mode = checkpoint_store._detect_checkpoint_root(Path(path))
    saved = checkpoint_store._snapshot_path(root, checkpoint_id)
    entries = checkpoint_store.load_checkpoint_metadata(checkpoint_id, path)["entries"]
    return sorted(
        name
        for name, existed in entries.items()
        if existed and not is_unchanged(saved / name, root / name)
    )


def _names(checkpoint_id: str, path: str) -> str:
    try:
        changed = _changed_files(checkpoint_id, path)
    except (OSError, ValueError, RuntimeError, KeyError):
        changed = []
    return ", ".join(changed[:20]) or "the files the rewrite matches"


def roll_back_failed_apply(
    payload: dict[str, Any],
    checkpoint: dict[str, Any] | None,
    path: str,
    earlier_checkpoints: set[str],
) -> None:
    """Undo the checkpoint Python made, and add to the apply error what became of the files."""
    if checkpoint is None:
        # Native tg made the checkpoint, and a failed apply does not report its id.
        made = sorted(checkpoint_ids(path) - earlier_checkpoints)
        note = "Files may have changed; find the checkpoint with `tg checkpoint list`."
        if len(made) > 1:
            note = (
                "Files may have changed; check the files the rewrite matches. "
                f"New checkpoints: {', '.join(made)}. One may be another program's and may "
                "already hold changed files; see `tg checkpoint list`."
            )
        elif made:
            note = (
                f"Files may have changed; check {_names(made[0], path)}. "
                f"Checkpoint {made[0]} holds them as they were; see `tg checkpoint list`."
            )
        payload["rollback"] = {"performed": False}
    else:
        checkpoint_id = checkpoint["checkpoint_id"]
        try:
            undone = checkpoint_store.undo_checkpoint(checkpoint_id, path, only_rewritten=True)
        except (OSError, ValueError, RuntimeError) as exc:
            note = (
                f"The undo of checkpoint {checkpoint_id} failed ({type(exc).__name__}); "
                f"check {_names(checkpoint_id, path)}, and retry with `tg checkpoint undo {checkpoint_id}`."
            )
            note = " ".join([note, *getattr(exc, "__notes__", ())])
            payload["rollback"] = {"performed": False, "checkpoint_id": checkpoint_id}
        else:
            note = f"Rolled back: restored {undone.restored_files} file(s)."
            if undone.saved_folder:
                note += f" What they held is kept in {undone.saved_folder}."
            payload["rollback"] = {
                "performed": True,
                "checkpoint_id": checkpoint_id,
                "restored_files": undone.restored_files,
                "removed_paths": undone.removed_paths,
            }
    payload["error"]["message"] = f"{payload['error']['message']} {note}"
