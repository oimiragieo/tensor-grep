from __future__ import annotations

import hashlib
import hmac
import json
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import audit_manifest, evidence_signing


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACLs")
def test_generate_keypair_private_key_has_only_current_user_ace(tmp_path: Path) -> None:
    from tensor_grep.cli import session_daemon_trust as trust

    key_path = tmp_path / "evidence.key"
    evidence_signing.generate_keypair(key_path)

    handle = trust._winsec.open_no_follow(str(key_path))
    assert handle is not None
    try:
        queried = trust._win_dacl_entries(handle)
        assert queried is not None
        assert [sid for sid, _mask in queried[1]] == [trust._win_current_user_sid()]
    finally:
        trust._winsec.close_handle(handle)


def test_load_private_key_rejects_oversized_file(tmp_path: Path) -> None:
    key_path = tmp_path / "oversized.key"
    key_path.write_bytes(b"x" * 65)

    with pytest.raises(evidence_signing.EvidenceSigningError, match="exceeds 64 byte"):
        evidence_signing.load_private_key(key_path)


def test_load_private_key_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.key"
    evidence_signing.generate_keypair(target)
    link = tmp_path / "linked.key"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported / not privileged on this platform")

    with pytest.raises(evidence_signing.EvidenceSigningError, match="non-symlink"):
        evidence_signing.load_private_key(link)


def test_verify_audit_manifest_rejects_oversized_hmac_key(tmp_path: Path) -> None:
    key_bytes = b"k" * 4097
    key_path = tmp_path / "oversized-hmac.key"
    key_path.write_bytes(key_bytes)
    manifest_path = tmp_path / "manifest.json"
    manifest: dict[str, object] = {
        "kind": "rewrite-audit-manifest",
        "previous_manifest_sha256": None,
    }
    canonical = audit_manifest._canonical_manifest_bytes(manifest)
    manifest["manifest_sha256"] = hashlib.sha256(canonical).hexdigest()
    manifest["signature"] = {
        "kind": "hmac-sha256",
        "key_path": str(key_path),
        "value": hmac.new(key_bytes, canonical, hashlib.sha256).hexdigest(),
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = audit_manifest.verify_audit_manifest(manifest_path, signing_key=key_path)

    assert result["checks"]["signature_valid"] is False
    assert result["valid"] is False
    assert any("exceeds 4096 byte" in error for error in result["errors"])


def test_atomic_write_bytes_propagates_posix_chmod_failure_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import _index_lock

    target = tmp_path / "secret.key"
    monkeypatch.setattr(_index_lock.os, "name", "posix")

    def _fail_chmod(_path: object, _mode: int) -> None:
        raise PermissionError("chmod denied")

    monkeypatch.setattr(_index_lock.os, "chmod", _fail_chmod)

    with pytest.raises(PermissionError, match="chmod denied"):
        _index_lock.atomic_write_bytes(target, b"secret-bytes", mode=0o600)

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
