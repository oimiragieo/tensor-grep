"""How a native rewrite answer is shaped for MCP and the Python CLI."""

from __future__ import annotations

import json
import re
from typing import Any

from tensor_grep.cli.incompleteness import unified_incomplete_envelope

# What `tg run --rewrite` says about UTF-16 files, which it cannot rewrite.
# Both are read only at the start of stderr: a file name can hold a line break, so the same words
# further down can be part of a name. A preview prints its `[rewrite]` counts first.
_UNPARSED_WARNING = re.compile(
    r"(?m)\A(?:\[rewrite\] .*\n)*tg: (\d+ UTF-16 source file\(s\) are not part of .+?)\r?$"
)
_LINE_BREAKS = re.compile("[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")
_UNPARSED_REFUSAL = "refusing to apply, nothing was changed: "
_UNPARSED_REFUSAL_LINE = re.compile(rf"(?m)\AError: ({_UNPARSED_REFUSAL}.+?)\r?$")


def _mark_unparsed(payload: dict[str, Any], reason: str) -> None:
    """The incompleteness fields that search and scan answers carry."""
    payload["result_incomplete"] = True
    payload["incomplete_reason_class"] = "unreadable_path"
    payload["incomplete_reason"] = reason
    payload["incomplete"] = unified_incomplete_envelope(payload)


def _stamp_unparsed(payload: dict[str, Any]) -> None:
    """Mark a plan that names files it left out."""
    names = payload.get("unparsed_files")
    if not names:
        return
    # One name must not add a line of its own to the reason.
    shown = ", ".join(
        _LINE_BREAKS.sub(lambda m: m[0].encode("unicode_escape").decode(), str(name))
        for name in names[:20]
    )
    more = f", {len(names) - 20} more" if len(names) > 20 else ""
    _mark_unparsed(
        payload, f"{len(names)} UTF-16 source file(s) are not part of this rewrite: {shown}{more}"
    )


def _embedded_refusal(exc: Exception) -> str | None:
    """The embedded engine's refusal of UTF-16 files, without its error prefix."""
    message = str(exc).removeprefix("AST rewrite failed: ")
    return message if message.startswith(_UNPARSED_REFUSAL) else None


def _is_partial_plan(stdout: str | None) -> bool:
    try:
        payload = json.loads(stdout or "")
    except (json.JSONDecodeError, RecursionError):
        return False
    return isinstance(payload, dict) and bool(payload.get("unparsed_files"))


def _normalize_apply_result_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """M12: inject applied_edits and normalize checkpoint timestamp/id format.

    The native Rust engine stores created_at as a Unix epoch seconds string and
    checkpoint_id as ckpt-{epoch}-{hex}, while the Python checkpoint_store uses
    ISO-8601 for created_at and ckpt-{datetime}-{hex}.  Normalize the native format
    here so all tg_rewrite_apply callers see a consistent envelope regardless of
    which code-path created the checkpoint.
    """
    from datetime import UTC, datetime

    # M12 part 1: inject top-level applied_edits count.
    if "applied_edits" not in payload:
        edits = payload.get("edits")
        if isinstance(edits, list):
            payload["applied_edits"] = len(edits)
        else:
            total = payload.get("total_edits")
            if isinstance(total, int) and not isinstance(total, bool):
                payload["applied_edits"] = total
            else:
                plan = payload.get("plan")
                plan_edits = plan.get("edits") if isinstance(plan, dict) else None
                payload["applied_edits"] = len(plan_edits) if isinstance(plan_edits, list) else 0

    # M12 part 2: normalize checkpoint created_at to ISO-8601 while preserving
    # checkpoint_id verbatim so callers can pass it back to rollback/undo.
    ckpt = payload.get("checkpoint")
    if isinstance(ckpt, dict):
        created_at = ckpt.get("created_at")
        # Detect epoch string: all digits, 8-12 chars (covers seconds since 1970 for years
        # 2001-2286).
        if (
            isinstance(created_at, str)
            and created_at.strip().isdigit()
            and 8 <= len(created_at.strip()) <= 12
        ):
            epoch_s = int(created_at.strip())
            ckpt["created_at"] = datetime.fromtimestamp(epoch_s, tz=UTC).isoformat()

    return payload
