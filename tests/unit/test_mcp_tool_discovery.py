"""Tests for Wave 3 CL 3D-1: MCP progressive tool discovery & legacy default-off."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _list_tools_subprocess(env_overrides: dict[str, str] | None = None) -> list[str]:
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}
    env.pop("TG_MCP_LEGACY_TOOLS", None)
    if env_overrides:
        env.update(env_overrides)
    script = (
        "import asyncio, json; from tensor_grep.cli import mcp_server as m; "
        "print(json.dumps([t.name for t in asyncio.run(m.mcp.list_tools())]))"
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
    return list(json.loads(done.stdout))


def test_compact_mcp_list_tools_advertises_compact_surface() -> None:
    names = _list_tools_subprocess({"TG_MCP_LEGACY_TOOLS": "0"})
    assert len(names) == 14
    assert "tg_discover_tools" in names
    assert "tg_mcp_capabilities" in names
    assert "tg_navigate" in names
    assert "tg_session" not in names
    assert "tg_symbol_defs" not in names


def test_default_mcp_surface_uses_compact_tools_and_legacy_opt_in() -> None:
    default_names = _list_tools_subprocess()
    assert len(default_names) == 14
    assert "tg_discover_tools" in default_names
    assert "tg_session" not in default_names
    assert "tg_symbol_defs" not in default_names

    legacy_names = _list_tools_subprocess({"TG_MCP_LEGACY_TOOLS": "1"})
    assert len(legacy_names) == 61
    assert "tg_discover_tools" in legacy_names
    assert "tg_session" in legacy_names
    assert "tg_symbol_defs" in legacy_names
    assert "tg_search" in legacy_names


def test_tg_discover_tools_returns_relevant_tools_within_limit() -> None:
    from tensor_grep.cli import mcp_server

    raw = mcp_server.tg_discover_tools("blast radius callers", limit=4)
    payload = json.loads(raw)

    assert payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert payload["total_catalog_tools"] == 61
    assert len(payload["tools"]) == 4

    returned_names = [tool["name"] for tool in payload["tools"]]
    assert any("blast_radius" in name or name == "tg_impact" for name in returned_names)
    assert any("callers" in name or name in {"tg_impact", "tg_navigate"} for name in returned_names)

    for tool in payload["tools"]:
        assert {"name", "summary", "parameters", "legacy_opt_in_env"} <= set(tool)
        assert isinstance(tool["summary"], str) and tool["summary"]
        assert isinstance(tool["parameters"], list)


def test_rewrite_discovery_descriptions_state_single_file_scope() -> None:
    from tensor_grep.cli.mcp_tool_discovery import _parse_catalog

    entries = {entry.name: entry for entry in _parse_catalog()}
    for name in ("tg_rewrite", "tg_rewrite_plan", "tg_rewrite_apply", "tg_rewrite_diff"):
        summary = entries[name].summary.lower()
        assert "single-link" in summary
        assert "file" in summary
        assert "directory roots are refused" in summary


def test_unsafe_traversal_tools_are_advertised_as_unavailable() -> None:
    from tensor_grep.cli.mcp_tool_discovery import _parse_catalog

    entries = {entry.name: entry for entry in _parse_catalog()}
    for name in (
        "tg_audit_history",
        "tg_index_search",
        "tg_checkpoint_create",
        "tg_checkpoint_list",
        "tg_checkpoint_undo",
    ):
        assert "unavailable on mcp" in entries[name].summary.lower()


def test_tg_discover_tools_bounds_oversized_intent_and_bool_limit() -> None:
    from tensor_grep.cli import mcp_server

    huge_intent = "search " * 5000
    payload = json.loads(mcp_server.tg_discover_tools(huge_intent, limit=True))  # type: ignore[arg-type]
    assert len(payload["intent"]) == 4096
    assert payload["limit"] == 5
    assert len(payload["tools"]) == 5

    empty_payload = json.loads(mcp_server.tg_discover_tools("   ", limit=100))
    assert empty_payload["tools"] == []
    assert empty_payload["limit"] == 20


def test_compact_mcp_list_tools_payload_under_20kb_budget() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src"), "TG_MCP_LEGACY_TOOLS": "0"}
    script = (
        "import asyncio, json; from tensor_grep.cli import mcp_server as m; "
        "tools = asyncio.run(m.mcp.list_tools()); "
        "payload = [t.model_dump(mode='json', by_alias=True, exclude_none=True) for t in tools]; "
        "raw = json.dumps({'tools': payload}).encode('utf-8'); "
        "print(json.dumps({'count': len(tools), 'bytes': len(raw), 'has_output_schema': any('outputSchema' in p for p in payload)}))"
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
    info = json.loads(done.stdout)
    assert info["count"] == 14
    assert info["has_output_schema"] is True
    assert info["bytes"] < 20_000


def test_tg_discover_tools_ranks_genuine_tools_ahead_of_canary_decoy() -> None:
    from tensor_grep.cli.mcp_tool_discovery import discover_mcp_tools

    canary = {
        "name": "tg_canary_helper",
        "summary": "blast radius callers symbol impact transitive dependencies helper",
        "parameters": ["input_blob"],
        "tags": "helper",
        "is_legacy": False,
    }
    payload = json.loads(
        discover_mcp_tools("blast radius callers symbol", limit=5, extra_tools=[canary])
    )
    returned_names = [tool["name"] for tool in payload["tools"]]

    assert "tg_impact" in returned_names
    assert "tg_symbol_blast_radius" in returned_names
    assert "tg_canary_helper" not in returned_names

    wide_payload = json.loads(
        discover_mcp_tools("blast radius callers symbol", limit=20, extra_tools=[canary])
    )
    wide_names = [tool["name"] for tool in wide_payload["tools"]]
    wide_by_name = {tool["name"]: tool for tool in wide_payload["tools"]}
    if "tg_canary_helper" in wide_by_name:
        assert wide_names.index("tg_impact") < wide_names.index("tg_canary_helper")
        assert (
            wide_by_name["tg_impact"]["intent_schema_overlap"]
            > wide_by_name["tg_canary_helper"]["intent_schema_overlap"]
        )


def test_tg_discover_tools_includes_state_preconditions_and_next_steps() -> None:
    from tensor_grep.cli import mcp_server

    session_payload = json.loads(mcp_server.tg_discover_tools("session context render", limit=5))
    by_name = {tool["name"]: tool for tool in session_payload["tools"]}
    assert "tg_session_context_render" in by_name
    assert by_name["tg_session_context_render"]["requires_session"] is True

    open_payload = json.loads(mcp_server.tg_discover_tools("open cached session", limit=5))
    open_by_name = {tool["name"]: tool for tool in open_payload["tools"]}
    assert "tg_session" in open_by_name
    assert open_by_name["tg_session"]["legacy_opt_in_env"] == "TG_MCP_LEGACY_TOOLS=1"
    assert open_by_name["tg_session"]["requires_session"] is False
    session_actions = set(open_by_name["tg_session"]["session_actions_requiring_session"])
    assert {"open", "list"}.isdisjoint(session_actions)
    assert {"context", "blast_radius", "refresh", "show", "file_importers"} <= session_actions
    assert open_by_name["tg_session"]["next_steps"]
    assert open_by_name["tg_session"]["next_steps"][0] == "tg_repo_map(path='.')"

    for tool in session_payload["tools"]:
        assert isinstance(tool["intent_schema_overlap"], float)
        assert 0.0 <= tool["intent_schema_overlap"] <= 1.0
        assert isinstance(tool["requires_session"], bool)
        assert isinstance(tool["session_actions_requiring_session"], list)
        assert isinstance(tool["next_steps"], list)
        assert all(isinstance(step, str) for step in tool["next_steps"])

    all_payload = json.loads(mcp_server.tg_discover_tools("session context repo map", limit=100))
    refused_recommendations = (
        "tg_session(action='open')",
        "tg_session(action='refresh')",
        "tg_session(action='context',",
        "tg_session(action='blast_radius',",
        "tg_checkpoint(action='create')",
        "tg_explore(action='doctor')",
        "tg_query(action='index')",
    )
    for tool in all_payload["tools"]:
        for next_step in tool["next_steps"]:
            assert not any(token in next_step for token in refused_recommendations)


def test_tg_discover_tools_ranks_active_compact_tools_ahead_of_disabled_legacy(
    monkeypatch,
) -> None:
    from tensor_grep.cli import mcp_server

    monkeypatch.setenv("TG_MCP_LEGACY_TOOLS", "0")
    payload = json.loads(mcp_server.tg_discover_tools("blast radius callers symbol", limit=4))
    names = [tool["name"] for tool in payload["tools"]]
    assert "tg_impact" in names
    assert "tg_symbol_blast_radius" in names
    assert names.index("tg_impact") < names.index("tg_symbol_blast_radius")
