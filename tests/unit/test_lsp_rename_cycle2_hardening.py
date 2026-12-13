"""Cycle 2 adversarial hardening regression tests for native LSP rename."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DidOpenTextDocumentParams,
    Position,
    PrepareRenameParams,
    PrepareRenamePlaceholder,
    RenameParams,
    TextDocumentEdit,
    TextDocumentIdentifier,
    TextDocumentItem,
)

from tensor_grep.cli import lsp_rename_spans
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    did_open,
    prepare_rename,
    rename,
)
from tests.unit.test_lsp_rename_cycle2_safety import (
    _apply_workspace_edit,
    _rename,
    _rename_raw,
)


def test_c2_b4_r1_rejects_non_js_language_keywords(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_go")
    pytest.importorskip("tree_sitter_rust")
    pytest.importorskip("tree_sitter_php")

    go_src = "package main\nfunc old() {}\nfunc main() { old() }\n"
    rs_src = "fn old() -> i32 { 1 }\nfn main() { old(); }\n"
    php_src = "<?php\nfunction old() { return 1; }\nold();\n"

    bad_cases = [
        ("go_for", {"main.go": go_src}, ("main.go", 1, 5), "for", "go"),
        ("rust_fn", {"main.rs": rs_src}, ("main.rs", 0, 3), "fn", "rust"),
        ("rust_self", {"main.rs": rs_src}, ("main.rs", 0, 3), "self", "rust"),
        ("php_function", {"app.php": php_src}, ("app.php", 1, 9), "function", "php"),
    ]
    for case_name, files, at, new_name, language_id in bad_cases:
        ws = tmp_path / case_name
        ws.mkdir()
        assert _rename_raw(ws, files, at, new_name, language_id=language_id) is None, case_name

    ws_go = tmp_path / "go_ok"
    ws_go.mkdir()
    assert (
        _rename(ws_go, {"main.go": go_src}, ("main.go", 1, 5), "fresh", language_id="go")["main.go"]
        == "package main\nfunc fresh() {}\nfunc main() { fresh() }\n"
    )

    ws_rs = tmp_path / "rs_ok"
    ws_rs.mkdir()
    assert (
        _rename(ws_rs, {"main.rs": rs_src}, ("main.rs", 0, 3), "fresh", language_id="rust")[
            "main.rs"
        ]
        == "fn fresh() -> i32 { 1 }\nfn main() { fresh(); }\n"
    )

    ws_php = tmp_path / "php_ok"
    ws_php.mkdir()
    assert (
        _rename(ws_php, {"app.php": php_src}, ("app.php", 1, 9), "fresh", language_id="php")[
            "app.php"
        ]
        == "<?php\nfunction fresh() { return 1; }\nfresh();\n"
    )


def test_c2_b4_r1_php_qualified_calls_fail_closed(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_php")

    ws_ns = tmp_path / "php_ns"
    ws_ns.mkdir()
    assert (
        _rename_raw(
            ws_ns,
            {"app.php": "<?php\nfunction old() { return 1; }\nOther\\old();\n"},
            ("app.php", 1, 9),
            "fresh",
            language_id="php",
        )
        is None
    )

    ws_root = tmp_path / "php_root"
    ws_root.mkdir()
    assert (
        _rename_raw(
            ws_root,
            {"app.php": "<?php\nfunction old() { return 1; }\n\\old();\n"},
            ("app.php", 1, 9),
            "fresh",
            language_id="php",
        )
        is None
    )

    ws_ok = tmp_path / "php_member_ok"
    ws_ok.mkdir()
    out = _rename(
        ws_ok,
        {"app.php": "<?php\nfunction old() { return 1; }\nold();\n$a->old();\n"},
        ("app.php", 1, 9),
        "fresh",
        language_id="php",
    )
    assert out["app.php"] == "<?php\nfunction fresh() { return 1; }\nfresh();\n$a->old();\n"


def test_c2_b4_r1_jsx_lowercase_intrinsic_tags_preserved(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_javascript")

    jsx_src = "function old() {}\nconst x = <old />;\nconst y = <old></old>;\nold();\n"
    ws_ok = tmp_path / "jsx_ok"
    ws_ok.mkdir()
    out = _rename(
        ws_ok,
        {"app.jsx": jsx_src},
        ("app.jsx", 0, 9),
        "fresh",
        language_id="javascript",
    )
    assert (
        out["app.jsx"]
        == "function fresh() {}\nconst x = <old />;\nconst y = <old></old>;\nfresh();\n"
    )

    ws_cursor = tmp_path / "jsx_cursor"
    ws_cursor.mkdir()
    assert (
        _rename_raw(
            ws_cursor,
            {"app.jsx": jsx_src},
            ("app.jsx", 1, 11),
            "fresh",
            language_id="javascript",
        )
        is None
    )


def test_c2_b4_r1_go_short_var_and_param_shadowing_rejected(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_go")

    ws_short = tmp_path / "go_short"
    ws_short.mkdir()
    assert (
        _rename_raw(
            ws_short,
            {
                "main.go": (
                    "package main\nfunc old() {}\n"
                    "func f() { old := 1; _ = old }\nfunc main() { old() }\n"
                )
            },
            ("main.go", 1, 5),
            "fresh",
            language_id="go",
        )
        is None
    )

    ws_param = tmp_path / "go_param"
    ws_param.mkdir()
    assert (
        _rename_raw(
            ws_param,
            {
                "main.go": (
                    "package main\nfunc old() {}\n"
                    "func g(a, old int) { _ = old }\nfunc main() { old() }\n"
                )
            },
            ("main.go", 1, 5),
            "fresh",
            language_id="go",
        )
        is None
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows case-insensitive filesystem only")
def test_c2_b4_r1_windows_case_mismatched_open_buffer_reuses_snapshot(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    disk_path = tmp_path / "demo.py"
    disk_path.write_text("def old(): return 1\n", encoding="utf-8")

    upper_uri = disk_path.resolve().with_name("DEMO.PY").as_uri()
    unsaved_text = "def old(): return 1\nval = old()\n"
    server = TensorGrepLSPServer("test", "v1")
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=upper_uri,
                language_id="python",
                version=1,
                text=unsaved_text,
            )
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=upper_uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )
    assert edit is not None
    assert edit.document_changes is not None and len(edit.document_changes) == 1
    doc_change = edit.document_changes[0]
    assert isinstance(doc_change, TextDocumentEdit)
    assert doc_change.text_document.uri == upper_uri
    assert [(e.range.start.line, e.range.start.character) for e in doc_change.edits] == [
        (0, 4),
        (1, 6),
    ]


def test_c2_b4_r1_prepare_rename_rejects_comment_string_shadow_and_member_cursor(
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")

    py_ws = tmp_path / "py_ws"
    py_ws.mkdir()
    (py_ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    py_file = py_ws / "service.py"
    py_text = (
        "def old(): return 1\n"
        "def use(old): return old()\n"
        "# old\n"
        'text = "old"\n'
        "def attr(obj): return obj.old()\n"
        "val = old()\n"
    )
    py_file.write_text(py_text, encoding="utf-8")
    py_server = TensorGrepLSPServer("test", "v1")
    py_uri = py_file.resolve().as_uri()
    did_open(
        py_server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=py_uri, language_id="python", version=1, text=py_text
            )
        ),
    )

    for line, char in [(1, 8), (1, 21), (2, 2), (3, 8), (4, 26)]:
        assert (
            prepare_rename(
                py_server,
                PrepareRenameParams(
                    text_document=TextDocumentIdentifier(uri=py_uri),
                    position=Position(line=line, character=char),
                ),
            )
            is None
        ), f"expected None at ({line}, {char})"

    py_ok = prepare_rename(
        py_server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=py_uri),
            position=Position(line=5, character=6),
        ),
    )
    assert isinstance(py_ok, PrepareRenamePlaceholder)
    assert py_ok.placeholder == "old"
    assert py_ok.range.start == Position(line=5, character=6)
    assert py_ok.range.end == Position(line=5, character=9)

    js_ws = tmp_path / "js_ws"
    js_ws.mkdir()
    (js_ws / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
    js_file = js_ws / "app.js"
    js_text = "function old(){return 1;}\nold();\nobj.old();\n"
    js_file.write_text(js_text, encoding="utf-8")
    js_server = TensorGrepLSPServer("test", "v1")
    js_uri = js_file.resolve().as_uri()
    did_open(
        js_server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=js_uri, language_id="javascript", version=1, text=js_text
            )
        ),
    )
    assert (
        prepare_rename(
            js_server,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=js_uri),
                position=Position(line=2, character=4),
            ),
        )
        is None
    )
    js_ok = prepare_rename(
        js_server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=1, character=0),
        ),
    )
    assert isinstance(js_ok, PrepareRenamePlaceholder)
    assert js_ok.placeholder == "old"


def test_c2_b4_r2_php_rename_preserves_variables_and_named_args(tmp_path: Path) -> None:
    src = "<?php\nfunction old() { return 1; }\n$old = 2;\necho $old;\nfoo(old: 1);\nold();\n"
    ws = tmp_path / "php_var"
    ws.mkdir()
    applied = _rename(ws, {"app.php": src}, ("app.php", 1, 9), "fresh", language_id="php")
    assert applied["app.php"] == (
        "<?php\nfunction fresh() { return 1; }\n$old = 2;\necho $old;\nfoo(old: 1);\nfresh();\n"
    )
    ws2 = tmp_path / "php_var_cur"
    ws2.mkdir()
    assert _rename_raw(ws2, {"app.php": src}, ("app.php", 2, 1), "fresh", language_id="php") is None


def test_c2_b4_r2_c_bare_and_wrapped_local_declarations_rejected(tmp_path: Path) -> None:
    cases = [
        "int old(void) { return 1; }\nint f(void) {\n    int old;\n    old = 2;\n    return old;\n}\nint main(void) { return old(); }\n",
        "int old(void) { return 1; }\nint f(void) {\n    int *old;\n    return 0;\n}\nint main(void) { return old(); }\n",
        "int old(void) { return 1; }\nint f(void) {\n    int a, old;\n    return old;\n}\nint main(void) { return old(); }\n",
    ]
    for idx, src in enumerate(cases):
        entries = [
            {"line": line_no, "kind": "function" if line_no == 1 else "reference"}
            for line_no, line in enumerate(src.splitlines(), start=1)
            if "old" in line
        ]
        assert (
            lsp_rename_spans.extract_verified_file_symbol_spans(
                src, str(tmp_path / f"case_{idx}.c"), "old", entries, new_name="fresh"
            )
            is None
        ), f"expected None for C shadow case {idx}"
    clean_c = "int old(void) { return 1; }\nint main(void) { return old(); }\n"
    clean_entries = [{"line": 1, "kind": "function"}, {"line": 2, "kind": "reference"}]
    assert lsp_rename_spans.extract_verified_file_symbol_spans(
        clean_c, str(tmp_path / "clean.c"), "old", clean_entries, new_name="fresh"
    ) == {0: [(4, 7)], 1: [(24, 27)]}


def test_c2_b4_r2_windows_request_uri_casing_reuses_cached_unsaved_buffer(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows case-insensitive URI lookup test")
    ws = tmp_path / "case_req_ws"
    sub = ws / "src"
    sub.mkdir(parents=True)
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    mod = sub / "demo.py"
    disk_text = "def old():\n    return 1\n"
    unsaved_text = "def old():\n    return 999\n\nval = old()\n"
    mod.write_text(disk_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    lower_uri = mod.resolve().as_uri()
    upper_uri = lower_uri.replace("/src/demo.py", "/SRC/DEMO.PY")
    assert upper_uri != lower_uri
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=lower_uri, language_id="python", version=1, text=unsaved_text
            )
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=upper_uri),
            position=Position(line=3, character=6),
            new_name="fresh",
        ),
    )
    assert edit is not None
    assert edit.document_changes is not None
    by_uri = {change.text_document.uri: change.edits for change in edit.document_changes}
    assert lower_uri in by_uri
    assert _apply_workspace_edit(edit, {lower_uri: unsaved_text})[lower_uri] == (
        "def fresh():\n    return 999\n\nval = fresh()\n"
    )


def test_c2_b4_r2_jsx_namespaced_tags_preserved(tmp_path: Path) -> None:
    src = (
        "function old() {}\n"
        "const a = <old:tag />;\n"
        "const b = <ns:old />;\n"
        "const c = <old:tag></old:tag>;\n"
        "const d = <Comp old:x={1} />;\n"
        "old();\n"
    )
    ws = tmp_path / "jsx_ns"
    ws.mkdir()
    applied = _rename(ws, {"app.jsx": src}, ("app.jsx", 0, 9), "fresh", language_id="javascript")
    assert applied["app.jsx"] == (
        "function fresh() {}\n"
        "const a = <old:tag />;\n"
        "const b = <ns:old />;\n"
        "const c = <old:tag></old:tag>;\n"
        "const d = <Comp old:x={1} />;\n"
        "fresh();\n"
    )
    ws2 = tmp_path / "jsx_ns_cur"
    ws2.mkdir()
    assert (
        _rename_raw(ws2, {"app.jsx": src}, ("app.jsx", 1, 11), "fresh", language_id="javascript")
        is None
    )


def test_c2_b4_r3_non_python_unsaved_buffer_includes_new_reference_lines(tmp_path: Path) -> None:
    ws = tmp_path / "js_unsaved"
    ws.mkdir()
    (ws / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
    app = ws / "app.js"
    disk_text = (
        "function calculateTotal(items) {\n"
        "  return items.length;\n"
        "}\n"
        "\n"
        "const total = calculateTotal([1]);\n"
    )
    unsaved_text = disk_text + "const again = calculateTotal([2]);\n"
    app.write_text(disk_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = app.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=uri, language_id="javascript", version=1, text=unsaved_text
            )
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=0, character=9),
            new_name="computeSum",
        ),
    )
    assert edit is not None
    updated = _apply_workspace_edit(edit, {uri: unsaved_text})[uri]
    assert updated == (
        "function computeSum(items) {\n"
        "  return items.length;\n"
        "}\n"
        "\n"
        "const total = computeSum([1]);\n"
        "const again = computeSum([2]);\n"
    )


def test_c2_b4_r3_cpp_enumerators_and_initialized_lambda_captures_rejected(tmp_path: Path) -> None:
    cases = [
        "int old() { return 1; }\nint f() { enum E { old }; return old; }\nint main() { return old(); }\n",
        "int old() { return 1; }\nint f(int x) { auto q = [old = x]() { return old; }; return q(); }\nint main() { return old(); }\n",
    ]
    for idx, src in enumerate(cases):
        entries = [
            {"line": line_no, "kind": "function" if line_no == 1 else "reference"}
            for line_no, line in enumerate(src.splitlines(), start=1)
            if "old" in line
        ]
        assert (
            lsp_rename_spans.extract_verified_file_symbol_spans(
                src, str(tmp_path / f"cpp_{idx}.cpp"), "old", entries, new_name="fresh"
            )
            is None
        ), f"expected None for C++ shadow case {idx}"


def test_c2_b4_r3_php_case_insensitive_calls_and_collisions(tmp_path: Path) -> None:
    src = "<?php\nfunction old() { return 1; }\nOLD();\nold();\n"
    ws = tmp_path / "php_ci"
    ws.mkdir()
    applied = _rename(ws, {"app.php": src}, ("app.php", 1, 9), "fresh", language_id="php")
    assert applied["app.php"] == "<?php\nfunction fresh() { return 1; }\nfresh();\nfresh();\n"

    collision_src = "<?php\nfunction old() { return 1; }\nfunction FRESH() { return 2; }\nold();\n"
    ws2 = tmp_path / "php_ci_col"
    ws2.mkdir()
    assert (
        _rename_raw(ws2, {"app.php": collision_src}, ("app.php", 1, 9), "fresh", language_id="php")
        is None
    )


def test_c2_b4_r4_type_parameter_shadows_rejected_across_ts_rust_java_cs(tmp_path: Path) -> None:
    ts_src = "function old() {}\nfunction f<old>(x: old): old { return x; }\nold();\n"
    ws_ts = tmp_path / "ts_tp"
    ws_ts.mkdir()
    assert (
        _rename_raw(ws_ts, {"app.ts": ts_src}, ("app.ts", 0, 9), "fresh", language_id="javascript")
        is None
    )

    rs_src = "fn old() {}\nfn f<old>(x: old) -> old { x }\nfn main() { old(); }\n"
    ws_rs = tmp_path / "rs_tp"
    ws_rs.mkdir()
    assert (
        _rename_raw(ws_rs, {"main.rs": rs_src}, ("main.rs", 0, 3), "fresh", language_id="rust")
        is None
    )

    java_src = "class A {\n  static void old() {}\n  <old> old f(old x) { return x; }\n}\n"
    java_entries = [{"line": 2, "kind": "function"}, {"line": 3, "kind": "reference"}]
    assert (
        lsp_rename_spans.extract_verified_file_symbol_spans(
            java_src, str(tmp_path / "A.java"), "old", java_entries, new_name="fresh"
        )
        is None
    )

    cs_src = "class A {\n  static void old() {}\n  old f<old>(old x) => x;\n}\n"
    cs_entries = [{"line": 2, "kind": "function"}, {"line": 3, "kind": "reference"}]
    assert (
        lsp_rename_spans.extract_verified_file_symbol_spans(
            cs_src, str(tmp_path / "A.cs"), "old", cs_entries, new_name="fresh"
        )
        is None
    )

    # Positive control: referencing `old` inside a generic function with a different type parameter succeeds.
    ts_ok = "function old() { return 1; }\nfunction f<T>(x: T): number { return old(); }\n"
    ws_ok = tmp_path / "ts_tp_ok"
    ws_ok.mkdir()
    applied = _rename(ws_ok, {"app.ts": ts_ok}, ("app.ts", 0, 9), "fresh", language_id="javascript")
    assert applied["app.ts"] == (
        "function fresh() { return 1; }\nfunction f<T>(x: T): number { return fresh(); }\n"
    )


def test_c2_b4_r4_php_rename_and_prepare_from_differently_cased_call(tmp_path: Path) -> None:
    src = "<?php\nfunction old() { return 1; }\nOLD();\nold();\n"
    ws = tmp_path / "php_upper_cur"
    ws.mkdir()
    applied = _rename(ws, {"app.php": src}, ("app.php", 2, 1), "fresh", language_id="php")
    assert applied["app.php"] == "<?php\nfunction fresh() { return 1; }\nfresh();\nfresh();\n"

    app = ws / "app.php"
    server = TensorGrepLSPServer("test", "v1")
    uri = app.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(uri=uri, language_id="php", version=1, text=src)
        ),
    )
    prepared = prepare_rename(
        server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=2, character=1),
        ),
    )
    assert isinstance(prepared, PrepareRenamePlaceholder)
    assert prepared.placeholder == "OLD"


def test_c2_b4_r5_closed_world_rejects_non_generic_binders_across_languages(tmp_path: Path) -> None:
    cases = [
        (
            "ts_mapped.ts",
            "class old {}\ntype X<T> = { [old in keyof T]: T[old] };\nconst x = new old();\n",
            [
                {"line": 1, "kind": "class"},
                {"line": 2, "kind": "reference"},
                {"line": 3, "kind": "reference"},
            ],
        ),
        (
            "ts_infer.ts",
            "class old {}\ntype Y<T> = T extends infer old ? old : never;\nconst x = new old();\n",
            [
                {"line": 1, "kind": "class"},
                {"line": 2, "kind": "reference"},
                {"line": 3, "kind": "reference"},
            ],
        ),
        (
            "JavaInst.java",
            "class A {\n  static void old() {}\n  void f(Object x) {\n    if (x instanceof String old) { System.out.println(old); }\n    old();\n  }\n}\n",
            [
                {"line": 2, "kind": "function"},
                {"line": 4, "kind": "reference"},
                {"line": 5, "kind": "reference"},
            ],
        ),
        (
            "CsCatch.cs",
            "class A {\n  static void old() {}\n  void F() {\n    try {} catch (System.Exception old) { System.Console.WriteLine(old); }\n    old();\n  }\n}\n",
            [
                {"line": 2, "kind": "function"},
                {"line": 4, "kind": "reference"},
                {"line": 5, "kind": "reference"},
            ],
        ),
        (
            "CsDeclPat.cs",
            "class A {\n  static void old() {}\n  void F(object x) {\n    if (x is string old) { System.Console.WriteLine(old); }\n    old();\n  }\n}\n",
            [
                {"line": 2, "kind": "function"},
                {"line": 4, "kind": "reference"},
                {"line": 5, "kind": "reference"},
            ],
        ),
        (
            "go_switch.go",
            "package p\nfunc old() {}\nfunc f(x any) {\n    switch old := x.(type) { case int: _ = old }\n    old()\n}\n",
            [
                {"line": 2, "kind": "function"},
                {"line": 4, "kind": "reference"},
                {"line": 5, "kind": "reference"},
            ],
        ),
    ]
    for filename, src, entries in cases:
        assert (
            lsp_rename_spans.extract_verified_file_symbol_spans(
                src, str(tmp_path / filename), "old", entries, new_name="fresh"
            )
            is None
        ), f"expected None for non-generic binder case {filename}"

    # Positive control: valid TS class rename with type annotation and `new` construction succeeds.
    ts_ok = "class old {}\nconst x: old = new old();\n"
    ws_ok = tmp_path / "ts_cls_ok"
    ws_ok.mkdir()
    applied = _rename(ws_ok, {"app.ts": ts_ok}, ("app.ts", 0, 6), "fresh", language_id="javascript")
    assert applied["app.ts"] == "class fresh {}\nconst x: fresh = new fresh();\n"


def test_c2_b4_r6_closed_world_leaves_reject_implicit_parameter_and_namespace_collisions(
    tmp_path: Path,
) -> None:
    cs_capture = (
        "class A {\n"
        "  static int old() => 1;\n"
        "  void F() {\n"
        "    System.Func<int,int> q = fresh => old();\n"
        "    System.Console.WriteLine(old());\n"
        "  }\n"
        "}\n"
    )
    cs_entries = [
        {"line": 2, "kind": "function"},
        {"line": 4, "kind": "reference"},
        {"line": 5, "kind": "reference"},
    ]
    assert (
        lsp_rename_spans.extract_verified_file_symbol_spans(
            cs_capture, str(tmp_path / "A.cs"), "old", cs_entries, new_name="fresh"
        )
        is None
    )

    cs_shadow = (
        "class A {\n"
        "  static int old() => 1;\n"
        "  void F() {\n"
        "    System.Func<int,int> q = old => old + 1;\n"
        "    System.Console.WriteLine(old());\n"
        "  }\n"
        "}\n"
    )
    assert (
        lsp_rename_spans.extract_verified_file_symbol_spans(
            cs_shadow, str(tmp_path / "B.cs"), "old", cs_entries, new_name="fresh"
        )
        is None
    )

    cpp_ns = "namespace fresh { int x; }\nint old() { return 1; }\nint g() { return old(); }\n"
    cpp_entries = [{"line": 2, "kind": "function"}, {"line": 3, "kind": "reference"}]
    assert (
        lsp_rename_spans.extract_verified_file_symbol_spans(
            cpp_ns, str(tmp_path / "a.cpp"), "old", cpp_entries, new_name="fresh"
        )
        is None
    )

    # Positive control: property access `obj.fresh` does not collide with renaming function `old -> fresh`.
    js_ok = "function old() { return 1; }\nconst o = { fresh: 2 };\nconst v = o.fresh + old();\n"
    ws_ok = tmp_path / "js_prop_ok"
    ws_ok.mkdir()
    applied = _rename(ws_ok, {"app.js": js_ok}, ("app.js", 0, 9), "fresh", language_id="javascript")
    assert applied["app.js"] == (
        "function fresh() { return 1; }\nconst o = { fresh: 2 };\nconst v = o.fresh + fresh();\n"
    )


def test_c2_b4_r7_nfkc_python_and_escaped_ts_identifier_collisions_rejected(tmp_path: Path) -> None:
    # 1. Python NFKC destination capture: U+212A KELVIN SIGN normalizes to 'K'.
    py_src = "def old():\n    return 1\n\ndef g():\n    K = 2\n    return old()\n"
    ws_py = tmp_path / "py_nfkc"
    ws_py.mkdir()
    assert _rename_raw(ws_py, {"demo.py": py_src}, ("demo.py", 0, 4), "\u212a") is None

    # Python NFKC source spelling of target symbol also fails closed rather than dropping a call.
    py_src_kelvin = "def K():\n    return 1\n\nx = \u212a()\n"
    ws_py2 = tmp_path / "py_nfkc_src"
    ws_py2.mkdir()
    assert _rename_raw(ws_py2, {"demo.py": py_src_kelvin}, ("demo.py", 0, 4), "fresh") is None

    # 2. C# verbatim identifier `@fresh` collision.
    cs_src = (
        "class A {\n"
        "  static int old() => 1;\n"
        "  static int @fresh() => 2;\n"
        "  static int g() => old();\n"
        "}\n"
    )
    cs_entries = [{"line": 2, "kind": "function"}, {"line": 4, "kind": "reference"}]
    assert (
        lsp_rename_spans.extract_verified_file_symbol_spans(
            cs_src, str(tmp_path / "A.cs"), "old", cs_entries, new_name="fresh"
        )
        is None
    )

    # 3. Rust raw identifier `r#fresh` collision.
    rs_src = "fn old() -> i32 { 1 }\nfn r#fresh() -> i32 { 2 }\nfn g() -> i32 { old() }\n"
    ws_rs = tmp_path / "rs_raw"
    ws_rs.mkdir()
    assert (
        _rename_raw(ws_rs, {"main.rs": rs_src}, ("main.rs", 0, 3), "fresh", language_id="rust")
        is None
    )

    # 4. JS unicode-escaped identifier `fr\u0065sh` and `fr\u{65}sh` capture.
    for idx, var_spelling in enumerate((r"fr\u0065sh", r"fr\u{65}sh")):
        js_src = f"function old() {{ return 1; }}\nfunction g() {{\n  let {var_spelling} = 2;\n  return old();\n}}\n"
        ws_js = tmp_path / f"js_esc_{idx}"
        ws_js.mkdir()
        assert (
            _rename_raw(
                ws_js, {"app.js": js_src}, ("app.js", 0, 9), "fresh", language_id="javascript"
            )
            is None
        )


def test_c2_b4_r8_nfkc_broken_file_canonical_target_validation_and_escaped_open_buffer(
    tmp_path: Path,
) -> None:
    # 1. Syntax-broken sibling Python file referencing NFKC-equivalent `\u212a` fails closed.
    ws_py = tmp_path / "py_nfkc_broken"
    ws_py.mkdir()
    assert (
        _rename_raw(
            ws_py,
            {"a.py": "def K():\n    return 1\n", "b.py": "x = \u212a()\nif True print(1)\n"},
            ("a.py", 0, 4),
            "fresh",
        )
        is None
    )

    # 2. Target name canonicalizing to `symbol` (e.g. `\U0000006Fld`) must still fail validation.
    ws_js = tmp_path / "js_esc_target"
    ws_js.mkdir()
    assert (
        _rename_raw(
            ws_js,
            {"app.js": "function old() { return 1; }\nold();\n"},
            ("app.js", 0, 9),
            r"\U0000006Fld",
            language_id="javascript",
        )
        is None
    )

    # 3. Unsaved other non-Python buffer referencing escaped `\u006fld` fails closed.
    ws_cs = tmp_path / "cs_other_buf"
    ws_cs.mkdir()
    a_cs = ws_cs / "A.cs"
    b_cs = ws_cs / "B.cs"
    a_text = "class old { }\n"
    b_text = "class Use { \\u006fld field; }\n"
    a_cs.write_text(a_text, encoding="utf-8")
    b_cs.write_text("class Use { }\n", encoding="utf-8")
    open_buffers = {
        lsp_rename_spans.doc_key(a_cs.resolve()): lsp_rename_spans.ConfinedDocument(
            a_cs.resolve(), a_cs.resolve().as_uri(), a_text
        ),
        lsp_rename_spans.doc_key(b_cs.resolve()): lsp_rename_spans.ConfinedDocument(
            b_cs.resolve(), b_cs.resolve().as_uri(), b_text
        ),
    }
    plan = lsp_rename_spans.build_native_rename_plan(
        workspace_root=ws_cs,
        current_repo_map={"files": [str(a_cs), str(b_cs)], "tests": []},
        defs_payload={"definitions": [{"file": str(a_cs), "line": 1, "kind": "class"}]},
        refs_payload={"references": []},
        symbol="old",
        open_buffers=open_buffers,
        new_name="fresh",
    )
    assert plan is None


def test_c2_b4_r9_nfc_symbol_java_multi_u_escape_and_open_buffer_byte_budget(
    tmp_path: Path,
) -> None:
    # 1. Rust NFC-equivalent symbol U+212A (KELVIN SIGN) vs unsaved `K()`.
    ws_rs = tmp_path / "rs_nfc"
    ws_rs.mkdir()
    a_rs, b_rs = ws_rs / "A.rs", ws_rs / "B.rs"
    a_rs_text = "fn \u212a() {}\nfn main() { \u212a(); }\n"
    b_rs_text = "fn use_it() { K(); }\n"
    a_rs.write_text(a_rs_text, encoding="utf-8")
    b_rs.write_text("", encoding="utf-8")
    rs_bufs = {
        lsp_rename_spans.doc_key(a_rs.resolve()): lsp_rename_spans.ConfinedDocument(
            a_rs.resolve(), a_rs.resolve().as_uri(), a_rs_text
        ),
        lsp_rename_spans.doc_key(b_rs.resolve()): lsp_rename_spans.ConfinedDocument(
            b_rs.resolve(), b_rs.resolve().as_uri(), b_rs_text
        ),
    }
    assert (
        lsp_rename_spans.build_native_rename_plan(
            workspace_root=ws_rs,
            current_repo_map={"files": [str(a_rs), str(b_rs)], "tests": []},
            defs_payload={"definitions": [{"file": str(a_rs), "line": 1, "kind": "function"}]},
            refs_payload={"references": [{"file": str(a_rs), "line": 2, "kind": "reference"}]},
            symbol="\u212a",
            open_buffers=rs_bufs,
            new_name="fresh",
        )
        is None
    )

    # 2. Java multi-`u` Unicode escape `\uuuu006fld` in unsaved buffer.
    ws_java = tmp_path / "java_multi_u"
    ws_java.mkdir()
    a_java, b_java = ws_java / "A.java", ws_java / "B.java"
    a_java_text = "class old { }\n"
    b_java_text = "class Use { \\uuuu006fld field; }\n"
    a_java.write_text(a_java_text, encoding="utf-8")
    b_java.write_text("class Use { }\n", encoding="utf-8")
    java_bufs = {
        lsp_rename_spans.doc_key(a_java.resolve()): lsp_rename_spans.ConfinedDocument(
            a_java.resolve(), a_java.resolve().as_uri(), a_java_text
        ),
        lsp_rename_spans.doc_key(b_java.resolve()): lsp_rename_spans.ConfinedDocument(
            b_java.resolve(), b_java.resolve().as_uri(), b_java_text
        ),
    }
    assert (
        lsp_rename_spans.build_native_rename_plan(
            workspace_root=ws_java,
            current_repo_map={"files": [str(a_java), str(b_java)], "tests": []},
            defs_payload={"definitions": [{"file": str(a_java), "line": 1, "kind": "class"}]},
            refs_payload={"references": []},
            symbol="old",
            open_buffers=java_bufs,
            new_name="fresh",
        )
        is None
    )

    # 3. Other live open buffer bytes must be charged against max_file_bytes / max_total_bytes.
    ws_budget = tmp_path / "java_budget"
    ws_budget.mkdir()
    a_b, b_b = ws_budget / "A.java", ws_budget / "B.java"
    a_b_text = "class old { }\n"
    b_b_text = "class Other { " + ("x" * 1000) + " }\n"
    a_b.write_text(a_b_text, encoding="utf-8")
    b_b.write_text("class Other { }\n", encoding="utf-8")
    budget_bufs = {
        lsp_rename_spans.doc_key(a_b.resolve()): lsp_rename_spans.ConfinedDocument(
            a_b.resolve(), a_b.resolve().as_uri(), a_b_text
        ),
        lsp_rename_spans.doc_key(b_b.resolve()): lsp_rename_spans.ConfinedDocument(
            b_b.resolve(), b_b.resolve().as_uri(), b_b_text
        ),
    }
    assert (
        lsp_rename_spans.build_native_rename_plan(
            workspace_root=ws_budget,
            current_repo_map={"files": [str(a_b), str(b_b)], "tests": []},
            defs_payload={"definitions": [{"file": str(a_b), "line": 1, "kind": "class"}]},
            refs_payload={"references": []},
            symbol="old",
            open_buffers=budget_bufs,
            new_name="fresh",
            max_file_bytes=len(a_b_text),
            max_total_bytes=len(a_b_text),
        )
        is None
    )


def test_c2_b4_r10_dynamic_globals_lookup_stale_repo_map_and_rust_2024_gen(tmp_path: Path) -> None:
    # 1. Dynamic string reflection lookups (`globals()["old"]()`, `getattr(mod, "old")`) fail closed,
    # while ordinary string literals remain preserved.
    ws_dyn = tmp_path / "py_globals"
    ws_dyn.mkdir()
    assert (
        _rename_raw(
            ws_dyn,
            {"demo.py": 'def old():\n    return 1\n\nval = globals()["old"]()\n'},
            ("demo.py", 0, 4),
            "fresh",
        )
        is None
    )
    ws_getattr = tmp_path / "py_getattr"
    ws_getattr.mkdir()
    assert (
        _rename_raw(
            ws_getattr,
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo\nval = getattr(demo, "old")()\n',
            },
            ("demo.py", 0, 4),
            "fresh",
        )
        is None
    )
    ws_str_ok = tmp_path / "py_plain_str"
    ws_str_ok.mkdir()
    applied = _rename(
        ws_str_ok,
        {"demo.py": 'def old():\n    return "old"\n\nval = old()\n'},
        ("demo.py", 0, 4),
        "fresh",
    )
    assert applied["demo.py"] == 'def fresh():\n    return "old"\n\nval = fresh()\n'

    # 2. Newly created unopened consumer file on disk after caching repo_map must be included.
    ws_stale = tmp_path / "stale_map"
    ws_stale.mkdir()
    (ws_stale / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    svc = ws_stale / "service.py"
    svc_text = "def old():\n    return 1\n"
    svc.write_text(svc_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    svc_uri = svc.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=svc_uri, language_id="python", version=1, text=svc_text
            )
        ),
    )
    # Prime the repo_map cache with only service.py.
    prepare_rename(
        server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=svc_uri),
            position=Position(line=0, character=4),
        ),
    )
    # Create an unopened consumer.py on disk after the cache was primed.
    consumer = ws_stale / "consumer.py"
    consumer_text = "from service import old\nval = old()\n"
    consumer.write_text(consumer_text, encoding="utf-8")

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=svc_uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )
    assert edit is not None
    updated = _apply_workspace_edit(
        edit, {svc_uri: svc_text, consumer.resolve().as_uri(): consumer_text}
    )
    assert updated[svc_uri] == "def fresh():\n    return 1\n"
    assert updated[consumer.resolve().as_uri()] == "from service import fresh\nval = fresh()\n"

    # 3. Rust 2024 reserved keyword `gen` must be rejected.
    ws_rs = tmp_path / "rs_gen"
    ws_rs.mkdir()
    assert (
        _rename_raw(
            ws_rs,
            {"main.rs": "fn old() {}\nfn main() { old(); }\n"},
            ("main.rs", 0, 3),
            "gen",
            language_id="rust",
        )
        is None
    )


def test_c2_b4_r11_aliased_dynamic_calls_kwargs_and_folded_strings_fail_closed(
    tmp_path: Path,
) -> None:
    cases = [
        (
            "aliased_patch",
            {
                "review_probe.py": (
                    "from unittest.mock import patch as p\n\n"
                    "def old():\n    return 1\n\n"
                    'handle = p("review_probe.old")\n'
                )
            },
            ("review_probe.py", 2, 4),
        ),
        (
            "patch_kwarg",
            {
                "review_probe.py": (
                    "from unittest.mock import patch\n\n"
                    "def old():\n    return 1\n\n"
                    'handle = patch(target="review_probe.old")\n'
                )
            },
            ("review_probe.py", 2, 4),
        ),
        (
            "aliased_attrgetter",
            {
                "demo.py": (
                    "from operator import attrgetter as ag\n\n"
                    "def old():\n    return 1\n\n"
                    'getter = ag("old")\n'
                )
            },
            ("demo.py", 2, 4),
        ),
        (
            "globals_concat",
            {"demo.py": 'def old():\n    return 1\n\nval = globals()["o" + "ld"]()\n'},
            ("demo.py", 0, 4),
        ),
        (
            "globals_fstring",
            {"demo.py": "def old():\n    return 1\n\nval = globals()[f\"o{'ld'}\"]()\n"},
            ("demo.py", 0, 4),
        ),
        (
            "globals_var_alias",
            {"demo.py": 'def old():\n    return 1\n\nns = globals()\nval = ns["old"]()\n'},
            ("demo.py", 0, 4),
        ),
    ]
    for name, files, at in cases:
        ws = tmp_path / name
        ws.mkdir()
        assert _rename_raw(ws, files, at, "fresh") is None, name


def test_c2_b4_r12_annotated_chained_globals_eval_exec_and_class_name_mangling(
    tmp_path: Path,
) -> None:
    reject_cases = [
        (
            "annotated_globals",
            {"demo.py": 'def old():\n    return 1\n\nns: dict = globals()\nval = ns["old"]()\n'},
            ("demo.py", 0, 4),
            "fresh",
        ),
        (
            "chained_globals",
            {
                "demo.py": (
                    'def old():\n    return 1\n\nns = alias = globals()\nval = alias["old"]()\n'
                )
            },
            ("demo.py", 0, 4),
            "fresh",
        ),
        (
            "eval_code",
            {"demo.py": 'def old():\n    return 1\n\nval = eval("old")()\n'},
            ("demo.py", 0, 4),
            "fresh",
        ),
        (
            "exec_code",
            {"demo.py": 'def old():\n    return 1\n\nexec("x = old()")\n'},
            ("demo.py", 0, 4),
            "fresh",
        ),
        (
            "mangled_bare_in_class",
            {
                "demo.py": (
                    "def old():\n    return 1\n\nclass C:\n    def call(self):\n        return old()\n"
                )
            },
            ("demo.py", 0, 4),
            "__fresh",
        ),
        (
            "mangled_attr_in_class",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": (
                    "import demo\n\nclass C:\n    def call(self):\n        return demo.old()\n"
                ),
            },
            ("demo.py", 0, 4),
            "__fresh",
        ),
    ]
    for name, files, at, target_name in reject_cases:
        ws = tmp_path / name
        ws.mkdir()
        assert _rename_raw(ws, files, at, target_name) is None, name

    # Positive controls: module-only __fresh and dunder __fresh__ inside class are NOT mangled.
    ws_mod = tmp_path / "mangled_mod_only"
    ws_mod.mkdir()
    applied_mod = _rename(
        ws_mod,
        {"demo.py": "def old():\n    return 1\n\nval = old()\n"},
        ("demo.py", 0, 4),
        "__fresh",
    )
    assert applied_mod["demo.py"] == "def __fresh():\n    return 1\n\nval = __fresh()\n"

    ws_dunder = tmp_path / "dunder_in_class"
    ws_dunder.mkdir()
    applied_dunder = _rename(
        ws_dunder,
        {
            "demo.py": (
                "def old():\n    return 1\n\nclass C:\n    def call(self):\n        return old()\n"
            )
        },
        ("demo.py", 0, 4),
        "__fresh__",
    )
    assert "return __fresh__()" in applied_dunder["demo.py"]


def test_c2_b4_r13_closed_world_dynamic_reflection_rejects_deep_aliases_nonconst_getattr_and_compile(
    tmp_path: Path,
) -> None:
    reject_cases = [
        (
            "four_hop_rotate_globals",
            {
                "demo.py": (
                    "def old():\n    return 1\n\n"
                    "a = b = c = d = lambda: {}\n"
                    "def rotate():\n"
                    "    global a, b, c, d\n"
                    "    a = b\n    b = c\n    c = d\n    d = globals\n"
                    "for _ in range(4):\n    rotate()\n"
                    'a()["old"]()\nold()\n'
                )
            },
            ("demo.py", 0, 4),
        ),
        (
            "nested_walrus_globals",
            {
                "demo.py": (
                    'def old():\n    return 1\n\n(a := (b := globals))\na()["old"]()\nold()\n'
                )
            },
            ("demo.py", 0, 4),
        ),
        (
            "nonconst_getattr_on_imported_module",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo\nname = "old"\nvalue = getattr(demo, name)()\n',
            },
            ("demo.py", 0, 4),
        ),
        (
            "reflective_builtins_eval",
            {
                "demo.py": (
                    "import builtins\n\ndef old():\n    return 1\n\n"
                    'runner = getattr(builtins, "eval")\nrunner("old")()\nold()\n'
                )
            },
            ("demo.py", 2, 4),
        ),
        (
            "reflective_builtins_globals",
            {
                "demo.py": (
                    "import builtins\n\ndef old():\n    return 1\n\n"
                    'g = getattr(builtins, "globals")\ng()["old"]()\nold()\n'
                )
            },
            ("demo.py", 2, 4),
        ),
        (
            "compile_reordered_kwargs",
            {
                "demo.py": (
                    "import sys\nimport types\n\ndef old():\n    return 1\n\n"
                    "runner = types.FunctionType(\n"
                    '    compile(filename="<x>", mode="eval", source="old()"),\n'
                    "    sys.modules[__name__].__dict__,\n)\nrunner()\nold()\n"
                )
            },
            ("demo.py", 3, 4),
        ),
    ]
    for name, files, at in reject_cases:
        ws = tmp_path / name
        ws.mkdir()
        assert _rename_raw(ws, files, at, "fresh") is None, name

    # Positive control: constant unrelated getattr on an object stays allowed.
    ws_ok = tmp_path / "const_unrelated_getattr"
    ws_ok.mkdir()
    applied = _rename(
        ws_ok,
        {
            "demo.py": 'def old(obj):\n    return getattr(obj, "other", None)\n\nval = old(object())\n'
        },
        ("demo.py", 0, 4),
        "fresh",
    )
    assert applied["demo.py"] == (
        'def fresh(obj):\n    return getattr(obj, "other", None)\n\nval = fresh(object())\n'
    )


def test_c2_b4_r14_builtins_alias_dunder_import_attr_patch_methodcaller_and_js_dollar_buffer(
    tmp_path: Path,
) -> None:
    py_cases = [
        (
            "builtins_assign_alias",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import builtins, demo\nb = builtins\ng = b.globals\nvalue = g()["old"]()\n',
            },
        ),
        (
            "builtins_dunder_dict_import",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo\nfrom builtins import __dict__ as d\nvalue = d["getattr"](demo, "old")()\n',
            },
        ),
        (
            "attr_mock_patch_alias",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo\nfrom unittest import mock\np = mock.patch\nname = "demo.old"\nhandle = p(name)\n',
            },
        ),
        (
            "patch_nonconst_kwarg",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo\nfrom unittest.mock import patch\nname = "demo.old"\nhandle = patch(target=name)\n',
            },
        ),
        (
            "operator_attrgetter_nonconst",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo, operator\nname = "old"\ngetter = operator.attrgetter(name)\nvalue = getter(demo)()\n',
            },
        ),
        (
            "operator_methodcaller",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import demo, operator\nvalue = operator.methodcaller("old")(demo)\n',
            },
        ),
    ]
    for name, files in py_cases:
        ws = tmp_path / name
        ws.mkdir()
        assert _rename_raw(ws, files, ("demo.py", 0, 4), "fresh") is None, name

    # JS `$foo` identifier in unsaved sibling buffer must be detected without `\b` failure.
    ws_js = tmp_path / "js_dollar_buf"
    ws_js.mkdir()
    def_js, use_js = ws_js / "def.js", ws_js / "use.js"
    def_text = "function $foo() { return 1; }\n$foo();\n"
    use_text = "console.log($foo());\n"
    def_js.write_text(def_text, encoding="utf-8")
    use_js.write_text("console.log(1);\n", encoding="utf-8")
    bufs = {
        lsp_rename_spans.doc_key(def_js.resolve()): lsp_rename_spans.ConfinedDocument(
            def_js.resolve(), def_js.resolve().as_uri(), def_text
        ),
        lsp_rename_spans.doc_key(use_js.resolve()): lsp_rename_spans.ConfinedDocument(
            use_js.resolve(), use_js.resolve().as_uri(), use_text
        ),
    }
    assert (
        lsp_rename_spans.build_native_rename_plan(
            workspace_root=ws_js,
            current_repo_map={"files": [str(def_js), str(use_js)], "tests": []},
            defs_payload={"definitions": [{"file": str(def_js), "line": 1, "kind": "function"}]},
            refs_payload={"references": [{"file": str(def_js), "line": 2, "kind": "reference"}]},
            symbol="$foo",
            open_buffers=bufs,
            new_name="$bar",
        )
        is None
    )


def test_c2_b4_r15_unconditional_dunder_builtins_import_and_js_dollar_word_resolution(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli.lsp_server import _word_cp_span_at_position

    # 1. `from os import __builtins__ as b` / `os.__builtins__` / `sys.modules` in a file
    # without static `import demo` must fail closed.
    py_cases = [
        (
            "os_dunder_builtins_import",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'from os import __builtins__ as b\nvalue = b["__import__"]("demo").old()\n',
            },
        ),
        (
            "os_dunder_builtins_attr",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import os\nvalue = os.__builtins__["__import__"]("demo").old()\n',
            },
        ),
        (
            "sys_modules_dynamic",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import sys\nvalue = sys.modules["demo"].old()\n',
            },
        ),
    ]
    for name, files in py_cases:
        ws = tmp_path / name
        ws.mkdir()
        assert _rename_raw(ws, files, ("demo.py", 0, 4), "fresh") is None, name

    # 2. JS identifier containing `$` resolves identically from `$` or following letter,
    # and end-to-end prepareRename/rename respects both single-file rename and sibling guard.
    text = "function $foo() { return 1; }"
    assert _word_cp_span_at_position(text, Position(line=0, character=9)) == ("$foo", 0, (9, 13))
    assert _word_cp_span_at_position(text, Position(line=0, character=10)) == ("$foo", 0, (9, 13))
    ws_js_ok = tmp_path / "js_dollar_e2e_ok"
    ws_js_ok.mkdir()
    ok_edit = _rename_raw(
        ws_js_ok,
        {"def.js": "function $foo() { return 1; }\n$foo();\n"},
        ("def.js", 0, 9),
        "$bar",
    )
    assert ok_edit is not None
    ws_js_sib = tmp_path / "js_dollar_e2e_sib"
    ws_js_sib.mkdir()
    def_js, use_js = ws_js_sib / "def.js", ws_js_sib / "use.js"
    def_js.write_text("function $foo() { return 1; }\n$foo();\n", encoding="utf-8")
    use_js.write_text("console.log(1);\n", encoding="utf-8")
    ls_js = TensorGrepLSPServer("tensor-grep-test", "0.1")
    ls_js.provider_mode = "native"
    ls_js.documents_cache[def_js.resolve().as_uri()] = "function $foo() { return 1; }\n$foo();\n"
    ls_js.documents_cache[use_js.resolve().as_uri()] = "console.log($foo());\n"
    assert (
        rename(
            ls_js,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=def_js.resolve().as_uri()),
                position=Position(line=0, character=9),
                new_name="$bar",
            ),
        )
        is None
    )


def test_c2_b4_r16_strict_re_compile_exemption_and_reflected_sys_modules(tmp_path: Path) -> None:
    import ast

    from tensor_grep.cli.lsp_rename_python_scopes import _has_unsafe_dynamic_reflection

    # 1. Only absolute `from re import compile` is exempt; relative/subpackage imports fail closed.
    assert _has_unsafe_dynamic_reflection(
        ast.parse("from .re import compile"),
        {"old", "fresh"},
        frozenset({"demo"}),
        touches_target=True,
    )
    assert _has_unsafe_dynamic_reflection(
        ast.parse("from re.evil import compile"),
        {"old", "fresh"},
        frozenset({"demo"}),
        touches_target=True,
    )
    assert not _has_unsafe_dynamic_reflection(
        ast.parse("from re import compile\nPAT = compile('x')"),
        {"old", "fresh"},
        frozenset({"demo"}),
        touches_target=False,
    )

    # 2. Reflected `getattr(sys, "modules")` and `attrgetter("modules")` fail closed.
    cases = [
        (
            "getattr_sys_modules",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import sys\nvalue = getattr(sys, "modules")["demo"].old()\n',
            },
        ),
        (
            "attrgetter_sys_modules",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import operator, sys\nvalue = operator.attrgetter("modules")(sys)["demo"].old()\n',
            },
        ),
        (
            "attrgetter_dotted_modules",
            {
                "demo.py": "def old():\n    return 1\n",
                "use.py": 'import operator, sys\nvalue = operator.attrgetter("a.modules")(sys)["demo"].old()\n',
            },
        ),
        (
            "relative_re_compile",
            {
                "demo.py": "from .re import compile\ndef old():\n    return 1\n",
            },
        ),
    ]
    for name, files in cases:
        ws = tmp_path / name
        ws.mkdir()
        assert (
            _rename_raw(
                ws,
                files,
                ("demo.py", 0, 4) if name != "relative_re_compile" else ("demo.py", 1, 4),
                "fresh",
            )
            is None
        ), name
