"""Path-containment regression tests for the checkpoint rollback safety net.

These import ONLY ``checkpoint_store`` (no ``cli.main`` / rust_core), so they run
standalone and in CI. They guard against the S1 audit finding: ``undo_checkpoint``
restored ``metadata["entries"]`` keys by joining them to the checkpoint root with no
containment check, so a tampered metadata file with an absolute or ``..`` entry could
overwrite or delete files anywhere the process can write (arbitrary file write/delete,
reachable from the MCP ``tg_checkpoint_undo`` tool, CLI ``tg checkpoint undo``, and
policy rollback).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tensor_grep.cli import checkpoint_store
from tests.helpers.checkpoint_creation import requires_checkpoint_creation


def _write_metadata(root: Path, checkpoint_id: str, entries: dict[str, bool]) -> None:
    meta_path = checkpoint_store._metadata_path(root, checkpoint_id)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": checkpoint_store._CHECKPOINT_VERSION,
        "checkpoint_id": checkpoint_id,
        "mode": "filesystem-snapshot",
        "root": str(root),
        "scope": "tree",
        "original_path": str(root),
        "created_at": "2026-01-01T00:00:00+00:00",
        "file_count": len(entries),
        "entries": entries,
        "active": True,
    }
    meta_path.write_text(json.dumps(payload), encoding="utf-8")


@requires_checkpoint_creation
def test_undo_restores_in_root_file_roundtrip(tmp_path: Path) -> None:
    """Baseline: a normal create→modify→undo restores the original content."""
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "pkg" / "mod.py"
    target.parent.mkdir(parents=True)
    target.write_text("original\n", encoding="utf-8")

    created = checkpoint_store.create_checkpoint(str(root))
    target.write_text("MUTATED\n", encoding="utf-8")

    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert target.read_text(encoding="utf-8") == "original\n"


@pytest.mark.parametrize(
    "evil_rel",
    [
        "../escape_relative.txt",
        "../../escape_two_levels.txt",
        "pkg/../../escape_via_subdir.txt",
    ],
)
def test_undo_refuses_parent_traversal_entries(tmp_path: Path, evil_rel: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = (root / evil_rel).resolve()
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("DO NOT TOUCH\n", encoding="utf-8")

    checkpoint_id = "ckpt-evil-relative"
    snapshot_dir = checkpoint_store._snapshot_path(root, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    # A snapshot blob the attacker would want copied over `outside`.
    (snapshot_dir / "payload").write_text("ATTACKER CONTENT\n", encoding="utf-8")
    _write_metadata(root, checkpoint_id, {evil_rel: True})

    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    # The out-of-root file must be untouched.
    assert outside.read_text(encoding="utf-8") == "DO NOT TOUCH\n"


def test_undo_refuses_absolute_entries(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("SECRET\n", encoding="utf-8")

    checkpoint_id = "ckpt-evil-absolute"
    snapshot_dir = checkpoint_store._snapshot_path(root, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    # Absolute entry marked as deleted → undo would unlink the victim outright.
    _write_metadata(root, checkpoint_id, {str(victim): False})

    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert victim.exists()
    assert victim.read_text(encoding="utf-8") == "SECRET\n"


@pytest.mark.parametrize(
    "evil_id",
    ["../escape", "../../escape", "sub/../../escape", ".."],
)
def test_checkpoint_dir_refuses_traversal_id(tmp_path: Path, evil_id: str) -> None:
    """Audit HIGH: checkpoint_id itself (not just entry keys) was joined to the store
    with no validation, so an absolute/`..` id escaped the checkpoint store."""
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(ValueError):
        checkpoint_store._checkpoint_dir(root, evil_id)


def test_load_metadata_refuses_traversal_to_external_file(tmp_path: Path) -> None:
    """Audit HIGH: an unvalidated checkpoint_id let load_checkpoint_metadata read a
    metadata.json OUTSIDE the checkpoint store (arbitrary metadata disclosure)."""
    root = tmp_path / "repo"
    root.mkdir()
    external = tmp_path / "external_store"
    external.mkdir()
    (external / "metadata.json").write_text(json.dumps({"secret": "leak"}), encoding="utf-8")

    storage = checkpoint_store._checkpoint_storage_dir(root)
    evil_id = os.path.relpath(external, storage)  # ..(/..)+/external_store
    with pytest.raises(ValueError):
        checkpoint_store.load_checkpoint_metadata(evil_id, str(root))


def test_undo_refuses_traversal_checkpoint_id(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint("../../evil-ckpt", str(root))


@requires_checkpoint_creation
def test_create_checkpoint_does_not_disclose_symlink_target(tmp_path: Path) -> None:
    """Audit HIGH: create_checkpoint followed symlinks, copying the CONTENT of a file OUTSIDE
    the checkpoint root into the snapshot (out-of-root disclosure, and it could re-materialize
    into the tree on undo). Symlinks must not be followed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "real.py").write_text("in-repo content\n", encoding="utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-OUT-OF-ROOT\n", encoding="utf-8")
    try:
        (repo / "link.txt").symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    created = checkpoint_store.create_checkpoint(str(repo))
    snapshot = checkpoint_store._snapshot_path(repo, created.checkpoint_id)

    # No snapshotted regular file may contain the out-of-root secret content.
    for path in snapshot.rglob("*"):
        if path.is_file() and not path.is_symlink():
            assert "SECRET-OUT-OF-ROOT" not in path.read_text(encoding="utf-8", errors="ignore")


