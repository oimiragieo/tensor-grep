from __future__ import annotations

import ast
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import mcp_server, repo_map
from tensor_grep.cli.mcp_tool_contract import _error_result
from tensor_grep.cli.navigation import lsp_provider


def _call_mcp_tool(name: str, arguments: dict[str, Any]) -> Any:
    raw = asyncio.run(mcp_server.mcp.call_tool(name, arguments))
    if isinstance(raw, tuple):
        _, meta = raw
        text = meta["result"]
        error_result = _error_result(text)
        if error_result is not None:
            return error_result
        return type("_ToolResult", (), {"is_error": False, "text": text})()
    return raw


def test_tg_search_rejects_count_matches_and_citations_before_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    sample = tmp_path / "sample.py"
    sample.write_text("tensor = 1\ntensor = 2\n", encoding="utf-8")

    def _fail_pipeline(**_kwargs: Any) -> Any:
        raise AssertionError("Pipeline must not be constructed when args are invalid")

    monkeypatch.setattr(mcp_server, "Pipeline", _fail_pipeline)

    raw = mcp_server.tg_search(
        pattern="tensor",
        path=str(sample),
        count_matches=True,
        citations=True,
        structured_json=True,
    )
    payload = json.loads(raw)
    assert payload["error"]["code"] == "invalid_input"
    assert "count_matches" in payload["error"]["message"]
    assert "citations" in payload["error"]["message"]
    assert payload["result_incomplete"] is True
    assert payload["total_matches"] == 0
    assert payload["matches"] == []
    assert "omitted" not in payload

    tool_result = _error_result(raw)
    assert tool_result is not None
    assert tool_result.is_error is True

    plain = mcp_server.tg_search(
        pattern="tensor",
        path=str(sample),
        count_matches=True,
        citations=True,
        structured_json=False,
    )
    assert plain.startswith("Search failed:")
    assert "count_matches" in plain


@pytest.mark.parametrize("action", ["search", "text"])
def test_tg_query_rejects_count_matches_and_citations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    sample = tmp_path / "sample.py"
    sample.write_text("tensor = 1\n", encoding="utf-8")

    def _fail_pipeline(**_kwargs: Any) -> Any:
        raise AssertionError("Pipeline must not be constructed when args are invalid")

    monkeypatch.setattr(mcp_server, "Pipeline", _fail_pipeline)

    raw = mcp_server.tg_query(
        action=action,
        pattern="tensor",
        path=str(sample),
        count_matches=True,
        citations=True,
    )
    payload = json.loads(raw)
    assert payload["error"]["code"] == "invalid_input"
    assert payload["result_incomplete"] is True
    assert "omitted" not in payload

    ws_raw = mcp_server.tg_query(
        action=action,
        pattern="tensor",
        workspace_roots=[str(tmp_path)],
        count_matches=True,
        citations=True,
    )
    ws_payload = json.loads(ws_raw)
    assert ws_payload["error"]["code"] == "invalid_input"

    mcp_res = _call_mcp_tool(
        "tg_query",
        {
            "action": action,
            "pattern": "tensor",
            "path": str(sample),
            "count_matches": True,
            "citations": True,
        },
    )
    assert mcp_res.is_error is True


def test_tg_search_and_find_controls_remain_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    sample = tmp_path / "sample.py"
    sample.write_text("tensor = 1\ntensor = 2\n", encoding="utf-8")

    count_payload = json.loads(
        mcp_server.tg_search(
            pattern="tensor",
            path=str(sample),
            count_matches=True,
            citations=False,
        )
    )
    assert "error" not in count_payload
    assert count_payload["total_matches"] == 2

    cit_payload = json.loads(
        mcp_server.tg_search(
            pattern="tensor",
            path=str(sample),
            count_matches=False,
            citations=True,
        )
    )
    assert "error" not in cit_payload
    assert len(cit_payload["citations"]) >= 1

    monkeypatch.setattr(
        mcp_server,
        "tg_find",
        lambda **_kwargs: json.dumps({"citations": [], "result_incomplete": False, "omitted": 0}),
    )
    find_payload = json.loads(
        mcp_server.tg_query(
            action="find",
            query="tensor",
            path=str(tmp_path),
            count_matches=True,
            citations=True,
        )
    )
    assert "error" not in find_payload


