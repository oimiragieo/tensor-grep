"""Regression tests for the atomic undo fix (H2).

Guards against the data-loss bug where ``tg checkpoint undo`` would partially
restore a working tree and then abort when it encountered a missing snapshot
file, leaving a half-clobbered tree while reporting ok=false.

These tests import only ``checkpoint_store`` (no ``cli.main`` / rust_core) so
they run standalone and in CI without any compiled extension present.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import checkpoint_store
from tensor_grep.cli.checkpoint_store import CheckpointCorruptError
from tests.helpers.checkpoint_creation import requires_checkpoint_creation

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_project(root: Path, files: dict[str, str]) -> None:
    """Write ``files`` dict (relpath -> content) under ``root``."""
    for rel, content in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


@requires_checkpoint_creation
def test_undo_cleanup_does_not_remove_or_follow_a_directory_symlink(tmp_path: Path) -> None:
    """Round-7 fresh-eyes: the post-undo empty-dir cleanup sweep must skip symlinks.

    ``root.rglob('*')`` yields a directory symlink, ``is_dir()`` follows it, and ``rmdir()`` would
    delete the user's symlink (or act through it on some platforms) -- the symlink-follow deletion
    class. The symlink is created BEFORE the checkpoint so undo's extra-file removal does not touch
    it and it reaches the cleanup sweep.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"src/alpha.py": "alpha\n"})

    external = tmp_path / "external"
    (external / "keep").mkdir(parents=True)
    link = root / "linkdir"
    try:
        link.symlink_to(external, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported / not privileged on this platform")

    created = checkpoint_store.create_checkpoint(str(root))
    (root / "src" / "alpha.py").write_text("alpha-MUTATED\n", encoding="utf-8")  # something to undo
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))

    assert link.is_symlink(), "the cleanup sweep removed the directory symlink"
    assert (external / "keep").is_dir(), (
        "the cleanup sweep acted THROUGH the symlink into its target"
    )