def _write_rust_format_metadata(repo: Path, checkpoint_id: str, entries: dict[str, bool]) -> None:
    """Write a checkpoint metadata.json in the RUST create path's exact wire format.

    The native `create_checkpoint` (rust_core/src/main.rs `CheckpointMetadata`) serializes only
    {version, checkpoint_id, mode, root, scope, original_path, created_at, file_count, entries}
    -- it does NOT emit the Python-only ``active`` / ``skipped_nested_repos`` fields that
    ``checkpoint_store._write_checkpoint_metadata`` adds. Writing the leaner Rust shape here makes
    these tests double as a cross-language contract guard: they fail if ``undo_checkpoint`` ever
    starts requiring a Python-only metadata field a Rust-created checkpoint never wrote.
    """
    meta_path = checkpoint_store._metadata_path(repo, checkpoint_id)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": checkpoint_store._CHECKPOINT_VERSION,
        "checkpoint_id": checkpoint_id,
        "mode": "filesystem-snapshot",
        "root": str(repo),
        "scope": "tree",
        "original_path": str(repo),
        "created_at": "2026-01-01T00:00:00+00:00",
        "file_count": len(entries),
        "entries": entries,
    }
    meta_path.write_text(json.dumps(payload), encoding="utf-8")


def test_rust_created_out_of_root_symlink_checkpoint_fails_closed_on_undo(tmp_path: Path) -> None:
    """audit #178 F1: pin the Python-undo half of the Rust-create -> Python-undo contract for an
    OUT-OF-ROOT symlink.

    The fixed Rust create path (`tg run/rewrite --apply --checkpoint`, main.rs
    `copy_checkpoint_entry`) now stores a tracked out-of-root symlink AS a symlink in the
    snapshot instead of following it and baking the target's bytes in -- proved on the create
    side by rust_core test ``test_create_checkpoint_does_not_disclose_symlink_target``. This test
    reproduces exactly that snapshot state (an out-of-root symlink stored as a symlink, plus a
    metadata.json in Rust's wire format) and pins the OTHER half: ``undo_checkpoint`` must FAIL
    CLOSED -- undo's read-only pre-flight ``_resolve_within_root`` (checkpoint_store.py:124-139,
    called at :1232-1235) resolves the stored snapshot symlink and refuses it (ValueError)
    because its target escapes the snapshot root, BEFORE mutating a single working-tree file. So
    the out-of-root target's content is never materialized into the repo and the working tree is
    left completely intact (fail-closed-but-not-restorable -- the accurate round-trip contract).
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    keep = repo / "keep.py"
    keep.write_text("original in-repo content\n", encoding="utf-8")

    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET-OUT-OF-ROOT\n", encoding="utf-8")

    checkpoint_id = "ckpt-20260101000000-deadbeef"
    snapshot_dir = checkpoint_store._snapshot_path(repo, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (snapshot_dir / "keep.py").write_text("original in-repo content\n", encoding="utf-8")

    # Mirror the Rust create path: the tracked symlink is stored AS a symlink pointing at its
    # original out-of-root target -- never the target's bytes.
    try:
        (snapshot_dir / "link.txt").symlink_to(secret)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    _write_rust_format_metadata(repo, checkpoint_id, {"keep.py": True, "link.txt": True})

    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(repo))

    # Fail-closed: the out-of-root target is untouched and its content was NOT written anywhere
    # into the working tree, and the pre-existing in-repo file is unchanged.
    assert secret.read_text(encoding="utf-8") == "SECRET-OUT-OF-ROOT\n"
    assert keep.read_text(encoding="utf-8") == "original in-repo content\n"
    for path in repo.rglob("*"):
        if (
            path.is_file()
            and not path.is_symlink()
            and checkpoint_store._CHECKPOINT_DIRNAME not in path.parts
        ):
            assert "SECRET-OUT-OF-ROOT" not in path.read_text(encoding="utf-8", errors="ignore")


def test_rust_created_in_root_dangling_symlink_checkpoint_restores_on_undo(tmp_path: Path) -> None:
    """C6-01: a tracked in-root DANGLING symlink captured via the Rust create path must
    restore identically as a dangling symlink on undo (keeping out-of-root symlinks fail-closed)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    keep = repo / "keep.py"
    keep.write_text("original in-repo content\n", encoding="utf-8")

    checkpoint_id = "ckpt-20260101000000-feedface"
    snapshot_dir = checkpoint_store._snapshot_path(repo, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (snapshot_dir / "keep.py").write_text("original in-repo content\n", encoding="utf-8")

    # An in-root RELATIVE symlink whose target does not exist in the snapshot (dangling).
    try:
        (snapshot_dir / "link.txt").symlink_to("missing_sibling")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    _write_rust_format_metadata(repo, checkpoint_id, {"keep.py": True, "link.txt": True})

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(repo))
    restored_link = repo / "link.txt"
    assert result.restored_files == 1  # keep.py is unchanged
    assert restored_link.is_symlink()
    assert os.readlink(restored_link) == "missing_sibling"
    assert not restored_link.exists()
    assert keep.read_text(encoding="utf-8") == "original in-repo content\n"


