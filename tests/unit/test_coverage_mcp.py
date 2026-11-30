from __future__ import annotations

import asyncio
import json
from pathlib import Path

from tensor_grep.cli import mcp_server


def test_tg_coverage_valid_scope_fails_closed_until_snapshot_support(
    tmp_path: Path, monkeypatch
) -> None:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    (anchor / "safe.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(anchor))

    payload = json.loads(mcp_server.tg_coverage(str(anchor)))

    assert payload["error"]["code"] == "unsupported_option"
    assert "confined snapshot" in payload["error"]["message"]
    assert payload["path"] == str(anchor.resolve())


def test_tg_coverage_still_rejects_out_of_root_and_missing_paths(
    tmp_path: Path, monkeypatch
) -> None:
    anchor = tmp_path / "anchor"
    outside = tmp_path / "outside"
    anchor.mkdir()
    outside.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(anchor))

    outside_payload = json.loads(mcp_server.tg_coverage(str(outside)))
    missing_payload = json.loads(mcp_server.tg_coverage(str(anchor / "missing")))

    assert outside_payload["error"]["code"] == "invalid_input"
    assert outside_payload["path"] == "[refused]"
    assert missing_payload["error"]["code"] == "unsupported_option"


def test_tg_coverage_wire_response_is_a_structured_tool_result(tmp_path: Path, monkeypatch) -> None:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(anchor))

    result = asyncio.run(mcp_server.mcp.call_tool("tg_coverage", {"path": str(anchor)}))

    assert result.is_error is True
    payload = json.loads(result.content[0].text)
    assert payload["error"]["code"] == "unsupported_option"
