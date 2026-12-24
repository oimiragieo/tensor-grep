import math
from typing import Any, cast


def _empty_metrics_day_bucket() -> dict[str, Any]:
    return {
        "requests": 0,
        "expensive_requests": 0,
        "distinct_client_pids": 0,
        "max_concurrent_distinct_clients": 0,
        "overlap_events": 0,
        "dup_requests": 0,
        "dup_targets": {},
        "by_command": {},
    }


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        parsed = int(cast(Any, value))
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _sanitize_metrics_counts(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    sanitized: dict[str, int] = {}
    for key, value in raw.items():
        parsed = _non_negative_int(value)
        if parsed is None:
            continue
        sanitized[str(key)] = parsed
    return sanitized


def _sanitize_metrics_days(raw: object) -> dict[str, dict[str, Any]]:
    """Defensively normalize a loaded (possibly hand-edited or stale-schema) days dict."""
    sanitized: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return sanitized
    for day, bucket in raw.items():
        if not isinstance(day, str) or not isinstance(bucket, dict):
            continue
        clean = _empty_metrics_day_bucket()
        for field in (
            "requests",
            "expensive_requests",
            "distinct_client_pids",
            "max_concurrent_distinct_clients",
            "overlap_events",
            "dup_requests",
        ):
            parsed = _non_negative_int(bucket.get(field, 0))
            clean[field] = 0 if parsed is None else parsed
        clean["dup_targets"] = _sanitize_metrics_counts(bucket.get("dup_targets"))
        clean["by_command"] = _sanitize_metrics_counts(bucket.get("by_command"))
        sanitized[day] = clean
    return sanitized