@requires_checkpoint_creation
def test_create_checkpoint_prunes_to_retention_cap(tmp_path: Path, monkeypatch) -> None:
    """Round-4 DoS: the checkpoint store had no retention cap, so every `tg checkpoint create`
    copied the whole scope into a new snapshot dir with unbounded disk growth. Bound the index to
    TG_CHECKPOINT_MAX while retaining older directories whose cleanup ownership is unknown."""
    monkeypatch.setenv("TG_CHECKPOINT_MAX", "3")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "f.py").write_text("x\n", encoding="utf-8")

    ids: list[str] = []
    for i in range(6):
        (root / "f.py").write_text(f"x{i}\n", encoding="utf-8")
        ids.append(checkpoint_store.create_checkpoint(str(root)).checkpoint_id)

    records = checkpoint_store._load_index(root)
    assert len(records) == 3, "index must be bounded to TG_CHECKPOINT_MAX"
    assert {r.checkpoint_id for r in records} == set(ids[-3:]), "keep the 3 newest"

    for dropped in ids[:-3]:
        assert checkpoint_store._checkpoint_dir(root, dropped).exists()  # unowned bytes retained
    for kept in ids[-3:]:
        assert checkpoint_store._checkpoint_dir(root, kept).exists()


@requires_checkpoint_creation
def test_retention_prunes_forged_id_but_preserves_unowned_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A tampered index cannot authorize deletion of a valid-shaped child directory."""
    monkeypatch.setenv("TG_CHECKPOINT_MAX", "1")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "sample.py").write_text("current = 2\n", encoding="utf-8")

    forged_id = "ckpt-20260101000000-feedface"
    forged_dir = checkpoint_store._checkpoint_dir(root, forged_id)
    forged_snapshot = forged_dir / "snapshot"
    forged_snapshot.mkdir(parents=True)
    (forged_snapshot / "sample.py").write_text("old = 1\n", encoding="utf-8")
    _write_metadata(root, forged_id, {"sample.py": True})
    metadata_before = checkpoint_store._metadata_path(root, forged_id).read_bytes()
    sentinel = forged_dir / "user-data.bin"
    sentinel.write_bytes(b"unowned sentinel must survive retention\n")
    checkpoint_store._write_index(
        root,
        [
            checkpoint_store.CheckpointRecord(
                version=checkpoint_store._CHECKPOINT_VERSION,
                checkpoint_id=forged_id,
                mode="filesystem-snapshot",
                root=str(root),
                created_at="2000-01-01T00:00:00+00:00",
                file_count=1,
            )
        ],
    )

    created = checkpoint_store.create_checkpoint(str(root))

    records = checkpoint_store._load_index(root)
    assert [record.checkpoint_id for record in records] == [created.checkpoint_id]
    assert forged_dir.is_dir()
    assert sentinel.read_bytes() == b"unowned sentinel must survive retention\n"
    assert checkpoint_store._metadata_path(root, forged_id).read_bytes() == metadata_before
    assert "directories are retained because the shared index cannot prove cleanup ownership" in (
        caplog.text
    )


def test_select_retained_checkpoints_prunes_by_created_at_not_insert_position(
    tmp_path: Path,
) -> None:
    """M8: created_at is stamped BEFORE the caller acquires index_lock, so concurrent
    writers can insert out of created_at order. Retention selection must sort by
    created_at (newest first) before slicing, not trust list position -- otherwise it can
    drop a genuinely NEWER checkpoint (the `checkpoint undo` safety net) and keep an older
    one."""
    root = tmp_path / "repo"
    root.mkdir()

    # Deliberately out-of-order: position 0 is the OLDEST record (as if its writer won the
    # lock-acquisition race despite being stamped first), positions 1/2 are progressively
    # newer -- mirroring a concurrent-insert race where lock-arrival order != created_at
    # order.
    records = [
        checkpoint_store.CheckpointRecord(
            version=checkpoint_store._CHECKPOINT_VERSION,
            checkpoint_id="oldest",
            mode="filesystem-snapshot",
            root=str(root),
            created_at="2026-01-01T00:00:00+00:00",
            file_count=1,
        ),
        checkpoint_store.CheckpointRecord(
            version=checkpoint_store._CHECKPOINT_VERSION,
            checkpoint_id="newest",
            mode="filesystem-snapshot",
            root=str(root),
            created_at="2026-01-03T00:00:00+00:00",
            file_count=1,
        ),
        checkpoint_store.CheckpointRecord(
            version=checkpoint_store._CHECKPOINT_VERSION,
            checkpoint_id="middle",
            mode="filesystem-snapshot",
            root=str(root),
            created_at="2026-01-02T00:00:00+00:00",
            file_count=1,
        ),
    ]

    retained, _dirs_to_delete = checkpoint_store._select_retained_checkpoints(
        root, records, max_records=2
    )

    assert _dirs_to_delete == []
    retained_ids = {record.checkpoint_id for record in retained}
    # Position-based (buggy) pruning would keep {"oldest", "newest"} (records[:2]).
    # created_at-based (fixed) pruning must keep the two NEWEST: {"newest", "middle"}.
    assert retained_ids == {"newest", "middle"}
    assert "oldest" not in retained_ids


# ---------------------------------------------------------------------------
# H3: snapshot SOURCE containment (symlinked/junctioned ancestor directory)
# ---------------------------------------------------------------------------
#
# S1 (above) confines the undo TARGET (`root / rel_path`) via `_resolve_within_root`.
# The snapshot SOURCE composition (`snapshot_dir / rel_path`) had no equivalent guard:
# `shutil.copy2(source, ..., follow_symlinks=False)` only refuses a symlink at the FINAL
# path component. A snapshot tree whose ANCESTOR directory is a symlink (or, on Windows, a
# directory junction) pointing outside the snapshot is transparently traversed by the OS --
# `tg checkpoint undo` then reads host-file content THROUGH the link and copies it into an
# otherwise validly-confined working-tree target: arbitrary-file-read-into-working-tree. A
# malicious repo can ship a pre-crafted `.tensor-grep/checkpoints/<id>/` (metadata.json +
# a snapshot tree with a symlinked ancestor) that a victim's `tg checkpoint undo <id>`
# then reads through.


def test_undo_refuses_source_with_symlinked_ancestor_directory(tmp_path: Path) -> None:
    """A symlinked ANCESTOR dir inside the snapshot tree must be refused, not traversed."""
    root = tmp_path / "repo"
    root.mkdir()

    outside = tmp_path / "outside_secret_dir"
    outside.mkdir()
    (outside / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")

    checkpoint_id = "ckpt-evil-ancestor-symlink"
    snapshot_dir = checkpoint_store._snapshot_path(root, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    evil_ancestor = snapshot_dir / "subdir"
    try:
        evil_ancestor.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    # `subdir/id_rsa` is itself a perfectly ordinary, non-traversal, in-root TARGET path --
    # S1's target containment alone has nothing to object to here.
    _write_metadata(root, checkpoint_id, {"subdir/id_rsa": True})

    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    # The host secret must never have been copied into the working tree.
    leaked_target = root / "subdir" / "id_rsa"
    assert not leaked_target.exists(), "host file content was copied into the working tree"


def test_undo_refuses_source_with_junctioned_ancestor_directory(tmp_path: Path) -> None:
    """Windows variant: a directory JUNCTION as the snapshot ancestor.

    Junctions are the more realistic Windows attack surface than symlinks: creating one
    needs no elevated privilege / Developer Mode (unlike `CreateSymbolicLink`), so this
    works for any local attacker on any Windows box. `Path.resolve()` follows a junction
    exactly like a symlink (both are NTFS reparse points resolved the same way by
    `GetFinalPathNameByHandle`), but `Path.is_symlink()` returns False for a junction -- so
    any guard that only checked `is_symlink()` on an ancestor would silently miss this.
    Proves the fix (`_resolve_within_root` via `Path.resolve()`) catches both mechanisms.
    """
    if os.name != "nt":
        pytest.skip("junctions are a Windows-only reparse-point mechanism")

    root = tmp_path / "repo"
    root.mkdir()

    outside = tmp_path / "outside_secret_dir"
    outside.mkdir()
    (outside / "id_rsa").write_text("SECRET-VIA-JUNCTION\n", encoding="utf-8")

    checkpoint_id = "ckpt-evil-junction"
    snapshot_dir = checkpoint_store._snapshot_path(root, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    evil_ancestor = snapshot_dir / "subdir"

    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(evil_ancestor), str(outside)],
        check=True,
        capture_output=True,
    )
    assert not evil_ancestor.is_symlink(), "sanity: a junction must NOT read as is_symlink()"

    _write_metadata(root, checkpoint_id, {"subdir/id_rsa": True})

    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    leaked_target = root / "subdir" / "id_rsa"
    assert not leaked_target.exists(), (
        "host file content was copied into the working tree via a junction"
    )


def test_undo_refuses_source_escape_without_touching_other_valid_entries(tmp_path: Path) -> None:
    """A malicious entry must abort the WHOLE undo before mutating any file -- including
    other, perfectly legitimate entries in the same checkpoint (matches the H2 all-or-nothing
    pre-flight contract: undo must not partially apply)."""
    root = tmp_path / "repo"
    root.mkdir()
    legit_target = root / "legit.py"
    legit_target.write_text("ORIGINAL\n", encoding="utf-8")

    outside = tmp_path / "outside_secret_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET\n", encoding="utf-8")

    checkpoint_id = "ckpt-mixed-legit-and-evil"
    snapshot_dir = checkpoint_store._snapshot_path(root, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (snapshot_dir / "legit.py").write_text("SNAPSHOTTED\n", encoding="utf-8")
    evil_ancestor = snapshot_dir / "subdir"
    try:
        evil_ancestor.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    _write_metadata(
        root,
        checkpoint_id,
        {"legit.py": True, "subdir/secret.txt": True},
    )

    with pytest.raises(ValueError):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    # The legit file must be untouched -- the whole undo aborted pre-flight.
    assert legit_target.read_text(encoding="utf-8") == "ORIGINAL\n"
    assert not (root / "subdir" / "secret.txt").exists()


@requires_checkpoint_creation
def test_undo_still_restores_normal_nested_snapshot_after_source_containment_fix(
    tmp_path: Path,
) -> None:
    """Baseline: an ordinary multi-level nested checkpoint (no symlinks anywhere) must keep
    round-tripping after source containment is enforced -- the fix must not be over-strict."""
    root = tmp_path / "repo"
    root.mkdir()
    nested = root / "a" / "b" / "c" / "deep.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("deep-original\n", encoding="utf-8")

    created = checkpoint_store.create_checkpoint(str(root))
    nested.write_text("deep-MUTATED\n", encoding="utf-8")

    result = checkpoint_store.undo_checkpoint(created.checkpoint_id, str(root))
    assert result.restored_files == 1
    assert nested.read_text(encoding="utf-8") == "deep-original\n"


# ---------------------------------------------------------------------------
# audit C4/#659 residual (task #211): checkpoint_store._write_json_atomic never gained the
# is_symlink() refusal precheck session_store/evidence_signing already carry -- it predates the
# C4 fix and was left as its own, un-hardened copy of the same atomic-write pattern (same-dir
# temp + fsync + os.replace, but no symlink check at all). Before this fix, a pre-existing
# symlink at metadata.json / index.json / the discovery cache would have been SILENTLY replaced
# by a real file (os.replace on POSIX swaps the link entry itself, never corrupting the symlink's
# TARGET, but destroying the symlink with no signal) -- now routed through the shared
# `_index_lock.atomic_write_json` helper so it fails closed like every sibling writer.
# ---------------------------------------------------------------------------


def _symlink_or_skip(link_path: Path, target: Path) -> None:
    try:
        link_path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")


def test_write_json_atomic_refuses_to_write_through_a_symlink(tmp_path: Path) -> None:
    real_target = tmp_path / "real.json"
    real_target.write_text('{"untouched": true}', encoding="utf-8")
    link_path = tmp_path / "link.json"
    _symlink_or_skip(link_path, real_target)

    with pytest.raises(OSError, match="symlink"):
        checkpoint_store._write_json_atomic(link_path, {"attacker": "payload"})

    # The refused attempt must leave the symlink -- and its target's content -- untouched.
    assert link_path.is_symlink()
    assert json.loads(real_target.read_text(encoding="utf-8")) == {"untouched": True}


def test_write_json_atomic_normal_write_still_succeeds(tmp_path: Path) -> None:
    dest = tmp_path / "index.json"

    checkpoint_store._write_json_atomic(dest, [{"checkpoint_id": "ckpt-1"}])

    assert json.loads(dest.read_text(encoding="utf-8")) == [{"checkpoint_id": "ckpt-1"}]


def test_write_json_atomic_overwrite_of_a_regular_file_still_succeeds(tmp_path: Path) -> None:
    """A regular (non-symlink) pre-existing file at the destination must still be overwritable --
    the new guard targets symlinks specifically, not "anything already there"."""
    dest = tmp_path / "metadata.json"
    dest.write_text('{"old": true}', encoding="utf-8")

    checkpoint_store._write_json_atomic(dest, {"new": True})

    assert json.loads(dest.read_text(encoding="utf-8")) == {"new": True}


@requires_checkpoint_creation
def test_create_checkpoint_refuses_existing_checkpoint_id_before_touching_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A colliding checkpoint id must leave pre-existing metadata and its symlink target intact."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "file.txt").write_text("hello\n", encoding="utf-8")

    fixed_now = datetime(2026, 1, 1, tzinfo=UTC)
    fixed_uuid = uuid.UUID("deadbeef-0000-4000-8000-000000000000")

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(checkpoint_store, "datetime", _FixedDatetime)
    monkeypatch.setattr(checkpoint_store, "uuid4", lambda: fixed_uuid)

    checkpoint_id = f"ckpt-{fixed_now.strftime('%Y%m%d%H%M%S')}-{fixed_uuid.hex[:8]}"
    metadata_path = checkpoint_store._metadata_path(root, checkpoint_id)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    real_target = tmp_path / "outside_secret.json"
    real_target.write_text('{"do-not-touch": true}', encoding="utf-8")
    _symlink_or_skip(metadata_path, real_target)

    with pytest.raises(FileExistsError):
        checkpoint_store.create_checkpoint(str(root))

    # Ownership acquisition refuses the existing checkpoint directory before metadata writes.
    assert json.loads(real_target.read_text(encoding="utf-8")) == {"do-not-touch": True}
    assert metadata_path.is_symlink()
    assert metadata_path.parent.is_dir()


def _init_git_repo_for_symlink_tests(repo: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is required for git-worktree-snapshot symlink checkpoint tests")
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )


@requires_checkpoint_creation
def test_checkpoint_roundtrip_preserves_untracked_and_tracked_dangling_symlinks(
    tmp_path: Path,
) -> None:
    """C6-01 positive control: no-change create+undo preserves preexisting dangling symlinks."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_for_symlink_tests(repo)

    real = repo / "real.py"
    real.write_text("print('ok')\n", encoding="utf-8")
    tracked_alias = repo / "tracked_alias"
    untracked_alias = repo / "alias"
    try:
        tracked_alias.symlink_to("missing_tracked.txt")
        untracked_alias.symlink_to("missing.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    subprocess.run(
        ["git", "-C", str(repo), "add", "real.py", "tracked_alias"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    created = checkpoint_store.create_checkpoint(str(repo))
    assert created.mode == "git-worktree-snapshot"
    metadata = checkpoint_store.load_checkpoint_metadata(created.checkpoint_id, str(repo))
    assert metadata["entries"]["tracked_alias"] is True
    assert metadata["entries"]["alias"] is True

    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))
    assert tracked_alias.is_symlink()
    assert os.readlink(tracked_alias) == "missing_tracked.txt"
    assert untracked_alias.is_symlink()
    assert os.readlink(untracked_alias) == "missing.txt"


