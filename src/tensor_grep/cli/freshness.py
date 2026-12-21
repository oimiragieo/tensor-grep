"""``tg freshness PATH`` -- has tg's persisted state drifted from the code?

WHY. tg persists sessions whose answers are served without re-parsing. Staleness detection
already exists (``_ensure_session_not_stale``), but it only fires when something *asks* for a
session, and it reports by raising. There was no way for an agent -- or a human -- to ask the
direct question "is what tg would tell me right now actually current?" before trusting an
answer.

THE FLOOR THIS SURFACE OWES. "No persisted state" is NOT "fresh". A freshness command that
returns a clean bill of health for a repo it has never indexed is worse than no command: it
converts absence of evidence into evidence of currency, which is the exact silent-confidence
failure the rest of this codebase's contract exists to prevent. So an empty state set reports
``result_incomplete`` with ``no_persisted_state``, never a confident "current".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

_STATUS_CURRENT = "current"
_STATUS_STALE = "stale"
_STATUS_UNKNOWN = "unknown"


def _session_status(payload: dict[str, Any]) -> tuple[str, str | None]:
    """Return ``(status, detail)`` for one persisted session.

    Delegates to the SAME staleness check the serving path uses rather than re-deriving one.
    A second, independently-written staleness rule is a second thing to drift; this surface
    is only useful if it agrees with what tg would actually do when serving.
    """
    from tensor_grep.cli.session_store import SessionStaleError, _ensure_session_not_stale

    try:
        _ensure_session_not_stale(payload, detect_added_files=True)
    except SessionStaleError as exc:
        return _STATUS_STALE, str(exc)
    except Exception as exc:  # covered: test_an_unexpected_staleness_error_is_unknown_never_current
        # An unexpected failure is UNKNOWN, never "current" -- a check that cannot run has
        # not passed.
        return _STATUS_UNKNOWN, f"{type(exc).__name__}: {exc}"
    return _STATUS_CURRENT, None


def _unified_cache_status(root: Path) -> tuple[dict[str, Any] | None, str | None, str | None]:
    from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root
    from tensor_grep.cli.unified_cache import (
        MANIFEST_REL_PATH,
        check_view_freshness,
        compute_canonical_merkle_contract,
        load_unified_manifest,
    )

    cache_root = resolve_canonical_cache_root(root)
    manifest_path = cache_root / MANIFEST_REL_PATH
    if not manifest_path.exists() and not manifest_path.is_symlink():
        return None, None, None

    manifest = load_unified_manifest(cache_root)
    if manifest is None:
        unverified_detail = "manifest_v1.json could not be verified or decoded"
        return (
            {
                "root": str(cache_root),
                "status": _STATUS_UNKNOWN,
                "views": {},
                "detail": unverified_detail,
            },
            _STATUS_UNKNOWN,
            unverified_detail,
        )

    contract = compute_canonical_merkle_contract(cache_root)
    if contract is None:
        trunc_detail = (
            "repository file walk or source-address verification was incomplete "
            "(scan_limit, deadline, confinement, or unreadable path)"
        )
        return (
            {
                "root": str(cache_root),
                "status": _STATUS_UNKNOWN,
                "views": {},
                "detail": trunc_detail,
            },
            _STATUS_UNKNOWN,
            trunc_detail,
        )
    merkle_context, _source_address = contract
    matched_merkle: str | None = (
        merkle_context if merkle_context == manifest.get("merkle_root") else None
    )

    raw_views = manifest.get("views")
    views_dict = raw_views if isinstance(raw_views, dict) else {}
    view_names = tuple(str(k) for k in views_dict)
    fresh_map = (
        check_view_freshness(manifest, matched_merkle, view_names, repo_root=cache_root)
        if matched_merkle is not None and view_names
        else dict.fromkeys(view_names, False)
    )
    ready_views = [
        str(name)
        for name, entry in views_dict.items()
        if isinstance(entry, dict) and entry.get("ready") is True
    ]

    status: str
    detail: str | None = None
    if matched_merkle is None:
        status = _STATUS_STALE
        detail = "working tree changed since .tg_cache/manifest_v1.json was recorded"
    elif not ready_views:
        status = _STATUS_STALE
        detail = "no ready views in .tg_cache/manifest_v1.json"
    elif any(not fresh_map.get(name, False) for name in ready_views):
        stale_views = [name for name in ready_views if not fresh_map.get(name, False)]
        status = _STATUS_STALE
        detail = f"stale cache view(s): {', '.join(stale_views)}"
    elif (
        "symbols_v1" in views_dict
        and "symbols_v1" not in ready_views
        and (cache_root / ".tg_cache" / "symbols_v1" / "metadata.sqlite3").is_file()
    ):
        from tensor_grep.cli.unified_cache import symbols_view_matches_snapshot

        if not symbols_view_matches_snapshot(cache_root, allow_empty_seed=True):
            status = _STATUS_STALE
            detail = "stale cache view(s): symbols_v1"
        else:
            status = _STATUS_CURRENT
    else:
        status = _STATUS_CURRENT

    cache_info: dict[str, Any] = {
        "root": str(cache_root),
        "merkle_root": manifest.get("merkle_root"),
        "status": status,
        "views": {
            name: {
                "ready": bool(
                    isinstance(views_dict.get(name), dict) and views_dict[name].get("ready") is True
                ),
                "fresh": bool(fresh_map.get(name, False)),
            }
            for name in view_names
        },
    }
    if detail:
        cache_info["detail"] = detail
    return cache_info, status, detail


def check_freshness(root: Path) -> dict[str, Any]:
    """Report whether every persisted session for ``root`` still matches the working tree."""
    from tensor_grep.cli.session_store import get_session, list_sessions

    payload: dict[str, Any] = {
        "path": str(root),
        "sessions": [],
        "session_count": 0,
        "stale_session_count": 0,
        "unified_cache_stale": False,
        "stale_views": [],
        "stale_count": 0,
        "unknown_count": 0,
    }

    try:
        records = list_sessions(str(root))
    except Exception as exc:
        payload["result_incomplete"] = True
        payload["incomplete_reason"] = "session_index_unreadable"
        payload["remediation"] = (
            f"could not read the session index for {root} ({type(exc).__name__}). "
            "Freshness is UNRESOLVED, not proven current."
        )
        payload["status"] = _STATUS_UNKNOWN
        return payload

    for record in records:
        session_id = getattr(record, "session_id", None)
        if session_id is None:
            continue
        # Annotated because the two branches disagree: the `except` arm always produces a
        # detail string while `_session_status` returns `str | None` for the current case.
        # Without this, mypy narrows `detail` to `str` from whichever arm it sees first.
        status: str
        detail: str | None
        try:
            session_payload = get_session(session_id, str(root))
        except Exception as exc:
            status, detail = _STATUS_UNKNOWN, f"{type(exc).__name__}: {exc}"
        else:
            status, detail = _session_status(session_payload)

        entry: dict[str, Any] = {"session_id": session_id, "status": status}
        if detail:
            entry["detail"] = detail
        payload["sessions"].append(entry)
        if status == _STATUS_STALE:
            payload["stale_session_count"] += 1
            payload["stale_count"] += 1
        elif status == _STATUS_UNKNOWN:
            payload["unknown_count"] += 1

    payload["session_count"] = len(payload["sessions"])

    cache_info, cache_status, _ = _unified_cache_status(root)
    if cache_info is not None:
        payload["unified_cache"] = cache_info
        payload["stale_views"] = _compute_stale_views(cache_info, cache_status)
        if cache_status == _STATUS_STALE:
            payload["unified_cache_stale"] = True
            payload["stale_count"] += 1
        elif cache_status == _STATUS_UNKNOWN:
            payload["unknown_count"] += 1

    has_persisted_state = payload["session_count"] > 0 or cache_info is not None
    if not has_persisted_state:
        # THE floor. Never report a confident "current" for state that does not exist.
        payload["result_incomplete"] = True
        payload["incomplete_reason"] = "no_persisted_state"
        payload["remediation"] = (
            f"tg has no persisted session for {root}, so there is nothing whose freshness "
            "could be checked. This is UNRESOLVED, not a clean bill of health -- open one "
            "with `tg session open PATH` if you want served answers to be staleness-tracked."
        )
    elif payload["unknown_count"]:
        payload["result_incomplete"] = True
        payload["incomplete_reason"] = (
            "cache_state_unreadable"
            if payload["session_count"] == 0 and cache_status == _STATUS_UNKNOWN
            else "session_state_unreadable"
        )
        payload["remediation"] = (
            f"{payload['unknown_count']} session(s) could not be checked; their freshness is "
            "UNRESOLVED, not current."
        )

    if payload["stale_count"] > 0:
        payload["status"] = _STATUS_STALE
    elif payload.get("result_incomplete") or payload["unknown_count"] > 0:
        payload["status"] = _STATUS_UNKNOWN
    else:
        payload["status"] = "fresh"

    remediation = _build_freshness_remediation(payload, root)
    if remediation is not None:
        payload["remediation"] = remediation

    return payload


def freshness_command(path: str, *, json_output: bool) -> int:
    """CLI body for ``tg freshness``. Returns the process exit code."""
    import json

    import typer

    payload = check_freshness(Path(path).expanduser().resolve())
    typer.echo(json.dumps(payload, indent=2) if json_output else render_freshness_text(payload))
    # Three-state exit contract: 0 = everything checked and current; 2 = stale or UNRESOLVED.
    stale_or_unresolved = bool(payload.get("result_incomplete")) or payload["stale_count"] > 0
    return 2 if stale_or_unresolved else 0


def render_freshness_text(payload: dict[str, Any]) -> str:
    lines = [f"{payload['path']}"]
    for entry in payload["sessions"]:
        detail = f"  -- {entry['detail']}" if entry.get("detail") else ""
        lines.append(f"  {entry['status']:<8} {entry['session_id']}{detail}")
    uc = payload.get("unified_cache")
    if isinstance(uc, dict):
        uc_detail = f"  -- {uc['detail']}" if uc.get("detail") else ""
        lines.append(f"  {uc.get('status', 'unknown')!s:<8} unified_cache{uc_detail}")
    lines.append(
        f"sessions={payload['session_count']} stale={payload['stale_count']} "
        f"unknown={payload['unknown_count']}"
    )
    stale_views = payload.get("stale_views")
    if isinstance(stale_views, list) and stale_views:
        lines.append(f"stale_views: {', '.join(str(view) for view in stale_views)}")
    if payload.get("result_incomplete"):
        lines.append(f"INCOMPLETE RESULT ({payload.get('incomplete_reason')})")
    remediation = payload.get("remediation")
    if remediation:
        lines.append(f"remediation: {remediation}")
    return "\n".join(lines)


def _compute_stale_views(
    cache_info: dict[str, Any] | None,
    cache_status: str | None,
) -> list[str]:
    """Return sorted stale view names for ``unified_cache``, or ``[]`` when current."""
    if cache_info is None or cache_status == _STATUS_CURRENT:
        return []
    if cache_status == _STATUS_STALE:
        views = cache_info.get("views")
        if isinstance(views, dict) and views:
            has_ready_view = any(
                isinstance(info, dict) and info.get("ready") is True for info in views.values()
            )
            if not has_ready_view:
                return ["manifest_v1"]
            stale = sorted(
                str(name)
                for name, info in views.items()
                if isinstance(info, dict) and not info.get("fresh", False)
            )
            if stale:
                return stale
        return ["manifest_v1"]
    if (
        cache_status == _STATUS_UNKNOWN
        and cache_info.get("detail") == "manifest_v1.json could not be verified or decoded"
    ):
        return ["manifest_v1"]
    return []


def _build_freshness_remediation(payload: dict[str, Any], root: Path) -> str | None:
    """Build an actionable remediation hint when ``status == 'stale'`` and result is complete."""
    del root
    if payload.get("result_incomplete"):
        return None
    if payload.get("status") != _STATUS_STALE:
        return None
    unified_stale = bool(payload.get("unified_cache_stale"))
    stale_sessions = int(payload.get("stale_session_count") or 0)
    raw_stale_views = payload.get("stale_views")
    symbols_stale = isinstance(raw_stale_views, list) and "symbols_v1" in raw_stale_views
    if unified_stale and stale_sessions == 0:
        if symbols_stale:
            return (
                "Unified cache (.tg_cache/manifest_v1.json) is out of date with the working tree "
                "(symbols_v1 is stale). Rebuild symbols with 'tg map <path>' and then rerun "
                "'tg prepare <path> \"<query>\"' (or 'tg search --index \"<pattern>\" <path>' "
                "for trigram views) to align the manifest."
            )
        return (
            "Unified cache (.tg_cache/manifest_v1.json) is out of date with the working tree. "
            "Run 'tg prepare <path> \"<query>\"' (or 'tg search --index \"<pattern>\" <path>' "
            "for trigram views) to refresh it."
        )
    if stale_sessions > 0 and not unified_stale:
        return (
            "Saved session snapshot(s) are stale. "
            "Run 'tg session refresh <session_id> <path>' for each stale session to refresh it."
        )
    if unified_stale and stale_sessions > 0:
        if symbols_stale:
            return (
                "Unified cache (.tg_cache/manifest_v1.json) and saved session snapshot(s) are "
                "out of date with the working tree (symbols_v1 is stale). Rebuild symbols with "
                "'tg map <path>', rerun 'tg prepare <path> \"<query>\"' (or 'tg search "
                '--index "<pattern>" <path>\' for trigram views) to align the manifest, and run '
                "'tg session refresh <session_id> <path>' for each stale session."
            )
        return (
            "Unified cache (.tg_cache/manifest_v1.json) and saved session snapshot(s) are out of "
            "date with the working tree. Run 'tg prepare <path> \"<query>\"' (or 'tg search "
            '--index "<pattern>" <path>\' for trigram views) and '
            "'tg session refresh <session_id> <path>' for each stale session to refresh them."
        )
    return None
