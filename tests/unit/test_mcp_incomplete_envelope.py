"""P3 -- unified `incomplete` envelope across every MCP tool response.

Adds a consistent additive top-level field to every tool JSON envelope:

    "incomplete": {"status": bool, "cause": str | None, "budget_remediable": bool}

so a client can check ONE field regardless of which tool it called, instead of
knowing each tool's surface-specific incompleteness vocabulary
(`result_incomplete` / `incomplete_reason` / `truncation_cause` / ...).

This must be purely additive: existing `result_incomplete`, `incomplete_reason`,
`incomplete_reason_class`, `truncation_cause`, and `budget_remediable` fields must
be left untouched (zero regressions on the existing partial-results contract
documented in the tensor-grep-architecture-contract skill).
"""

import json

import pytest

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli import mcp_server
from tensor_grep.cli.incompleteness import unified_incomplete_envelope
from tensor_grep.cli.mcp_server import (
    _TG_MCP_SERVER_CONTRACT_VERSION,
    _inject_mcp_contract_fields,
    tg_mcp_capabilities,
    tg_repo_map,
    tg_session_list,
    tg_session_open,
)
from tensor_grep.core import completeness
from tensor_grep.core.completeness import CompletenessEvidence, project
from tensor_grep.core.result import SearchResult

# Frozen truth table fixtures (mirrors test_completeness_projection.py's TRUTH_TABLE) --
# AGT-07 Task 09's "migrate one consumer first; run every truth-table row through old and
# new projections" requirement, applied to the migrated consumer (_inject_mcp_contract_fields).
_TRUTH_TABLE_PAYLOADS: list[tuple[str, dict[str, object]]] = [
    ("complete_empty_scan", {}),
    ("display_cap_only", {"result_incomplete": False}),
    (
        "file_scan_cap",
        {
            "scan_limit": {
                "possibly_truncated": True,
                "truncation_cause": "scan_limit",
                "budget_remediable": True,
            }
        },
    ),
    (
        "deadline",
        {"incomplete_reason": "deadline", "result_incomplete": True, "budget_remediable": True},
    ),
    ("unreadable_path", {"unreadable_paths": {"count": 2}}),
    (
        "mixed_roots_one_partial",
        {"partial": True, "results_by_root": {"a": {"incomplete": {"status": True}}}},
    ),
    (
        "unknown_legacy_evidence",
        {"result_incomplete": True, "incomplete_reason": "some_future_cause_not_yet_classified"},
    ),
]


def _assert_incomplete_envelope(result: str, tool_name: str) -> dict:
    parsed = json.loads(result)
    assert isinstance(parsed, dict), f"{tool_name}: response is not a dict"
    assert "incomplete" in parsed, f"{tool_name}: incomplete envelope missing; keys={list(parsed)}"
    envelope = parsed["incomplete"]
    assert isinstance(envelope, dict), f"{tool_name}: incomplete must be an object"
    assert set(envelope) == {"status", "cause", "budget_remediable"}, (
        f"{tool_name}: unexpected incomplete envelope keys={list(envelope)}"
    )
    assert isinstance(envelope["status"], bool)
    assert envelope["cause"] is None or isinstance(envelope["cause"], str)
    assert isinstance(envelope["budget_remediable"], bool)
    return parsed


def test_incomplete_envelope_present_on_normally_complete_tool() -> None:
    """A tool with no incompleteness concept still gets the default-false envelope."""
    parsed = _assert_incomplete_envelope(tg_mcp_capabilities(), "tg_mcp_capabilities")
    assert parsed["incomplete"] == {
        "status": False,
        "cause": None,
        "budget_remediable": False,
    }


def test_incomplete_envelope_present_on_repo_map() -> None:
    _assert_incomplete_envelope(tg_repo_map("."), "tg_repo_map")