@requires_checkpoint_creation
def test_checkpoint_undo_restores_deleted_and_overwritten_dangling_symlink(
    tmp_path: Path,
) -> None:
    """C6-01: deleting or overwriting a checkpointed dangling symlink restores the original link."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_for_symlink_tests(repo)

    (repo / "keep.py").write_text("keep\n", encoding="utf-8")
    alias = repo / "alias"
    try:
        alias.symlink_to("missing.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    subprocess.run(["git", "-C", str(repo), "add", "keep.py"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    created = checkpoint_store.create_checkpoint(str(repo))

    alias.unlink()
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))
    assert alias.is_symlink()
    assert os.readlink(alias) == "missing.txt"

    alias.unlink()
    alias.write_text("overwritten\n", encoding="utf-8")
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))
    assert alias.is_symlink()
    assert os.readlink(alias) == "missing.txt"


@pytest.mark.parametrize("link_name", ["alias.txt", "alias"])
@requires_checkpoint_creation
def test_single_file_checkpoint_preserves_dangling_symlink(tmp_path: Path, link_name: str) -> None:
    """C6-01: single-file checkpoint targeting a dangling symlink captures and restores it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    alias = repo / link_name
    try:
        alias.symlink_to("missing.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    created = checkpoint_store.create_checkpoint(str(alias))
    metadata = checkpoint_store.load_checkpoint_metadata(created.checkpoint_id, str(alias))
    assert metadata["entries"] == {link_name: True}

    alias.unlink()
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(alias))
    assert alias.is_symlink()
    assert os.readlink(alias) == "missing.txt"