@requires_checkpoint_creation
def test_undo_commit_failure_restores_a_removed_file(tmp_path: Path, monkeypatch) -> None:
    """Round-7 rank-6: if the commit phase raises AFTER unlinking an extra file, the best-effort
    revert must recreate that file from the bytes snapshotted before unlink -- not lose it.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"src/a.py": "a-original\n"})
    created = checkpoint_store.create_checkpoint(str(root))

    (root / "src" / "a.py").write_text("a-MODIFIED\n", encoding="utf-8")  # staged + copied on undo
    extra = root / "src" / "extra.py"
    extra.write_text("extra-content\n", encoding="utf-8")  # not in snapshot -> removed during undo
    assert extra.exists()

    target = root / "src" / "a.py"
    original_publish = checkpoint_store.publish_restored_file

    def _boom_publish(root_arg, path, *args, **kwargs):
        if Path(path) == target:
            raise OSError("simulated commit-phase failure")
        return original_publish(root_arg, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", _boom_publish)

    with pytest.raises(Exception):  # noqa: B017 - the commit failure is re-raised by design
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))

    assert extra.exists(), "commit-phase revert permanently lost the removed file"
    assert extra.read_text(encoding="utf-8") == "extra-content\n"


# ---------------------------------------------------------------------------
# Test: corrupt snapshot aborts BEFORE touching any working-tree file
# ---------------------------------------------------------------------------


@requires_checkpoint_creation
def test_undo_with_missing_snapshot_file_leaves_tree_intact(tmp_path: Path) -> None:
    """Deleting a snapshot blob must prevent any working-tree mutation.

    Regression for H2: previously undo would delete extra-files and overwrite
    some targets before hitting the missing blob, leaving a partial tree while
    reporting ok=false / 'checkpoint_not_found'.
    """
    root = tmp_path / "repo"
    root.mkdir()

    # Initial state: two files.
    _make_project(
        root,
        {
            "src/alpha.py": "alpha-original\n",
            "src/beta.py": "beta-original\n",
        },
    )

    # Create checkpoint capturing both files.
    created = checkpoint_store.create_checkpoint(str(root))
    ckpt_id = created.checkpoint_id

    # Mutate the working tree so there is something to restore.
    (root / "src" / "alpha.py").write_text("alpha-MUTATED\n", encoding="utf-8")
    (root / "src" / "beta.py").write_text("beta-MUTATED\n", encoding="utf-8")
    # Add a new file not in the snapshot (should be removed on successful undo).
    (root / "src" / "extra.py").write_text("extra\n", encoding="utf-8")

    # Corrupt the checkpoint by deleting the alpha.py snapshot blob.
    snapshot_dir = checkpoint_store._snapshot_path(root, ckpt_id)
    alpha_blob = snapshot_dir / "src" / "alpha.py"
    assert alpha_blob.exists(), "pre-condition: snapshot blob must exist before we corrupt it"
    alpha_blob.unlink()

    # undo_checkpoint MUST raise CheckpointCorruptError.
    with pytest.raises(CheckpointCorruptError) as exc_info:
        checkpoint_store.undo_checkpoint(ckpt_id, str(root))

    err = exc_info.value
    # Error message must not contain raw OS error text such as "[WinError 2]" or
    # "[Errno 2]" — only a clean, human-readable description.
    assert "[WinError" not in str(err), f"Raw WinError leaked into message: {err}"
    assert "[Errno" not in str(err), f"Raw errno leaked into message: {err}"
    # The missing_files attribute must list the corrupted entry.
    assert "src/alpha.py" in err.missing_files, (
        f"Expected 'src/alpha.py' in missing_files, got {err.missing_files}"
    )

    # --- Tree must be completely unchanged ---
    assert (root / "src" / "alpha.py").read_text(encoding="utf-8") == "alpha-MUTATED\n", (
        "alpha.py was modified despite corrupt snapshot — atomicity violated"
    )
    assert (root / "src" / "beta.py").read_text(encoding="utf-8") == "beta-MUTATED\n", (
        "beta.py was modified despite corrupt snapshot — atomicity violated"
    )
    assert (root / "src" / "extra.py").exists(), (
        "extra.py was deleted despite corrupt snapshot — atomicity violated"
    )


@requires_checkpoint_creation
def test_undo_with_missing_snapshot_file_error_is_checkpoint_corrupt_not_file_not_found(
    tmp_path: Path,
) -> None:
    """CheckpointCorruptError must be distinct from FileNotFoundError.

    Agents check the error code to decide whether to retry; conflating
    "checkpoint record missing" with "snapshot blob missing" causes agents
    to believe their edits are intact when the tree is actually half-clobbered.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"mod.py": "v1\n"})

    created = checkpoint_store.create_checkpoint(str(root))
    ckpt_id = created.checkpoint_id

    (root / "mod.py").write_text("v2\n", encoding="utf-8")

    # Remove the snapshot blob to simulate corruption.
    blob = checkpoint_store._snapshot_path(root, ckpt_id) / "mod.py"
    blob.unlink()

    # Must raise CheckpointCorruptError, NOT FileNotFoundError.
    with pytest.raises(CheckpointCorruptError):
        checkpoint_store.undo_checkpoint(ckpt_id, str(root))

    # Must NOT raise plain FileNotFoundError for an existing checkpoint record.
    # (If it did, the caller couldn't distinguish "record missing" from "blob corrupt".)
    try:
        checkpoint_store.undo_checkpoint(ckpt_id, str(root))
    except CheckpointCorruptError:
        pass  # expected
    except FileNotFoundError as exc:
        pytest.fail(f"undo raised FileNotFoundError instead of CheckpointCorruptError: {exc}")


