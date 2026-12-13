"""Cycle 3 hardening regression tests for native LSP rename completeness gates (C3-F7)."""

from __future__ import annotations

import shutil
import subprocess
import sys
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
    WorkspaceEdit,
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


def _rename_raw(
    tmp_path: Path,
    files: dict[str, str],
    at: tuple[str, int, int],
    new_name: str,
) -> WorkspaceEdit | None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    server = TensorGrepLSPServer("test", "v1")
    uris: dict[str, str] = {}
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        uris[name], _ = _open_js_or_lang_doc(server, path, "python")
    target_name, line, character = at
    return rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uris[target_name]),
            position=Position(line=line, character=character),
            new_name=new_name,
        ),
    )


def _apply_workspace_edit_text(
    edit: WorkspaceEdit, files: dict[str, str], tmp_path: Path
) -> dict[str, str]:
    uri_to_name = {(tmp_path / name).resolve().as_uri(): name for name in files}
    results = dict(files)
    for change in edit.document_changes or []:
        assert isinstance(change, TextDocumentEdit)
        name = uri_to_name[change.text_document.uri]
        lines = results[name].split("\n")
        for current in sorted(
            change.edits,
            key=lambda e: (e.range.start.line, e.range.start.character),
            reverse=True,
        ):
            s, e = current.range.start, current.range.end
            lines[s.line : e.line + 1] = [
                lines[s.line][: s.character] + current.new_text + lines[e.line][e.character :]
            ]
        results[name] = "\n".join(lines)
    return results


def _run_python_check(run_dir: Path, files: dict[str, str], code: str) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        target = run_dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(run_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_c3_f8_tracks_direct_copied_chained_multitarget_annotated_and_dotted_module_aliases(
    tmp_path: Path,
) -> None:
    flat_files = {
        "provider.py": "def widget(): return 1\ndef other(): return 2\n",
        "c_copy.py": (
            "import provider as p\n"
            "q = p\n"
            "r = q\n"
            "def local(q):\n"
            "    return q.widget()\n"
            "def run():\n"
            "    return p.widget() + q.widget() + r.widget() + p.other() + q.other()\n"
        ),
        "c_multi.py": (
            "import provider as p\na = b = p\ndef run():\n    return a.widget() + b.widget()\n"
        ),
        "c_ann.py": (
            "import provider as p\nq: object = p\ndef run():\n    return q.widget() + q.other()\n"
        ),
    }
    flat_ws = tmp_path / "flat"
    flat_edit = _rename_raw(flat_ws, flat_files, ("provider.py", 0, 4), "renewed")
    assert flat_edit is not None
    flat_applied = _apply_workspace_edit_text(flat_edit, flat_files, flat_ws)
    assert "def renewed(): return 1" in flat_applied["provider.py"]
    assert (
        "p.renewed() + q.renewed() + r.renewed() + p.other() + q.other()"
        in flat_applied["c_copy.py"]
    )
    assert "def local(q):\n    return q.widget()" in flat_applied["c_copy.py"]
    assert "a.renewed() + b.renewed()" in flat_applied["c_multi.py"]
    assert "q.renewed() + q.other()" in flat_applied["c_ann.py"]
    _run_python_check(
        tmp_path / "flat_run",
        flat_applied,
        (
            "import provider, c_copy, c_multi, c_ann\n"
            "dummy = type('D', (), {'widget': staticmethod(lambda: 99)})()\n"
            "assert provider.renewed() == 1 and not hasattr(provider, 'widget')\n"
            "assert c_copy.local(dummy) == 99 and c_copy.run() == 7\n"
            "assert c_multi.run() == 2 and c_ann.run() == 3\n"
        ),
    )

    dotted_files = {
        "pkg/__init__.py": "",
        "pkg/provider.py": "def widget(): return 1\ndef other(): return 2\n",
        "c_dotted.py": (
            "import pkg.provider\n"
            "q = pkg.provider\n"
            "def local(q):\n"
            "    return q.widget()\n"
            "def run():\n"
            "    return pkg.provider.widget() + q.widget() + pkg.provider.other() + q.other()\n"
        ),
    }
    dotted_ws = tmp_path / "dotted"
    dotted_edit = _rename_raw(dotted_ws, dotted_files, ("pkg/provider.py", 0, 4), "renewed")
    assert dotted_edit is not None
    dotted_applied = _apply_workspace_edit_text(dotted_edit, dotted_files, dotted_ws)
    assert (
        "pkg.provider.renewed() + q.renewed() + pkg.provider.other() + q.other()"
        in dotted_applied["c_dotted.py"]
    )
    assert "def local(q):\n    return q.widget()" in dotted_applied["c_dotted.py"]
    _run_python_check(
        tmp_path / "dotted_run",
        dotted_applied,
        (
            "import c_dotted, pkg.provider\n"
            "dummy = type('D', (), {'widget': staticmethod(lambda: 99)})()\n"
            "assert pkg.provider.renewed() == 1 and not hasattr(pkg.provider, 'widget')\n"
            "assert c_dotted.local(dummy) == 99 and c_dotted.run() == 6\n"
        ),
    )


@pytest.mark.parametrize(
    ("case_name", "snippet", "is_dotted"),
    [
        ("reassigned", "import provider as p\nq = p\nq = object()\nq.widget()\n", False),
        ("conditional", "import provider as p\nif True:\n    q = p\nq.widget()\n", False),
        (
            "local_alias",
            "import provider as p\ndef f():\n    q = p\n    return q.widget()\n",
            False,
        ),
        ("container", "import provider as p\nitems = [p]\n", False),
        ("returned", "import provider as p\ndef f():\n    return p\n", False),
        ("dotted_escape", "import pkg.provider\ndef use(x): return x\nuse(pkg.provider)\n", True),
        ("deleted", "import provider as p\nq = p\ndel q\n", False),
        (
            "global_alias",
            "import provider as p\nq = p\ndef f():\n    global q\n    return q.widget()\n",
            False,
        ),
    ],
)
def test_c3_f8_refuses_reassigned_conditional_local_or_escaped_module_aliases(
    tmp_path: Path,
    case_name: str,
    snippet: str,
    is_dotted: bool,
) -> None:
    if is_dotted:
        files = {
            "pkg/__init__.py": "",
            "pkg/provider.py": "def widget(): return 1\n",
            "consumer.py": snippet,
        }
        at = ("pkg/provider.py", 0, 4)
    else:
        files = {"provider.py": "def widget(): return 1\n", "consumer.py": snippet}
        at = ("provider.py", 0, 4)
    assert _rename_raw(tmp_path / case_name, files, at, "renewed") is None


def test_c3_f19_refuses_visibility_change_across_direct_and_transitive_wildcard_imports(
    tmp_path: Path,
) -> None:
    direct_ws = tmp_path / "direct"
    direct_files = {
        "provider.py": "def widget(): return 1\n",
        "consumer.py": "from provider import *\nval = widget()\n",
    }
    direct_ws.mkdir(parents=True, exist_ok=True)
    (direct_ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    server = TensorGrepLSPServer("test", "v1")
    uris: dict[str, str] = {}
    for name, text in direct_files.items():
        path = direct_ws / name
        path.write_text(text, encoding="utf-8")
        uris[name], _ = _open_js_or_lang_doc(server, path, "python")
    prep = prepare_rename(
        server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=uris["provider.py"]),
            position=Position(line=0, character=4),
        ),
    )
    assert prep is not None
    assert prep.placeholder == "widget"
    assert (
        rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=uris["provider.py"]),
                position=Position(line=0, character=4),
                new_name="_hidden",
            ),
        )
        is None
    )

    transitive_explicit = {
        "provider.py": "def widget(): return 1\n",
        "reexport.py": "from provider import *\n",
        "consumer.py": "from reexport import widget\nval = widget()\n",
    }
    assert (
        _rename_raw(
            tmp_path / "trans_explicit", transitive_explicit, ("provider.py", 0, 4), "_hidden"
        )
        is None
    )

    transitive_attr = {
        "provider.py": "def widget(): return 1\n",
        "reexport.py": "from provider import *\n",
        "consumer.py": "import reexport\nval = reexport.widget()\n",
    }
    assert (
        _rename_raw(tmp_path / "trans_attr", transitive_attr, ("provider.py", 0, 4), "_hidden")
        is None
    )

    downstream_wildcard = {
        "provider.py": "def widget(): return 1\n",
        "reexport.py": "from provider import widget\n",
        "consumer.py": "from reexport import *\nval = widget()\n",
    }
    assert (
        _rename_raw(
            tmp_path / "downstream_wild", downstream_wildcard, ("provider.py", 0, 4), "_hidden"
        )
        is None
    )

    reverse_visibility = {
        "provider.py": "def _secret(): return 1\n",
        "consumer.py": "from provider import *\n",
    }
    assert (
        _rename_raw(tmp_path / "reverse", reverse_visibility, ("provider.py", 0, 4), "public_fn")
        is None
    )


