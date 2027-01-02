"""Canonical vocabulary for recognising a DISCLOSED incomplete result.

Task #276 slice C0. When the native search path learns to exit 2 on an incomplete walk, every
exit-code consumer must become three-state aware: ``0``/``1`` parse output, ``2`` parse output
AND read the incompleteness marker, ``>2`` error.

This module exists so that vocabulary lives in exactly ONE place. It is deliberately a package
module rather than a copy-pasted tuple: `scripts/agent_readiness.py`, `benchmarks/
run_rg_parity_benchmarks.py` and `benchmarks/run_gpu_native_benchmarks.py` are three separate
entry points that all already import from ``tensor_grep.cli``, and three private copies of a
marker list would drift the first time a fifth cause is added. Fix the class, not the instance.

THE DESIGN POINT -- this is an ALLOW-LIST, never a bare ``returncode == 2`` tolerance. Exit 2 is
overloaded: it is what an honest incomplete scan returns, but it is ALSO what a catastrophic
failure returns -- a regex syntax error, an unresolvable engine -- exactly as in ripgrep, whose
own documentation describes 2 as "true for both catastrophic errors ... and soft errors". A
consumer that tolerates the bare code would swallow every one of those and become a check that
cannot fail.
"""

from __future__ import annotations

import sys
from typing import Any


def is_positive_finite_deadline(value: object) -> bool:
    """Return True when ``value`` is a positive finite real number usable as a deadline."""
    # Range check avoids OverflowError from math.isfinite() on huge ints like 10**400.
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and 0 < value <= sys.float_info.max
    )


def apply_scanner_incompleteness_tuple(
    result: Any,
    payload: dict[str, Any],
    project_inc: object,
    project_unreadable: object = None,
) -> None:
    """Merge ``project_cfg['scanner_incompleteness']`` into ``result`` and ``payload``."""
    if isinstance(project_inc, tuple) and len(project_inc) == 2:
        reason_class, reason = str(project_inc[0]), str(project_inc[1])
        if reason_class == "scan_limit":
            payload["scan_truncated"] = True
        prior = result.incomplete_reason
        if not result.result_incomplete:
            result.incomplete_reason_class = reason_class
            result.incomplete_reason = reason
            result.result_incomplete = True
        elif reason_class == "unreadable_path" and result.incomplete_reason_class != reason_class:
            result.incomplete_reason_class = reason_class
            result.incomplete_reason = f"{reason} (prior budget stop: {prior})" if prior else reason
        elif reason not in (prior or ""):
            result.incomplete_reason = f"{prior}; {reason}" if prior else reason
    if (
        isinstance(project_unreadable, dict)
        and isinstance(project_unreadable.get("count"), int)
        and not isinstance(project_unreadable.get("count"), bool)
        and project_unreadable["count"] > 0
    ):
        existing = payload.get("unreadable_paths")
        proj_sample = list(project_unreadable.get("sample") or [])
        if isinstance(existing, dict):
            existing_sample = list(existing.get("sample") or [])
            payload["unreadable_paths"] = {
                "count": int(existing.get("count", 0)) + project_unreadable["count"],
                "sample": list(dict.fromkeys(existing_sample + proj_sample)),
            }
        else:
            payload["unreadable_paths"] = {
                "count": project_unreadable["count"],
                "sample": proj_sample,
            }


# Two homes, because the marker's location differs by route and BOTH are load-bearing:
#   * the JSON envelope's keys, written only when the result is genuinely incomplete
#     (`formatters/json_fmt.py:127`, `:140`) -- so a complete envelope never carries them;
#   * the plain-text route's stderr sentinel (`backends/ripgrep_backend.py:143`, `:324`, `:443`,
#     and the timeout variant at `:187`).
# An independent audit caught why the second is required: a JSON-key-only check has a treatment
# arm that can never fire for a caller that only exercises plain-text routes.
INCOMPLETENESS_MARKERS: tuple[str, ...] = (
    "result_incomplete",
    "incomplete_reason_class",
    "keeping partial results",
)


