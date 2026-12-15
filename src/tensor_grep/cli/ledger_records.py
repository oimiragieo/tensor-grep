"""Schema validation helpers for ``tg ledger`` claims and findings index records."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

_HEX_CHARS = frozenset("0123456789abcdef")


def parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def valid_sha256_hex(value: Any) -> TypeGuard[str]:
    """True iff ``value`` is a lowercase 64-char hex sha256 digest."""
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX_CHARS for ch in value)


def _is_non_empty_str(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value)


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_positive_int(value: Any) -> TypeGuard[int]:
    return type(value) is int and value >= 1


def validate_claim_records(
    records: list[dict[str, Any]],
    *,
    index_path: Path,
    label: str,
    schema_version: int,
    error_cls: type[Exception],
    require_valid_expiry: bool,
) -> list[dict[str, Any]]:
    """Validate every claim record in ``records``; fail closed on any malformed entry."""
    for entry in records:
        version = entry.get("ledger_schema_version")
        if type(version) is not int or version != schema_version:
            raise error_cls(f"{label} at {index_path} has invalid ledger_schema_version")
        if entry.get("kind") != "claim":
            raise error_cls(f"{label} at {index_path} has invalid claim kind")
        if not _is_non_empty_str(entry.get("claim_id")):
            raise error_cls(f"{label} at {index_path} is missing claim_id")
        if not _is_non_empty_str(entry.get("agent_id")):
            raise error_cls(f"{label} at {index_path} is missing agent_id")
        if not _is_str_list(entry.get("symbols")) or not _is_str_list(entry.get("files")):
            raise error_cls(f"{label} at {index_path} has invalid symbols or files")
        if "scope" in entry and entry["scope"] is not None and not isinstance(entry["scope"], str):
            raise error_cls(f"{label} at {index_path} has invalid scope")
        if not isinstance(entry.get("intent"), str):
            raise error_cls(f"{label} at {index_path} has invalid intent")
        if "note" in entry and entry["note"] is not None and not isinstance(entry["note"], str):
            raise error_cls(f"{label} at {index_path} has invalid note")
        if parse_iso(entry.get("created_at")) is None:
            raise error_cls(f"{label} at {index_path} has invalid created_at")
        expires_at = entry.get("expires_at")
        if not _is_non_empty_str(expires_at):
            raise error_cls(f"{label} at {index_path} has invalid expires_at")
        if require_valid_expiry and parse_iso(expires_at) is None:
            raise error_cls(f"{label} at {index_path} has unparseable expires_at")
        if not _is_positive_int(entry.get("ttl_seconds")):
            raise error_cls(f"{label} at {index_path} has invalid ttl_seconds")
        if not isinstance(entry.get("revision"), dict):
            raise error_cls(f"{label} at {index_path} has invalid revision")
    return records


def validate_finding_records(
    records: list[dict[str, Any]],
    *,
    index_path: Path,
    label: str,
    schema_version: int,
    corrupt_cls: type[Exception],
    integrity_cls: type[Exception],
    require_valid_sha256_as_corrupt: bool,
    valid_artifact_kinds: frozenset[str],
) -> list[dict[str, Any]]:
    """Validate every finding record in ``records``; fail closed on any malformed entry."""
    for entry in records:
        version = entry.get("ledger_schema_version")
        if type(version) is not int or version != schema_version:
            raise corrupt_cls(f"{label} at {index_path} has invalid ledger_schema_version")
        if entry.get("kind") != "finding":
            raise corrupt_cls(f"{label} at {index_path} has invalid finding kind")
        finding_id = entry.get("finding_id")
        if not _is_non_empty_str(finding_id):
            raise corrupt_cls(f"{label} at {index_path} is missing finding_id")
        if not _is_non_empty_str(entry.get("agent_id")):
            raise corrupt_cls(f"{label} at {index_path} is missing agent_id")
        if entry.get("artifact_kind") not in valid_artifact_kinds:
            raise corrupt_cls(f"{label} at {index_path} has invalid artifact_kind")
        if (
            "symbol" in entry
            and entry["symbol"] is not None
            and not isinstance(entry["symbol"], str)
        ):
            raise corrupt_cls(f"{label} at {index_path} has invalid symbol")
        sha = entry.get("receipt_sha256")
        if not _is_non_empty_str(sha):
            raise corrupt_cls(f"{label} at {index_path} is missing receipt_sha256")
        if not valid_sha256_hex(sha):
            if require_valid_sha256_as_corrupt:
                raise corrupt_cls(f"{label} at {index_path} has malformed receipt_sha256")
            raise integrity_cls(
                f"Finding {finding_id} has a malformed receipt_sha256 on record (not a 64-char "
                "hex sha256 digest) -- refusing to derive a blob path from it."
            )
        if not _is_non_empty_str(entry.get("blob_relpath")):
            raise corrupt_cls(f"{label} at {index_path} has invalid blob_relpath")
        if type(entry.get("signed")) is not bool:
            raise corrupt_cls(f"{label} at {index_path} has invalid signed flag")
        if (
            "key_id" in entry
            and entry["key_id"] is not None
            and not isinstance(entry["key_id"], str)
        ):
            raise corrupt_cls(f"{label} at {index_path} has invalid key_id")
        if not isinstance(entry.get("revision"), dict):
            raise corrupt_cls(f"{label} at {index_path} has invalid revision")
        if parse_iso(entry.get("created_at")) is None:
            raise corrupt_cls(f"{label} at {index_path} has invalid created_at")
        if parse_iso(entry.get("expires_at")) is None:
            raise corrupt_cls(f"{label} at {index_path} has invalid expires_at")
        if not _is_positive_int(entry.get("ttl_seconds")):
            raise corrupt_cls(f"{label} at {index_path} has invalid ttl_seconds")
    return records
