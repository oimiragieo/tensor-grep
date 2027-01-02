"""Empty diff-impact response payload."""

from __future__ import annotations

import posixpath
from pathlib import Path
from typing import Any

from tensor_grep.cli.diff_impact_risk import apply_incomplete_evidence_floor


def _normalize_impact_path(raw: str, root: Path) -> str:
    """Normalize an affected file/test path to canonical POSIX repo-relative form when inside root."""
    normalized = raw.replace("\\", "/").strip()
    if not normalized:
        return ""
    candidate = Path(raw)
    try:
        root_resolved = root.resolve()
        target = candidate if candidate.is_absolute() else (root_resolved / candidate)
        resolved = target.resolve()
        if resolved.is_relative_to(root_resolved):
            return resolved.relative_to(root_resolved).as_posix()
        return resolved.as_posix()
    except OSError:
        collapsed = posixpath.normpath(normalized)
        return "" if collapsed == "." else collapsed


def _empty_payload(
    root: Path,
    ref: str | None,
    staged: bool,
    *,
    partial: bool,
    reason: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "root": str(root).replace("\\", "/"),
        "ref": ref,
        "staged": staged,
        "changed_files": [],
        "changed_symbols": [],
        "callers": [],
        "affected_files": [],
        "affected_tests": [],
        "blast_radius_score": 0.0,
        "risk_tier": "low",
        "risk_reasons": [],
        "risk_cap_evidence": "not_applicable",
        "partial": partial,
        "downgrade_reasons": [reason] if partial and reason else [],
        "symbol_count": 0,
        "caller_count": 0,
        "file_count": 0,
        "test_count": 0,
        "deleted_files": [],
        "not_analyzed_paths": [],
        "unparsed_changed_files": [],
        "binary_files": [],
        "mode_changed_files": [],
        "submodule_changed_files": [],
        "result_incomplete": partial,
        "incomplete_reason": reason if partial else None,
    }
    if partial:
        payload["error"] = error
        payload["risk_tier"], payload["risk_reasons"], payload["blast_radius_score"] = (
            apply_incomplete_evidence_floor("low", [], 0.0)
        )
    return payload


def _build_diff_impact_payload(
    *,
    root: Path,
    ref: str | None,
    staged: bool,
    changed_files: list[str],
    changed_symbols: list[dict[str, Any]],
    union_callers: list[dict[str, Any]],
    sorted_affected_files: list[str],
    sorted_tests: list[str],
    overall_score: float,
    risk_tier: str,
    risk_reasons: list[str],
    partial: bool,
    downgrade_reasons: list[str],
    deleted_files: list[str],
    not_analyzed_paths: list[dict[str, Any]],
    binary_files: list[str],
    mode_changed_files: list[str],
    submodule_changed_files: list[str],
    partial_reasons: list[str],
    uncertainty_fields: dict[str, Any],
) -> dict[str, Any]:
    return {
        "root": str(root).replace("\\", "/"),
        "ref": ref,
        "staged": staged,
        "changed_files": changed_files,
        "changed_symbols": changed_symbols,
        "callers": union_callers,
        "affected_files": sorted_affected_files,
        "affected_tests": sorted_tests,
        "blast_radius_score": overall_score,
        "risk_tier": risk_tier,
        "risk_reasons": risk_reasons,
        "risk_cap_evidence": "incomplete",
        "partial": partial,
        "downgrade_reasons": downgrade_reasons,
        "symbol_count": len(changed_symbols),
        "caller_count": len(union_callers),
        "file_count": len(sorted_affected_files),
        "test_count": len(sorted_tests),
        "deleted_files": deleted_files,
        "not_analyzed_paths": not_analyzed_paths,
        "unparsed_changed_files": sorted(
            entry["path"]
            for entry in not_analyzed_paths
            if entry["reason"].startswith(("coverage_gap", "extraction_failed"))
        ),
        "binary_files": binary_files,
        "mode_changed_files": mode_changed_files,
        "submodule_changed_files": submodule_changed_files,
        "result_incomplete": partial,
        "incomplete_reason": (partial_reasons[0] if partial and partial_reasons else None),
        **uncertainty_fields,
        **(
            {"incomplete_reason_class": "coverage_gap"}
            if partial and partial_reasons[:1] == ["coverage_gap"]
            else {}
        ),
    }


def _emit_diff_impact_output(payload: dict[str, Any], *, json_output: bool) -> None:
    import json

    import typer

    if json_output:
        typer.echo(json.dumps(payload, indent=2))
        return
    from tensor_grep.cli import main as cli_main

    if not payload.get("error"):  # a failed run is not a scan that ran out of time
        cli_main._emit_scan_incompleteness_banner(payload)
    if payload.get("result_incomplete"):
        typer.echo(f"Diff impact INCOMPLETE: {payload.get('incomplete_reason')}", err=True)
    if payload.get("error"):
        typer.echo(f"Error: {payload['error']}", err=True)
    typer.echo(
        f"Diff impact: changed_files={len(payload['changed_files'])} changed_symbols={payload['symbol_count']} "
        f"callers={payload['caller_count']} affected_files={len(payload['affected_files'])} "
        f"affected_tests={payload['test_count']} score={payload['blast_radius_score']} risk={payload['risk_tier']} "
        f"reasons={','.join(payload.get('risk_reasons', []))}"
    )
