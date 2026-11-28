from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import mcp_compact, mcp_server
from tensor_grep.cli.main import app

_REQUIRES_AST_GREP = pytest.mark.skipif(
    shutil.which("ast-grep") is None and shutil.which("sg") is None,
    reason="ast-grep binary required for real AST CLI/MCP parity tests",
)


def _create_mixed_language_subprocess_fixture(root: Path) -> None:
    (root / "app.py").write_text(
        "import subprocess\nsubprocess.run(cmd, shell=True, check=True)\n",
        encoding="utf-8",
    )
    (root / "main.rs").write_text(
        'fn main() { let _ = std::process::Command::new("sh"); }\n',
        encoding="utf-8",
    )
    (root / "index.js").write_text(
        "child_process.exec(cmd, { cwd: '.' }, cb);\n",
        encoding="utf-8",
    )


def test_tg_scan_schema_exposes_matched_only_and_compact() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    serialized_tools = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]
    by_name = {t["name"]: t for t in serialized_tools}
    assert "tg_scan" in by_name
    props = by_name["tg_scan"]["inputSchema"]["properties"]
    assert props["matched_only"]["type"] == "boolean"
    assert props["matched_only"]["default"] is True
    assert props["compact"]["type"] == "boolean"
    if not mcp_server._legacy_tools_enabled():
        assert len(json.dumps({"tools": serialized_tools}).encode("utf-8")) < 12288
    else:
        import os
        import subprocess
        import sys

        repo_root = Path(__file__).resolve().parents[2]
        env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
        env.pop("TG_MCP_LEGACY_TOOLS", None)
        script = (
            "import asyncio, json; from tensor_grep.cli import mcp_server as m; "
            "tools = [t.model_dump(mode='json', by_alias=True, exclude_none=True) "
            "for t in asyncio.run(m.mcp.list_tools())]; "
            "print(len(json.dumps({'tools': tools}).encode('utf-8')))"
        )
        done = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
        )
        assert int(done.stdout.strip()) < 12288


@_REQUIRES_AST_GREP
def test_mcp_tg_scan_matches_cli_tg_scan_on_mixed_language_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _create_mixed_language_subprocess_fixture(tmp_path)

    cli_result = CliRunner().invoke(
        app,
        [
            "scan",
            "--ruleset",
            "subprocess-safe",
            "--path",
            str(tmp_path),
            "--json",
            "--allow-broad-generated-scan",
        ],
    )
    assert cli_result.exit_code == 0, cli_result.stdout
    cli_payload = json.loads(cli_result.stdout)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    # Default matched_only=True omits zero-match "clear" rules and keeps <= 3,000 B.
    mcp_default_raw = mcp_server.tg_scan(
        action="scan",
        ruleset="subprocess-safe",
        path=".",
        allow_broad_generated_scan=True,
    )
    assert len(mcp_default_raw.encode("utf-8")) <= 3000
    mcp_default = json.loads(mcp_default_raw)

    assert "error" not in mcp_default, mcp_default
    assert mcp_default["language"] == cli_payload["language"] == "mixed"
    assert (
        mcp_default["languages"]
        == cli_payload["languages"]
        == [
            "javascript",
            "python",
            "rust",
        ]
    )
    assert mcp_default["total_matches"] == cli_payload["total_matches"] == 3
    assert mcp_default["matched_rules"] == cli_payload["matched_rules"] == 3
    assert mcp_default["rule_count"] == cli_payload["rule_count"]
    assert mcp_default["total_rules"] == cli_payload["rule_count"]
    assert mcp_default["clear_rules_omitted"] == len(cli_payload["findings"]) - 3
    assert all(f["matches"] > 0 and f["status"] != "clear" for f in mcp_default["findings"])

    cli_matched_summary = sorted(
        (f["rule_id"], f["language"], f["matches"])
        for f in cli_payload["findings"]
        if f["matches"] > 0
    )
    mcp_default_summary = sorted(
        (f["rule_id"], f["language"], f["matches"]) for f in mcp_default["findings"]
    )
    assert mcp_default_summary == cli_matched_summary

    # matched_only=False returns the full rule audit list including zero-match "clear" rules.
    mcp_full_raw = mcp_server.tg_scan(
        action="scan",
        ruleset="subprocess-safe",
        path=".",
        allow_broad_generated_scan=True,
        matched_only=False,
    )
    mcp_full = json.loads(mcp_full_raw)
    assert "error" not in mcp_full, mcp_full
    assert any(f["matches"] == 0 and f["status"] == "clear" for f in mcp_full["findings"])
    cli_full_summary = sorted(
        (f["rule_id"], f["language"], f["matches"]) for f in cli_payload["findings"]
    )
    mcp_full_summary = sorted(
        (f["rule_id"], f["language"], f["matches"]) for f in mcp_full["findings"]
    )
    assert mcp_full_summary == cli_full_summary


