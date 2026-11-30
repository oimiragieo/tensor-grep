"""Stable request and pre-image digest helpers for MCP rewrite plans."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from tensor_grep.cli.mcp.security import _PLAN_DIGEST_VERSION


def _normalize_plan_digest_path(file_value: object) -> str:
    if not isinstance(file_value, str) or not file_value.strip():
        return ""
    try:
        return Path(file_value).expanduser().as_posix()
    except (OSError, ValueError):
        return file_value


def _plan_edit_site_signatures(plan_payload: dict[str, Any]) -> list[str] | None:
    """Return stable signatures binding file, byte range, and current pre-image."""
    edits = plan_payload.get("edits")
    if not isinstance(edits, list):
        return None
    signatures: list[str] = []
    for edit in edits:
        if not isinstance(edit, dict):
            return None
        file_token = _normalize_plan_digest_path(edit.get("file"))
        byte_range = edit.get("byte_range")
        start = byte_range.get("start") if isinstance(byte_range, dict) else None
        end = byte_range.get("end") if isinstance(byte_range, dict) else None
        original = edit.get("original_text")
        pre_image = hashlib.sha256(
            (original if isinstance(original, str) else "").encode()
        ).hexdigest()
        signatures.append(f"{file_token}\x1f{start}\x1f{end}\x1f{pre_image}")
    signatures.sort()
    return signatures


def _compute_plan_digest(plan_payload: object) -> str | None:
    if not isinstance(plan_payload, dict) or plan_payload.get("error"):
        return None
    signatures = _plan_edit_site_signatures(plan_payload)
    if signatures is None:
        return None
    hasher = hashlib.sha256()
    hasher.update(_PLAN_DIGEST_VERSION.encode("utf-8"))
    for component in (
        str(plan_payload.get("pattern", "")).strip(),
        str(plan_payload.get("replacement", "")).strip(),
        str(plan_payload.get("lang", "")).strip().casefold(),
    ):
        hasher.update(b"\x1e")
        hasher.update(component.encode("utf-8"))
    hasher.update(b"\x1d")
    hasher.update(str(len(signatures)).encode("utf-8"))
    for signature in signatures:
        hasher.update(b"\x1e")
        hasher.update(signature.encode("utf-8"))
    return hasher.hexdigest()


def _plan_match_count(plan_payload: object) -> int | None:
    if not isinstance(plan_payload, dict):
        return None
    total = plan_payload.get("total_edits")
    if isinstance(total, int) and not isinstance(total, bool):
        return total
    edits = plan_payload.get("edits")
    return len(edits) if isinstance(edits, list) else None


def _stamp_plan_digest(plan_json: str) -> str:
    try:
        payload = json.loads(plan_json)
    except json.JSONDecodeError:
        return plan_json
    if not isinstance(payload, dict) or payload.get("error"):
        return plan_json
    digest = _compute_plan_digest(payload)
    if digest is None:
        return plan_json
    payload["plan_digest"] = digest
    count = _plan_match_count(payload)
    if count is not None:
        payload.setdefault("match_count", count)
    return json.dumps(payload, indent=2)