@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("tg_symbol_defs", {"symbol": "hello"}),
        ("tg_symbol_source", {"symbol": "hello"}),
        ("tg_symbol_impact", {"symbol": "hello"}),
        ("tg_symbol_refs", {"symbol": "hello"}),
        ("tg_symbol_callers", {"symbol": "hello"}),
        ("tg_symbol_blast_radius_plan", {"symbol": "hello"}),
        ("tg_symbol_blast_radius", {"symbol": "hello"}),
        ("tg_symbol_blast_radius_render", {"symbol": "hello"}),
        ("tg_repo_map", {}),
        ("tg_ruleset_scan", {"ruleset": "security"}),
        ("tg_navigate", {"action": "defs", "symbol": "hello"}),
        ("tg_impact", {"action": "impact", "symbol": "hello"}),
        ("tg_scan", {"action": "scan", "ruleset": "security"}),
        ("tg_audit", {"action": "history"}),
        (
            "tg_rewrite",
            {"action": "plan", "pattern": "x", "replacement": "y", "lang": "python"},
        ),
    ],
)
def test_refusal_envelope_carries_the_incomplete_object(
    tmp_path, monkeypatch: pytest.MonkeyPatch, tool_name: str, kwargs: dict[str, object]
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(root))

    payload = json.loads(getattr(mcp_server, tool_name)(path=str(outside), **kwargs))

    expected_code = "unsupported_option" if tool_name == "tg_audit" else "invalid_input"
    assert payload["error"]["code"] == expected_code
    assert payload["incomplete"] == {
        "status": True,
        "cause": "error",
        "budget_remediable": False,
    }


def test_incomplete_envelope_present_on_session_open() -> None:
    """P3 gap-fix: tg_session_open previously bypassed the injector entirely
    (bare `json.dumps`), so `incomplete` was absent from its success response."""
    _assert_incomplete_envelope(tg_session_open("."), "tg_session_open")


def test_incomplete_envelope_present_on_session_list() -> None:
    """P3 gap-fix: tg_session_list previously bypassed the injector entirely
    (bare `json.dumps`), so `incomplete` was absent from its success response."""
    _assert_incomplete_envelope(tg_session_list("."), "tg_session_list")