@requires_checkpoint_creation
def test_undo_succeeds_when_snapshot_intact(tmp_path: Path) -> None:
    """Baseline: a normal create→mutate→undo roundtrip still works after the fix."""
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(
        root,
        {
            "pkg/a.py": "original-a\n",
            "pkg/b.py": "original-b\n",
        },
    )

    created = checkpoint_store.create_checkpoint(str(root))
    ckpt_id = created.checkpoint_id

    (root / "pkg" / "a.py").write_text("modified-a\n", encoding="utf-8")
    (root / "pkg" / "b.py").write_text("modified-b\n", encoding="utf-8")
    (root / "pkg" / "c.py").write_text("new-c\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(ckpt_id, str(root))

    assert result.restored_files == 2
    assert (root / "pkg" / "a.py").read_text(encoding="utf-8") == "original-a\n"
    assert (root / "pkg" / "b.py").read_text(encoding="utf-8") == "original-b\n"
    # c.py was not in the snapshot so it must have been removed.
    assert not (root / "pkg" / "c.py").exists()


def test_undo_missing_metadata_raises_file_not_found(tmp_path: Path) -> None:
    """undo with a non-existent checkpoint id must still raise FileNotFoundError."""
    root = tmp_path / "repo"
    root.mkdir()

    with pytest.raises(FileNotFoundError):
        checkpoint_store.undo_checkpoint("ckpt-does-not-exist", str(root))


@requires_checkpoint_creation
def test_checkpoint_corrupt_error_message_contains_count_and_path(tmp_path: Path) -> None:
    """CheckpointCorruptError message must identify the first bad file and total count."""
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(
        root,
        {
            "x.py": "x\n",
            "y.py": "y\n",
        },
    )

    created = checkpoint_store.create_checkpoint(str(root))
    ckpt_id = created.checkpoint_id

    # Remove both blobs to trigger a multi-file corrupt report.
    snap = checkpoint_store._snapshot_path(root, ckpt_id)
    (snap / "x.py").unlink()
    (snap / "y.py").unlink()

    with pytest.raises(CheckpointCorruptError) as exc_info:
        checkpoint_store.undo_checkpoint(ckpt_id, str(root))

    err = exc_info.value
    msg = str(err)
    # Both files should appear in missing_files.
    assert len(err.missing_files) == 2
    # The count must be in the message.
    assert "2 snapshot file" in msg
    # Must name the first missing entry.
    assert err.missing_files[0] in msg
    # No raw OS errors.
    assert "[WinError" not in msg
    assert "[Errno" not in msg


@requires_checkpoint_creation
def test_checkpoint_corrupt_error_missing_files_attribute_populated(tmp_path: Path) -> None:
    """CheckpointCorruptError.missing_files must be a non-empty list of rel paths."""
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"lib.py": "lib\n"})

    created = checkpoint_store.create_checkpoint(str(root))
    ckpt_id = created.checkpoint_id

    (checkpoint_store._snapshot_path(root, ckpt_id) / "lib.py").unlink()

    with pytest.raises(CheckpointCorruptError) as exc_info:
        checkpoint_store.undo_checkpoint(ckpt_id, str(root))

    err = exc_info.value
    assert isinstance(err.missing_files, list)
    assert len(err.missing_files) >= 1
    assert all(isinstance(f, str) for f in err.missing_files)


# ---------------------------------------------------------------------------
# (#297) Undo must never destroy a file it cannot revert
#
# The commit phase is only crash-safe because every destructive step first records the bytes it
# is about to destroy; the revert path restores from that record and nothing else. A file whose
# read fails has no record, so unlinking it is irreversible -- the one outcome undo exists to
# prevent. Before #297 the read failure set `removed_bytes = None` and the unlink proceeded.
# ---------------------------------------------------------------------------


def _read_bytes_raiser(canary_name: str, pristine):
    """A `Path.read_bytes` that fails for ONE filename, delegating the rest to the real one.

    Scoped deliberately: a blanket raiser would also break the snapshot machinery and the undo
    would abort for an unrelated reason, so the test would pass without proving anything.
    """

    def fake(self, *args, **kwargs):
        if self.name == canary_name:
            raise PermissionError(13, "Permission denied", str(self))
        return pristine(self, *args, **kwargs)

    return fake


@requires_checkpoint_creation
def test_undo_refuses_to_delete_an_unreadable_extra_file(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"src/alpha.py": "alpha-original\n"})
    created = checkpoint_store.create_checkpoint(str(root))

    # `extra.py` postdates the checkpoint, so undo's job is to delete it.
    extra = root / "src" / "extra.py"
    extra.write_text("extra-content\n", encoding="utf-8")

    # CONTROL: unpatched, undo really does remove it and succeeds. Without this arm, an undo
    # that failed for any unrelated reason would satisfy the treatment assertions below.
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert not extra.exists(), "premise: undo must genuinely delete this file when it can read it"

    extra.write_text("extra-content\n", encoding="utf-8")
    monkeypatch.setattr(Path, "read_bytes", _read_bytes_raiser("extra.py", Path.read_bytes))

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError) as caught:
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))

    assert caught.value.path.endswith("extra.py")
    monkeypatch.undo()
    assert extra.exists(), "the file undo could not revert must still be on disk"
    assert extra.read_text(encoding="utf-8") == "extra-content\n", "and unmodified"