def test_c3_f19_allows_explicit_import_to_private_and_wildcard_public_to_public(
    tmp_path: Path,
) -> None:
    explicit_ws = tmp_path / "explicit_private"
    explicit_files = {
        "provider.py": "def widget(): return 1\n",
        "consumer.py": "from provider import widget\nval = widget()\n",
    }
    explicit_edit = _rename_raw(explicit_ws, explicit_files, ("provider.py", 0, 4), "_hidden")
    assert explicit_edit is not None
    explicit_applied = _apply_workspace_edit_text(explicit_edit, explicit_files, explicit_ws)
    assert "def _hidden(): return 1" in explicit_applied["provider.py"]
    assert "from provider import _hidden\nval = _hidden()" in explicit_applied["consumer.py"]
    _run_python_check(
        tmp_path / "explicit_run",
        explicit_applied,
        "import provider, consumer\nassert provider._hidden() == 1 and consumer.val == 1\n",
    )

    wild_direct_ws = tmp_path / "wild_direct"
    wild_direct_files = {
        "provider.py": "def widget(): return 1\n",
        "consumer.py": "from provider import *\nval = widget()\n",
    }
    wild_direct_edit = _rename_raw(
        wild_direct_ws, wild_direct_files, ("provider.py", 0, 4), "renewed"
    )
    assert wild_direct_edit is not None
    wild_direct_applied = _apply_workspace_edit_text(
        wild_direct_edit, wild_direct_files, wild_direct_ws
    )
    assert "def renewed(): return 1" in wild_direct_applied["provider.py"]
    assert "val = renewed()" in wild_direct_applied["consumer.py"]
    _run_python_check(
        tmp_path / "wild_direct_run",
        wild_direct_applied,
        "import provider, consumer\nassert provider.renewed() == 1 and consumer.val == 1\n",
    )

    wild_trans_ws = tmp_path / "wild_trans"
    wild_trans_files = {
        "provider.py": "def widget(): return 1\n",
        "reexport.py": "from provider import *\n",
        "consumer.py": "from reexport import *\nval = widget()\n",
    }
    wild_trans_edit = _rename_raw(wild_trans_ws, wild_trans_files, ("provider.py", 0, 4), "renewed")
    assert wild_trans_edit is not None
    wild_trans_applied = _apply_workspace_edit_text(
        wild_trans_edit, wild_trans_files, wild_trans_ws
    )
    assert "def renewed(): return 1" in wild_trans_applied["provider.py"]
    assert "val = renewed()" in wild_trans_applied["consumer.py"]
    _run_python_check(
        tmp_path / "wild_trans_run",
        wild_trans_applied,
        "import provider, reexport, consumer\n"
        "assert provider.renewed() == 1 and reexport.renewed() == 1 and consumer.val == 1\n",
    )


def test_c3_f20_rewrites_quoted_forward_annotations_and_preserves_non_type_strings(
    tmp_path: Path,
) -> None:
    import typing

    ws = tmp_path / "fwd_ann"
    files = {
        "provider.py": (
            "import typing\n"
            "from typing import Annotated, Callable, Literal\n"
            "\n"
            "class widget: pass\n"
            "\n"
            'def make(x: "widget") -> "list[widget]":\n'
            '    """widget"""\n'
            '    msg = "widget"\n'
            "    return [x]\n"
            "\n"
            'item: "widget" = widget()\n'
            'lit: Literal["widget"] = "widget"\n'
            'lit2: typing.Literal["widget", "other"] = "other"\n'
            'ann: Annotated["widget", "widget"] = widget()\n'
            "ann_call: Annotated[int, widget()] = 1\n"
            'outer: list["widget"] = []\n'
            'nested: "dict[str, widget | None]" = {}\n'
            'fn_t: "Callable[[widget], widget]" = make\n'
            "deep: \"list['widget']\" = []\n"
        ),
        "consumer.py": (
            'import provider as p\n\ndef load() -> "p.widget":\n    return p.widget()\n'
        ),
    }
    edit = _rename_raw(ws, files, ("provider.py", 3, 6), "renewed")
    assert edit is not None
    applied = _apply_workspace_edit_text(edit, files, ws)

    prov = applied["provider.py"]
    assert "class renewed: pass" in prov
    assert 'def make(x: "renewed") -> "list[renewed]":' in prov
    assert '    """widget"""' in prov
    assert '    msg = "widget"' in prov
    assert 'item: "renewed" = renewed()' in prov
    assert 'lit: Literal["widget"] = "widget"' in prov
    assert 'lit2: typing.Literal["widget", "other"] = "other"' in prov
    assert 'ann: Annotated["renewed", "widget"] = renewed()' in prov
    assert "ann_call: Annotated[int, renewed()] = 1" in prov
    assert 'outer: list["renewed"] = []' in prov
    assert 'nested: "dict[str, renewed | None]" = {}' in prov
    assert 'fn_t: "Callable[[renewed], renewed]" = make' in prov
    assert "deep: \"list['renewed']\" = []" in prov
    assert 'def load() -> "p.renewed":' in applied["consumer.py"]
    assert "return p.renewed()" in applied["consumer.py"]

    ns: dict[str, Any] = {}
    exec(prov, ns)
    renewed_cls = ns["renewed"]
    assert typing.get_type_hints(ns["make"], ns) == {
        "x": renewed_cls,
        "return": list[renewed_cls],
    }


@pytest.mark.parametrize(
    ("case_name", "ann_code"),
    [
        ("escaped", 'def make() -> "\\x77idget":\n    return widget()\n'),
        ("implicit_concat", 'def make() -> "wid" "get":\n    return widget()\n'),
        ("multiline", 'def make() -> """\nwidget\n""":\n    return widget()\n'),
        ("colliding", 'def make() -> "renewed":\n    return widget()\n'),
        ("colliding_nested", 'def make() -> "list[renewed]":\n    return [widget()]\n'),
        ("class_shadow", 'class C:\n    widget = 1\n    def m(self) -> "widget": pass\n'),
    ],
)
def test_c3_f20_refuses_unmappable_or_colliding_quoted_annotations(
    tmp_path: Path,
    case_name: str,
    ann_code: str,
) -> None:
    files = {"provider.py": f"class widget: pass\n{ann_code}"}
    assert _rename_raw(tmp_path / case_name, files, ("provider.py", 0, 6), "renewed") is None


