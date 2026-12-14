"""Cycle 3 completeness regression tests for MCP AST routing (C3-F13 / B4.1)."""

from __future__ import annotations

import json
from pathlib import Path

from tensor_grep.backends.ast_backend import AstBackend
from tensor_grep.cli import mcp_server
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import Pipeline


def _setup_ast_corpus(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / "sample.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_c3_f13_tg_ast_search_routes_native_tree_sitter_pattern_when_wrapper_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    root = _setup_ast_corpus(tmp_path, monkeypatch)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    for pattern, expected_reason in (
        ("function_definition", "ast_structural_index"),
        ("(function_definition)", "ast_structural_match"),
    ):
        pipeline = Pipeline(
            config=SearchConfig(ast=True, lang="python", query_pattern=pattern, no_messages=True)
        )
        assert pipeline.selected_backend_name == "AstBackend"
        assert pipeline.selected_backend_reason == "ast_backend_available_fallback"

        out = mcp_server.tg_ast_search(pattern, "python", str(root), structured_json=True)
        payload = json.loads(out)
        assert "error" not in payload
        assert payload["routing"]["backend"] == "AstBackend"
        assert payload["routing"]["reason"] == expected_reason
        assert payload["total_matches"] == 1
        assert payload["matches"][0]["line_number"] == 1


def test_c3_f13_tg_ast_search_still_fails_closed_for_metavariable_pattern_without_wrapper(
    tmp_path: Path, monkeypatch
) -> None:
    root = _setup_ast_corpus(tmp_path, monkeypatch)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    out_json = mcp_server.tg_ast_search("foo($A)", "python", str(root), structured_json=True)
    payload = json.loads(out_json)
    assert payload["error"]["code"] == "unavailable"

    out_plain = mcp_server.tg_ast_search("foo($A)", "python", str(root), structured_json=False)
    assert out_plain.startswith("Error:")


def test_c3_f13_tg_ast_search_fails_closed_when_both_ast_backends_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    root = _setup_ast_corpus(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend.is_available",
        lambda self: False,
    )

    out = mcp_server.tg_ast_search("function_definition", "python", str(root), structured_json=True)
    payload = json.loads(out)
    assert payload["error"]["code"] == "unavailable"
