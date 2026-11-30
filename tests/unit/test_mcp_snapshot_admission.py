"""Retryable propagation when MCP snapshot capacity is occupied."""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock

import pytest


def test_snapshot_admission_shares_the_aggregate_budget_equally() -> None:
    from tensor_grep.cli import mcp_ruleset_snapshot as snapshot_module

    assert (
        snapshot_module._MCP_SNAPSHOT_ADMISSION_SLOTS
        * snapshot_module._MCP_RULESET_SNAPSHOT_MAX_BYTES
        == snapshot_module._MCP_RULESET_SNAPSHOT_MAX_AGGREGATE_BYTES
    )


@contextmanager
def _all_snapshot_slots_occupied(snapshot_module):
    with ExitStack() as admission:
        for _ in range(snapshot_module._MCP_SNAPSHOT_ADMISSION_SLOTS):
            admission.enter_context(snapshot_module.snapshot_admission())
        yield


@pytest.mark.parametrize(
    "tool",
    ["tg_search", "tg_find", "tg_ast_search", "tg_context_render", "tg_agent_capsule"],
)
def test_snapshot_busy_is_retryable_for_search_routes(tmp_path, monkeypatch, tool: str) -> None:
    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    (tmp_path / "sample.py").write_text("needle = True\n", encoding="utf-8")
    if tool == "tg_ast_search":
        ast_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
        pipeline = MagicMock()
        pipeline.get_backend.return_value = ast_backend
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "test_ast_backend"
        monkeypatch.setattr(mcp_server, "Pipeline", lambda **_kwargs: pipeline)

        def call() -> str:
            return mcp_server.tg_ast_search(
                pattern="$NAME = True", lang="python", path=str(tmp_path)
            )

    elif tool == "tg_find":

        def call() -> str:
            return mcp_server.tg_find(query="needle", path=str(tmp_path))

    elif tool == "tg_context_render":

        def call() -> str:
            return mcp_server.tg_context_render(query="needle", path=str(tmp_path))

    elif tool == "tg_agent_capsule":

        def call() -> str:
            return mcp_server.tg_agent_capsule(query="needle", path=str(tmp_path))

    else:

        def call() -> str:
            return mcp_server.tg_search(pattern="needle", path=str(tmp_path), structured_json=True)

    with _all_snapshot_slots_occupied(mcp_ruleset_snapshot):
        payload = json.loads(call())

    assert payload["error"]["code"] == "resource_limit"
    assert payload["error"]["retryable"] is True


def test_snapshot_busy_plain_search_has_retryable_marker(tmp_path, monkeypatch) -> None:
    from tensor_grep.cli import mcp_ruleset_snapshot, mcp_server

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    (tmp_path / "sample.py").write_text("needle = True\n", encoding="utf-8")

    with _all_snapshot_slots_occupied(mcp_ruleset_snapshot):
        result = mcp_server.tg_search(pattern="needle", path=str(tmp_path), structured_json=False)

    assert result.startswith("tg_search failed: resource_limit (retryable):")