def test_incomplete_envelope_derives_from_result_incomplete_true() -> None:
    """When a payload already carries `result_incomplete: true`, the unified
    envelope must reflect status=True and surface `incomplete_reason` as cause,
    while leaving the legacy fields byte-identical."""
    raw = json.dumps({
        "result_incomplete": True,
        "incomplete_reason": "scan hit max_repo_files",
        "incomplete_reason_class": "scan_limit",
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    # Legacy fields untouched.
    assert stamped["result_incomplete"] is True
    assert stamped["incomplete_reason"] == "scan hit max_repo_files"
    assert stamped["incomplete_reason_class"] == "scan_limit"
    # New unified envelope derived from them.
    assert stamped["incomplete"]["status"] is True
    assert stamped["incomplete"]["cause"] == "scan hit max_repo_files"


def test_incomplete_envelope_derives_from_truncated_when_result_incomplete_absent() -> None:
    """A tool can signal incompleteness via `truncated: true` (a scan-capped result) WITHOUT
    also setting `result_incomplete` -- e.g. tg_search's no-match envelope stamps both
    `truncated` (from a separate scan_capped derivation) and `result_incomplete` from a
    DIFFERENT source (all_results.result_incomplete), and the two can disagree. Codex Sol audit
    2026-09-06 CRITICAL finding: keying unified_incomplete_envelope on result_incomplete alone
    silently reports a genuinely truncated/capped response as incomplete.status=False."""
    raw = json.dumps({
        "result_incomplete": False,
        "truncated": True,
        "omitted_matches": 12,
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True
    assert stamped["truncated"] is True  # legacy field untouched


def test_incomplete_envelope_derives_from_partial_flag() -> None:
    """tg_query's multi-root aggregate stamps `partial: true` + `omitted_roots` (not
    `result_incomplete` or `truncated`) when the shared deadline truncates the root fan-out.
    Codex Sol delta-verification audit 2026-09-06 CRITICAL finding: unified_incomplete_envelope
    ignored both fields, so a genuinely partial multi-root response reported incomplete.status=False."""
    raw = json.dumps({
        "results_by_root": {"a": {}, "b": {}},
        "omitted_roots": ["c"],
        "partial": True,
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True
    assert stamped["partial"] is True  # legacy field untouched


def test_incomplete_envelope_aggregates_nested_results_by_root() -> None:
    """A tg_query aggregate can have NO top-level partial/omitted_roots (every root answered
    within budget) while one CHILD root's own response is itself incomplete (e.g. that root hit
    its own scan cap). The parent envelope must surface that, not just its own top-level fields."""
    raw = json.dumps({
        "results_by_root": {
            "a": {"incomplete": {"status": False, "cause": None, "budget_remediable": False}},
            "b": {"incomplete": {"status": True, "cause": "scan_limit", "budget_remediable": True}},
        },
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True


def test_incomplete_envelope_derives_status_from_unreadable_paths() -> None:
    """Round-3 Codex Sol final-verification audit finding: build_repo_map stamps a top-level
    `unreadable_paths: {count, sample}` key (repo_map.py, deliberately separate from scan_limit
    since "raise the budget" is the wrong remedy for a permission-denied directory) with NO
    accompanying result_incomplete/truncated/partial sibling. tg_repo_map injects that dict
    verbatim, so a repo walk that hit an unreadable path reported incomplete.status=False."""
    raw = json.dumps({
        "unreadable_paths": {"count": 2, "sample": ["/root/locked"]},
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True
    assert stamped["incomplete"]["cause"] == "unreadable_path"
    # Not budget-remediable -- raising a scan cap does not fix a permission-denied path.
    assert stamped["incomplete"]["budget_remediable"] is False


def test_incomplete_envelope_derives_status_from_scan_limit_possibly_truncated_alone() -> None:
    """Round-3 Codex Sol final-verification audit finding: status was derived from
    result_incomplete/truncated/partial/nested children, but NEVER from
    scan_limit.possibly_truncated itself -- it only read scan_limit's cause/remediable fields
    AFTER status was already true from something else. tg_repo_map injects build_repo_map's
    raw dict verbatim (mcp_server.py tg_repo_map), and build_repo_map can emit a payload with
    ONLY nested scan_limit.possibly_truncated=True and no top-level truncated/partial/
    result_incomplete sibling -- exactly the production shape this test reproduces without the
    masking top-level truncated=True the prior (now-fixed) test accidentally included."""
    raw = json.dumps({
        "scan_limit": {
            "max_repo_files": 1000,
            "scanned_files": 1000,
            "possibly_truncated": True,
            "truncation_cause": "project-files",
            "budget_remediable": True,
        },
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True, (
        f"scan_limit.possibly_truncated=True must drive status=True on its own: {stamped}"
    )
    assert stamped["incomplete"]["cause"] == "project-files"
    assert stamped["incomplete"]["budget_remediable"] is True


def test_incomplete_envelope_prefers_scan_limit_truncation_cause_over_generic_truncated() -> None:
    """Codex Sol delta-verification audit 2026-09-06 HIGH finding: scan_limit.truncation_cause
    (e.g. "scan_limit", "unreadable_path", "unknown" -- a fail-closed allowlist per AGENTS.md)
    and scan_limit.budget_remediable are the ACTIONABLE cause/remediation signal, but the unified
    envelope only ever fell back to a generic "truncated" cause and never read them, degrading
    an actionable cause into a useless one and always reporting non-remediable."""
    raw = json.dumps({
        "truncated": True,
        "scan_limit": {
            "max_repo_files": 1000,
            "scanned_files": 1000,
            "possibly_truncated": True,
            "truncation_cause": "unreadable_path",
            "budget_remediable": False,
        },
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True
    assert stamped["incomplete"]["cause"] == "unreadable_path"
    assert stamped["incomplete"]["budget_remediable"] is False


def test_incomplete_envelope_surfaces_scan_limit_budget_remediable_true() -> None:
    """The other half of the same gap: a budget-cap truncation (scan_limit) IS remediable by
    raising max_repo_files, but the envelope's own budget_remediable never read scan_limit's
    more specific value -- it only ever checked the top-level (usually-absent) field."""
    raw = json.dumps({
        "truncated": True,
        "scan_limit": {
            "max_repo_files": 1000,
            "scanned_files": 1000,
            "possibly_truncated": True,
            "truncation_cause": "scan_limit",
            "budget_remediable": True,
        },
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["cause"] == "scan_limit"
    assert stamped["incomplete"]["budget_remediable"] is True


def test_incomplete_envelope_derives_budget_remediable() -> None:
    raw = json.dumps({
        "result_incomplete": True,
        "incomplete_reason": "hit scan_limit",
        "budget_remediable": True,
    })
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"]["status"] is True
    assert stamped["incomplete"]["budget_remediable"] is True


def test_incomplete_envelope_defaults_false_when_no_signal() -> None:
    raw = json.dumps({"pattern": "foo", "matches": []})
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"] == {
        "status": False,
        "cause": None,
        "budget_remediable": False,
    }


def test_incomplete_envelope_does_not_overwrite_existing_key() -> None:
    """If a payload already set its own `incomplete` dict (future tool), the
    injector must not clobber an explicitly-set True status with a false default."""
    raw = json.dumps({"incomplete": {"status": True, "cause": "x", "budget_remediable": True}})
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    assert stamped["incomplete"] == {"status": True, "cause": "x", "budget_remediable": True}


def test_incomplete_envelope_non_dict_passthrough() -> None:
    array_json = json.dumps([1, 2, 3])
    assert _inject_mcp_contract_fields(array_json) == array_json


def test_inject_mcp_contract_fields_constructs_completeness_evidence_internally(
    monkeypatch,
) -> None:
    """AGT-07 Task 09: the migrated consumer must build/consume `CompletenessEvidence`
    internally (via `project`/`from_legacy_envelope`) rather than operating on the raw
    `unified_incomplete_envelope` dict projection directly."""
    calls: list[dict] = []
    real_project = completeness.project

    def spy_project(payload: dict) -> CompletenessEvidence:
        calls.append(payload)
        return real_project(payload)

    monkeypatch.setattr(completeness, "project", spy_project)
    raw = json.dumps({"result_incomplete": True, "incomplete_reason": "hit scan_limit"})
    _inject_mcp_contract_fields(raw)
    assert calls, "_inject_mcp_contract_fields did not call core.completeness.project"


def test_inject_mcp_contract_fields_matches_legacy_projection_for_every_truth_table_row() -> None:
    """Run every frozen truth-table row through OLD (direct unified_incomplete_envelope) and
    NEW (post-migration via CompletenessEvidence, as exercised by _inject_mcp_contract_fields)
    projections and assert they match exactly."""
    for name, payload in _TRUTH_TABLE_PAYLOADS:
        old = unified_incomplete_envelope(payload)
        new = project(payload).to_legacy_dict()
        assert new == old, (
            f"row {name!r}: core.completeness diverged from legacy: {new!r} != {old!r}"
        )

        stamped = json.loads(_inject_mcp_contract_fields(json.dumps(payload)))
        assert stamped["incomplete"] == old, (
            f"row {name!r}: _inject_mcp_contract_fields diverged from legacy: "
            f"{stamped['incomplete']!r} != {old!r}"
        )


def test_inject_mcp_contract_fields_mutation_control_unreadable_path_not_remediable() -> None:
    """Mutation control (consumer-level): an unreadable-path cause must never be reported as
    budget_remediable through the migrated consumer's output."""
    raw = json.dumps({"unreadable_paths": {"count": 1}})
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    mutated = dict(stamped["incomplete"])
    mutated["budget_remediable"] = True  # wrong: unreadable_path is never remediable
    assert stamped["incomplete"] != mutated


def test_inject_mcp_contract_fields_mutation_control_nested_partial_not_complete() -> None:
    """Mutation control (consumer-level): a nested-incomplete root must never be reported as
    complete through the migrated consumer's output."""
    raw = json.dumps({"results_by_root": {"a": {"incomplete": {"status": True}}}})
    stamped = json.loads(_inject_mcp_contract_fields(raw))
    mutated = {"status": False, "cause": None, "budget_remediable": False}  # wrong: complete
    assert stamped["incomplete"] != mutated
    assert stamped["incomplete"]["status"] is True


def test_contract_version_bumped_for_incomplete_envelope() -> None:
    """This is an additive top-level field change; the contract version must
    have moved past 1.7.0 (the version this envelope was introduced against)."""
    major, minor, _patch = (int(x) for x in _TG_MCP_SERVER_CONTRACT_VERSION.split("."))
    assert (major, minor) >= (1, 8), (
        f"_TG_MCP_SERVER_CONTRACT_VERSION={_TG_MCP_SERVER_CONTRACT_VERSION} was not bumped"
    )


def test_max_repo_files_cap_is_budget_remediable_scan_limit():
    raw = json.dumps({
        "truncated": True,
        "scan_limit": {"max_repo_files": 5, "scanned_files": 5, "possibly_truncated": True},
    })
    inc = json.loads(_inject_mcp_contract_fields(raw))["incomplete"]
    assert inc["cause"] == "scan_limit" and inc["budget_remediable"] is True


def test_scan_limit_of_unknown_shape_stays_fail_closed():
    raw = json.dumps({"truncated": True, "scan_limit": {"possibly_truncated": True}})
    inc = json.loads(_inject_mcp_contract_fields(raw))["incomplete"]
    assert inc["cause"] == "truncated" and inc["budget_remediable"] is False


def test_unreadable_paths_still_outrank_the_max_repo_files_cap():
    raw = json.dumps({
        "truncated": True,
        "unreadable_paths": {"count": 1},
        "scan_limit": {"max_repo_files": 5, "scanned_files": 5, "possibly_truncated": True},
    })
    inc = json.loads(_inject_mcp_contract_fields(raw))["incomplete"]
    assert inc["cause"] == "unreadable_path" and inc["budget_remediable"] is False


def test_backend_failure_beside_the_file_cap_stays_non_remediable():
    # council wave-2b r28: an AST backend failure is recorded as an explicit, UNCLASSIFIED
    # incomplete_reason and the scan keeps going, so the same envelope can also carry the
    # cause-less max_repo_files scan_limit. No larger budget repairs a backend failure, so the
    # cap inference must not mark it remediable.
    raw = json.dumps({
        "truncated": True,
        "result_incomplete": True,
        "incomplete_reason": "AST backend failed on a.py",
        "scan_limit": {"max_repo_files": 1, "scanned_files": 1, "possibly_truncated": True},
    })
    inc = json.loads(_inject_mcp_contract_fields(raw))["incomplete"]
    assert inc["cause"] == "AST backend failed on a.py" and inc["budget_remediable"] is False


def _forced_ast_pipeline(monkeypatch, search_impl):
    """Force tg_ast_search onto one recording backend.

    The tool builds `_self.Pipeline(config=config)` and calls `pipeline.get_backend()`, refuses
    any backend whose class name is not AstBackend/AstGrepWrapperBackend, and calls
    `backend.search(current_file, pattern, config=config)`.
    """
    calls = []

    class AstGrepWrapperBackend:  # the name is load-bearing: the tool allowlists class names
        def search(self, file_path, pattern, config=None):
            calls.append(file_path)
            return search_impl(file_path, pattern, config)

    class _ForcedPipeline:
        def __init__(self, config=None, **_kwargs):
            self._backend = AstGrepWrapperBackend()

        def get_backend(self):
            return self._backend

    monkeypatch.setattr(mcp_server, "Pipeline", _ForcedPipeline)
    return calls


def _two_file_root(tmp_path, monkeypatch):
    (tmp_path / "a.py").write_text("def a():\n    pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def b():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))


def test_tg_ast_search_backend_failure_then_cap_is_non_remediable(tmp_path, monkeypatch):
    _two_file_root(tmp_path, monkeypatch)

    def _boom(_file_path, _pattern, _config):
        raise BackendExecutionError("simulated AST failure")

    calls = _forced_ast_pipeline(monkeypatch, _boom)
    payload = json.loads(
        mcp_server.tg_ast_search("def $F(): $$$B", "python", str(tmp_path), max_repo_files=1)
    )
    assert len(calls) == 1, (calls, payload)
    assert "error" not in payload, payload
    assert payload["result_incomplete"] is True, payload
    assert "AST backend failed" in (payload.get("incomplete_reason") or ""), payload
    assert payload["scan_limit"]["max_repo_files"] == 1, payload
    assert payload["scan_limit"]["possibly_truncated"] is True, payload
    assert payload["incomplete"]["budget_remediable"] is False, payload


def test_tg_ast_search_cap_only_same_route_is_remediable(tmp_path, monkeypatch):
    _two_file_root(tmp_path, monkeypatch)
    calls = _forced_ast_pipeline(monkeypatch, lambda _f, _p, _c: SearchResult())
    payload = json.loads(
        mcp_server.tg_ast_search("def $F(): $$$B", "python", str(tmp_path), max_repo_files=1)
    )
    assert len(calls) == 1, (calls, payload)
    assert payload["scan_limit"]["possibly_truncated"] is True, payload
    assert payload["incomplete"]["budget_remediable"] is True, payload
