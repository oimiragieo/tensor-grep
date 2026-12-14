"""Regression tests for Cycle 4 ledger bounds and atomicity (C4-F8)."""

from __future__ import annotations

import json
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
