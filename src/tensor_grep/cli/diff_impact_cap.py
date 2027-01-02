"""Whether diff-impact evidence is complete enough for small counts to be believed."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.diff_impact_risk import apply_incomplete_evidence_floor
from tensor_grep.cli.repo_map_coverage_gaps import blocking_gaps
from tensor_grep.cli.sql_query import _IMPORT_BEARING_SUFFIXES


def defining_files(symbols: list[dict[str, Any]]) -> dict[str, set[str]]:
    """The files that define each name, in one pass over the map."""
    files: dict[str, set[str]] = {}
    for symbol in symbols:
        if symbol.get("kind") != "module":  # Rust: `mod run;` only names the file
            files.setdefault(str(symbol.get("name")), set()).add(str(symbol.get("file")))
    return files


def radius_is_doubtful(radius: dict[str, Any], files_defining: int) -> bool:
    """Whether one changed symbol's caller count may be short, or be another symbol's."""
    callers = radius.get("callers")
    return bool(
        radius.get("no_match")
        or radius.get("partial")
        or radius.get("result_incomplete")
        or not isinstance(callers, list)
        or sum(d.get("kind") != "module" for d in radius.get("definitions") or []) > 1
        # A caller's import narrows `definitions`; the other file's callers stay uncertain.
        or files_defining > 1
        # One caller that was found does not show that an unread file holds no other.
        or blocking_gaps(radius.get("resolution_gaps") or [], answer_empty=True)
    )


def apply_evidence_floor(
    payload: dict[str, Any],
    risk_tier: str,
    risk_reasons: list[str],
    *,
    doubt: bool,
    resolved: bool,
) -> tuple[str, list[str]]:
    """At least `high` unless small counts can be believed; may raise the payload's score."""
    # tg reads no symbols from these, so "no callers" says nothing about them.
    read = {s for spec in lang_registry.LANGUAGE_REGISTRY.values() for s in spec.suffixes}
    blind = _IMPORT_BEARING_SUFFIXES - read
    if not (
        doubt
        or payload["partial"]
        or payload["submodule_changed_files"]
        or any(Path(f).suffix.lower() in blind for f in payload["changed_files"])
        or (payload["changed_symbols"] and not resolved)
    ):
        return risk_tier, risk_reasons
    risk_tier, risk_reasons, payload["blast_radius_score"] = apply_incomplete_evidence_floor(
        risk_tier, risk_reasons, payload["blast_radius_score"]
    )
    return risk_tier, risk_reasons


def risk_cap_evidence_status(changed_symbols: list[dict[str, Any]], lookup_complete: bool) -> str:
    if not changed_symbols:
        return "not_applicable"
    return "complete" if lookup_complete else "incomplete"


def collect_test_reference_evidence(
    changed_symbols: list[dict[str, Any]],
    repo_map_payload: dict[str, Any],
    reference_lookup: Callable[
        [dict[str, Any], str, float | None, int | None, tuple[str, ...]], bool
    ],
    *,
    deadline_monotonic: float | None,
    max_repo_files: int | None,
    analysis_complete: bool,
    initial_complete: bool,
) -> bool:
    complete = initial_complete and analysis_complete and bool(changed_symbols)
    if not analysis_complete:
        return False
    if not changed_symbols:  # nothing left to look up, e.g. only unused removed symbols
        return initial_complete
    origins_by_name: dict[str, set[str]] = {}
    for symbol in changed_symbols:
        name = str(symbol.get("name", ""))
        origins_by_name.setdefault(name, set()).add(str(symbol.get("file", "")))
    evidence_by_name: dict[str, bool] = {}
    for symbol in changed_symbols:
        name = str(symbol.get("name", ""))
        if not name:
            complete = False
            continue
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            complete = False
            break
        if name not in evidence_by_name:
            evidence_by_name[name] = reference_lookup(
                repo_map_payload,
                name,
                deadline_monotonic,
                max_repo_files,
                tuple(sorted(origins_by_name[name])),
            )
        if not evidence_by_name[name]:
            complete = False
    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        complete = False
    return complete