@requires_checkpoint_creation
def test_undo_rolls_back_an_already_applied_removal_when_a_later_file_is_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    """The abort message promises "changes already applied have been rolled back". Test it.

    Removals iterate `reverse=True`, so `extra_z.py` is unlinked (and recorded) BEFORE
    `extra_a.py` is reached and fails. That ordering is what makes this exercise the revert
    path rather than just the abort.
    """
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"src/alpha.py": "alpha-original\n"})
    created = checkpoint_store.create_checkpoint(str(root))

    (root / "src" / "extra_a.py").write_text("a-content\n", encoding="utf-8")
    (root / "src" / "extra_z.py").write_text("z-content\n", encoding="utf-8")

    monkeypatch.setattr(Path, "read_bytes", _read_bytes_raiser("extra_a.py", Path.read_bytes))
    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError):
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    monkeypatch.undo()

    z_path = root / "src" / "extra_z.py"
    assert z_path.exists(), (
        "extra_z.py was unlinked before the abort; the revert must have recreated it, or undo "
        "destroyed a file while failing"
    )
    assert z_path.read_text(encoding="utf-8") == "z-content\n", "recreated with its real content"
    assert (root / "src" / "extra_a.py").exists()


# (#298) A corrupt checkpoint must not be reported as a missing one
# ---------------------------------------------------------------------------


@requires_checkpoint_creation
def test_corrupt_checkpoint_reports_its_own_error_code_not_not_found(tmp_path: Path) -> None:
    """The record was FOUND; its snapshot is unusable. Those are different problems.

    Reported as `checkpoint_not_found`, the reader goes looking for a checkpoint that is sitting
    right there and never learns the only fact that matters -- the snapshot cannot restore the
    tree. This file's own docstring at the H2 regression describes that mislabel as the symptom
    of the OLD buggy shape.
    """
    import json

    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"src/alpha.py": "alpha\n"})
    created = checkpoint_store.create_checkpoint(str(root))

    # CONTROL: a genuinely absent checkpoint must STILL report checkpoint_not_found. Without this
    # arm the fix could rename every failure and the treatment below would still pass.
    missing = CliRunner().invoke(
        app, ["checkpoint", "undo", "ckpt-does-not-exist", str(root), "--json"]
    )
    assert missing.exit_code == 1
    assert json.loads(missing.stdout)["error"] == "checkpoint_not_found"

    # TREATMENT: delete a snapshot blob so the pre-flight raises CheckpointCorruptError.
    snapshot_files = sorted((root / ".tensor-grep").rglob("alpha.py"))
    assert snapshot_files, "premise: the snapshot blob must exist before we delete it"
    snapshot_files[0].unlink()

    result = CliRunner().invoke(
        app, ["checkpoint", "undo", created.checkpoint_id, str(root), "--json"]
    )
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["error"] == "checkpoint_corrupt", (
        "a corrupt snapshot must not masquerade as a missing checkpoint"
    )
    assert payload["ok"] is False


@pytest.mark.parametrize("prior", [b"current user work", b"", None])
@requires_checkpoint_creation
def test_undo_publication_failure_recovers_current_target(tmp_path, monkeypatch, prior):
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"a.py": "snapshot"})
    created = checkpoint_store.create_checkpoint(str(root))
    target = root / "a.py"
    if prior is None:
        target.unlink()
    else:
        target.write_bytes(prior)
    publish = checkpoint_store.publish_restored_file
    failure = OSError("commit partial copy")
    reached = []

    def fail_after_publish(root_arg, path, *args, **kwargs):
        if Path(path) == target:
            publish(root_arg, path, *args, **kwargs)
            reached.append(target)
            raise failure
        return publish(root_arg, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", fail_after_publish)
    with pytest.raises(OSError) as caught:
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert caught.value is failure
    assert reached == [target]
    if prior is None:
        assert not target.exists()
    else:
        assert target.read_bytes() == prior


@requires_checkpoint_creation
def test_undo_success_preserves_snapshot_metadata(tmp_path):
    import os

    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"a.py": "snapshot"})
    target = root / "a.py"
    os.utime(target, ns=(1_600_000_000_000_000_000,) * 2)
    created = checkpoint_store.create_checkpoint(str(root))
    snapshot = checkpoint_store._snapshot_path(root, created.checkpoint_id) / "a.py"
    target.write_bytes(b"current")
    (root / "extra.py").write_bytes(b"extra")
    result = checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert target.read_bytes() == b"snapshot"
    assert not (root / "extra.py").exists()
    assert result.restored_files == 1
    assert result.removed_paths == 1
    assert target.stat().st_mtime_ns == snapshot.stat().st_mtime_ns
    assert target.stat().st_mode == snapshot.stat().st_mode