def test_c3_f21_refuses_nfkc_fstring_identifier_and_renames_ascii_fstring(tmp_path: Path) -> None:
    nfkc_ws = tmp_path / "nfkc_bare"
    nfkc_ws.mkdir(parents=True, exist_ok=True)
    (nfkc_ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    mod_path = nfkc_ws / "mod.py"
    nfkc_src = 'def widget():\n    return 1\nmsg = f"{\uff57idget()}"\n'
    mod_path.write_text(nfkc_src, encoding="utf-8")
    server = TensorGrepLSPServer("test", "v1")
    mod_uri, _ = _open_js_or_lang_doc(server, mod_path, "python")
    assert (
        prepare_rename(
            server,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=mod_uri),
                position=Position(line=0, character=4),
            ),
        )
        is None
    )
    assert (
        _rename_raw(
            tmp_path / "nfkc_bare_rename", {"mod.py": nfkc_src}, ("mod.py", 0, 4), "renewed"
        )
        is None
    )

    attr_files = {
        "provider.py": "def widget():\n    return 1\n",
        "consumer.py": 'import provider as p\nmsg = f"{p.\uff57idget()}"\n',
    }
    assert _rename_raw(tmp_path / "nfkc_attr", attr_files, ("provider.py", 0, 4), "renewed") is None

    ascii_src = 'def widget():\n    return 1\nval = widget()\nmsg = f"{widget()}"\n'
    ascii_ws = tmp_path / "ascii_ok"
    edit = _rename_raw(ascii_ws, {"mod.py": ascii_src}, ("mod.py", 0, 4), "renewed")
    assert edit is not None
    applied = _apply_workspace_edit_text(edit, {"mod.py": ascii_src}, ascii_ws)
    assert applied["mod.py"] == (
        'def renewed():\n    return 1\nval = renewed()\nmsg = f"{renewed()}"\n'
    )
    _run_python_check(
        tmp_path / "ascii_run",
        applied,
        'import mod\nassert mod.val == 1 and mod.msg == "1"\n',
    )


def test_c3_f22_rejects_python_reserved_compiler_binding_destinations(tmp_path: Path) -> None:
    src = (
        "def widget():\n    return 42\n\nclass Box:\n    def call(self):\n        return widget()\n"
    )
    ws = tmp_path / "prep"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    mod_path = ws / "mod.py"
    mod_path.write_text(src, encoding="utf-8")
    server = TensorGrepLSPServer("test", "v1")
    mod_uri, _ = _open_js_or_lang_doc(server, mod_path, "python")
    assert (
        prepare_rename(
            server,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=mod_uri),
                position=Position(line=0, character=4),
            ),
        )
        is not None
    )

    for bad_name, label in (
        ("__debug__", "debug"),
        ("\uff3f_debug__", "debug_nfkc"),
        ("__class__", "class"),
        ("\uff3f_class__", "class_nfkc"),
    ):
        assert (
            _rename_raw(tmp_path / f"bad_{label}", {"mod.py": src}, ("mod.py", 0, 4), bad_name)
            is None
        ), bad_name

    for ok_name in ("renewed", "_helper"):
        ok_ws = tmp_path / f"ok_{ok_name}"
        edit = _rename_raw(ok_ws, {"mod.py": src}, ("mod.py", 0, 4), ok_name)
        assert edit is not None
        applied = _apply_workspace_edit_text(edit, {"mod.py": src}, ok_ws)
        assert f"def {ok_name}():" in applied["mod.py"]
        assert f"return {ok_name}()" in applied["mod.py"]
        ns: dict[str, Any] = {}
        exec(compile(applied["mod.py"], "mod.py", "exec"), ns)
        assert ns["Box"]().call() == 42


