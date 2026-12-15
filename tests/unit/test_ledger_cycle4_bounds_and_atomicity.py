"""Regression tests for Cycle 4 ledger bounds and atomicity (C4-F8)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from tensor_grep.cli import ledger_store
from tensor_grep.cli.evidence_signing import receipt_digest


def _make_project(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "mod.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    return root


def _claims_index_path(root: Path) -> Path:
    return root / ".tensor-grep" / "ledger" / "claims" / "index.json"


def _findings_index_path(root: Path) -> Path:
    return root / ".tensor-grep" / "ledger" / "findings" / "index.json"


def _findings_blobs_dir(root: Path) -> Path:
    return root / ".tensor-grep" / "ledger" / "findings" / "blobs"


def test_record_and_find_multibyte_utf8_artifact_stays_within_read_limit(
    tmp_path: Path,
) -> None:
    root = _make_project(tmp_path)
    payload = {
        "symbol": "utf8_symbol",
        "snippet": "é" * 1_500_000,
    }
    artifact_path = tmp_path / "utf8_artifact.json"
    raw_input = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(raw_input) < ledger_store._MAX_ARTIFACT_FILE_BYTES
    artifact_path.write_bytes(raw_input)

    recorded = ledger_store.record_finding(
        str(root), receipt_path=str(artifact_path), symbol="utf8_symbol"
    )
    expected_sha = receipt_digest(payload)
    assert recorded["finding"]["receipt_sha256"] == expected_sha

    blob_path = _findings_blobs_dir(root) / f"{expected_sha}.json"
    assert blob_path.exists()

    found = ledger_store.find_findings(str(root), symbol="utf8_symbol")
    assert blob_path.stat().st_size <= ledger_store._MAX_ARTIFACT_FILE_BYTES
    assert found["count"] == 1
    assert found["any_fresh"] is False  # non-git dir fails closed to stale
    assert found["findings"][0]["receipt_sha256"] == expected_sha


def test_write_claims_and_findings_index_refuses_oversized_serialized_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Claims index: refuse on fresh root before touching index.json
    fresh_claims_root = _make_project(tmp_path, "fresh_claims")
    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_MAX_INDEX_FILE_BYTES", 256)
        with pytest.raises(ledger_store.LedgerIndexTooLargeError):
            ledger_store.submit_claim(
                str(fresh_claims_root),
                symbols=["alpha"],
                agent_id="agent-1",
            )
    assert not _claims_index_path(fresh_claims_root).exists()

    # 2. Claims index: refuse appending over cap while preserving existing valid index
    existing_claims_root = _make_project(tmp_path, "existing_claims")
    ledger_store.submit_claim(
        str(existing_claims_root),
        symbols=["alpha"],
        agent_id="agent-1",
    )
    claims_index = _claims_index_path(existing_claims_root)
    initial_claims_bytes = claims_index.read_bytes()
    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_MAX_INDEX_FILE_BYTES", len(initial_claims_bytes) + 50)
        with pytest.raises(ledger_store.LedgerIndexTooLargeError):
            ledger_store.submit_claim(
                str(existing_claims_root),
                symbols=["beta"],
                agent_id="agent-2",
            )
    assert claims_index.read_bytes() == initial_claims_bytes

    # 3. Findings index: refuse on fresh root before touching findings/index.json
    fresh_findings_root = _make_project(tmp_path, "fresh_findings")
    artifact_a = tmp_path / "a.json"
    artifact_a.write_text(json.dumps({"symbol": "alpha", "ok": True}), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_MAX_INDEX_FILE_BYTES", 256)
        with pytest.raises(ledger_store.LedgerIndexTooLargeError):
            ledger_store.record_finding(
                str(fresh_findings_root),
                receipt_path=str(artifact_a),
                symbol="alpha",
            )
    assert not _findings_index_path(fresh_findings_root).exists()

    # 4. Findings index: refuse appending over cap while preserving existing valid index
    existing_findings_root = _make_project(tmp_path, "existing_findings")
    ledger_store.record_finding(
        str(existing_findings_root),
        receipt_path=str(artifact_a),
        symbol="alpha",
    )
    findings_index = _findings_index_path(existing_findings_root)
    initial_findings_bytes = findings_index.read_bytes()
    artifact_b = tmp_path / "b.json"
    artifact_b.write_text(json.dumps({"symbol": "beta", "ok": True}), encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_MAX_INDEX_FILE_BYTES", len(initial_findings_bytes) + 50)
        with pytest.raises(ledger_store.LedgerIndexTooLargeError):
            ledger_store.record_finding(
                str(existing_findings_root),
                receipt_path=str(artifact_b),
                symbol="beta",
            )
    assert findings_index.read_bytes() == initial_findings_bytes


def test_record_and_find_ordinary_ascii_artifact_round_trip(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    payload = {"symbol": "verify_token", "files": ["mod.py"], "ok": True}
    artifact_path = tmp_path / "ascii_artifact.json"
    artifact_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    recorded = ledger_store.record_finding(str(root), receipt_path=str(artifact_path))
    expected_sha = receipt_digest(payload)
    assert recorded["finding"]["symbol"] == "verify_token"
    assert recorded["finding"]["receipt_sha256"] == expected_sha

    found = ledger_store.find_findings(str(root), symbol="verify_token")
    assert found["count"] == 1
    assert found["findings"][0]["receipt_sha256"] == expected_sha


def test_record_finding_corrupt_index_writes_no_orphan_blob(tmp_path: Path) -> None:
    root = _make_project(tmp_path)
    index_path = _findings_index_path(root)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text("{corrupt", encoding="utf-8")

    payload = {"symbol": "corrupt_target", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.record_finding(str(root), receipt_path=str(artifact_path))

    blobs_dir = _findings_blobs_dir(root)
    assert not (blobs_dir / f"{expected_sha}.json").exists()
    assert not blobs_dir.exists() or list(blobs_dir.iterdir()) == []


def test_record_finding_oversized_serialized_index_writes_no_orphan_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path)
    payload = {"symbol": "oversized_target", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)

    monkeypatch.setattr(ledger_store, "_MAX_INDEX_FILE_BYTES", 256)
    with pytest.raises(ledger_store.LedgerIndexTooLargeError):
        ledger_store.record_finding(
            str(root), receipt_path=str(artifact_path), symbol="oversized_target"
        )

    blobs_dir = _findings_blobs_dir(root)
    assert not (blobs_dir / f"{expected_sha}.json").exists()
    assert not blobs_dir.exists() or list(blobs_dir.iterdir()) == []


def test_record_finding_index_write_failure_rolls_back_new_blob_but_keeps_existing_dedup_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"symbol": "rollback_target", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)

    def _fail_write_index(
        root: Path, records: list[dict[str, object]], *, encoded: bytes | None = None
    ) -> None:
        raise OSError("disk full")

    # 1. Fresh artifact: index write failure must roll back the newly created blob.
    fresh_root = _make_project(tmp_path, "fresh_rollback")
    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_write_findings_index", _fail_write_index)
        with pytest.raises(OSError, match="disk full"):
            ledger_store.record_finding(str(fresh_root), receipt_path=str(artifact_path))
    assert not (_findings_blobs_dir(fresh_root) / f"{expected_sha}.json").exists()
    assert not _findings_index_path(fresh_root).exists()

    # 2. Pre-existing deduplicated blob: index write failure must NOT delete the existing blob.
    dedup_root = _make_project(tmp_path, "dedup_rollback")
    ledger_store.record_finding(str(dedup_root), receipt_path=str(artifact_path))
    blob_path = _findings_blobs_dir(dedup_root) / f"{expected_sha}.json"
    assert blob_path.exists()
    initial_blob_bytes = blob_path.read_bytes()
    initial_index_bytes = _findings_index_path(dedup_root).read_bytes()

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_write_findings_index", _fail_write_index)
        with pytest.raises(OSError, match="disk full"):
            ledger_store.record_finding(str(dedup_root), receipt_path=str(artifact_path))

    assert blob_path.exists()
    assert blob_path.read_bytes() == initial_blob_bytes
    assert _findings_index_path(dedup_root).read_bytes() == initial_index_bytes


def test_record_finding_pending_blob_size_enforces_total_blob_byte_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path)
    payload_a = {"symbol": "alpha", "pad": "x" * 200}
    payload_b = {"symbol": "beta", "pad": "y" * 200}
    artifact_a = tmp_path / "a.json"
    artifact_b = tmp_path / "b.json"
    raw_a = json.dumps(payload_a).encode("utf-8")
    raw_b = json.dumps(payload_b).encode("utf-8")
    artifact_a.write_bytes(raw_a)
    artifact_b.write_bytes(raw_b)

    sha_a = receipt_digest(payload_a)
    sha_b = receipt_digest(payload_b)
    cap = max(len(raw_a), len(raw_b)) + 50
    assert len(raw_a) + len(raw_b) > cap

    monkeypatch.setattr(ledger_store, "_MAX_ARTIFACT_FILE_BYTES", cap)
    monkeypatch.setenv("TG_LEDGER_MAX_BLOB_BYTES", str(cap))

    ledger_store.record_finding(str(root), receipt_path=str(artifact_a), symbol="alpha")
    assert (_findings_blobs_dir(root) / f"{sha_a}.json").exists()

    orig_evict = ledger_store._evict_findings_over_cap
    saw_no_blob_b_during_evict: list[bool] = []

    def _spy_evict(*args: object, **kwargs: object) -> list[dict[str, object]]:
        saw_no_blob_b_during_evict.append(
            not (_findings_blobs_dir(root) / f"{sha_b}.json").exists()
        )
        return orig_evict(*args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_evict_findings_over_cap", _spy_evict)
        ledger_store.record_finding(str(root), receipt_path=str(artifact_b), symbol="beta")

    assert saw_no_blob_b_during_evict == [True]
    records = json.loads(_findings_index_path(root).read_text(encoding="utf-8"))
    assert {r["symbol"] for r in records} == {"beta"}
    assert not (_findings_blobs_dir(root) / f"{sha_a}.json").exists()
    assert (_findings_blobs_dir(root) / f"{sha_b}.json").exists()


def _create_dir_link(target: Path, link_path: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link_path))
    else:
        os.symlink(target, link_path, target_is_directory=True)


def _remove_dir_link(link_path: Path) -> None:
    if link_path.is_symlink():
        link_path.unlink()
    elif os.path.lexists(link_path):
        os.rmdir(link_path)


def test_ledger_writes_reject_symlinked_or_junctioned_storage_dirs(
    tmp_path: Path,
) -> None:
    # 1. Claims dir as symlink/junction pointing outside root -> submit_claim & release_claim fail closed.
    claims_root = _make_project(tmp_path, "claims_project")
    outside_claims = tmp_path / "outside_claims"
    outside_claims.mkdir()
    claims_link = claims_root / ".tensor-grep" / "ledger" / "claims"
    _create_dir_link(outside_claims, claims_link)
    try:
        with pytest.raises(OSError):
            ledger_store.submit_claim(str(claims_root), symbols=["alpha"], agent_id="agent-1")
        assert list(outside_claims.iterdir()) == []

        (outside_claims / "index.json").write_text("[]", encoding="utf-8")
        with pytest.raises(OSError):
            ledger_store.release_claim(str(claims_root), claim_id="claim-missing")
        assert (outside_claims / "index.json").read_text(encoding="utf-8") == "[]"
        assert not (outside_claims / ".index.json.lock").exists()
    finally:
        _remove_dir_link(claims_link)

    artifact = tmp_path / "artifact.json"
    artifact.write_text(json.dumps({"symbol": "sym_link", "ok": True}), encoding="utf-8")

    # 2. Findings dir as symlink/junction pointing outside root -> record_finding fails closed.
    findings_root = _make_project(tmp_path, "findings_project")
    outside_findings = tmp_path / "outside_findings"
    outside_findings.mkdir()
    findings_link = findings_root / ".tensor-grep" / "ledger" / "findings"
    _create_dir_link(outside_findings, findings_link)
    try:
        with pytest.raises(OSError):
            ledger_store.record_finding(
                str(findings_root), receipt_path=str(artifact), symbol="sym_link"
            )
        assert list(outside_findings.iterdir()) == []
    finally:
        _remove_dir_link(findings_link)

    # 3. Findings blobs dir as symlink/junction pointing outside root -> record_finding fails closed.
    blobs_root = _make_project(tmp_path, "blobs_project")
    outside_blobs = tmp_path / "outside_blobs"
    outside_blobs.mkdir()
    blobs_link = _findings_blobs_dir(blobs_root)
    _create_dir_link(outside_blobs, blobs_link)
    try:
        with pytest.raises(OSError):
            ledger_store.record_finding(
                str(blobs_root), receipt_path=str(artifact), symbol="sym_link"
            )
        assert list(outside_blobs.iterdir()) == []
    finally:
        _remove_dir_link(blobs_link)


def test_record_finding_post_publish_index_error_keeps_blob_referenced_by_published_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = {"symbol": "post_publish_keep", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)

    # Case A: index is published AND after_publish fires, then post-publish close/cleanup raises.
    root_a = _make_project(tmp_path, "post_publish_a")

    def _publish_with_callback_then_fail(
        root: Path,
        records: list[dict[str, object]],
        *,
        encoded: bytes | None = None,
        parent_fd: int | None = None,
        after_publish: Callable[[], None] | None = None,
    ) -> None:
        index_path = _findings_index_path(root)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_bytes(
            encoded if encoded is not None else json.dumps(records).encode("utf-8")
        )
        if after_publish is not None:
            after_publish()
        raise OSError("post-publish close failed")

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_write_findings_index", _publish_with_callback_then_fail)
        with pytest.raises(OSError, match="post-publish close failed"):
            ledger_store.record_finding(str(root_a), receipt_path=str(artifact_path))

    blob_a = _findings_blobs_dir(root_a) / f"{expected_sha}.json"
    assert _findings_index_path(root_a).exists()
    assert blob_a.exists()

    # Case B: index is published WITHOUT after_publish firing (interrupt right after replace).
    root_b = _make_project(tmp_path, "post_publish_b")

    def _publish_without_callback_then_fail(
        root: Path,
        records: list[dict[str, object]],
        *,
        encoded: bytes | None = None,
        parent_fd: int | None = None,
        after_publish: Callable[[], None] | None = None,
    ) -> None:
        index_path = _findings_index_path(root)
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_bytes(
            encoded if encoded is not None else json.dumps(records).encode("utf-8")
        )
        raise OSError("post-publish interrupt")

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_write_findings_index", _publish_without_callback_then_fail)
        with pytest.raises(OSError, match="post-publish interrupt"):
            ledger_store.record_finding(str(root_b), receipt_path=str(artifact_path))

    blob_b = _findings_blobs_dir(root_b) / f"{expected_sha}.json"
    assert _findings_index_path(root_b).exists()
    assert blob_b.exists()


def test_record_finding_post_publish_blob_error_cleans_up_orphan_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path, "blob_post_publish_fail")
    payload = {"symbol": "orphan_blob", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)
    blob_path = _findings_blobs_dir(root) / f"{expected_sha}.json"

    def _fail_after_blob_publish(*args: object, **kwargs: object) -> tuple[int, int]:
        blob_path.parent.mkdir(parents=True, exist_ok=True)
        blob_path.write_bytes(artifact_path.read_bytes())
        temp_ready = kwargs.get("temp_ready")
        if callable(temp_ready):
            with blob_path.open("rb") as handle:
                temp_ready(handle.fileno(), blob_path)
        after_publish = kwargs.get("after_publish")
        if callable(after_publish):
            after_publish()
        raise OSError("post-publish fsync failed")

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "atomic_write_bytes_confined", _fail_after_blob_publish)
        with pytest.raises(OSError, match="post-publish fsync failed"):
            ledger_store.record_finding(str(root), receipt_path=str(artifact_path))

    assert not blob_path.exists()


def test_record_finding_preserves_new_finding_when_existing_entries_have_future_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path, "future_timestamps")
    monkeypatch.setattr(ledger_store, "_MAX_LIVE_FINDINGS", 3)

    seeded_records = []
    for i in range(3):
        seeded_payload = {"symbol": f"future_{i}", "ok": True}
        seeded_sha = receipt_digest(seeded_payload)
        seeded_blob = _findings_blobs_dir(root) / f"{seeded_sha}.json"
        seeded_blob.parent.mkdir(parents=True, exist_ok=True)
        seeded_blob.write_text(json.dumps(seeded_payload), encoding="utf-8")
        seeded_records.append({
            "ledger_schema_version": ledger_store.LEDGER_SCHEMA_VERSION,
            "kind": "finding",
            "finding_id": f"finding-2099010100000{i}-0000000{i}",
            "agent_id": "agent-future",
            "artifact_kind": "evidence-receipt",
            "symbol": f"future_{i}",
            "receipt_sha256": seeded_sha,
            "blob_relpath": ledger_store._blob_relpath(seeded_sha),
            "signed": False,
            "key_id": None,
            "revision": {"status": "unavailable", "reason": "non-git"},
            "created_at": f"2099-01-01T00:00:0{i}+00:00",
            "expires_at": "2099-01-02T00:00:00+00:00",
            "ttl_seconds": 86400,
        })

    index_path = _findings_index_path(root)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(json.dumps(seeded_records), encoding="utf-8")

    new_payload = {"symbol": "current_finding", "ok": True}
    artifact_path = tmp_path / "current.json"
    artifact_path.write_text(json.dumps(new_payload), encoding="utf-8")
    new_sha = receipt_digest(new_payload)

    recorded = ledger_store.record_finding(
        str(root), receipt_path=str(artifact_path), symbol="current_finding"
    )
    new_finding_id = recorded["finding"]["finding_id"]

    persisted = json.loads(index_path.read_text(encoding="utf-8"))
    assert len(persisted) == 3
    assert any(entry["finding_id"] == new_finding_id for entry in persisted)
    assert (_findings_blobs_dir(root) / f"{new_sha}.json").exists()

    found = ledger_store.find_findings(str(root), symbol="current_finding")
    assert found["count"] == 1
    assert found["findings"][0]["finding_id"] == new_finding_id


def test_record_finding_rollback_refuses_swapped_parent_junction_or_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path, "swapped_parent_rollback")
    payload = {"symbol": "swapped_parent", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)

    outside = tmp_path / "outside_blobs"
    outside.mkdir()
    decoy = outside / f"{expected_sha}.json"
    decoy_bytes = b'{"decoy": true}'
    decoy.write_bytes(decoy_bytes)

    blobs_dir = _findings_blobs_dir(root)
    displaced = tmp_path / "displaced_blobs"

    def _swap_parent_and_fail(
        r: Path, records: list[dict[str, object]], *, encoded: bytes | None = None
    ) -> None:
        blobs_dir.rename(displaced)
        _create_dir_link(outside, blobs_dir)
        raise OSError("disk full")

    try:
        with monkeypatch.context() as mp:
            mp.setattr(ledger_store, "_write_findings_index", _swap_parent_and_fail)
            with pytest.raises(OSError):
                ledger_store.record_finding(str(root), receipt_path=str(artifact_path))

        assert decoy.exists()
        assert decoy.read_bytes() == decoy_bytes
    finally:
        if blobs_dir.is_symlink() or (os.path.lexists(blobs_dir) and displaced.exists()):
            _remove_dir_link(blobs_dir)


def test_record_finding_rollback_refuses_foreign_leaf_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path, "foreign_leaf_rollback")
    payload = {"symbol": "foreign_leaf", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)
    blob_path = _findings_blobs_dir(root) / f"{expected_sha}.json"
    foreign_bytes = b'{"foreign": true}'

    def _replace_leaf_and_fail(
        r: Path, records: list[dict[str, object]], *, encoded: bytes | None = None
    ) -> None:
        foreign_tmp = blob_path.with_name("foreign.tmp")
        foreign_tmp.write_bytes(foreign_bytes)
        foreign_tmp.replace(blob_path)
        raise OSError("disk full")

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "_write_findings_index", _replace_leaf_and_fail)
        with pytest.raises(OSError, match="disk full"):
            ledger_store.record_finding(str(root), receipt_path=str(artifact_path))

    assert blob_path.exists()
    assert blob_path.read_bytes() == foreign_bytes


def test_record_finding_does_not_delete_foreign_leaf_appearing_before_blob_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_project(tmp_path, "foreign_leaf_before_publish")
    payload = {"symbol": "race_before_publish", "ok": True}
    artifact_path = tmp_path / "artifact.json"
    artifact_path.write_text(json.dumps(payload), encoding="utf-8")
    expected_sha = receipt_digest(payload)
    blob_path = _findings_blobs_dir(root) / f"{expected_sha}.json"
    foreign_bytes = b'{"foreign_preexisting": true}'
    real_atomic_write = ledger_store.atomic_write_bytes_confined

    def _race_foreign_leaf_before_publish(
        r: Path, path: Path, data: bytes, **kwargs: object
    ) -> tuple[int, int]:
        if path == blob_path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(foreign_bytes)
        return real_atomic_write(r, path, data, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as mp:
        mp.setattr(ledger_store, "atomic_write_bytes_confined", _race_foreign_leaf_before_publish)
        with pytest.raises(FileExistsError):
            ledger_store.record_finding(str(root), receipt_path=str(artifact_path))

    assert blob_path.exists()
    assert blob_path.read_bytes() == foreign_bytes


@pytest.mark.parametrize("corrupt_bytes", [b"", b"[null]", b"[123]"])
def test_c5_f2_empty_or_malformed_findings_index_fails_closed_and_preserves_blobs(
    tmp_path: Path, corrupt_bytes: bytes
) -> None:
    root = _make_project(tmp_path, "corrupt_findings_index")
    artifact_a = tmp_path / "a.json"
    artifact_a.write_text(json.dumps({"symbol": "alpha", "ok": True}), encoding="utf-8")
    recorded = ledger_store.record_finding(str(root), receipt_path=str(artifact_a), symbol="alpha")
    sha_a = recorded["finding"]["receipt_sha256"]
    blob_a = _findings_blobs_dir(root) / f"{sha_a}.json"
    assert blob_a.exists()

    _findings_index_path(root).write_bytes(corrupt_bytes)

    artifact_b = tmp_path / "b.json"
    artifact_b.write_text(json.dumps({"symbol": "beta", "ok": True}), encoding="utf-8")
    sha_b = receipt_digest({"symbol": "beta", "ok": True})
    blob_b = _findings_blobs_dir(root) / f"{sha_b}.json"

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.find_findings(str(root), symbol="alpha")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.record_finding(str(root), receipt_path=str(artifact_b), symbol="beta")

    assert blob_a.exists(), "existing artifact blob was deleted after corrupt/empty index"
    assert not blob_b.exists(), "new orphan blob should not be left behind on corrupt index"


@pytest.mark.parametrize("corrupt_bytes", [b"", b"[null]", b"[123]"])
def test_c5_f2_empty_or_malformed_claims_index_fails_closed(
    tmp_path: Path, corrupt_bytes: bytes
) -> None:
    root = _make_project(tmp_path, "corrupt_claims_index")
    ledger_store.submit_claim(str(root), symbols=["alpha"], agent_id="agent-a")
    _claims_index_path(root).write_bytes(corrupt_bytes)

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.list_claims(str(root))

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.submit_claim(str(root), symbols=["beta"], agent_id="agent-b")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.release_claim(str(root), symbol="alpha", agent_id="agent-a")


def test_c5_f2_fresh_repo_without_index_files_still_returns_empty_and_allows_writes(
    tmp_path: Path,
) -> None:
    root = _make_project(tmp_path, "fresh_repo")
    assert ledger_store.list_claims(str(root)) == {"claims": [], "count": 0}
    assert ledger_store.find_findings(str(root), symbol="alpha") == {
        "findings": [],
        "count": 0,
        "any_fresh": False,
    }
    claim_res = ledger_store.submit_claim(str(root), symbols=["alpha"], agent_id="agent-a")
    assert claim_res["claim"]["symbols"] == ["alpha"]
    artifact = tmp_path / "a.json"
    artifact.write_text(json.dumps({"symbol": "alpha", "ok": True}), encoding="utf-8")
    finding_res = ledger_store.record_finding(str(root), receipt_path=str(artifact), symbol="alpha")
    assert finding_res["finding"]["symbol"] == "alpha"


@pytest.mark.parametrize(
    "mutator",
    [
        pytest.param(lambda _recs: [{}], id="empty-dict"),
        pytest.param(lambda recs: [recs[0], {}], id="mixed-valid-and-empty-dict"),
        pytest.param(
            lambda recs: [{**recs[0], "kind": "claim"}],
            id="wrong-kind",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "finding_id": ""}],
            id="empty-finding-id",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "expires_at": "not-a-timestamp"}],
            id="malformed-expiry",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "expires_at": ""}],
            id="empty-expiry",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "receipt_sha256": ""}],
            id="empty-digest",
        ),
    ],
)
def test_c5_f2_malformed_finding_dict_records_fail_closed_and_preserve_blobs(
    tmp_path: Path, mutator: Callable[[list[dict[str, object]]], list[dict[str, object]]]
) -> None:
    root = _make_project(tmp_path, "malformed_finding_dicts")
    artifact_a = tmp_path / "a.json"
    artifact_a.write_text(json.dumps({"symbol": "alpha", "ok": True}), encoding="utf-8")
    recorded = ledger_store.record_finding(str(root), receipt_path=str(artifact_a), symbol="alpha")
    sha_a = recorded["finding"]["receipt_sha256"]
    blob_a = _findings_blobs_dir(root) / f"{sha_a}.json"
    assert blob_a.exists()

    index_path = _findings_index_path(root)
    original_records = json.loads(index_path.read_text(encoding="utf-8"))
    index_path.write_text(json.dumps(mutator(original_records)), encoding="utf-8")

    artifact_b = tmp_path / "b.json"
    artifact_b.write_text(json.dumps({"symbol": "beta", "ok": True}), encoding="utf-8")
    sha_b = receipt_digest({"symbol": "beta", "ok": True})
    blob_b = _findings_blobs_dir(root) / f"{sha_b}.json"

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.find_findings(str(root), symbol="alpha")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.record_finding(str(root), receipt_path=str(artifact_b), symbol="beta")

    assert blob_a.exists()
    assert not blob_b.exists()


def test_c5_f2_malformed_finding_digest_fails_closed_on_record_and_find(tmp_path: Path) -> None:
    root = _make_project(tmp_path, "malformed_finding_digest")
    artifact_a = tmp_path / "a.json"
    artifact_a.write_text(json.dumps({"symbol": "alpha", "ok": True}), encoding="utf-8")
    recorded = ledger_store.record_finding(str(root), receipt_path=str(artifact_a), symbol="alpha")
    sha_a = recorded["finding"]["receipt_sha256"]
    blob_a = _findings_blobs_dir(root) / f"{sha_a}.json"

    index_path = _findings_index_path(root)
    records = json.loads(index_path.read_text(encoding="utf-8"))
    records[0]["receipt_sha256"] = "not-a-64-hex-digest"
    index_path.write_text(json.dumps(records), encoding="utf-8")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.record_finding(str(root), receipt_path=str(artifact_a), symbol="beta")

    with pytest.raises(ledger_store.LedgerIntegrityError):
        ledger_store.find_findings(str(root), symbol="other")

    assert blob_a.exists()


@pytest.mark.parametrize(
    "mutator",
    [
        pytest.param(lambda _recs: [{}], id="empty-dict"),
        pytest.param(lambda recs: [recs[0], {}], id="mixed-valid-and-empty-dict"),
        pytest.param(
            lambda recs: [{**recs[0], "kind": "finding"}],
            id="wrong-kind",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "claim_id": ""}],
            id="empty-claim-id",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "symbols": "not-a-list"}],
            id="invalid-symbols-type",
        ),
        pytest.param(
            lambda recs: [{**recs[0], "expires_at": ""}],
            id="empty-expiry",
        ),
    ],
)
def test_c5_f2_malformed_claim_dict_records_fail_closed(
    tmp_path: Path, mutator: Callable[[list[dict[str, object]]], list[dict[str, object]]]
) -> None:
    root = _make_project(tmp_path, "malformed_claim_dicts")
    ledger_store.submit_claim(str(root), symbols=["alpha"], agent_id="agent-a")
    index_path = _claims_index_path(root)
    original_records = json.loads(index_path.read_text(encoding="utf-8"))
    corrupted_text = json.dumps(mutator(original_records))
    index_path.write_text(corrupted_text, encoding="utf-8")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.list_claims(str(root))

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.submit_claim(str(root), symbols=["beta"], agent_id="agent-b")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.release_claim(str(root), symbol="alpha", agent_id="agent-a")

    assert index_path.read_text(encoding="utf-8") == corrupted_text


def test_c5_f2_malformed_claim_expiry_string_fails_closed_on_writes(tmp_path: Path) -> None:
    root = _make_project(tmp_path, "malformed_claim_expiry_write")
    ledger_store.submit_claim(str(root), symbols=["alpha"], agent_id="agent-a")
    index_path = _claims_index_path(root)
    records = json.loads(index_path.read_text(encoding="utf-8"))
    records[0]["expires_at"] = "not-a-timestamp"
    corrupted_text = json.dumps(records)
    index_path.write_text(corrupted_text, encoding="utf-8")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.submit_claim(str(root), symbols=["beta"], agent_id="agent-b")

    with pytest.raises(ledger_store.LedgerCorruptIndexError):
        ledger_store.release_claim(str(root), symbol="alpha", agent_id="agent-a")

    assert index_path.read_text(encoding="utf-8") == corrupted_text