@requires_checkpoint_creation
def test_undo_metadata_preparation_failure_recovers_bytes(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"a.py": "snapshot"})
    created = checkpoint_store.create_checkpoint(str(root))
    target = root / "a.py"
    target.write_bytes(b"current")
    utime = checkpoint_store.os.utime
    failure = OSError("commit metadata copy")
    reached = []

    def fail_metadata(path, *args, **kwargs):
        if isinstance(path, int) or (isinstance(path, Path) and path.parent == target.parent):
            if not reached:
                reached.append(target.read_bytes())
                raise failure
        return utime(path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store.os, "utime", fail_metadata)
    with pytest.raises(OSError) as caught:
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert caught.value is failure
    assert reached == [b"current"]
    assert target.read_bytes() == b"current"


@pytest.mark.parametrize("first_absent", [False, True])
@pytest.mark.parametrize("cleanup_fails", [False, True])
@requires_checkpoint_creation
def test_undo_later_publication_failure_recovers_prior_mutations(
    tmp_path, monkeypatch, first_absent, cleanup_fails
):
    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"a.py": "snapshot a", "b.py": "snapshot b"})
    created = checkpoint_store.create_checkpoint(str(root))
    first, later, extra = (root / name for name in ("a.py", "b.py", "extra.py"))
    if first_absent:
        first.unlink()
    else:
        first.write_bytes(b"current a")
    if cleanup_fails:
        later.unlink()
    else:
        later.write_bytes(b"current b")
    extra.write_bytes(b"extra")
    publish = checkpoint_store.publish_restored_file
    failure = OSError("later publication failure")
    reached = []
    cleanup_attempts = []

    def fail_later_after_publish(root_arg, path, *args, **kwargs):
        path = Path(path)
        if path in (first, later):
            reached.append(path)
            assert not extra.exists()
            if path == later:
                assert first.read_bytes() == b"snapshot a"
                publish(root_arg, path, *args, **kwargs)
                raise failure
        return publish(root_arg, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", fail_later_after_publish)
    if cleanup_fails:
        from tensor_grep.cli import checkpoint_undo_io

        unlink_with_pinned_parent = checkpoint_undo_io.unlink_with_pinned_parent

        def fail_cleanup(root_arg, path, *args, **kwargs):
            if Path(path) == later:
                cleanup_attempts.append(Path(path))
                raise OSError("cleanup unavailable")
            return unlink_with_pinned_parent(root_arg, path, *args, **kwargs)

        monkeypatch.setattr(checkpoint_undo_io, "unlink_with_pinned_parent", fail_cleanup)

    if cleanup_fails:
        with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError) as caught:
            checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
        assert caught.value.__cause__ is failure
    else:
        with pytest.raises(OSError) as caught:
            checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
        assert caught.value is failure
    assert reached == [first, later]
    assert extra.read_bytes() == b"extra"
    if first_absent:
        assert not first.exists()
    else:
        assert first.read_bytes() == b"current a"
    if cleanup_fails:
        assert cleanup_attempts == [later]
        assert later.read_bytes() == b"snapshot b"
    else:
        assert later.read_bytes() == b"current b"