def test_c3_f23_rejects_strict_mode_restricted_js_ts_binding_names(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")

    cases = (
        ("mod.mjs", "export function widget() { return 1; }\nwidget();\n", (0, 16)),
        ("mod.js", '"use strict";\nfunction widget() { return 1; }\nwidget();\n', (1, 9)),
        ("esm.js", "export function widget() { return 1; }\nwidget();\n", (0, 16)),
        (
            "fn_strict.js",
            'function widget() {\n  "use strict";\n  return 1;\n}\nwidget();\n',
            (0, 9),
        ),
        (
            "caller_strict.js",
            'function widget() { return 1; }\nfunction caller() {\n  "use strict";\n  return widget();\n}\n',
            (0, 9),
        ),
        ("mod.ts", "export function widget(): number { return 1; }\nwidget();\n", (0, 16)),
    )
    for filename, src, (line, col) in cases:
        for bad_name in ("arguments", "eval"):
            assert (
                _rename_raw(
                    tmp_path / f"bad_{filename}_{bad_name}",
                    {filename: src},
                    (filename, line, col),
                    bad_name,
                )
                is None
            ), f"{filename} -> {bad_name}"

        ok_ws = tmp_path / f"ok_{filename}"
        edit = _rename_raw(ok_ws, {filename: src}, (filename, line, col), "renewed")
        assert edit is not None, filename
        applied = _apply_workspace_edit_text(edit, {filename: src}, ok_ws)
        assert "function renewed(" in applied[filename]
        assert "renewed();" in applied[filename]
        if filename.endswith((".mjs", ".js")) and shutil.which("node"):
            out_file = ok_ws / f"checked_{filename}"
            out_file.write_text(applied[filename], encoding="utf-8")
            proc = subprocess.run(
                ["node", "--check", str(out_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr

    sloppy_src = "function widget() { return 1; }\nconst out = widget();\n"
    for allowed_name in ("eval", "arguments"):
        sloppy_ws = tmp_path / f"sloppy_{allowed_name}"
        edit = _rename_raw(sloppy_ws, {"sloppy.js": sloppy_src}, ("sloppy.js", 0, 9), allowed_name)
        assert edit is not None, f"sloppy.js -> {allowed_name}"
        applied = _apply_workspace_edit_text(edit, {"sloppy.js": sloppy_src}, sloppy_ws)
        assert f"function {allowed_name}()" in applied["sloppy.js"]
        assert f"const out = {allowed_name}();" in applied["sloppy.js"]
        if shutil.which("node"):
            out_file = sloppy_ws / f"checked_{allowed_name}.js"
            out_file.write_text(applied["sloppy.js"], encoding="utf-8")
            chk = subprocess.run(
                ["node", "--check", str(out_file)], capture_output=True, text=True, check=False
            )
            assert chk.returncode == 0, chk.stderr
            run = subprocess.run(
                ["node", "-e", applied["sloppy.js"] + "\nif (out !== 1) throw new Error('bad');\n"],
                capture_output=True,
                text=True,
                check=False,
            )
            assert run.returncode == 0, run.stderr

    capture_src = "function widget() { return 1; }\nfunction caller() { return widget(); }\n"
    assert (
        _rename_raw(
            tmp_path / "capture_args", {"cap.js": capture_src}, ("cap.js", 0, 9), "arguments"
        )
        is None
    )

    assert lsp_rename_spans._is_valid_ts_target_name("mod.go", "arguments") is True
    assert lsp_rename_spans._is_valid_ts_target_name("lib.rs", "arguments") is True


@pytest.mark.parametrize(
    ("expr", "is_collision"),
    [
        ('globalThis["widget"]()', False),
        ("globalThis[`widget`]()", False),
        ('global["widget"]()', False),
        ('window["wid" + "get"]()', False),
        ('(globalThis)["widget"]()', False),
        ('globalThis?.["widget"]()', False),
        ('globalThis.window["widget"]()', False),
        ('globalThis["\\u0077idget"]()', False),
        ('globalThis["\\u{77}idget"]()', False),
        ('globalThis[`wid${"get"}`]()', False),
        ('globalThis["renewed"]()', True),
        ("(globalThis).widget()", False),
        ("global.widget()", False),
    ],
)
def test_c3_f24_refuses_computed_global_references_and_collisions_in_js_and_ts(
    tmp_path: Path, expr: str, is_collision: bool
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")

    fixtures: list[tuple[str, str, str]] = [
        ("mod.js", "javascript", f"function widget() {{ return 1; }}\n{expr};\n"),
        ("mod.ts", "typescript", f"function widget() {{ return 1; }}\n{expr};\n"),
    ]
    if expr == 'globalThis["widget"]()':
        fixtures.append((
            "mod_as.ts",
            "typescript",
            'function widget() { return 1; }\n(globalThis as any)["widget"]();\n',
        ))

    for idx, (filename, lang_id, src) in enumerate(fixtures):
        ws = tmp_path / f"case_{idx}"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
        mod_path = ws / filename
        mod_path.write_text(src, encoding="utf-8")
        if not is_collision:
            server = TensorGrepLSPServer("test", "v1")
            mod_uri, _ = _open_js_or_lang_doc(server, mod_path, lang_id)
            assert (
                prepare_rename(
                    server,
                    PrepareRenameParams(
                        text_document=TextDocumentIdentifier(uri=mod_uri),
                        position=Position(line=0, character=9),
                    ),
                )
                is None
            ), f"{filename}: {expr}"
        assert _rename_raw(ws / "rename", {filename: src}, (filename, 0, 9), "renewed") is None, (
            f"{filename}: {expr}"
        )


def test_c3_f24_allows_plain_string_literals_and_non_global_subscripts(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")

    src = (
        "function widget() { return 1; }\n"
        'const label = "widget";\n'
        'const v = obj["widget"]();\n'
        'const opt = other?.["widget"]();\n'
        'const g = globalThis["other"]();\n'
        "const r = widget();\n"
    )
    expected = (
        "function renewed() { return 1; }\n"
        'const label = "widget";\n'
        'const v = obj["widget"]();\n'
        'const opt = other?.["widget"]();\n'
        'const g = globalThis["other"]();\n'
        "const r = renewed();\n"
    )
    for filename in ("mod.js", "mod.ts"):
        ws = tmp_path / f"ok_{filename}"
        edit = _rename_raw(ws, {filename: src}, (filename, 0, 9), "renewed")
        assert edit is not None, filename
        applied = _apply_workspace_edit_text(edit, {filename: src}, ws)
        assert applied[filename] == expected


def test_c3_b3_r1_f2_exported_module_alias_copies_direct_wildcard_dotted_and_transitive(
    tmp_path: Path,
) -> None:
    files = {
        "provider.py": "def widget(): return 1\n",
        "aliaser.py": "import provider as p\nq = p\n",
        "aliaser2.py": "from aliaser import q as r\ns = r\n",
        "consumer.py": "from aliaser import q\nvalue = q.widget()\n",
        "consumer_star.py": "from aliaser import *\nvalue = q.widget() + p.widget()\n",
        "consumer_dot.py": "import aliaser\nvalue = aliaser.q.widget()\n",
        "consumer_trans.py": "from aliaser2 import s\nvalue = s.widget()\n",
    }
    ws = tmp_path / "ok"
    edit = _rename_raw(ws, files, ("provider.py", 0, 4), "renewed")
    assert edit is not None
    applied = _apply_workspace_edit_text(edit, files, ws)
    assert "def renewed(): return 1" in applied["provider.py"]
    assert "value = q.renewed()" in applied["consumer.py"]
    assert "value = q.renewed() + p.renewed()" in applied["consumer_star.py"]
    assert "value = aliaser.q.renewed()" in applied["consumer_dot.py"]
    assert "value = s.renewed()" in applied["consumer_trans.py"]
    _run_python_check(
        tmp_path / "ok_run",
        applied,
        (
            "import provider, consumer, consumer_star, consumer_dot, consumer_trans\n"
            "assert provider.renewed() == 1 and not hasattr(provider, 'widget')\n"
            "assert consumer.value == 1 and consumer_star.value == 2\n"
            "assert consumer_dot.value == 1 and consumer_trans.value == 1\n"
        ),
    )

    escape_files = {
        "provider.py": "def widget(): return 1\n",
        "aliaser.py": "import provider as p\nq = p\n",
        "consumer_escape.py": "from aliaser import q\ndef use(x): return x\nuse(q)\n",
    }
    assert _rename_raw(tmp_path / "escape", escape_files, ("provider.py", 0, 4), "renewed") is None


def test_c3_b3_r1_f3_deferred_class_annotations_later_binding_and_capture(
    tmp_path: Path,
) -> None:
    import inspect
    import typing

    quoted_later_binding = "class widget: pass\nclass C:\n    field: 'widget'\n    widget = int\n"
    ns_pre: dict[str, Any] = {}
    exec(compile(quoted_later_binding, "<test>", "exec", dont_inherit=True), ns_pre)
    assert inspect.get_annotations(ns_pre["C"], globals=ns_pre, eval_str=True)["field"] is int
    assert (
        _rename_raw(
            tmp_path / "q_bind", {"mod.py": quoted_later_binding}, ("mod.py", 0, 6), "renewed"
        )
        is None
    )

    quoted_later_capture = "class widget: pass\nclass C:\n    field: 'widget'\n    renewed = int\n"
    assert (
        _rename_raw(
            tmp_path / "q_cap", {"mod.py": quoted_later_capture}, ("mod.py", 0, 6), "renewed"
        )
        is None
    )

    future_later_binding = (
        "from __future__ import annotations\n"
        "class widget: pass\n"
        "class C:\n"
        "    field: widget\n"
        "    widget = int\n"
    )
    assert (
        _rename_raw(
            tmp_path / "f_bind", {"mod.py": future_later_binding}, ("mod.py", 1, 6), "renewed"
        )
        is None
    )

    future_later_capture = (
        "from __future__ import annotations\n"
        "class widget: pass\n"
        "class C:\n"
        "    field: widget\n"
        "    renewed = int\n"
    )
    assert (
        _rename_raw(
            tmp_path / "f_cap", {"mod.py": future_later_capture}, ("mod.py", 1, 6), "renewed"
        )
        is None
    )

    for case_name, line_no, src in (
        ("ok_quoted", 0, "class widget: pass\nclass C:\n    field: 'widget'\n    other = int\n"),
        (
            "ok_future",
            1,
            "from __future__ import annotations\n"
            "class widget: pass\n"
            "class C:\n"
            "    field: widget\n"
            "    other = int\n",
        ),
    ):
        ws = tmp_path / case_name
        edit = _rename_raw(ws, {"mod.py": src}, ("mod.py", line_no, 6), "renewed")
        assert edit is not None, case_name
        applied = _apply_workspace_edit_text(edit, {"mod.py": src}, ws)
        assert "renewed" in applied["mod.py"]
        ns_post: dict[str, Any] = {}
        exec(compile(applied["mod.py"], "<test>", "exec", dont_inherit=True), ns_post)
        assert typing.get_type_hints(ns_post["C"], ns_post)["field"] is ns_post["renewed"]
        assert (
            inspect.get_annotations(ns_post["C"], globals=ns_post, eval_str=True)["field"]
            is ns_post["renewed"]
        )


def test_c3_b3_r1_f4_computed_global_octal_surrogate_pair_and_undecodable_static_keys(
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")

    def _assert_refused(case_name: str, filename: str, lang_id: str, src: str) -> None:
        ws = tmp_path / case_name
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
        mod_path = ws / filename
        mod_path.write_text(src, encoding="utf-8")
        server = TensorGrepLSPServer("test", "v1")
        mod_uri, _ = _open_js_or_lang_doc(server, mod_path, lang_id)
        assert (
            prepare_rename(
                server,
                PrepareRenameParams(
                    text_document=TextDocumentIdentifier(uri=mod_uri),
                    position=Position(line=0, character=9),
                ),
            )
            is None
        ), case_name
        assert _rename_raw(ws / "rename", {filename: src}, (filename, 0, 9), "renewed") is None, (
            case_name
        )

    if shutil.which("node"):
        chk_octal = subprocess.run(
            ["node", "-e", 'if ("\\167idget" !== "widget") throw new Error("octal mismatch");'],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk_octal.returncode == 0, chk_octal.stderr
        astral_check_file = tmp_path / "astral_check.js"
        astral_check_file.write_text(
            'function \U00010400() { return 1; }\nglobalThis["\\uD801\\uDC00"]();\n',
            encoding="utf-8",
        )
        chk_astral_syntax = subprocess.run(
            ["node", "--check", str(astral_check_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk_astral_syntax.returncode == 0, chk_astral_syntax.stderr
        chk_astral_exec = subprocess.run(
            [
                "node",
                "-e",
                (
                    "function \U00010400() { return 1; }\n"
                    'if ("\\uD801\\uDC00" !== "\U00010400" || \U00010400() !== 1) '
                    'throw new Error("astral mismatch");\n'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk_astral_exec.returncode == 0, chk_astral_exec.stderr

    # Sloppy .js legacy octal matching widget
    _assert_refused(
        "octal_match",
        "mod.js",
        "javascript",
        'function widget() { return 1; }\nglobalThis["\\167idget"]();\n',
    )

    # Sloppy .js non-matching octal positive control ("\157ther" === "other")
    octal_ok_src = 'function widget() { return 1; }\nglobalThis["\\157ther"]();\nwidget();\n'
    octal_ok_ws = tmp_path / "octal_ok"
    octal_ok_edit = _rename_raw(octal_ok_ws, {"mod.js": octal_ok_src}, ("mod.js", 0, 9), "renewed")
    assert octal_ok_edit is not None
    octal_ok_applied = _apply_workspace_edit_text(
        octal_ok_edit, {"mod.js": octal_ok_src}, octal_ok_ws
    )
    assert "function renewed()" in octal_ok_applied["mod.js"]
    assert "renewed();" in octal_ok_applied["mod.js"]

    # Astral JS & TS surrogate-pair escape and split concat
    for ext, lang_id in (("js", "javascript"), ("ts", "typescript")):
        _assert_refused(
            f"astral_pair_{ext}",
            f"mod.{ext}",
            lang_id,
            'function \U00010400() { return 1; }\nglobalThis["\\uD801\\uDC00"]();\n',
        )
        _assert_refused(
            f"astral_split_{ext}",
            f"mod.{ext}",
            lang_id,
            'function \U00010400() { return 1; }\nglobalThis["\\uD801" + "\\uDC00"]();\n',
        )

    # Undecodable static global keys (strict octal, lone surrogate) refused
    _assert_refused(
        "strict_octal_ts",
        "mod.ts",
        "typescript",
        'function widget() { return 1; }\nglobalThis["\\167idget"]();\n',
    )
    _assert_refused(
        "strict_octal_mjs",
        "mod.mjs",
        "javascript",
        'function widget() { return 1; }\nglobalThis["\\167idget"]();\n',
    )
    _assert_refused(
        "lone_surrogate_js",
        "mod.js",
        "javascript",
        'function widget() { return 1; }\nglobalThis["\\uD801"]();\n',
    )
    _assert_refused(
        "lone_surrogate_ts",
        "mod.ts",
        "typescript",
        'function widget() { return 1; }\nglobalThis["\\uD801"]();\n',
    )

    # Dynamic non-static key on an unrelated dynamic variable remains allowed
    dyn_src = (
        'function widget() { return 1; }\nconst key = "other";\nglobalThis[key]();\nwidget();\n'
    )
    for ext in ("js", "ts"):
        dyn_ws = tmp_path / f"dyn_ok_{ext}"
        dyn_edit = _rename_raw(dyn_ws, {f"mod.{ext}": dyn_src}, (f"mod.{ext}", 0, 9), "renewed")
        assert dyn_edit is not None, ext
        dyn_applied = _apply_workspace_edit_text(dyn_edit, {f"mod.{ext}": dyn_src}, dyn_ws)
        assert "function renewed()" in dyn_applied[f"mod.{ext}"]
        assert "renewed();" in dyn_applied[f"mod.{ext}"]

        # Astral identifier target recognition & surrogate-pair new_name collision
        astral_ok_src = 'function widget() { return 1; }\nglobalThis["other"]();\nwidget();\n'
        astral_ws = tmp_path / f"astral_target_ok_{ext}"
        astral_edit = _rename_raw(
            astral_ws, {f"mod.{ext}": astral_ok_src}, (f"mod.{ext}", 0, 9), "\U00010400"
        )
        assert astral_edit is not None, ext
        astral_applied = _apply_workspace_edit_text(
            astral_edit, {f"mod.{ext}": astral_ok_src}, astral_ws
        )
        assert "function \U00010400()" in astral_applied[f"mod.{ext}"]
        assert "\U00010400();" in astral_applied[f"mod.{ext}"]
        assert (
            _rename_raw(
                tmp_path / f"astral_col_{ext}",
                {
                    f"mod.{ext}": 'function widget() { return 1; }\nglobalThis["\\uD801\\uDC00"]();\n'
                },
                (f"mod.{ext}", 0, 9),
                "\U00010400",
            )
            is None
        ), ext


def test_c3_b3_r2_f1_broken_intermediary_alias_taint_fails_closed_via_build_native_rename_plan(
    tmp_path: Path,
) -> None:
    def _direct_plan(ws: Path, files: dict[str, str]) -> lsp_rename_spans.NativeRenamePlan | None:
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
        docs: dict[str, lsp_rename_spans.ConfinedDocument] = {}
        file_paths: list[str] = []
        for name, text in files.items():
            p = (ws / name).resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            file_paths.append(str(p))
            docs[lsp_rename_spans.doc_key(p)] = lsp_rename_spans.ConfinedDocument(
                resolved_path=p, uri=p.as_uri(), text=text, raw_bytes=len(text.encode("utf-8"))
            )
        prov = (ws / "provider.py").resolve()
        return lsp_rename_spans.build_native_rename_plan(
            workspace_root=ws,
            current_repo_map={"path": str(ws), "files": file_paths, "tests": []},
            defs_payload={
                "symbol": "widget",
                "definitions": [
                    {"name": "widget", "kind": "function", "file": str(prov), "line": 1}
                ],
            },
            refs_payload={"symbol": "widget", "definitions": [], "references": []},
            symbol="widget",
            open_buffers=docs,
            new_name="renewed",
            request_doc_key=lsp_rename_spans.doc_key(prov),
            request_line=0,
            request_span=(4, 10),
        )

    provider_src = "def widget(): return 1\nvalue = widget()\n"
    broken_aliaser = "import provider as p\nq = p\n(\n"
    cases = {
        "direct": {
            "provider.py": provider_src,
            "aliaser.py": broken_aliaser,
            "consumer.py": "from aliaser import q\nvalue = q.widget()\n",
        },
        "transitive": {
            "provider.py": provider_src,
            "aliaser.py": broken_aliaser,
            "mid.py": "from aliaser import q\nr = q\n",
            "consumer.py": "from mid import r\nvalue = r.widget()\n",
        },
        "dotted": {
            "provider.py": provider_src,
            "aliaser.py": broken_aliaser,
            "consumer.py": "import aliaser\nvalue = aliaser.q.widget()\n",
        },
        "wildcard": {
            "provider.py": provider_src,
            "aliaser.py": broken_aliaser,
            "consumer.py": "from aliaser import *\nvalue = q.widget()\n",
        },
    }
    for name, files in cases.items():
        assert _direct_plan(tmp_path / f"{name}_plan", files) is None, name
        assert (
            _rename_raw(tmp_path / f"{name}_lsp", files, ("provider.py", 0, 4), "renewed") is None
        ), name

    ok_files = {
        "provider.py": provider_src,
        "unrelated_broken.py": "x = 1\n(\n",
        "other.py": "from unrelated_broken import helper\nhelper.bar()\n",
    }
    ok_plan = _direct_plan(tmp_path / "ok_plan", ok_files)
    assert ok_plan is not None
    assert set(ok_plan.spans_by_file) == {
        lsp_rename_spans.doc_key((tmp_path / "ok_plan" / "provider.py").resolve())
    }
    ok_edit = _rename_raw(tmp_path / "ok_lsp", ok_files, ("provider.py", 0, 4), "renewed")
    assert ok_edit is not None
    applied = _apply_workspace_edit_text(ok_edit, ok_files, tmp_path / "ok_lsp")
    assert applied["provider.py"] == "def renewed(): return 1\nvalue = renewed()\n"


def test_c3_b3_r2_f2_tristate_js_static_key_depth_wrapping_primitives_and_dynamic_control(
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")

    deep_name = "abcdefghijklmnopqr"
    deep_concat = " + ".join(f'"{ch}"' for ch in deep_name)
    deep_src = f"function {deep_name}() {{ return 1; }}\nglobalThis[{deep_concat}]();\n"
    cls_deep = lsp_rename_spans._classify_tree_sitter_symbol(
        deep_src, "mod.js", deep_name, new_name="renewed"
    )
    assert cls_deep is not None and cls_deep.ambiguous is True
    assert (
        _rename_raw(tmp_path / "deep_concat", {"mod.js": deep_src}, ("mod.js", 0, 9), "renewed")
        is None
    )

    parens_src = f'function widget() {{ return 1; }}\nglobalThis[{"(" * 36}"widget"{")" * 36}]();\n'
    cls_parens = lsp_rename_spans._classify_tree_sitter_symbol(
        parens_src, "mod.js", "widget", new_name="renewed"
    )
    assert cls_parens is not None and cls_parens.ambiguous is True
    assert (
        _rename_raw(tmp_path / "deep_parens", {"mod.js": parens_src}, ("mod.js", 0, 9), "renewed")
        is None
    )

    for label, expr in (
        ("plus_num", '"foo" + 1'),
        ("tmpl_num", "`foo${1}`"),
        ("plus_bool", '"foo" + true'),
        ("plus_undef", '"foo" + undefined'),
    ):
        prim_src = f"function foo1() {{ return 1; }}\nglobalThis[{expr}]();\n"
        cls_prim = lsp_rename_spans._classify_tree_sitter_symbol(
            prim_src, "mod.js", "foo1", new_name="renewed"
        )
        assert cls_prim is not None and cls_prim.ambiguous is True, label
        assert (
            _rename_raw(tmp_path / label, {"mod.js": prim_src}, ("mod.js", 0, 9), "renewed") is None
        ), label

    dyn_src = (
        "function widget() { return 1; }\n"
        "const out = globalThis[dynamicKey]();\n"
        'const out2 = globalThis["prefix_" + dynamicKey]();\n'
        "const r = widget();\n"
    )
    for ext in ("js", "ts"):
        ws = tmp_path / f"dyn_{ext}"
        edit = _rename_raw(ws, {f"mod.{ext}": dyn_src}, (f"mod.{ext}", 0, 9), "renewed")
        assert edit is not None, ext
        applied = _apply_workspace_edit_text(edit, {f"mod.{ext}": dyn_src}, ws)
        assert "function renewed()" in applied[f"mod.{ext}"]
        assert "const r = renewed();" in applied[f"mod.{ext}"]
        assert "globalThis[dynamicKey]()" in applied[f"mod.{ext}"]
        assert 'globalThis["prefix_" + dynamicKey]()' in applied[f"mod.{ext}"]


def test_c3_b3_r3_f1_dotted_import_propagates_broken_and_clean_package_parent_taint(
    tmp_path: Path,
) -> None:
    def _direct_plan(ws: Path, files: dict[str, str]) -> lsp_rename_spans.NativeRenamePlan | None:
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
        docs: dict[str, lsp_rename_spans.ConfinedDocument] = {}
        file_paths: list[str] = []
        for name, text in files.items():
            p = (ws / name).resolve()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            file_paths.append(str(p))
            docs[lsp_rename_spans.doc_key(p)] = lsp_rename_spans.ConfinedDocument(
                resolved_path=p, uri=p.as_uri(), text=text, raw_bytes=len(text.encode("utf-8"))
            )
        prov = (ws / "provider.py").resolve()
        return lsp_rename_spans.build_native_rename_plan(
            workspace_root=ws,
            current_repo_map={"path": str(ws), "files": file_paths, "tests": []},
            defs_payload={
                "symbol": "widget",
                "definitions": [
                    {"name": "widget", "kind": "function", "file": str(prov), "line": 1}
                ],
            },
            refs_payload={"symbol": "widget", "definitions": [], "references": []},
            symbol="widget",
            open_buffers=docs,
            new_name="renewed",
            request_doc_key=lsp_rename_spans.doc_key(prov),
            request_line=0,
            request_span=(4, 10),
        )

    provider_src = "def widget(): return 1\nvalue = widget()\n"
    broken_init = "import provider as p\nq = p\n(\n"
    fail_cases = {
        "direct_pkg": {
            "provider.py": provider_src,
            "pkg/__init__.py": broken_init,
            "pkg/child.py": "value = 1\n",
            "consumer.py": "import pkg.child\nvalue = pkg.q.widget()\n",
        },
        "nested_pkg": {
            "provider.py": provider_src,
            "a/__init__.py": broken_init,
            "a/b/__init__.py": "other = 1\n",
            "a/b/child.py": "value = 1\n",
            "consumer.py": "import a.b.child\nvalue = a.q.widget()\n",
        },
        "transitive_pkg": {
            "provider.py": provider_src,
            "pkg/__init__.py": broken_init,
            "pkg/child.py": "value = 1\n",
            "mid.py": "import pkg.child\nr = pkg.q\n",
            "consumer.py": "from mid import r\nvalue = r.widget()\n",
        },
    }
    for name, files in fail_cases.items():
        assert _direct_plan(tmp_path / f"{name}_plan", files) is None, name
        assert (
            _rename_raw(tmp_path / f"{name}_lsp", files, ("provider.py", 0, 4), "renewed") is None
        ), name

    clean_files = {
        "provider.py": provider_src,
        "pkg/__init__.py": "import provider as p\nq = p\n",
        "pkg/child.py": "value = 1\n",
        "consumer.py": "import pkg.child\nvalue = pkg.q.widget()\n",
    }
    clean_plan = _direct_plan(tmp_path / "clean_plan", clean_files)
    assert clean_plan is not None
    assert set(clean_plan.spans_by_file) == {
        lsp_rename_spans.doc_key((tmp_path / "clean_plan" / "provider.py").resolve()),
        lsp_rename_spans.doc_key((tmp_path / "clean_plan" / "consumer.py").resolve()),
    }
    clean_edit = _rename_raw(tmp_path / "clean_lsp", clean_files, ("provider.py", 0, 4), "renewed")
    assert clean_edit is not None
    clean_applied = _apply_workspace_edit_text(clean_edit, clean_files, tmp_path / "clean_lsp")
    assert clean_applied["provider.py"] == "def renewed(): return 1\nvalue = renewed()\n"
    assert clean_applied["consumer.py"] == "import pkg.child\nvalue = pkg.q.renewed()\n"

    ok_files = {
        "provider.py": provider_src,
        "unrelated_pkg/__init__.py": "x = 1\n(\n",
        "unrelated_pkg/child.py": "value = 1\n",
        "consumer.py": "import unrelated_pkg.child\nunrelated_pkg.helper.bar()\n",
    }
    assert _direct_plan(tmp_path / "ok_plan", ok_files) is not None
    ok_edit = _rename_raw(tmp_path / "ok_lsp", ok_files, ("provider.py", 0, 4), "renewed")
    assert ok_edit is not None
    ok_applied = _apply_workspace_edit_text(ok_edit, ok_files, tmp_path / "ok_lsp")
    assert ok_applied["provider.py"] == "def renewed(): return 1\nvalue = renewed()\n"


def test_c3_b3_r3_f2_deeply_wrapped_js_ts_global_receivers_fail_closed(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_typescript")

    wrapped = f"{'(' * 40}globalThis{')' * 40}"
    fail_exprs = (
        ("sub_widget", f'{wrapped}["widget"]()'),
        ("mem_widget", f"{wrapped}.widget()"),
        ("sub_renewed", f'{wrapped}["renewed"]()'),
        ("mem_renewed", f"{wrapped}.renewed()"),
    )
    for ext in ("js", "ts"):
        for label, expr in fail_exprs:
            src = f"function widget() {{ return 1; }}\n{expr};\nwidget();\n"
            ws = tmp_path / f"{ext}_{label}"
            ws.mkdir(parents=True, exist_ok=True)
            (ws / "package.json").write_text('{"name":"demo","version":"0.1.0"}\n', "utf-8")
            mod_path = (ws / f"mod.{ext}").resolve()
            mod_path.write_text(src, encoding="utf-8")
            doc = lsp_rename_spans.ConfinedDocument(
                resolved_path=mod_path,
                uri=mod_path.as_uri(),
                text=src,
                raw_bytes=len(src.encode("utf-8")),
            )
            cls = lsp_rename_spans._classify_tree_sitter_symbol(
                src, str(mod_path), "widget", new_name="renewed"
            )
            assert cls is not None and cls.ambiguous is True, f"{ext}:{label}"
            plan = lsp_rename_spans.build_native_rename_plan(
                workspace_root=ws,
                current_repo_map={"path": str(ws), "files": [str(mod_path)], "tests": []},
                defs_payload={
                    "symbol": "widget",
                    "definitions": [
                        {"name": "widget", "kind": "function", "file": str(mod_path), "line": 1}
                    ],
                },
                refs_payload={"symbol": "widget", "definitions": [], "references": []},
                symbol="widget",
                open_buffers={lsp_rename_spans.doc_key(mod_path): doc},
                new_name="renewed",
                request_doc_key=lsp_rename_spans.doc_key(mod_path),
                request_line=0,
                request_span=(9, 15),
            )
            assert plan is None, f"{ext}:{label}"
            assert _rename_raw(ws, {f"mod.{ext}": src}, (f"mod.{ext}", 0, 9), "renewed") is None, (
                f"{ext}:{label}"
            )

        ok_src = 'function widget() { return 1; }\nobj.widget();\nobj["widget"]();\nwidget();\n'
        ok_ws = tmp_path / f"ok_{ext}"
        ok_edit = _rename_raw(ok_ws, {f"mod.{ext}": ok_src}, (f"mod.{ext}", 0, 9), "renewed")
        assert ok_edit is not None, ext
        ok_applied = _apply_workspace_edit_text(ok_edit, {f"mod.{ext}": ok_src}, ok_ws)
        assert ok_applied[f"mod.{ext}"] == (
            'function renewed() { return 1; }\nobj.widget();\nobj["widget"]();\nrenewed();\n'
        )


def _c3_b3_direct_plan(ws: Path, files: dict[str, str]) -> lsp_rename_spans.NativeRenamePlan | None:
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    docs: dict[str, lsp_rename_spans.ConfinedDocument] = {}
    file_paths: list[str] = []
    for name, text in files.items():
        p = (ws / name).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        file_paths.append(str(p))
        docs[lsp_rename_spans.doc_key(p)] = lsp_rename_spans.ConfinedDocument(
            resolved_path=p, uri=p.as_uri(), text=text, raw_bytes=len(text.encode("utf-8"))
        )
    prov = (ws / "provider.py").resolve()
    return lsp_rename_spans.build_native_rename_plan(
        workspace_root=ws,
        current_repo_map={"path": str(ws), "files": file_paths, "tests": []},
        defs_payload={
            "symbol": "widget",
            "definitions": [{"name": "widget", "kind": "function", "file": str(prov), "line": 1}],
        },
        refs_payload={"symbol": "widget", "definitions": [], "references": []},
        symbol="widget",
        open_buffers=docs,
        new_name="renewed",
        request_doc_key=lsp_rename_spans.doc_key(prov),
        request_line=0,
        request_span=(4, 10),
    )


def test_c3_b3_r4_dotted_import_suppresses_overwritten_parent_package_alias(
    tmp_path: Path,
) -> None:
    _direct_plan = _c3_b3_direct_plan

    provider_src = "def widget(): return 1\n"
    child_def_src = "def widget(): return 2\n"
    child_lambda_src = "widget = lambda: 2\n"
    pkg_init = "import provider as child\nimport provider as q\n"

    direct_files = {
        "provider.py": provider_src,
        "pkg/__init__.py": pkg_init,
        "pkg/child.py": child_def_src,
        "consumer.py": "import pkg.child\nval_real = pkg.child.widget()\nval_alias = pkg.q.widget()\n",
    }
    direct_plan = _direct_plan(tmp_path / "direct_plan", direct_files)
    assert direct_plan is not None
    direct_consumer_key = lsp_rename_spans.doc_key(
        (tmp_path / "direct_plan" / "consumer.py").resolve()
    )
    assert set(direct_plan.spans_by_file[direct_consumer_key]) == {2}
    direct_lsp_files = {**direct_files, "pkg/child.py": child_lambda_src}
    direct_edit = _rename_raw(
        tmp_path / "direct_lsp", direct_lsp_files, ("provider.py", 0, 4), "renewed"
    )
    assert direct_edit is not None
    direct_applied = _apply_workspace_edit_text(
        direct_edit, direct_lsp_files, tmp_path / "direct_lsp"
    )
    assert direct_applied["provider.py"] == "def renewed(): return 1\n"
    assert direct_applied["consumer.py"] == (
        "import pkg.child\nval_real = pkg.child.widget()\nval_alias = pkg.q.renewed()\n"
    )
    _run_python_check(
        tmp_path / "direct_exec",
        direct_applied,
        "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 1",
    )

    trans_files = {
        "provider.py": provider_src,
        "pkg/__init__.py": pkg_init,
        "pkg/child.py": child_def_src,
        "mid.py": "import pkg.child\nr = pkg.child\ns = pkg.q\n",
        "consumer2.py": "from mid import r, s\nx = r.widget()\ny = s.widget()\n",
    }
    trans_plan = _direct_plan(tmp_path / "trans_plan", trans_files)
    assert trans_plan is not None
    trans_c2_key = lsp_rename_spans.doc_key((tmp_path / "trans_plan" / "consumer2.py").resolve())
    assert set(trans_plan.spans_by_file[trans_c2_key]) == {2}
    trans_lsp_files = {**trans_files, "pkg/child.py": child_lambda_src}
    trans_edit = _rename_raw(
        tmp_path / "trans_lsp", trans_lsp_files, ("provider.py", 0, 4), "renewed"
    )
    assert trans_edit is not None
    trans_applied = _apply_workspace_edit_text(trans_edit, trans_lsp_files, tmp_path / "trans_lsp")
    assert trans_applied["consumer2.py"] == (
        "from mid import r, s\nx = r.widget()\ny = s.renewed()\n"
    )
    _run_python_check(
        tmp_path / "trans_exec",
        trans_applied,
        "import consumer2; assert consumer2.x == 2 and consumer2.y == 1",
    )

    for label, cond_init, extra in (
        (
            "cond_child",
            "flag = True\nif flag:\n    import provider as child\n",
            {},
        ),
        (
            "tainted_child",
            "from broken_mod import thing as child\n",
            {"broken_mod.py": "x = (\n"},
        ),
    ):
        ctrl_files = {
            "provider.py": provider_src,
            "pkg/__init__.py": cond_init,
            "pkg/child.py": child_def_src,
            "mid.py": "import pkg.child\nr = pkg.child\n",
            "consumer.py": "import pkg.child\nfrom mid import r\na = pkg.child.widget()\nb = r.widget()\n",
            **extra,
        }
        ctrl_plan = _direct_plan(tmp_path / f"{label}_plan", ctrl_files)
        assert ctrl_plan is not None, label
        assert set(ctrl_plan.spans_by_file) == {
            lsp_rename_spans.doc_key((tmp_path / f"{label}_plan" / "provider.py").resolve())
        }, label
        ctrl_lsp_files = {**ctrl_files, "pkg/child.py": child_lambda_src}
        ctrl_edit = _rename_raw(
            tmp_path / f"{label}_lsp", ctrl_lsp_files, ("provider.py", 0, 4), "renewed"
        )
        assert ctrl_edit is not None, label
        ctrl_applied = _apply_workspace_edit_text(
            ctrl_edit, ctrl_lsp_files, tmp_path / f"{label}_lsp"
        )
        assert ctrl_applied["provider.py"] == "def renewed(): return 1\n", label
        assert ctrl_applied["consumer.py"] == ctrl_files["consumer.py"], label

    broken_files = {
        "provider.py": provider_src,
        "pkg/__init__.py": "import provider as q\n(\n",
        "pkg/child.py": child_def_src,
        "consumer.py": "import pkg.child\nval = pkg.q.widget()\n",
    }
    assert _direct_plan(tmp_path / "broken_plan", broken_files) is None
    assert (
        _rename_raw(
            tmp_path / "broken_lsp",
            {**broken_files, "pkg/child.py": child_lambda_src},
            ("provider.py", 0, 4),
            "renewed",
        )
        is None
    )


def test_c3_b3_r5_module_wide_submodule_overwrite_suppression(tmp_path: Path) -> None:
    prov_src = "def widget(): return 1\n"
    child_def = "extra = 1\ndef widget(): return 2\n"
    child_lam = "extra = 1\nwidget = lambda: 2\n"
    pkg_init = "import provider as child\nimport provider as q\n"
    positive_cases = (
        (
            "case_a_alias",
            "import pkg\nimport pkg.child as real_child\nval_real = pkg.child.widget()\nval_alias = pkg.q.widget()\n",
            "import pkg\nimport pkg.child as real_child\nval_real = pkg.child.widget()\nval_alias = pkg.q.renewed()\n",
            "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 1",
        ),
        (
            "case_b_fwd",
            "import pkg\nimport pkg.child\nval_real = pkg.child.widget()\nval_alias = pkg.q.widget()\n",
            "import pkg\nimport pkg.child\nval_real = pkg.child.widget()\nval_alias = pkg.q.renewed()\n",
            "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 1",
        ),
        (
            "case_b_rev",
            "import pkg.child\nimport pkg\nval_real = pkg.child.widget()\nval_alias = pkg.q.widget()\n",
            "import pkg.child\nimport pkg\nval_real = pkg.child.widget()\nval_alias = pkg.q.renewed()\n",
            "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 1",
        ),
        (
            "case_c_pkg_alias",
            "import pkg as p\nimport pkg.child as real_child\nval_real = p.child.widget()\nval_alias = p.q.widget()\n",
            "import pkg as p\nimport pkg.child as real_child\nval_real = p.child.widget()\nval_alias = p.q.renewed()\n",
            "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 1",
        ),
        (
            "case_from_submod",
            "import pkg\nfrom pkg.child import extra\nval_real = pkg.child.widget()\nval_alias = pkg.q.widget()\n",
            "import pkg\nfrom pkg.child import extra\nval_real = pkg.child.widget()\nval_alias = pkg.q.renewed()\n",
            "import consumer; assert consumer.val_real == 2 and consumer.val_alias == 1",
        ),
    )
    for label, cons_src, expected_cons, py_check in positive_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": pkg_init,
            "pkg/child.py": child_def,
            "consumer.py": cons_src,
        }
        plan = _c3_b3_direct_plan(tmp_path / f"{label}_plan", files)
        assert plan is not None, label
        cons_key = lsp_rename_spans.doc_key((tmp_path / f"{label}_plan" / "consumer.py").resolve())
        assert set(plan.spans_by_file[cons_key]) == {3}, label
        lsp_files = {**files, "pkg/child.py": child_lam}
        edit = _rename_raw(tmp_path / f"{label}_lsp", lsp_files, ("provider.py", 0, 4), "renewed")
        assert edit is not None, label
        applied = _apply_workspace_edit_text(edit, lsp_files, tmp_path / f"{label}_lsp")
        assert applied["consumer.py"] == expected_cons, label
        _run_python_check(tmp_path / f"{label}_exec", applied, py_check)

    fail_closed_cases = (
        (
            "case_d_pre_use",
            pkg_init,
            "import pkg\nval1 = pkg.child.widget()\nimport pkg.child\nval2 = pkg.child.widget()\n",
        ),
        (
            "case_e_cond_ow",
            pkg_init,
            "import pkg\nflag = True\nif flag:\n    import pkg.child\nval = pkg.child.widget()\n",
        ),
        (
            "broken_pkg_init",
            "import provider as q\n(\n",
            "import pkg\nimport pkg.child as real_child\nval = pkg.q.widget()\n",
        ),
    )
    for label, init_src, cons_src in fail_closed_cases:
        files = {
            "provider.py": prov_src,
            "pkg/__init__.py": init_src,
            "pkg/child.py": child_def,
            "consumer.py": cons_src,
        }
        assert _c3_b3_direct_plan(tmp_path / f"{label}_plan", files) is None, label
        assert (
            _rename_raw(
                tmp_path / f"{label}_lsp",
                {**files, "pkg/child.py": child_lam},
                ("provider.py", 0, 4),
                "renewed",
            )
            is None
        ), label