def test_undo_refuses_out_of_root_dangling_symlink_in_snapshot(tmp_path: Path) -> None:
    """C6-01 negative control: an out-of-root dangling symlink in a snapshot still fails closed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    keep = repo / "keep.py"
    keep.write_text("original\n", encoding="utf-8")

    outside_missing = tmp_path / "outside" / "missing_secret.txt"
    checkpoint_id = "ckpt-20260101000000-outdangle"
    snapshot_dir = checkpoint_store._snapshot_path(repo, checkpoint_id)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    (snapshot_dir / "keep.py").write_text("original\n", encoding="utf-8")
    try:
        (snapshot_dir / "escape.txt").symlink_to(outside_missing)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    _write_rust_format_metadata(repo, checkpoint_id, {"keep.py": True, "escape.txt": True})

    with pytest.raises(ValueError, match="outside root"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(repo))

    assert keep.read_text(encoding="utf-8") == "original\n"
    assert not os.path.lexists(repo / "escape.txt")
    assert not os.path.lexists(outside_missing)


@requires_checkpoint_creation
def test_checkpoint_disk_budget_ignores_symlink_target_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C6-01: budget pre-flight must use lstat and not charge symlink target sizes."""
    monkeypatch.setenv("TG_CHECKPOINT_MAX_FILE_BYTES", "16")
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo_for_symlink_tests(repo)

    outside_big = tmp_path / "outside_big.bin"
    outside_big.write_bytes(b"x" * 1024)
    (repo / "small.py").write_text("ok\n", encoding="utf-8")
    live_link = repo / "big_link"
    dangling_link = repo / "dangling_link"
    try:
        live_link.symlink_to(outside_big)
        dangling_link.symlink_to("missing.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    subprocess.run(
        ["git", "-C", str(repo), "add", "small.py", "big_link", "dangling_link"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )

    # Create refuses a link that leads outside, so ask the budget check itself.
    entries = dict.fromkeys(["small.py", "big_link", "dangling_link"], True)
    checkpoint_store._check_checkpoint_disk_budget(repo, entries)


@pytest.mark.skipif(
    os.name != "nt", reason="Windows directory symlinks carry FILE_ATTRIBUTE_DIRECTORY"
)
@requires_checkpoint_creation
def test_create_checkpoint_refuses_dangling_directory_symlink(tmp_path: Path) -> None:
    """R1 MEDIUM: dangling Windows directory symlinks must be rejected as directory reparse
    points before scope detection rather than treated as single-file checkpoints."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep.py").write_text("keep\n", encoding="utf-8")
    missing_dir = tmp_path / "missing_dir"
    dangling_dir_link = repo / "dangling_dir_link"
    try:
        dangling_dir_link.symlink_to(missing_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation requires privilege on this platform")

    assert dangling_dir_link.is_symlink()
    assert not dangling_dir_link.exists()
    assert not dangling_dir_link.is_dir()

    with pytest.raises(OSError, match="reparse point"):
        checkpoint_store.create_checkpoint(str(dangling_dir_link))

    assert not (repo / checkpoint_store._CHECKPOINT_DIRNAME).exists()


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows-only reparse-point mechanism")
@requires_checkpoint_creation
def test_create_checkpoint_refuses_dangling_windows_junction(tmp_path: Path) -> None:
    """R1 MEDIUM: dangling Windows directory junctions must be rejected as directory reparse
    points before scope detection and before touching checkpoint storage."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep.py").write_text("keep\n", encoding="utf-8")
    missing_dir = tmp_path / "missing_dir"
    dangling_junction = repo / "dangling_junction"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(dangling_junction), str(missing_dir)],
        capture_output=True,
    )
    if result.returncode:
        pytest.skip("junction creation is unavailable in this environment")

    assert not dangling_junction.is_symlink()
    assert not dangling_junction.exists()
    assert not dangling_junction.is_dir()
    assert os.path.lexists(dangling_junction)

    with pytest.raises(OSError, match="reparse point"):
        checkpoint_store.create_checkpoint(str(dangling_junction))

    assert not (repo / checkpoint_store._CHECKPOINT_DIRNAME).exists()