@pytest.mark.parametrize("replace_after_publish", [False, True])
@requires_checkpoint_creation
def test_undo_rollback_refuses_reused_published_identity(
    tmp_path, monkeypatch, replace_after_publish, request
):
    import os

    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"a.py": "snapshot a", "b.py": "snapshot b"})
    created = checkpoint_store.create_checkpoint(str(root))
    first, later = root / "a.py", root / "b.py"
    first.write_bytes(b"current a")
    later.write_bytes(b"current b")
    replacement = tmp_path / "unrelated replacement"
    replacement_descriptor = None
    if os.name == "nt":
        from tensor_grep.io import windows_publication

        replacement_descriptor = windows_publication.open_temporary(replacement)
        with os.fdopen(replacement_descriptor, "wb", closefd=False) as stream:
            stream.write(b"UNRELATED_SENTINEL")
            stream.flush()
        os.fsync(replacement_descriptor)
        replacement_info = os.fstat(replacement_descriptor)

        def close_replacement() -> None:
            if replacement_descriptor is not None:
                os.close(replacement_descriptor)

        request.addfinalizer(close_replacement)
    else:
        replacement.write_bytes(b"UNRELATED_SENTINEL")
        replacement_info = replacement.stat()
    publish = checkpoint_store.publish_restored_file
    failure = OSError("later publication failure")
    first_published = False

    def replace_after_first_publish(root_arg, path, *args, **kwargs):
        nonlocal first_published
        path = Path(path)
        if path == later:
            raise failure
        if path == first and not first_published:
            first_published = True
            if replace_after_publish:
                record_identity = kwargs["on_new_file_identity"]

                def record_reused_identity(identity):
                    # Model an inode number reused for the unrelated replacement deterministically.
                    if hasattr(identity, "_descriptor") and identity._descriptor is not None:
                        from tensor_grep.cli.checkpoint_undo_io import _PinnedFileIdentity

                        reused = _PinnedFileIdentity(
                            (replacement_info.st_dev, replacement_info.st_ino),
                            os.dup(identity._descriptor),
                        )
                    else:
                        reused = (replacement_info.st_dev, replacement_info.st_ino)
                    record_identity(reused)

                kwargs["on_new_file_identity"] = record_reused_identity
            publish(root_arg, path, *args, **kwargs)
            if replace_after_publish:
                if os.name == "nt":
                    windows_publication.replace_open(replacement_descriptor, first)
                else:
                    os.replace(replacement, first)
            return
        return publish(root_arg, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", replace_after_first_publish)

    if replace_after_publish:
        caught = None
        try:
            checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
        except Exception as error:
            caught = error
        if os.name == "nt":
            assert replacement_descriptor is not None
            os.close(replacement_descriptor)
            replacement_descriptor = None
        assert first.read_bytes() == b"UNRELATED_SENTINEL"
        assert isinstance(caught, checkpoint_store.CheckpointUndoUnsafeError)
    else:
        with pytest.raises(OSError, match="later publication failure"):
            checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
        assert first.read_bytes() == b"current a"


@requires_checkpoint_creation
def test_undo_callback_failure_after_publish_does_not_reuse_prior_identity(
    tmp_path, monkeypatch, request
):
    import os

    from tensor_grep.io import confined

    root = tmp_path / "repo"
    root.mkdir()
    _make_project(root, {"a.py": "snapshot a", "b.py": "snapshot b"})
    created = checkpoint_store.create_checkpoint(str(root))
    first, later = root / "a.py", root / "b.py"
    first.write_bytes(b"current a")
    later.write_bytes(b"current b")
    prior_info = first.stat()
    replacement = tmp_path / "unrelated replacement"
    replacement_descriptor = None
    if os.name == "nt":
        from tensor_grep.io import windows_publication

        replacement_descriptor = windows_publication.open_temporary(replacement)
        with os.fdopen(replacement_descriptor, "wb", closefd=False) as stream:
            stream.write(b"UNRELATED_SENTINEL")
            stream.flush()
        os.fsync(replacement_descriptor)

        def close_replacement() -> None:
            if replacement_descriptor is not None:
                os.close(replacement_descriptor)

        request.addfinalizer(close_replacement)
    else:
        replacement.write_bytes(b"UNRELATED_SENTINEL")

    publish = checkpoint_store.publish_restored_file
    original_file_identity = confined._file_identity
    spoof_reused_identity = False

    def report_reused_prior_identity(path):
        identity = original_file_identity(path)
        if spoof_reused_identity and Path(path) == first:
            return (prior_info.st_dev, prior_info.st_ino, identity[2], identity[3])
        return identity

    failure = OSError("injected post-publication identity callback failure")
    first_published = False

    def fail_after_first_publish(root_arg, path, *args, **kwargs):
        nonlocal first_published, spoof_reused_identity
        path = Path(path)
        if path == later:
            raise OSError("later publication failure")
        if path == first and not first_published:
            first_published = True

            def fail_after_pin(_identity):
                raise failure

            kwargs["on_new_file_identity"] = fail_after_pin
            try:
                publish(root_arg, path, *args, **kwargs)
            except OSError as error:
                if error is failure:
                    if os.name == "nt":
                        windows_publication.replace_open(replacement_descriptor, first)
                    else:
                        os.replace(replacement, first)
                    spoof_reused_identity = True
                    monkeypatch.setattr(confined, "_file_identity", report_reused_prior_identity)
                raise
            return
        return publish(root_arg, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", fail_after_first_publish)

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError) as caught:
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))

    if os.name == "nt":
        assert replacement_descriptor is not None
        os.close(replacement_descriptor)
        replacement_descriptor = None
    assert caught.value.path == str(first)
    assert spoof_reused_identity, repr(caught.value.__cause__)
    assert confined._file_identity(first)[:2] == (prior_info.st_dev, prior_info.st_ino)
    assert first.read_bytes() == b"UNRELATED_SENTINEL"
    assert later.read_bytes() == b"current b"