def test_mcp_tg_scan_compact_enforces_4000_byte_cap_with_many_matches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    oversized_findings = [
        {
            "rule_id": f"python-rule-{idx:02d}",
            "language": "python",
            "severity": "high",
            "message": f"Finding {idx}: avoid unsafe pattern {'x' * 120}",
            "fingerprint": f"{idx:064x}",
            "matches": 3,
            "files": [f"src/mod_{idx}.py", f"src/helper_{idx}.py"],
            "evidence": [
                {"file": f"src/mod_{idx}.py", "match_count": 2},
                {"file": f"src/helper_{idx}.py", "match_count": 1},
            ],
            "status": "new",
        }
        for idx in range(30)
    ]
    oversized_payload = {
        "version": 1,
        "schema_version": 1,
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "AstBackend",
        "routing_reason": "builtin-ruleset-scan",
        "sidecar_used": False,
        "config_path": "builtin:subprocess-safe",
        "path": str(tmp_path),
        "ruleset": "subprocess-safe",
        "language": "python",
        "rule_count": 40,
        "matched_rules": 30,
        "total_matches": 90,
        "backends": ["AstGrepWrapperBackend"],
        "findings": [
            *oversized_findings,
            *[
                {
                    "rule_id": f"clear-rule-{idx:02d}",
                    "language": "python",
                    "severity": "medium",
                    "message": "Clear rule",
                    "fingerprint": f"c{idx:063x}",
                    "matches": 0,
                    "files": [],
                    "evidence": [],
                    "status": "clear",
                }
                for idx in range(10)
            ],
        ],
        "incomplete": {"status": False, "cause": None, "budget_remediable": False},
    }

    monkeypatch.setattr(
        mcp_server,
        "tg_ruleset_scan",
        lambda **_kwargs: json.dumps(oversized_payload, indent=2),
    )

    compact_raw = mcp_server.tg_scan(
        action="scan",
        ruleset="subprocess-safe",
        path=".",
        compact=True,
    )
    assert len(compact_raw.encode("utf-8")) <= mcp_compact.COMPACT_RESULT_MAX_BYTES
    compact_payload = json.loads(compact_raw)
    assert compact_payload["compact_truncated"] is True
    assert compact_payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert compact_payload["rule_count"] == 40
    assert compact_payload["total_rules"] == 40
    assert compact_payload["matched_rules"] == 30
    assert compact_payload["total_matches"] == 90
    assert compact_payload["clear_rules_omitted"] == 10
    assert 1 <= len(compact_payload["findings"]) < 30
    assert all(f["status"] != "clear" for f in compact_payload["findings"])


