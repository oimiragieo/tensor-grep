"""Tests for DF3-02/DF3-06: Verbatim-first MCP render compaction and context_consistency truth."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from tensor_grep.cli import mcp_compact, mcp_server


def _make_realistic_render_repo(root: Path) -> Path:
    project = root / "billing_app"
    project.mkdir()
    (project / "core.py").write_text(
        '"""Core invoice calculation module."""\n\n'
        "def compute_invoice(amount: float, tax_rate: float) -> float:\n"
        '    """Compute final total with tax."""\n'
        "    subtotal = round(amount, 2)\n"
        "    tax = round(subtotal * tax_rate, 2)\n"
        "    return round(subtotal + tax, 2)\n",
        encoding="utf-8",
    )
    for idx in range(1, 8):
        (project / f"handler_{idx}.py").write_text(
            "from core import compute_invoice\n\n"
            f"def handle_order_{idx}(amount: float) -> float:\n"
            f'    """Order handler {idx} with lengthy diagnostic doc {"d" * 220}."""\n'
            "    return compute_invoice(amount, 0.08)\n",
            encoding="utf-8",
        )
    (project / "test_billing.py").write_text(
        "from core import compute_invoice\n\n"
        "def test_compute_invoice() -> None:\n"
        "    assert compute_invoice(100.0, 0.08) == 108.0\n",
        encoding="utf-8",
    )
    return project


def test_tg_context_render_compact_preserves_nonempty_verbatim_and_truth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_realistic_render_repo(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    raw = mcp_server.tg_context(
        action="render",
        query="compute_invoice",
        path=str(project),
        max_files=8,
        max_sources=8,
        compact=True,
    )
    assert len(raw.encode("utf-8")) <= 4000
    payload = json.loads(raw)
    assert "error" not in payload
    assert isinstance(payload.get("rendered_context"), str)
    assert payload["rendered_context"]

    cc = payload["context_consistency"]
    assert isinstance(cc, dict)
    assert "rendered_context_includes_primary" in cc
    assert "rendered_context_includes_primary_symbol" in cc
    assert "render_matches_primary_target" in cc
    assert "primary_symbol_truncated" in cc
    assert "omitted_primary_reason" in cc

    primary_file = cc.get("primary_file")
    expected = (
        isinstance(primary_file, str)
        and bool(primary_file)
        and (primary_file in payload["rendered_context"])
    )
    assert cc["rendered_context_includes_primary"] is expected


def test_shrink_string_to_fit_restores_original_and_returns_false_when_unfit() -> None:
    payload = {
        "routing_backend": "RepoMap",
        "error": {"code": "err", "message": "x" * 200},
        "rendered_context": "def compute_invoice():\n    return 42\n",
    }
    original = payload["rendered_context"]

    fitted = mcp_compact._shrink_string_to_fit(payload, "rendered_context", 120)
    assert fitted is False
    assert payload["rendered_context"] == original


def test_cq2_care_sheds_bulky_diagnostics_before_shrinking_rendered_context() -> None:
    rendered_body = "=== core.py ===\ndef compute_invoice(amount: float) -> float:\n" + (
        "    x = 1\n" * 60
    )
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "rendered_context": rendered_body,
        "sections": [
            {"kind": "source", "path": f"handler_{i}.py", "snippet": "z" * 400} for i in range(12)
        ],
        "source_budget": {
            "allocated": 12000,
            "entries": [{"file": f"f_{i}.py"} for i in range(40)],
        },
        "omitted_sections": [
            {"section": f"sec_{i}", "reason": "token_budget", "detail": "m" * 120}
            for i in range(15)
        ],
        "token_budget": {"max_tokens": 16000, "breakdown": list(range(200))},
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "render_matches_primary_target": True,
            "primary_symbol_truncated": False,
            "omitted_primary_reason": None,
            "query_language_hints": ["python"] * 50,
            "validation_alignment": {"kept_commands": ["pytest " + ("k" * 200) for _ in range(8)]},
        },
    }

    raw = mcp_compact.compact_mcp_json_result(json.dumps(payload), action="render", max_bytes=4000)
    assert len(raw.encode("utf-8")) <= 4000
    compacted = json.loads(raw)
    assert compacted["rendered_context"] == rendered_body
    assert "sections" not in compacted
    assert compacted["context_consistency"]["rendered_context_includes_primary"] is True
    assert compacted["context_consistency"]["rendered_context_includes_primary_symbol"] is True
    assert compacted["context_consistency"]["render_matches_primary_target"] is True
    assert compacted["context_consistency"]["primary_symbol_truncated"] is False


def test_forced_truncation_and_omission_update_context_consistency_truthfully() -> None:
    sec_0 = "=== helper.py ===\ndef helper():\n    return 1\n" + ("# padding\n" * 450)
    sec_primary = "\n\n=== target.py ===\ndef primary_target_fn():\n    return 2\n" + (
        "# tail\n" * 250
    )
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "rendered_context": sec_0 + sec_primary,
        "truncated": False,
        "token_estimate": 2500,
        "sections": [{"kind": "source", "path": f"s_{i}.py", "blob": "s" * 300} for i in range(10)],
        "source_budget": {"entries": list(range(100))},
        "omitted_sections": [{"section": f"o_{i}"} for i in range(20)],
        "token_budget": {"used": 4000, "extra": "t" * 500},
        "context_consistency": {
            "primary_file": "target.py",
            "navigation_primary_file": "target.py",
            "primary_file_included": True,
            "primary_symbol": "primary_target_fn",
            "primary_symbol_included": True,
            "primary_symbol_truncated": False,
            "render_matches_primary_target": True,
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "confidence_downgraded": False,
            "omitted_primary_reason": None,
            "query_language_hints": ["python"] * 60,
        },
    }

    raw = mcp_compact.compact_mcp_json_result(json.dumps(payload), action="render", max_bytes=4000)
    assert len(raw.encode("utf-8")) <= 4000
    compacted = json.loads(raw)
    assert len(compacted["rendered_context"].encode("utf-8")) >= 1024
    assert "target.py" not in compacted["rendered_context"]
    assert compacted["truncated"] is True
    assert compacted["token_estimate"] == max(
        1, math.ceil(len(compacted["rendered_context"]) / 3.5)
    )
    cc = compacted["context_consistency"]
    assert cc["truncated_by_compact"] is True
    assert cc["rendered_context_includes_primary"] is False
    assert cc["rendered_context_includes_primary_symbol"] is False
    assert cc["render_matches_primary_target"] is False
    assert cc["confidence_downgraded"] is True
    assert isinstance(cc["omitted_primary_reason"], str) and cc["omitted_primary_reason"]

    # Tight budget where rendered_context cannot fit alongside mandatory error + consistency.
    tiny_payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "candidate_edit_targets": [{"file": "x.py"}],
        "error": {"code": "partial", "message": "e" * 300},
        "rendered_context": "=== target.py ===\ndef primary_target_fn():\n    return 2\n"
        + ("# pad\n" * 40),
        "truncated": False,
        "token_estimate": 99,
        "context_consistency": {
            "primary_file": "target.py",
            "navigation_primary_file": "target.py",
            "primary_symbol": "primary_target_fn",
            "primary_symbol_truncated": False,
            "render_matches_primary_target": True,
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "confidence_downgraded": False,
            "omitted_primary_reason": None,
        },
    }
    tiny_raw = mcp_compact.compact_mcp_json_result(
        json.dumps(tiny_payload), action="render", max_bytes=1060
    )
    assert len(tiny_raw.encode("utf-8")) <= 1060
    tiny_compacted = json.loads(tiny_raw)
    assert "rendered_context" not in tiny_compacted
    assert tiny_compacted["truncated"] is True
    assert tiny_compacted["token_estimate"] == 0
    assert tiny_compacted["omissions"]["compact_omitted"] == {
        "candidate_edit_targets": 1,
        "rendered_context": 1,
    }
    assert tiny_compacted["omissions"]["omitted_count"] == 2
    tiny_cc = tiny_compacted["context_consistency"]
    assert tiny_cc["truncated_by_compact"] is True
    assert tiny_cc["rendered_context_includes_primary"] is False
    assert tiny_cc["rendered_context_includes_primary_symbol"] is False
    assert tiny_cc["render_matches_primary_target"] is False
    assert tiny_cc["confidence_downgraded"] is True
    assert isinstance(tiny_cc["omitted_primary_reason"], str) and tiny_cc["omitted_primary_reason"]


def test_mid_symbol_truncation_marks_primary_symbol_truncated_and_updates_metadata() -> None:
    rendered_body = (
        "Query: compute_invoice\n\n"
        "File: core.py\nSummary:\n- function compute_invoice @ line 3\n\n"
        "Source:\n```text\ndef compute_invoice(amount: float) -> float:\n"
        + ("    subtotal = round(amount, 2)\n" * 200)
    )
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "symbol-blast-radius-render",
        "sidecar_used": False,
        "symbol": "compute_invoice",
        "path": "core.py",
        "rendered_context": rendered_body,
        "truncated": False,
        "token_estimate": 2000,
        "context_consistency": {
            "primary_file": "core.py",
            "navigation_primary_file": "core.py",
            "primary_file_included": True,
            "primary_symbol": "compute_invoice",
            "primary_symbol_included": True,
            "primary_symbol_truncated": False,
            "render_matches_primary_target": True,
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "confidence_downgraded": False,
            "omitted_primary_reason": None,
        },
        "confidence": {"overall": 0.92, "level": "high", "downgrade_reasons": []},
    }

    raw = mcp_compact.compact_mcp_json_result(
        json.dumps(payload), action="blast_radius_render", max_bytes=2000
    )
    assert len(raw.encode("utf-8")) <= 2000
    compacted = json.loads(raw)
    assert compacted["rendered_context"].endswith("...")
    assert compacted["truncated"] is True
    assert compacted["token_estimate"] == max(
        1, math.ceil(len(compacted["rendered_context"]) / 3.5)
    )
    cc = compacted["context_consistency"]
    assert cc["rendered_context_includes_primary"] is True
    assert cc["rendered_context_includes_primary_symbol"] is True
    assert cc["primary_symbol_truncated"] is True
    assert cc["confidence_downgraded"] is True
    assert cc["omitted_primary_reason"] == "primary_symbol_truncated_by_compact"


def test_json_aware_render_reservation_handles_escape_heavy_unicode_without_premature_stop() -> (
    None
):
    # ~480 UTF-8 bytes, but >900 JSON bytes due to \u00e9, \n, \", and \\ escapes under ensure_ascii=True.
    escape_heavy_render = 'def café():\n    return "é\\n"\n' + ('# résumé "quote" \\ \n' * 28)
    assert len(escape_heavy_render.encode("utf-8")) < 1024
    expected_json_cost = len(json.dumps(escape_heavy_render, ensure_ascii=True).encode("utf-8"))
    assert expected_json_cost > 800

    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "symbol-blast-radius-render",
        "sidecar_used": False,
        "symbol": "café",
        "path": "café.py",
        "definitions": [{"file": "café.py", "line": 1, "name": "café"}],
        "files": ["café.py", "caller_1.py"],
        "callers": [
            {
                "file": f"caller_{i}.py",
                "line": i,
                "caller": f"call_{i}",
                "snippet": "x" * 200,
            }
            for i in range(1, 18)
        ],
        "rendered_context": escape_heavy_render,
    }

    raw = mcp_compact.compact_mcp_json_result(
        json.dumps(payload), action="blast_radius_render", max_bytes=4000
    )
    assert len(raw.encode("utf-8")) <= 4000
    compacted = json.loads(raw)
    # Because list trimming reserved the true JSON-escaped cost of escape_heavy_render,
    # callers were trimmed instead of prematurely stopping and truncating rendered_context.
    assert compacted["rendered_context"] == escape_heavy_render
    assert len(compacted["callers"]) < len(payload["callers"])


def test_secondary_field_reduction_runs_before_dropping_rendered_context() -> None:
    rendered_body = "=== core.py ===\ndef compute_invoice():\n    return 42\n"
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "symbol-blast-radius-render",
        "sidecar_used": False,
        "symbol": "compute_invoice",
        "path": "deep/" + ("segment/" * 450) + "core.py",
        "rendered_context": rendered_body,
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "render_matches_primary_target": True,
            "primary_symbol_truncated": False,
            "omitted_primary_reason": None,
        },
    }

    raw = mcp_compact.compact_mcp_json_result(
        json.dumps(payload), action="blast_radius_render", max_bytes=1200
    )
    assert len(raw.encode("utf-8")) <= 1200
    compacted = json.loads(raw)
    assert compacted["rendered_context"] == rendered_body
    assert len(compacted["path"]) < len(payload["path"])


def test_record_omissions_updates_omitted_count_when_merging_compact_omitted() -> None:
    bounded: dict[str, object] = {
        "omissions": {
            "compact_omitted": {"coverage": 2},
            "omitted_count": 2,
            "omitted_section_count": 1,
        }
    }
    mcp_compact._record_omissions(bounded, {"coverage": 1, "file_summaries": 3})
    omissions = bounded["omissions"]
    assert isinstance(omissions, dict)
    assert omissions["compact_omitted"] == {"coverage": 3, "file_summaries": 3}
    assert omissions["omitted_count"] == 6
    assert omissions["omitted_section_count"] == 2


def test_render_consistency_ignores_query_and_caller_mentions_when_primary_source_trimmed() -> None:
    rendered_body = (
        "Query: compute_invoice in core.py\n\n"
        "Callers:\n"
        "- handler_1.py:4: compute_invoice(amount, 0.08)\n\n"
        "## File: handler_1.py\n"
        "Summary:\n"
        "- function handle_order_1 @ line 3\n\n"
        "## Source:\n```text\n"
        "def handle_order_1(amount: float) -> float:\n"
        "    return compute_invoice(amount, 0.08)\n" + ("    # pad\n" * 180) + "```\n\n"
        "## File: core.py\n"
        "Summary:\n"
        "- function compute_invoice @ line 3\n\n"
        "## Source:\n```text\n"
        "def compute_invoice(amount: float, tax_rate: float) -> float:\n"
        + ("    subtotal = round(amount, 2)\n" * 180)
        + "```"
    )
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "rendered_context": rendered_body,
        "truncated": False,
        "token_estimate": 2000,
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "primary_file_present": True,
            "primary_symbol_present": True,
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "render_matches_primary_target": True,
            "primary_symbol_truncated": False,
            "confidence_downgraded": False,
            "omitted_primary_reason": None,
        },
        "confidence": {"overall": 0.9, "level": "high", "downgrade_reasons": []},
    }

    raw = mcp_compact.compact_mcp_json_result(json.dumps(payload), action="render", max_bytes=2200)
    assert len(raw.encode("utf-8")) <= 2200
    compacted = json.loads(raw)
    assert "Query: compute_invoice in core.py" in compacted["rendered_context"]
    assert "handler_1.py:4: compute_invoice" in compacted["rendered_context"]
    assert "## File: core.py" not in compacted["rendered_context"]
    cc = compacted["context_consistency"]
    assert cc["rendered_context_includes_primary"] is False
    assert cc["rendered_context_includes_primary_symbol"] is False
    assert cc["primary_file_present"] is False
    assert cc["primary_symbol_present"] is False
    assert cc["render_matches_primary_target"] is False
    assert cc["confidence_downgraded"] is True

    # Summary-only retention without primary Source block keeps file=True, symbol=False.
    summary_only_payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "rendered_context": (
            "Query: compute_invoice\n\n"
            "File: core.py\n"
            "Summary:\n"
            "- function compute_invoice @ line 3\n\n"
            "Source:\n```text\n"
            "def compute_invoice(amount: float) -> float:\n" + ("    x = amount\n" * 160) + "```"
        ),
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "render_matches_primary_target": True,
            "primary_symbol_truncated": False,
        },
    }
    trimmed_summary_only = dict(summary_only_payload)
    trimmed_summary_only["rendered_context"] = (
        "Query: compute_invoice\n\nFile: core.py\nSummary:\n- function compute_invoice @ line 3\n\n..."
    )
    mcp_compact._sync_render_consistency(trimmed_summary_only)
    summary_cc = trimmed_summary_only["context_consistency"]
    assert summary_cc["rendered_context_includes_primary"] is True
    assert summary_cc["rendered_context_includes_primary_symbol"] is False
    assert summary_cc["render_matches_primary_target"] is False


def test_secondary_section_truncation_does_not_mark_primary_symbol_truncated() -> None:
    rendered_body = (
        "Query: compute_invoice\n\n"
        "File: core.py\n"
        "Summary:\n"
        "- function compute_invoice @ line 3\n\n"
        "Source:\n```text\n"
        "def compute_invoice(amount: float, tax_rate: float) -> float:\n"
        "    subtotal = round(amount, 2)\n"
        "    return round(subtotal * (1.0 + tax_rate), 2)\n"
        "```\n\n"
        "File: handler_1.py\n"
        "Summary:\n"
        "- function handle_order_1 @ line 3\n\n"
        "Source:\n```text\n"
        "def handle_order_1(amount: float) -> float:\n"
        + ("    x = compute_invoice(amount, 0.08)\n" * 160)
        + "```"
    )
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "symbol-blast-radius-render",
        "sidecar_used": False,
        "symbol": "compute_invoice",
        "path": "core.py",
        "rendered_context": rendered_body,
        "truncated": False,
        "token_estimate": 2000,
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "primary_file_included": True,
            "primary_symbol_included": True,
            "primary_symbol_truncated": False,
            "render_matches_primary_target": True,
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "confidence_downgraded": False,
            "omitted_primary_reason": None,
        },
        "confidence": {"overall": 0.92, "level": "high", "downgrade_reasons": []},
    }

    raw = mcp_compact.compact_mcp_json_result(
        json.dumps(payload), action="blast_radius_render", max_bytes=2000
    )
    assert len(raw.encode("utf-8")) <= 2000
    compacted = json.loads(raw)
    assert compacted["rendered_context"].endswith("...")
    assert (
        "def compute_invoice(amount: float, tax_rate: float) -> float:"
        in compacted["rendered_context"]
    )
    assert "File: handler_1.py" in compacted["rendered_context"]
    cc = compacted["context_consistency"]
    assert cc["rendered_context_includes_primary"] is True
    assert cc["rendered_context_includes_primary_symbol"] is True
    assert cc["primary_symbol_truncated"] is False
    assert cc["confidence_downgraded"] is False
    assert cc["omitted_primary_reason"] is None


def test_shed_omitted_sections_preserves_total_counts_categories_and_reasons() -> None:
    rendered_body = "=== core.py ===\ndef compute_invoice():\n    return 42\n" + (
        "    x = 1\n" * 60
    )
    payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "rendered_context": rendered_body,
        "omitted_sections": [
            {
                "section": "sources",
                "omitted_count": 50,
                "reason": "token_budget",
                "detail": "d" * 600,
            },
            {
                "section": "callers",
                "omitted_count": 12,
                "reason": "source_budget",
                "detail": "e" * 600,
            },
        ],
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "primary_symbol_truncated": False,
        },
    }

    raw = mcp_compact.compact_mcp_json_result(json.dumps(payload), action="render", max_bytes=1600)
    assert len(raw.encode("utf-8")) <= 1600
    compacted = json.loads(raw)
    assert "omitted_sections" not in compacted
    omissions = compacted["omissions"]
    assert omissions["compact_omitted"] == {"sources": 50, "callers": 12}
    assert omissions["omitted_count"] == 62
    assert omissions["omitted_section_count"] == 2
    assert omissions["reasons"] == {"token_budget": 50, "source_budget": 12}

    # Last-resort compaction when many categories force omission truncation: totals stay intact
    # and omission_details_truncated is explicitly flagged instead of silently dropping counts.
    many_categories = {f"cat_{idx}": 2 for idx in range(12)}
    many_reasons = {f"reason_{idx}": 3 for idx in range(10)}
    huge_payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "context-render",
        "sidecar_used": False,
        "omissions": {
            "compact_omitted": many_categories,
            "omitted_count": 24,
            "omitted_section_count": 12,
            "reasons": many_reasons,
        },
        "files": [{"path": f"src/m{i}.py", "body": "x" * 200} for i in range(10)],
    }
    tiny_raw = mcp_compact.compact_mcp_json_result(
        json.dumps(huge_payload), action="render", max_bytes=420
    )
    assert len(tiny_raw.encode("utf-8")) <= 420
    tiny_compacted = json.loads(tiny_raw)
    tiny_omissions = tiny_compacted["omissions"]
    assert tiny_omissions["omitted_count"] >= 24
    assert tiny_omissions["omitted_section_count"] >= 12
    assert tiny_omissions.get("omission_details_truncated") is True

    # Even at the deepest fallback tier (max_bytes=240, forcing (0, 0, 0) / minimal dict),
    # both omitted_count, omitted_section_count, and omission_details_truncated survive.
    deep_raw = mcp_compact.compact_mcp_json_result(
        json.dumps(huge_payload), action="render", max_bytes=240
    )
    assert len(deep_raw.encode("utf-8")) <= 240
    deep_compacted = json.loads(deep_raw)
    deep_omissions = deep_compacted["omissions"]
    assert deep_omissions["omitted_count"] >= 24
    assert deep_omissions["omitted_section_count"] >= 12
    assert deep_omissions.get("omission_details_truncated") is True


def test_secondary_field_reduction_exhausts_tiers_for_verbatim_before_truncating_render() -> None:
    # Outcome A: secondary field is 480 chars (fits under max_str=500), so tier (500, 8, 10)
    # cannot fit full rendered_context, but tier (240, 4, 6) / (120, 3, 4) shrinks `path` so the
    # full un-truncated rendered_context fits verbatim.
    rendered_body = "=== core.py ===\ndef compute_invoice():\n" + ("    x = 1\n" * 40)
    base_payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "symbol-blast-radius-render",
        "sidecar_used": False,
        "symbol": "compute_invoice",
        "path": "deep/" + ("segment/" * 58) + "core.py",
        "rendered_context": rendered_body,
        "context_consistency": {
            "primary_file": "core.py",
            "primary_symbol": "compute_invoice",
            "rendered_context_includes_primary": True,
            "rendered_context_includes_primary_symbol": True,
            "render_matches_primary_target": True,
            "primary_symbol_truncated": False,
            "omitted_primary_reason": None,
        },
    }
    assert len(base_payload["path"]) < 500
    raw_fit = mcp_compact.compact_mcp_json_result(
        json.dumps(base_payload), action="blast_radius_render", max_bytes=1100
    )
    assert len(raw_fit.encode("utf-8")) <= 1100
    compacted_fit = json.loads(raw_fit)
    assert compacted_fit["rendered_context"] == rendered_body
    assert len(compacted_fit["path"]) < len(base_payload["path"])

    # Outcome B: even after exhausting all secondary-field reduction tiers, the full
    # rendered_context cannot fit, so rendered_context must be truncated cleanly.
    oversized_render_payload = dict(base_payload)
    oversized_render_payload["rendered_context"] = "=== core.py ===\ndef compute_invoice():\n" + (
        "    x = 1\n" * 160
    )
    raw_truncated = mcp_compact.compact_mcp_json_result(
        json.dumps(oversized_render_payload), action="blast_radius_render", max_bytes=1100
    )
    assert len(raw_truncated.encode("utf-8")) <= 1100
    compacted_truncated = json.loads(raw_truncated)
    assert compacted_truncated["rendered_context"] != oversized_render_payload["rendered_context"]
    assert compacted_truncated["rendered_context"].endswith("...")
    assert compacted_truncated["compact_truncated"] is True