# Causes a bigger budget CAN fix, in BOTH spellings the product ships. The two vocabularies are
# deliberately NOT unified (#293): `truncation_cause` is hyphenated, `incomplete_reason_class` /
# `partial_reason` are underscored, each is internally consistent, and renaming either breaks a
# documented contract for no correctness gain. So this maps both rather than normalising.
_BUDGET_REMEDIABLE_CAUSES: frozenset[str] = frozenset({
    "project-files",  # the --max-files/--max-repo-files count cap -- raise it
    "max-scan-entries",  # DirectoryScanner's own entry budget -- raise it
    "scan_limit",  # underscored sibling of the above
    "deadline",  # the --deadline wall-clock bound -- raise it
    "timeout",  # a per-file/subprocess wall-clock bound -- raise it
})


def budget_remediable(cause: str | None) -> bool:
    """Can a BIGGER budget fix this truncation cause? Fail-closed.

    Task #307-C. The knowledge this encodes already existed -- but only inside
    `tests/unit/test_truncation_cause_vocabulary_ratchet.py`, which meant CI could branch on it and
    the shipped CLI could not. `budget_remediable` was emitted by exactly ONE surface (the MCP
    `scan_limit` object, `mcp_server.py`, task #283) while every CLI route stamped a cause with no
    machine-branchable "is a retry worth it?" flag. A consumer that cannot tell
    `raise --max-repo-files` from `you will never read that directory` retries forever or gives up
    on a fixable scan.

    ALLOW-LIST, never a deny-list (#282). ``unreadable-path``/``unreadable_path`` is the value that
    must return False, but enumerating the *unsafe* cases fails OPEN on any cause a future author
    adds and this function has not been taught -- an unrecognised cause would be advertised as
    "just raise the limit", which is the wrong-knob advice #283 exists to prevent. So: name the
    SAFE causes, and return False for everything else including ``None`` and ``"unknown"``.
    """
    return cause in _BUDGET_REMEDIABLE_CAUSES


def disclosed_incomplete(stdout: str | None, stderr: str | None) -> bool:
    """True when an exit-2 run DISCLOSED that its scan was incomplete.

    Merely naming a path is not a disclosure: a bare ``permission denied`` line with no sentinel
    is indistinguishable from a hard failure, so it deliberately returns False.
    """
    haystack = f"{stdout or ''} {stderr or ''}"
    return any(marker in haystack for marker in INCOMPLETENESS_MARKERS)


def incomplete_class_fragment(results: Any) -> dict[str, str]:
    """`incomplete_reason_class` as a splat-able fragment, emitted ONLY when classified.

    MCP carried `result_incomplete` (14 sites) and the free-text `incomplete_reason`, but never
    the closed-vocabulary CLASS the CLI has emitted since task #276 slice 1 -- so an agent on the
    most machine-facing surface tg has could learn THAT a result was partial but had to
    string-sniff prose to learn WHY. `docs/CONTRACTS.md` introduced the class precisely so callers
    would not have to do that.

    Returns an EMPTY dict when unclassified, so `**` contributes nothing and a payload without a
    classified cause stays byte-identical to contract 1.5.0. Emitting `null` instead would teach
    readers to skip the key, which is how a disclosure field quietly becomes decoration.

    NOTE the asymmetry, because it is deliberate and a caller must not get it backwards: an
    ABSENT class means "cause not classifiable", NOT "scan complete". Completeness is carried by
    `result_incomplete` alone. See the AST-backend-failure site, which sets `result_incomplete`
    and deliberately emits no class rather than mislabelling a backend bug as `unreadable_path`.

    Distinct from MCP's own `truncation_cause` on the `scan_limit` object, which has an explicit
    `"unknown"` member and its own hyphenated vocabulary. Task #293 settled that these two must
    NOT be unified; this helper only ever emits the CLI-family value it is handed.

    THE TWO ERROR ENVELOPES ARE NOT ALIKE, and an audit corrected me on this. Both set
    `result_incomplete: True` as a literal rather than from the aggregate:

    * `broad_scan_refused` DOES classify, as `"scan_limit"`. I first argued it should not --
      "it already has `error.code`, so the class adds nothing" -- but that reasoning was wrong.
      The site reports `truncated: true` AND `result_incomplete: true`, which is a scan-policy
      ceiling: precisely what `scan_limit` denotes. My objection was that "raise the limit" and
      "narrow the scope" are different remedies, but the class encodes BUDGET-REMEDIABILITY, and
      both of those are budget-remediable. `error.code` is a sibling signal, not a substitute.
    * `invalid_input` does NOT classify. Nothing was walked and the request never became a scan,
      so no member of a completeness vocabulary applies. It still routes through this helper so
      the coverage is structural: every serialized `result_incomplete` payload goes through one
      place, and this one legitimately contributes `{}`.

    Recorded because "already has an error code" is a seductive reason to skip a disclosure, and
    it was wrong once here already.

    Relocated from `mcp_server.py` (P3, MCP incompleteness envelope standardization) alongside
    `unified_incomplete_envelope` below, since both derive the MCP incompleteness vocabulary and
    belong in the module that owns that vocabulary rather than in the MCP tool-registration file.
    """
    value = getattr(results, "incomplete_reason_class", None)
    return {"incomplete_reason_class": value} if value else {}