@pytest.mark.parametrize("list_key", ["rules", "rule_results"])
def test_mcp_tg_scan_filters_clear_rules_on_rules_and_rule_results_payloads(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    list_key: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    synthetic_payload = {
        "version": 1,
        "schema_version": 1,
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "AstBackend",
        "routing_reason": "builtin-ruleset-scan",
        "sidecar_used": False,
        "total_rules": 5,
        "matched_rules": 1,
        "total_matches": 2,
        list_key: [
            {"rule_id": "r-hit", "matches": 2, "status": "new"},
            {"rule_id": "r-clear", "matches": 0, "status": "clear"},
            {"rule_id": "r-clear-missing-matches", "status": "clear"},
            {"rule_id": "r-clear-bool-matches", "matches": False, "status": "clear"},
            {"rule_id": "r-suppressed", "matches": 0, "status": "suppressed"},
        ],
        "incomplete": {"status": False, "cause": None, "budget_remediable": False},
    }
    monkeypatch.setattr(
        mcp_server,
        "tg_ruleset_scan",
        lambda **_kwargs: json.dumps(synthetic_payload, indent=2),
    )

    filtered = json.loads(mcp_server.tg_scan(action="scan", ruleset="subprocess-safe", path="."))
    assert [r["rule_id"] for r in filtered[list_key]] == [
        "r-hit",
        "r-clear-missing-matches",
        "r-clear-bool-matches",
        "r-suppressed",
    ]
    assert filtered["total_rules"] == 5
    assert filtered["matched_rules"] == 1
    assert filtered["clear_rules_omitted"] == 1

    unfiltered = json.loads(
        mcp_server.tg_scan(action="scan", ruleset="subprocess-safe", path=".", matched_only=False)
    )
    assert [r["rule_id"] for r in unfiltered[list_key]] == [
        "r-hit",
        "r-clear",
        "r-clear-missing-matches",
        "r-clear-bool-matches",
        "r-suppressed",
    ]


def test_mcp_tg_scan_compact_preserves_summary_counts_in_last_resort_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    oversized_payload = {
        "version": 1,
        "schema_version": 1,
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "AstBackend",
        "routing_reason": "r" * 2500,
        "sidecar_used": False,
        "path": str(tmp_path),
        "ruleset": "subprocess-safe",
        "language": "python",
        "rule_count": 15,
        "matched_rules": 10,
        "total_matches": 20,
        "findings": [
            *[
                {
                    "rule_id": f"python-rule-{idx:02d}",
                    "language": "python",
                    "severity": "high",
                    "message": "x" * 200,
                    "matches": 2,
                    "status": "new",
                }
                for idx in range(10)
            ],
            *[
                {
                    "rule_id": f"clear-rule-{idx:02d}",
                    "language": "python",
                    "severity": "medium",
                    "message": "Clear rule",
                    "matches": 0,
                    "status": "clear",
                }
                for idx in range(5)
            ],
        ],
        "incomplete": {"status": True, "cause": "c" * 2500, "budget_remediable": True},
    }
    monkeypatch.setattr(
        mcp_server,
        "tg_ruleset_scan",
        lambda **_kwargs: json.dumps(oversized_payload, indent=2),
    )

    last_resort_raw = mcp_server.tg_scan(
        action="scan",
        ruleset="subprocess-safe",
        path=".",
        compact=True,
    )
    assert len(last_resort_raw.encode("utf-8")) <= mcp_compact.COMPACT_RESULT_MAX_BYTES
    last_resort = json.loads(last_resort_raw)
    assert last_resort["compact_truncated"] is True
    assert "findings" not in last_resort
    assert last_resort["rule_count"] == 15
    assert last_resort["total_rules"] == 15
    assert last_resort["matched_rules"] == 10
    assert last_resort["total_matches"] == 20
    assert last_resort["clear_rules_omitted"] == 5

    tight_budget = 360
    tight_raw = mcp_compact.compact_mcp_json_result(
        json.dumps({
            **oversized_payload,
            "total_rules": 15,
            "clear_rules_omitted": 5,
        }),
        action="scan",
        max_bytes=tight_budget,
    )
    assert len(tight_raw.encode("utf-8")) <= tight_budget
    tight = json.loads(tight_raw)
    assert tight["compact_truncated"] is True
    assert tight["rule_count"] == 15
    assert tight["total_rules"] == 15
    assert tight["matched_rules"] == 10
    assert tight["total_matches"] == 20
    assert tight["clear_rules_omitted"] == 5
