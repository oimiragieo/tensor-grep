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


def test_c3_f11_tg_ast_search_real_scanner_entry_limit_empty_and_partial_results(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "a.py").write_text("def alpha():\n    pass\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.py").write_text("def beta():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "1")
    empty_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert empty_payload["total_matches"] == 0
    assert empty_payload["truncated"] is True
    assert empty_payload["result_incomplete"] is True
    assert empty_payload["incomplete_reason_class"] == "scan_limit"
    assert empty_payload["scan_limit"]["possibly_truncated"] is True
    assert empty_payload["scan_limit"]["truncation_cause"] == "scan_limit"
    assert empty_payload["scan_limit"]["budget_remediable"] is True
    assert empty_payload["incomplete"]["status"] is True
    assert empty_payload["incomplete"]["budget_remediable"] is True

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "3")
    partial_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert partial_payload["total_matches"] == 1
    assert partial_payload["truncated"] is True
    assert partial_payload["result_incomplete"] is True
    assert partial_payload["incomplete_reason_class"] == "scan_limit"
    assert partial_payload["scan_limit"]["possibly_truncated"] is True
    assert partial_payload["scan_limit"]["truncation_cause"] == "scan_limit"
    assert partial_payload["scan_limit"]["budget_remediable"] is True

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "100")
    complete_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert complete_payload["total_matches"] == 2
    assert complete_payload["truncated"] is False
    assert complete_payload["result_incomplete"] is False
    assert "incomplete_reason_class" not in complete_payload
    assert complete_payload["scan_limit"]["possibly_truncated"] is False
    assert "truncation_cause" not in complete_payload["scan_limit"]
    assert complete_payload["incomplete"]["status"] is False


def test_c3_f11_tg_ast_search_scanner_unreadable_path_and_unknown_cause(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "a.py").write_text("def alpha():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    class _StubScanner:
        def __init__(self, cause: str, unreadable_count: int) -> None:
            self.scan_truncated = True
            self.scan_truncation_cause = cause
            self.unreadable_path_count = unreadable_count

        def walk(self, path_str: str):
            yield str(Path(path_str) / "a.py")

    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner("unreadable_path", 2),
    )
    unreadable_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert unreadable_payload["truncated"] is True
    assert unreadable_payload["result_incomplete"] is True
    assert unreadable_payload["incomplete_reason_class"] == "unreadable_path"
    assert unreadable_payload["scan_limit"]["truncation_cause"] == "unreadable_path"
    assert unreadable_payload["scan_limit"]["budget_remediable"] is False
    assert unreadable_payload["scan_limit"]["unreadable_path_count"] == 2
    assert unreadable_payload["incomplete"]["budget_remediable"] is False

    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner("future-cause", 0),
    )
    unknown_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert unknown_payload["truncated"] is True
    assert unknown_payload["result_incomplete"] is True
    assert "incomplete_reason_class" not in unknown_payload
    assert unknown_payload["scan_limit"]["truncation_cause"] == "unknown"
    assert unknown_payload["scan_limit"]["budget_remediable"] is False
    assert unknown_payload["incomplete"]["budget_remediable"] is False
