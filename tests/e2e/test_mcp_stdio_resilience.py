"""Live MCP stdio resilience tests across meta-tools and invalid-call recovery (TG-02)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from tensor_grep.cli.runtime_paths import resolve_native_tg_binary

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
_TOOL_TIMEOUT_SECONDS = 10.0


def _make_temp_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    sample = repo / "app.py"
    sample.write_text(
        "import subprocess\n\n"
        "def run_cmd(cmd: str) -> object:\n"
        "    return subprocess.run(cmd, shell=True)\n\n"
        "def invoke() -> object:\n"
        "    return run_cmd('echo hi')\n\n"
        "def bad_eval(x: str) -> object:\n"
        "    return eval(x)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return sample


def _mcp_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("TG_MCP_LEGACY_TOOLS", None)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    return env


async def _run_stdio_resilience_session(repo: Path, sample: Path) -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "tensor_grep", "mcp"],
        cwd=repo,
        env=_mcp_env(),
        encoding="utf-8",
        encoding_error_handler="replace",
    )
    async with stdio_client(server) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await asyncio.wait_for(session.initialize(), timeout=20.0)
            assert init.server_info.name == "tensor-grep"

            tool_calls: list[tuple[str, dict[str, Any]]] = [
                ("tg_navigate", {"action": "defs", "symbol": "run_cmd", "path": str(repo)}),
                ("tg_navigate", {"action": "callers", "symbol": "run_cmd", "path": str(repo)}),
                ("tg_query", {"action": "search", "pattern": "eval", "path": str(repo)}),
                ("tg_impact", {"action": "blast_radius", "symbol": "run_cmd", "path": str(repo)}),
                ("tg_explore", {"action": "orient", "path": str(repo)}),
                (
                    "tg_scan",
                    {"action": "scan", "ruleset": "subprocess-safe", "path": str(repo)},
                ),
                ("tg_checkpoint", {"action": "list", "path": str(repo)}),
                (
                    "tg_rewrite",
                    {
                        "action": "plan",
                        "pattern": "eval($X)",
                        "replacement": "safe_eval($X)",
                        "lang": "python",
                        "path": str(sample),
                    },
                ),
            ]

            native_tg_available = resolve_native_tg_binary() is not None

            for tool_name, arguments in tool_calls:
                result = await asyncio.wait_for(
                    session.call_tool(tool_name, arguments),
                    timeout=_TOOL_TIMEOUT_SECONDS,
                )
                assert result.content, f"{tool_name} returned empty content"
                text = getattr(result.content[0], "text", "")
                assert text, f"{tool_name} returned empty text"
                parsed = json.loads(text)
                assert isinstance(parsed, dict), f"{tool_name} did not return a JSON object"

                action = arguments["action"]
                if tool_name == "tg_checkpoint" and action == "list":
                    # tg_checkpoint(list) returns unsupported_option by design; verify fast JSON.
                    assert parsed["error"]["code"] == "unsupported_option"
                elif (
                    tool_name == "tg_rewrite"
                    and action == "plan"
                    and not native_tg_available
                    # A test running in parallel may have built one since; then the plan must work.
                    and parsed["routing_reason"] == "native-tg-unavailable"
                ):
                    # Without a standalone native tg binary, tg_rewrite(plan) fails closed.
                    assert parsed["error"]["code"] == "unavailable"
                else:
                    assert result.is_error is False, f"{tool_name}({action}) failed: {text}"
                    assert "error" not in parsed, f"{tool_name}({action}) returned error: {text}"
                    if tool_name == "tg_navigate" and action == "defs":
                        assert parsed["definitions"], f"empty definitions: {text}"
                    elif tool_name == "tg_navigate" and action == "callers":
                        assert parsed["callers"], f"empty callers: {text}"
                    elif tool_name == "tg_query" and action == "search":
                        assert parsed["total_matches"] >= 1
                        assert parsed["matches"], f"empty matches: {text}"
                    elif tool_name == "tg_impact" and action == "blast_radius":
                        assert parsed["affected_files"], f"empty affected_files: {text}"
                    elif tool_name == "tg_explore" and action == "orient":
                        assert parsed["central_files"], f"empty central_files: {text}"
                    elif tool_name == "tg_scan" and action == "scan":
                        assert parsed["total_matches"] >= 1
                        assert parsed["findings"], f"empty findings: {text}"
                    elif tool_name == "tg_rewrite" and action == "plan":
                        assert parsed.get("edits"), f"empty rewrite edits: {text}"

            # Invalid call (missing required `action`) must return an error without wedging session.
            invalid = await asyncio.wait_for(
                session.call_tool("tg_explore", {"path": str(repo)}),
                timeout=_TOOL_TIMEOUT_SECONDS,
            )
            assert invalid.is_error is True

            # Subsequent call in the SAME stdio session must succeed cleanly.
            caps = await asyncio.wait_for(
                session.call_tool("tg_mcp_capabilities", {}),
                timeout=_TOOL_TIMEOUT_SECONDS,
            )
            assert caps.is_error is False
            caps_text = getattr(caps.content[0], "text", "")
            caps_payload = json.loads(caps_text)
            assert caps_payload["routing_backend"] == "MCPRuntime"


def test_mcp_stdio_tools_respond_and_recover_after_invalid_call(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    sample = _make_temp_git_repo(repo)
    asyncio.run(_run_stdio_resilience_session(repo, sample))