def unified_incomplete_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    """P3: derive the unified MCP `incomplete` envelope from a tool's existing,
    surface-specific incompleteness signals (`result_incomplete`,
    `incomplete_reason`, `budget_remediable`), so every MCP tool response gains
    ONE consistent field a client can check regardless of which tool it called --
    without touching any of those legacy fields (purely additive; the caller uses
    ``setdefault`` so a tool that already sets its own ``incomplete`` key wins
    outright).

    Falls back to ``{"status": False, "cause": None, "budget_remediable": False}``
    for a tool with no incompleteness concept at all.
    """
    # A tool can signal incompleteness via `result_incomplete` OR a separate `truncated` flag
    # (e.g. tg_search's scan-capped no-match envelope stamps `truncated` from a distinct
    # scan_capped derivation that is not routed through all_results.result_incomplete). Keying
    # on `result_incomplete` alone silently reports a genuinely truncated response as complete.
    #
    # A multi-root aggregate (tg_query) signals incompleteness a THIRD way: `partial: true` when
    # the shared deadline truncated the root fan-out. And even a NON-partial aggregate can carry
    # an incomplete CHILD: results_by_root[*] holds each root's own already-stamped `incomplete`
    # object (stamped when that root's single-root response was built), so the parent must check
    # those too rather than only its own top-level fields (Codex Sol delta-verification audit,
    # 2026-09-06).
    nested_incomplete = False
    results_by_root = payload.get("results_by_root")
    if isinstance(results_by_root, dict):
        for child in results_by_root.values():
            # A root that answered with an error was not searched, whatever its own flag says.
            if isinstance(child, dict) and (
                child.get("error") or child.get("incomplete", {}).get("status")
            ):
                nested_incomplete = True
                break

    # scan_limit.truncation_cause/.budget_remediable are the ACTIONABLE signal (a fail-closed
    # allowlist -- "scan_limit"/"unreadable_path"/"unknown", per AGENTS.md) when a tool sets
    # them; preferring them over the generic "truncated" fallback keeps a client from losing
    # the one piece of information that tells it whether raising a budget will even help.
    #
    # scan_limit.possibly_truncated ITSELF must also drive `status` -- round-3 final-verification
    # audit finding: `tg_repo_map` injects `build_repo_map`'s raw dict verbatim, and that dict can
    # carry ONLY a nested scan_limit (possibly_truncated=True + cause + remediable) with no
    # top-level truncated/partial/result_incomplete sibling. Reading the cause/remediable fields
    # without also folding possibly_truncated into `status` left that shape reporting complete.
    scan_limit = payload.get("scan_limit")
    scan_limit_truncated = (
        bool(scan_limit.get("possibly_truncated")) if isinstance(scan_limit, dict) else False
    )
    scan_limit_cause = scan_limit.get("truncation_cause") if isinstance(scan_limit, dict) else None
    scan_limit_remediable = (
        scan_limit.get("budget_remediable") if isinstance(scan_limit, dict) else None
    )

    # tg_search/tg_ast_search emit scan_limit {max_repo_files, scanned_files, possibly_truncated}
    # WITHOUT a cause when only the per-call file-count cap tripped -- exactly what a larger
    # max_repo_files fixes. Require the max_repo_files key so any other cause-less shape stays
    # fail-closed.
    # council wave-2b r28: infer ONLY for cap-only incompleteness. An explicit reason that is not
    # a budget class (e.g. an AST backend failure) or a nested incompleteness means a bigger
    # budget cannot make the answer complete, so the inference must not fire.
    _explicit_reason = payload.get("incomplete_reason")
    _explicit_is_budget = payload.get("incomplete_reason_class") in {
        "scan_limit",
        "deadline",
        "timeout",
    }
    if (
        scan_limit_truncated
        and scan_limit_cause is None
        and scan_limit_remediable is None
        and isinstance(scan_limit, dict)
        and "max_repo_files" in scan_limit
        and (_explicit_reason is None or _explicit_is_budget)
        and not nested_incomplete
    ):
        scan_limit_cause = "scan_limit"
        scan_limit_remediable = True

    # unreadable_paths is `build_repo_map`'s own top-level signal, deliberately kept separate
    # from scan_limit (a permission-denied path is never fixed by raising a budget), with no
    # result_incomplete/truncated/partial sibling of its own -- another shape status must check.
    unreadable_paths = payload.get("unreadable_paths")
    has_unreadable_paths = bool(
        isinstance(unreadable_paths, dict) and unreadable_paths.get("count")
    )

    status = (
        bool(payload.get("result_incomplete", False))
        or bool(payload.get("truncated", False))
        or bool(payload.get("partial", False))
        or nested_incomplete
        or scan_limit_truncated
        or has_unreadable_paths
    )

    # unreadable_path OUTRANKS EVERY budget cause when both fire (docs/CONTRACTS.md:24-27):
    # no budget increase makes a path readable, so reporting any budget cause hands the caller a
    # knob that cannot help.
    #
    # The contract scope is EXACT: `unreadable_path` outranks every BUDGET cause -- it says
    # nothing about non-budget reasons. So unreadable beats scan_limit and any explicit reason
    # CLASSIFIED as a budget cause, and leaves anything else alone. An earlier draft made
    # unreadable win UNCONDITIONALLY, which silently overwrote legitimate non-budget reasons.
    #
    # The budget classes come from `incomplete_reason_class`, which is the field that actually
    # carries the classification (`cli/main.py` sets "deadline"/"scan_limit";
    # `ripgrep_backend.py` sets "timeout"); `incomplete_reason` itself is free text.
    _BUDGET_CLASSES = {"scan_limit", "deadline", "timeout"}
    explicit_reason = payload.get("incomplete_reason")
    explicit_class = payload.get("incomplete_reason_class")
    explicit_is_budget = explicit_class in _BUDGET_CLASSES

    cause: Any | None
    if has_unreadable_paths and (explicit_reason is None or explicit_is_budget):
        cause = "unreadable_path"
    else:
        cause = explicit_reason
        if cause is None and has_unreadable_paths:
            cause = "unreadable_path"
        if cause is None and scan_limit_cause is not None:
            cause = scan_limit_cause
    if cause is None and payload.get("truncated"):
        cause = "truncated"
    if cause is None and payload.get("partial"):
        cause = "partial"
    if cause is None and nested_incomplete:
        cause = "nested_incomplete"
    if cause is not None and not isinstance(cause, str):
        cause = str(cause)
    # Fixing only the cause leaves `budget_remediable=True` beside `cause="unreadable_path"` --
    # a self-contradicting envelope that still tells the caller to raise a budget.
    remediable = (
        False
        if has_unreadable_paths
        else bool(
            scan_limit_remediable
            if scan_limit_remediable is not None
            else payload.get("budget_remediable", False)
        )
    )
    # A deadline stamps only `partial` and `deadline_limit`; name it as the CLI does.
    deadline_limit = payload.get("deadline_limit")
    if (
        isinstance(deadline_limit, dict)
        and deadline_limit.get("deadline_exceeded")
        and not has_unreadable_paths
        and (explicit_reason is None or explicit_is_budget)
    ):
        status, cause, remediable = True, "deadline", True
    return {
        "status": status,
        "cause": cause,
        "budget_remediable": remediable if status else False,
    }