@pytest.mark.parametrize(
    ("source", "symbol", "encoding", "expected_col"),
    [
        ("function fun() {}\nfun()\n", "fun", "utf-16", 9),
        ("/*😀*/ function work() {}\nwork()\n", "work", "utf-16", 16),
        ("/*😀*/ function work() {}\nwork()\n", "work", "utf-8", 18),
        ("/*😀*/ function work() {}\nwork()\n", "work", "utf-32", 15),
        ("/*x\u2028y*/ function work() {}\nwork()\n", "work", "utf-16", 17),
    ],
)
def test_external_lsp_definitions_and_references_send_exact_negotiated_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    symbol: str,
    encoding: str,
    expected_col: int,
) -> None:
    file_path = tmp_path / "sample.js"
    file_path.write_text(source, encoding="utf-8")
    sent_positions: dict[str, dict[str, int]] = {}

    class _RecordingClient:
        request_timeout_seconds = 3.0
        initialize_timeout_seconds = 3.0
        position_encoding = encoding

        def ensure_document(self, **_kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, Any]) -> Any:
            if method == "workspace/symbol":
                return []
            if method == "textDocument/definition":
                sent_positions["definition"] = dict(params["position"])
                return [
                    {
                        "uri": file_path.resolve().as_uri(),
                        "range": {
                            "start": {"line": 0, "character": expected_col},
                            "end": {"line": 0, "character": expected_col + len(symbol)},
                        },
                    }
                ]
            if method == "textDocument/references":
                sent_positions["references"] = dict(params["position"])
                return [
                    {
                        "uri": file_path.resolve().as_uri(),
                        "range": {
                            "start": {"line": 1, "character": 0},
                            "end": {"line": 1, "character": len(symbol)},
                        },
                    }
                ]
            return []

    class _FakeManager:
        def get_client(self, *, language: str, workspace_root: Path) -> _RecordingClient:
            return _RecordingClient()

    monkeypatch.setattr(repo_map, "_EXTERNAL_LSP_PROVIDER_MANAGER", _FakeManager())

    defs = lsp_provider._external_definitions(
        tmp_path,
        symbol,
        [{"file": str(file_path), "line": 1, "kind": "function"}],
        repo_map={"symbols": [], "files": [str(file_path)]},
    )
    assert sent_positions["definition"] == {"line": 0, "character": expected_col}
    assert defs[0]["line"] == 1

    refs = lsp_provider._external_references(
        tmp_path,
        symbol,
        [{"file": str(file_path), "line": 1}],
    )
    assert sent_positions["references"] == {"line": 0, "character": expected_col}
    assert refs[0]["line"] == 2
    assert refs[0]["text"] == f"{symbol}()"


def test_external_lsp_skips_client_with_unsupported_position_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_path = tmp_path / "sample.js"
    file_path.write_text("function fun() {}\nfun()\n", encoding="utf-8")
    called_methods: list[str] = []

    class _UnsupportedClient:
        request_timeout_seconds = 3.0
        initialize_timeout_seconds = 3.0
        position_encoding = "utf-7"

        def ensure_document(self, **_kwargs: object) -> None:
            called_methods.append("ensure_document")

        def request(self, method: str, _params: dict[str, Any]) -> Any:
            called_methods.append(method)
            return []

    class _FakeManager:
        def get_client(self, *, language: str, workspace_root: Path) -> _UnsupportedClient:
            return _UnsupportedClient()

    monkeypatch.setattr(repo_map, "_EXTERNAL_LSP_PROVIDER_MANAGER", _FakeManager())

    defs = lsp_provider._external_definitions(
        tmp_path,
        "fun",
        [{"file": str(file_path), "line": 1, "kind": "function"}],
        repo_map={"symbols": [], "files": [str(file_path)]},
    )
    refs = lsp_provider._external_references(
        tmp_path,
        "fun",
        [{"file": str(file_path), "line": 1}],
    )
    assert defs == []
    assert refs == []
    assert "textDocument/definition" not in called_methods
    assert "textDocument/references" not in called_methods


