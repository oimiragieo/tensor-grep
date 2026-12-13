"""Cycle 3 hardening regression tests for native LSP rename completeness gates (C3-F7)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DidOpenTextDocumentParams,
    Position,
    PrepareRenameParams,
    RenameParams,
    TextDocumentEdit,
    TextDocumentIdentifier,
    TextDocumentItem,
)

from tensor_grep.cli import lsp_rename_spans, repo_map
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    did_open,
    prepare_rename,
    rename,
)


def _open_js_or_lang_doc(
    server: TensorGrepLSPServer, path: Path, language_id: str
) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8")
    uri = path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=uri,
                language_id=language_id,
                version=1,
                text=text,
            )
        ),
    )
    return uri, text


@pytest.mark.parametrize(
    "case_name",
    [
        "refs_caller_scan_limit",
        "refs_deadline_limit",
        "repo_map_scan_limit",
        "defs_unreadable_paths",
        "refs_blocking_resolution_gap",
        "php_alt_lookup_incomplete",
    ],
)
def test_c3_f7_flagged_incomplete_payloads_refuse_prepare_rename_and_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    if case_name == "php_alt_lookup_incomplete":
        pytest.importorskip("tree_sitter_php")
        (tmp_path / "composer.json").write_text('{"name": "demo/app"}\n', encoding="utf-8")
        def_path = tmp_path / "def.php"
        def_path.write_text("<?php\nfunction widget() { return 1; }\nwidget();\n", encoding="utf-8")
        consumer_path = tmp_path / "consumer.php"
        consumer_path.write_text("<?php\nwidget();\n", encoding="utf-8")
        language_id = "php"
        cursor = Position(line=1, character=9)
        req_line, req_span = 1, (9, 15)
        symbols: list[dict[str, Any]] = [
            {"name": "widget", "kind": "function", "file": str(def_path), "line": 2},
            {"name": "Widget", "kind": "function", "file": str(consumer_path), "line": 2},
        ]
    else:
        (tmp_path / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
        def_path = tmp_path / "def.js"
        def_path.write_text("function widget() { return 1; }\nwidget();\n", encoding="utf-8")
        consumer_path = tmp_path / "consumer.js"
        consumer_path.write_text(
            'import { widget } from "./def";\nwidget();\n',
            encoding="utf-8",
        )
        language_id = "javascript"
        cursor = Position(line=0, character=9)
        req_line, req_span = 0, (9, 15)
        symbols = [
            {"name": "widget", "kind": "function", "file": str(def_path), "line": 1},
        ]

    base_repo_map: dict[str, Any] = {
        "path": str(tmp_path),
        "files": [str(def_path)],
        "tests": [],
        "symbols": symbols,
        "imports": [],
    }
    base_defs: dict[str, Any] = {
        "symbol": "widget",
        "definitions": [
            {
                "name": "widget",
                "kind": "function",
                "file": str(def_path),
                "line": req_line + 1,
                "start_line": req_line + 1,
                "end_line": req_line + 1,
            }
        ],
    }
    base_refs: dict[str, Any] = {
        "symbol": "widget",
        "definitions": list(base_defs["definitions"]),
        "references": [
            {
                "name": "widget",
                "kind": "reference",
                "file": str(def_path),
                "line": req_line + 2,
                "text": "widget();",
            }
        ],
    }

    if case_name == "refs_caller_scan_limit":
        base_refs["result_incomplete"] = True
        base_refs["caller_scan_limit"] = {
            "possibly_truncated": True,
            "ceiling": 2000,
            "files_total": 2001,
        }
    elif case_name == "refs_deadline_limit":
        base_refs["partial"] = True
        base_refs["deadline_limit"] = {"deadline_exceeded": True}
    elif case_name == "repo_map_scan_limit":
        base_repo_map["scan_limit"] = {"possibly_truncated": True}
    elif case_name == "defs_unreadable_paths":
        base_defs["unreadable_paths"] = ["locked/"]
    elif case_name == "refs_blocking_resolution_gap":
        base_refs["resolution_gaps"] = [
            {
                "language": "javascript",
                "reason": "parse-cap",
                "affects_completeness": "when_empty",
            }
        ]

    def _fake_build_repo_map(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return dict(base_repo_map)

    def _fake_build_defs(rm: dict[str, Any], sym: str, **_kwargs: Any) -> dict[str, Any]:
        if case_name == "php_alt_lookup_incomplete" and sym != "widget":
            return {"symbol": sym, "definitions": []}
        return dict(base_defs)

    def _fake_build_refs(rm: dict[str, Any], sym: str, **_kwargs: Any) -> dict[str, Any]:
        if case_name == "php_alt_lookup_incomplete" and sym != "widget":
            return {
                "symbol": sym,
                "definitions": [],
                "references": [],
                "result_incomplete": True,
                "caller_scan_limit": {
                    "possibly_truncated": True,
                    "ceiling": 2000,
                    "files_total": 2001,
                },
            }
        return dict(base_refs)

    monkeypatch.setattr(repo_map, "build_repo_map", _fake_build_repo_map)
    monkeypatch.setattr(repo_map, "build_symbol_defs_from_map", _fake_build_defs)
    monkeypatch.setattr(repo_map, "build_symbol_refs_from_map", _fake_build_refs)

    server = TensorGrepLSPServer("test", "v1")
    uri, def_text = _open_js_or_lang_doc(server, def_path, language_id)

    if case_name != "php_alt_lookup_incomplete":
        open_buffers = {
            lsp_rename_spans.doc_key(def_path.resolve()): lsp_rename_spans.ConfinedDocument(
                resolved_path=def_path.resolve(),
                uri=uri,
                text=def_text,
                raw_bytes=len(def_text.encode("utf-8")),
            )
        }
        assert (
            lsp_rename_spans.build_native_rename_plan(
                workspace_root=tmp_path,
                current_repo_map=base_repo_map,
                defs_payload=base_defs,
                refs_payload=base_refs,
                symbol="widget",
                open_buffers=open_buffers,
                new_name="renamed",
                request_doc_key=lsp_rename_spans.doc_key(def_path.resolve()),
                request_line=req_line,
                request_span=req_span,
            )
            is None
        )

    assert (
        prepare_rename(
            server,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=uri),
                position=cursor,
            ),
        )
        is None
    )
    assert (
        rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=uri),
                position=cursor,
                new_name="renamed",
            ),
        )
        is None
    )


def test_c3_f7_live_caller_scan_ceiling_refuses_js_rename_with_omitted_closed_consumer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    (tmp_path / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")

    provider_path = tmp_path / "provider.js"
    provider_path.write_text(
        "export function widget() { return 1; }\nwidget();\n",
        encoding="utf-8",
    )
    filler_dir = tmp_path / "fillers"
    filler_dir.mkdir()
    filler_paths: list[Path] = []
    for idx in range(1999):
        fp = filler_dir / f"filler_{idx:04d}.js"
        fp.write_text(f"export const f_{idx} = {idx};\n", encoding="utf-8")
        filler_paths.append(fp)

    consumer_path = tmp_path / "zz_consumer.js"
    consumer_path.write_text(
        'import { widget } from "./provider.js";\nwidget();\n',
        encoding="utf-8",
    )

    all_paths = [provider_path, *filler_paths, consumer_path]
    assert len(all_paths) == 2001

    current_repo_map: dict[str, Any] = {
        "path": str(tmp_path),
        "files": [str(p) for p in all_paths],
        "tests": [],
        "symbols": [
            {
                "name": "widget",
                "kind": "function",
                "file": str(provider_path),
                "line": 1,
                "start_line": 1,
                "end_line": 1,
            }
        ],
        "imports": [],
    }

    refs_payload = repo_map.build_symbol_refs_from_map(current_repo_map, "widget")
    assert refs_payload.get("result_incomplete") is True
    assert refs_payload.get("caller_scan_limit", {}).get("possibly_truncated") is True
    assert refs_payload.get("caller_scan_limit", {}).get("ceiling") == 2000
    assert refs_payload.get("caller_scan_limit", {}).get("files_total") == 2001
    ref_files = {str(Path(r["file"]).resolve()) for r in refs_payload.get("references", [])}
    assert str(consumer_path.resolve()) not in ref_files

    monkeypatch.setattr(repo_map, "build_repo_map", lambda *_a, **_kw: current_repo_map)

    server = TensorGrepLSPServer("test", "v1")
    provider_uri, _ = _open_js_or_lang_doc(server, provider_path, "javascript")
    cursor = Position(line=0, character=16)

    assert (
        prepare_rename(
            server,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=provider_uri),
                position=cursor,
            ),
        )
        is None
    )
    assert (
        rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=provider_uri),
                position=cursor,
                new_name="renamed",
            ),
        )
        is None
    )


def test_c3_f7_positive_controls_allow_never_gaps_and_unrelated_language_gaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_go")

    js_ws = tmp_path / "js_ok"
    js_ws.mkdir()
    (js_ws / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
    js_path = js_ws / "def.js"
    js_path.write_text("function widget() { return 1; }\nwidget();\n", encoding="utf-8")

    js_repo_map: dict[str, Any] = {
        "path": str(js_ws),
        "files": [str(js_path)],
        "tests": [],
        "symbols": [{"name": "widget", "kind": "function", "file": str(js_path), "line": 1}],
        "imports": [],
        "resolution_gaps": [
            {
                "language": "javascript",
                "reason": "js-ts-scope",
                "affects_completeness": "never",
            },
            {
                "language": "python",
                "reason": "syntax-error",
                "affects_completeness": "when_empty",
            },
        ],
    }
    js_defs = {
        "symbol": "widget",
        "definitions": [
            {
                "name": "widget",
                "kind": "function",
                "file": str(js_path),
                "line": 1,
                "start_line": 1,
                "end_line": 1,
            }
        ],
        "resolution_gaps": list(js_repo_map["resolution_gaps"]),
    }
    js_refs = {
        "symbol": "widget",
        "definitions": list(js_defs["definitions"]),
        "references": [
            {
                "name": "widget",
                "kind": "reference",
                "file": str(js_path),
                "line": 2,
                "text": "widget();",
            }
        ],
        "resolution_gaps": list(js_repo_map["resolution_gaps"]),
    }

    monkeypatch.setattr(repo_map, "build_repo_map", lambda *_a, **_kw: js_repo_map)
    monkeypatch.setattr(repo_map, "build_symbol_defs_from_map", lambda *_a, **_kw: js_defs)
    monkeypatch.setattr(repo_map, "build_symbol_refs_from_map", lambda *_a, **_kw: js_refs)

    js_server = TensorGrepLSPServer("test", "v1")
    js_uri, _ = _open_js_or_lang_doc(js_server, js_path, "javascript")
    js_cursor = Position(line=0, character=9)

    prep_js = prepare_rename(
        js_server,
        PrepareRenameParams(text_document=TextDocumentIdentifier(uri=js_uri), position=js_cursor),
    )
    assert prep_js is not None
    assert prep_js.placeholder == "widget"

    edit_js = rename(
        js_server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=js_cursor,
            new_name="renamed",
        ),
    )
    assert edit_js is not None and edit_js.document_changes is not None
    assert isinstance(edit_js.document_changes[0], TextDocumentEdit)
    assert len(edit_js.document_changes[0].edits) == 2

    go_ws = tmp_path / "go_ok"
    go_ws.mkdir()
    (go_ws / "go.mod").write_text("module example.com/demo\n\ngo 1.21\n", encoding="utf-8")
    go_path = go_ws / "main.go"
    go_path.write_text(
        "package main\nfunc widget() {}\nfunc main() { widget() }\n", encoding="utf-8"
    )

    go_repo_map: dict[str, Any] = {
        "path": str(go_ws),
        "files": [str(go_path)],
        "tests": [],
        "symbols": [{"name": "widget", "kind": "function", "file": str(go_path), "line": 2}],
        "imports": [],
        "resolution_gaps": [
            {
                "language": "go",
                "reason": "import_resolution_only",
                "affects_completeness": "never",
            }
        ],
    }
    go_defs = {
        "symbol": "widget",
        "definitions": [
            {
                "name": "widget",
                "kind": "function",
                "file": str(go_path),
                "line": 2,
                "start_line": 2,
                "end_line": 2,
            }
        ],
        "resolution_gaps": list(go_repo_map["resolution_gaps"]),
    }
    go_refs = {
        "symbol": "widget",
        "definitions": list(go_defs["definitions"]),
        "references": [
            {
                "name": "widget",
                "kind": "reference",
                "file": str(go_path),
                "line": 3,
                "text": "widget()",
            }
        ],
        "resolution_gaps": list(go_repo_map["resolution_gaps"]),
    }

    monkeypatch.setattr(repo_map, "build_repo_map", lambda *_a, **_kw: go_repo_map)
    monkeypatch.setattr(repo_map, "build_symbol_defs_from_map", lambda *_a, **_kw: go_defs)
    monkeypatch.setattr(repo_map, "build_symbol_refs_from_map", lambda *_a, **_kw: go_refs)

    go_server = TensorGrepLSPServer("test", "v1")
    go_uri, _ = _open_js_or_lang_doc(go_server, go_path, "go")
    go_cursor = Position(line=1, character=5)

    prep_go = prepare_rename(
        go_server,
        PrepareRenameParams(text_document=TextDocumentIdentifier(uri=go_uri), position=go_cursor),
    )
    assert prep_go is not None
    assert prep_go.placeholder == "widget"

    edit_go = rename(
        go_server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=go_uri),
            position=go_cursor,
            new_name="renamed",
        ),
    )
    assert edit_go is not None and edit_go.document_changes is not None
    assert isinstance(edit_go.document_changes[0], TextDocumentEdit)
    assert len(edit_go.document_changes[0].edits) == 2