@requires_checkpoint_creation
def test_create_checkpoint_refuses_dangling_directory_reparse_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-platform control: lstat directory attributes on a dangling symlink trigger leaf
    directory refusal before _detect_checkpoint_scope even when target.is_dir() is False."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "keep.py").write_text("keep\n", encoding="utf-8")
    dangling = repo / "dangling_dir"
    try:
        dangling.symlink_to(tmp_path / "missing_dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    real_lstat = Path.lstat
    target_abs = dangling.absolute()

    class _DirectoryReparseStat:
        def __init__(self, inner: os.stat_result) -> None:
            self._inner = inner
            self.st_file_attributes = (
                0x410  # FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_DIRECTORY
            )

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    def mocked_lstat(path: Path) -> object:
        result = real_lstat(path)
        if path.absolute() == target_abs:
            return _DirectoryReparseStat(result)
        return result

    monkeypatch.setattr(Path, "lstat", mocked_lstat)  # type: ignore[arg-type]
    monkeypatch.setattr(
        checkpoint_store,
        "_detect_checkpoint_scope",
        lambda _path: pytest.fail(
            "_detect_checkpoint_scope must not run for directory reparse leaf"
        ),
    )

    with pytest.raises(OSError, match=r"reparse point|not a real directory"):
        checkpoint_store.create_checkpoint(str(dangling))

    assert not (repo / checkpoint_store._CHECKPOINT_DIRNAME).exists()


@pytest.mark.parametrize("kind", ["outside", "relative-outside", "absolute-inside"])
@requires_checkpoint_creation
def test_create_refuses_a_link_that_undo_would_refuse(tmp_path: Path, kind: str) -> None:
    repo = tmp_path / "repo"
    (repo / "d").mkdir(parents=True)
    (repo / "real.py").write_text("in-repo content\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside\n", encoding="utf-8")
    target = {
        "outside": str(tmp_path / "outside.txt"),
        "relative-outside": os.path.join("..", "..", "outside.txt"),
        "absolute-inside": str(repo / "real.py"),
    }[kind]
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    try:
        (repo / "d" / "link").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    with pytest.raises(ValueError, match="'d/link'"):
        checkpoint_store.create_checkpoint(str(repo))

    storage = repo / ".tensor-grep" / "checkpoints"
    assert not [p for p in storage.rglob("*") if p.is_file() and not p.is_symlink()]
    # Leaving the link out with --paths still gives a checkpoint that undo accepts.
    created = checkpoint_store.create_checkpoint(str(repo), paths=["real.py"])
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))