@requires_checkpoint_creation
def test_checkpoint_excludes_tg_cache_from_snapshot_and_undo_divergence(tmp_path: Path) -> None:
    import os
    import time

    root = tmp_path / "repo"
    root.mkdir()
    _make_project(
        root,
        {
            "src/app.py": "print('ok')\n",
            ".tg_cache/symbols_v1/metadata.sqlite3": "sqlite-bytes",
            ".tg_cache/symbols_v1/metadata.sqlite3.lock": "lock",
        },
    )

    created = checkpoint_store.create_checkpoint(str(root))
    assert created.file_count == 1
    snapshot_dir = root / ".tensor-grep" / "checkpoints" / created.checkpoint_id / "snapshot"
    assert not (snapshot_dir / ".tg_cache").exists()

    cache_db = root / ".tg_cache" / "symbols_v1" / "metadata.sqlite3"
    cache_db.write_text("sqlite-mutated", encoding="utf-8")
    future = time.time() + 10
    os.utime(cache_db, (future, future))

    undone = checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert undone.diverged_paths == []
    assert cache_db.read_text(encoding="utf-8") == "sqlite-mutated"


@requires_checkpoint_creation
def test_git_checkpoint_excludes_unignored_tg_cache_from_snapshot_and_undo(tmp_path: Path) -> None:
    import os
    import subprocess
    import time

    root = tmp_path / "git-repo"
    root.mkdir()
    _make_project(
        root,
        {
            "src/app.py": "print('ok')\n",
            ".tg_cache/symbols_v1/metadata.sqlite3": "sqlite-bytes",
            ".tg_cache/symbols_v1/metadata.sqlite3.lock": "lock",
        },
    )
    subprocess.run(["git", "-C", str(root), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(root), "add", "src/app.py"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    created = checkpoint_store.create_checkpoint(str(root))
    assert created.mode == "git-worktree-snapshot"
    assert created.file_count == 1
    snapshot_dir = root / ".tensor-grep" / "checkpoints" / created.checkpoint_id / "snapshot"
    assert not (snapshot_dir / ".tg_cache").exists()

    cache_db = root / ".tg_cache" / "symbols_v1" / "metadata.sqlite3"
    cache_db.write_text("sqlite-mutated", encoding="utf-8")
    future = time.time() + 10
    os.utime(cache_db, (future, future))

    undone = checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert undone.diverged_paths == []
    assert cache_db.read_text(encoding="utf-8") == "sqlite-mutated"


@requires_checkpoint_creation
def test_filesystem_checkpoint_create_aborts_on_unreadable_subdir_preventing_undo_data_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C4-F1: create_checkpoint must fail closed when os.walk hits an unreadable subdirectory."""
    import os

    root = tmp_path / "non-git-repo"
    root.mkdir()
    _make_project(
        root,
        {
            "a.py": "a-original\n",
            "sub/b.py": "b-original\n",
        },
    )

    unreadable_dir = root / "sub"
    real_scandir = os.scandir

    def _scandir_fail_on_sub(path: str | os.PathLike[str] = ".") -> object:
        if Path(path) == unreadable_dir:
            raise PermissionError(13, "Permission denied", str(unreadable_dir))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _scandir_fail_on_sub)

    with pytest.raises(PermissionError):
        checkpoint_store.create_checkpoint(str(root))

    assert not (root / ".tensor-grep" / "checkpoints").exists()
    assert checkpoint_store.list_checkpoints(str(root)) == []
    assert (root / "sub" / "b.py").read_text(encoding="utf-8") == "b-original\n"


@requires_checkpoint_creation
def test_filesystem_checkpoint_undo_aborts_before_mutation_on_unreadable_subdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C4-F1: undo_checkpoint must fail closed before staging or mutating on unreadable dirs."""
    import os

    root = tmp_path / "non-git-repo"
    root.mkdir()
    _make_project(
        root,
        {
            "a.py": "a-original\n",
            "sub/b.py": "b-original\n",
        },
    )

    created = checkpoint_store.create_checkpoint(str(root))
    (root / "a.py").write_text("a-MODIFIED\n", encoding="utf-8")

    unreadable_dir = root / "sub"
    real_scandir = os.scandir

    def _scandir_fail_on_sub(path: str | os.PathLike[str] = ".") -> object:
        if Path(path) == unreadable_dir:
            raise PermissionError(13, "Permission denied", str(unreadable_dir))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _scandir_fail_on_sub)

    with pytest.raises(PermissionError):
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))

    assert (root / "a.py").read_text(encoding="utf-8") == "a-MODIFIED\n"
    assert (root / "sub" / "b.py").read_text(encoding="utf-8") == "b-original\n"


