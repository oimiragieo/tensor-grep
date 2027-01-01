"""Render display-pagination and completeness caveats for CLI surfaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _omitted_files_gap(payload: dict[str, Any]) -> dict[str, Any] | None:
    """The files the symbol cache left out, in the shape of a coverage gap."""
    from tensor_grep.cli import repo_map_coverage_gaps as gaps

    omitted = payload.get("symbol_cache_coverage")
    if not (payload.get("partial") and isinstance(omitted, dict) and omitted.get("omitted_files")):
        return None
    entries = [(str(e.get("path")), str(e.get("reason"))) for e in omitted.get("sample", [])]
    if any("deadline" in reason for _, reason in entries):
        return None
    kind = "parse-cap" if omitted.get("parse_cap_only") else "unreadable"
    if kind == "unreadable":
        entries = [e for e in entries if not e[1].startswith("symbol cache file exceeds")]
    base = Path(str(payload["path"])) if payload.get("path") else None
    names = [gaps._sample_name(Path(path), base) for path, _ in entries[: gaps._SAMPLE_LIMIT]]
    return {
        "reason": gaps._REASON[kind],
        "remediation": gaps._REMEDIATION[kind],
        "files_sample": names,
    }


def coverage_gap_banner(payload: dict[str, Any]) -> str | None:
    """Banner for a scan that was blocked by a coverage gap, naming that gap's OWN remedy.

    Built from the structured `coverage_gap_limit` stamp (never the generic "the scan did not
    finish" text, whose remedy names --max-repo-files -- the wrong knob for a parse-cap or syntax
    error). ASCII-only: it prints to Windows consoles."""
    limit = payload.get("coverage_gap_limit")
    if payload.get("incomplete_reason_class") == "coverage_gap" and not limit:
        limit = {
            "possibly_truncated": True,
            "reason": payload.get("incomplete_reason"),
            "remediation": payload.get("scan_remediation"),
        }
    if not (isinstance(limit, dict) and limit.get("possibly_truncated")):
        limit = _omitted_files_gap(payload)
        if limit is None:
            return None
    reason = str(limit.get("reason") or "files were skipped by the symbol graph")
    remedy = str(limit.get("remediation") or "narrow PATH")
    sample = ", ".join(str(name) for name in limit.get("files_sample", []))
    where = f" (e.g. {sample})" if sample else ""
    return (
        f"INCOMPLETE RESULT: {reason}{where}, so definitions/callers may be missing. "
        f"Remedy: {remedy}."
    )


def _output_limit_note(payload: dict[str, Any]) -> str | None:
    """Describe exact display omissions without classifying the analysis as incomplete."""
    limit = payload.get("output_limit")
    if not isinstance(limit, dict):
        return None

    def _omitted(flag_key: str, total_key: str, returned_key: str, omitted_key: str) -> int | None:
        if not limit.get(flag_key):
            return None
        if limit.get(omitted_key) is not None:
            return max(0, int(limit[omitted_key]))
        return max(0, int(limit.get(total_key, 0)) - int(limit.get(returned_key, 0)))

    dropped: list[str] = []
    knobs: set[str] = set()
    callers_omitted = _omitted(
        "callers_truncated", "total_callers", "returned_callers", "omitted_callers"
    )
    if callers_omitted:
        dropped.append(f"{callers_omitted} caller(s)")
        knobs.add("--max-callers")
    files_omitted = _omitted("files_truncated", "total_files", "returned_files", "omitted_files")
    if files_omitted:
        dropped.append(f"{files_omitted} file(s)")
        knobs.add("--max-files")
    tests_omitted = _omitted("tests_truncated", "total_tests", "returned_tests", "omitted_tests")
    tests_knob = (
        "--max-files" if "max_files" in limit else "--max-tests" if "max_tests" in limit else None
    )
    if tests_omitted and tests_knob is not None:
        dropped.append(f"{tests_omitted} test file(s)")
        knobs.add(tests_knob)
    consumers_omitted = _omitted(
        "import_consumers_truncated",
        "total_import_consumers",
        "returned_import_consumers",
        "omitted_import_consumers",
    )
    if consumers_omitted:
        dropped.append(f"{consumers_omitted} import consumer(s)")
        knobs.add("--max-files")
    if not dropped and limit.get("possibly_truncated"):
        map_files_omitted = max(
            0,
            int(
                limit.get(
                    "omitted_files",
                    int(limit.get("original_files", 0)) - int(limit.get("emitted_files", 0)),
                )
            ),
        )
        map_tests_omitted = max(
            0,
            int(
                limit.get(
                    "omitted_tests",
                    int(limit.get("total_tests", 0)) - int(limit.get("returned_tests", 0)),
                )
            ),
        )
        if map_files_omitted:
            dropped.append(f"{map_files_omitted} file(s)")
            knobs.add("--max-files")
        if map_tests_omitted:
            dropped.append(f"{map_tests_omitted} test file(s)")
            knobs.add("--max-files")
    if not dropped:
        return None
    knob_text = "--max-callers/--max-files" if len(knobs) == 2 else knobs.pop()
    return f"OUTPUT LIMITED: display omitted {' and '.join(dropped)}; raise {knob_text} to see more"