@requires_checkpoint_creation
def test_create_accepts_a_relative_link_inside_the_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "d").mkdir(parents=True)
    (repo / "real.py").write_text("in-repo content\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    try:
        (repo / "d" / "link").symlink_to(os.path.join("..", "real.py"))
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")

    created = checkpoint_store.create_checkpoint(str(repo))
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))


def _link(link: Path, target: str, *, folder: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=folder)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation requires privilege on this platform")


@requires_checkpoint_creation
def test_create_refuses_a_link_that_leaves_the_chosen_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "d").mkdir(parents=True)
    (repo / "real.py").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    _link(repo / "d" / "link", os.path.join("..", "real.py"))

    with pytest.raises(ValueError, match="'d/link'"):
        checkpoint_store.create_checkpoint(str(repo), paths=["d"])

    # With the target chosen too, undo accepts the checkpoint, so create must.
    created = checkpoint_store.create_checkpoint(str(repo), paths=["d", "real.py"])
    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))


@requires_checkpoint_creation
def test_create_and_undo_agree_on_a_target_through_a_folder_link(tmp_path: Path) -> None:
    """`hop/..` is not the folder that holds `hop` where links are followed first (POSIX)."""
    repo = tmp_path / "repo"
    (repo / "d").mkdir(parents=True)
    (repo / "real.py").write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    _link(repo / "d" / "hop", "..", folder=True)  # stays inside: d/.. is the root
    _link(repo / "d" / "out", os.path.join("hop", "..", "real.py"))

    try:
        created = checkpoint_store.create_checkpoint(str(repo))
    except ValueError as exc:
        assert "'d/out'" in str(exc)
        assert sys.platform != "win32"  # Windows collapses `..` first: this target is inside
        # A refused create keeps only links: no copy of the files.
        storage = repo / ".tensor-grep" / "checkpoints"
        assert not [p for p in storage.rglob("*") if p.is_file() and not p.is_symlink()]
    else:
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(repo))