@requires_checkpoint_creation
def test_filesystem_checkpoint_prunes_unreadable_ignored_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignored snapshot dirs are pruned before os.walk descends, so unreadability there is ignored."""
    import os

    root = tmp_path / "non-git-repo"
    root.mkdir()
    _make_project(
        root,
        {
            "a.py": "a-original\n",
            "node_modules/pkg/index.js": "module.exports = 1;\n",
        },
    )

    ignored_dir = root / "node_modules"
    real_scandir = os.scandir

    def _scandir_fail_on_ignored(path: str | os.PathLike[str] = ".") -> object:
        if not isinstance(path, int) and Path(path) == ignored_dir:
            raise PermissionError(13, "Permission denied", str(ignored_dir))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", _scandir_fail_on_ignored)

    created = checkpoint_store.create_checkpoint(str(root))
    assert created.file_count == 1
    (root / "a.py").write_text("a-MODIFIED\n", encoding="utf-8")

    undone = checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert undone.restored_files == 1
    assert (root / "a.py").read_text(encoding="utf-8") == "a-original\n"
    assert (root / "node_modules" / "pkg" / "index.js").exists()


@requires_checkpoint_creation
def test_filesystem_checkpoint_create_and_undo_succeed_when_all_dirs_readable(
    tmp_path: Path,
) -> None:
    """Positive control: normal filesystem create + undo restores edits and deletes only new files."""
    root = tmp_path / "non-git-repo"
    root.mkdir()
    _make_project(
        root,
        {
            "a.py": "a-original\n",
            "sub/b.py": "b-original\n",
        },
    )

    created = checkpoint_store.create_checkpoint(str(root))
    assert created.mode == "filesystem-snapshot"
    assert created.file_count == 2

    (root / "a.py").write_text("a-MODIFIED\n", encoding="utf-8")
    extra = root / "sub" / "extra.py"
    extra.write_text("extra\n", encoding="utf-8")

    undone = checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert undone.restored_files == 2
    assert undone.removed_paths == 1
    assert (root / "a.py").read_text(encoding="utf-8") == "a-original\n"
    assert (root / "sub" / "b.py").read_text(encoding="utf-8") == "b-original\n"
    assert not extra.exists()