def test_lsp_provider_has_no_top_level_lsp_position_encoding_import_and_fallback_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = ast.parse(Path(lsp_provider.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "lsp_position_encoding" not in alias.name
                assert "lsprotocol" not in alias.name
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert "lsp_position_encoding" not in node.module
            assert "lsprotocol" not in node.module

    monkeypatch.setitem(sys.modules, "lsprotocol", None)
    monkeypatch.setitem(sys.modules, "lsprotocol.types", None)
    monkeypatch.setitem(sys.modules, "tensor_grep.cli.lsp_position_encoding", None)

    sample = tmp_path / "sample.js"
    sample.write_text("/*😀*/ function work() {}\nwork()\n", encoding="utf-8")
    assert repo_map._symbol_character_in_file(sample, 1, "work") == 16

    sample_u2028 = tmp_path / "u2028.js"
    sample_u2028.write_text("/*x\u2028y*/ function work() {}\nwork()\n", encoding="utf-8")
    assert lsp_provider._symbol_character_in_file(sample_u2028, 1, "work") == 17
    assert lsp_provider._symbol_character_in_file(sample_u2028, 99, "work") == 0

    class _Utf8Client:
        request_timeout_seconds = 3.0
        initialize_timeout_seconds = 3.0

        def __init__(self) -> None:
            self.capabilities = {"positionEncoding": "utf-8"}

        def ensure_document(self, **_kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, Any]) -> Any:
            if method == "workspace/symbol":
                return []
            if method == "textDocument/references":
                assert params["position"] == {"line": 0, "character": 18}
                return [
                    {
                        "uri": sample.resolve().as_uri(),
                        "range": {
                            "start": {"line": 1, "character": 0},
                            "end": {"line": 1, "character": 6},
                        },
                    }
                ]
            return []

    class _FakeManager:
        def get_client(self, *, language: str, workspace_root: Path) -> _Utf8Client:
            return _Utf8Client()

    monkeypatch.setattr(repo_map, "_EXTERNAL_LSP_PROVIDER_MANAGER", _FakeManager())
    refs = lsp_provider._external_references(
        tmp_path,
        "work",
        [{"file": str(sample), "line": 1}],
    )
    assert refs[0]["text"] == "work()"


@pytest.mark.parametrize("initial_encoding", ["utf-16", None])
def test_external_lsp_reads_position_encoding_after_ensure_document_starts_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    initial_encoding: str | None,
) -> None:
    file_path = tmp_path / "sample.js"
    file_path.write_text("/*😀*/ function work() {}\nwork()\n", encoding="utf-8")
    sent_positions: dict[str, dict[str, int]] = {}

    class _LazyStartClient:
        request_timeout_seconds = 3.0
        initialize_timeout_seconds = 3.0

        def __init__(self) -> None:
            self.position_encoding: str | None = initial_encoding
            self.capabilities: dict[str, Any] = {}

        def ensure_document(self, **_kwargs: object) -> None:
            self.position_encoding = "utf-32"
            self.capabilities = {"positionEncoding": "utf-32"}

        def request(self, method: str, params: dict[str, Any]) -> Any:
            if method == "workspace/symbol":
                return []
            if method == "textDocument/definition":
                sent_positions["definition"] = dict(params["position"])
                return [
                    {
                        "uri": file_path.resolve().as_uri(),
                        "range": {
                            "start": {"line": 0, "character": 15},
                            "end": {"line": 0, "character": 19},
                        },
                    }
                ]
            if method == "textDocument/references":
                sent_positions["references"] = dict(params["position"])
                return [
                    {
                        "uri": file_path.resolve().as_uri(),
                        "range": {
                            "start": {"line": 1, "character": 0},
                            "end": {"line": 1, "character": 4},
                        },
                    }
                ]
            return []

    class _FakeManager:
        def get_client(self, *, language: str, workspace_root: Path) -> _LazyStartClient:
            return _LazyStartClient()

    monkeypatch.setattr(repo_map, "_EXTERNAL_LSP_PROVIDER_MANAGER", _FakeManager())

    defs = lsp_provider._external_definitions(
        tmp_path,
        "work",
        [{"file": str(file_path), "line": 1, "kind": "function"}],
        repo_map={"symbols": [], "files": [str(file_path)]},
    )
    assert sent_positions["definition"] == {"line": 0, "character": 15}
    assert defs[0]["line"] == 1

    refs = lsp_provider._external_references(
        tmp_path,
        "work",
        [{"file": str(file_path), "line": 1}],
    )
    assert sent_positions["references"] == {"line": 0, "character": 15}
    assert refs[0]["line"] == 2
    assert refs[0]["text"] == "work()"
