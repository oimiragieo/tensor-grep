"""Cycle 2 safety regression tests for native LSP rename."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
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
    WorkspaceEdit,
)

from tensor_grep.cli import (
    lsp_rename_python,
    lsp_rename_python_scopes,
    lsp_rename_spans,
)
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    _get_repo_map,
    did_open,
    prepare_rename,
    rename,
)


def test_c2_f15_uncached_rename_reads_target_once_and_keeps_snapshot_consistent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    mod_path = tmp_path / "mod.py"
    mod_path.write_text("def old(): return 1\n", encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    uri = mod_path.resolve().as_uri()
    _get_repo_map(server, uri)

    calls = 0
    real_read_confined = lsp_rename_spans.read_confined

    def _fake_read_confined(
        root: Path,
        path: Path,
        limit: int,
        *,
        require_single_link: bool = False,
        parent_fd: int | None = None,
    ) -> bytes:
        nonlocal calls
        if path.name == "mod.py":
            calls += 1
            if calls == 1:
                return b"def old(): return 1\n"
            return b"# shifted\ndef old(): return 1\n"
        return real_read_confined(
            root,
            path,
            limit,
            require_single_link=require_single_link,
            parent_fd=parent_fd,
        )

    monkeypatch.setattr(lsp_rename_spans, "read_confined", _fake_read_confined)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )

    assert calls == 1
    assert edit is not None
    assert edit.document_changes is not None and len(edit.document_changes) == 1
    doc_change = edit.document_changes[0]
    assert isinstance(doc_change, TextDocumentEdit)
    assert len(doc_change.edits) == 1
    text_edit = doc_change.edits[0]
    assert text_edit.range.start.line == 0
    assert text_edit.range.start.character == 4
    assert text_edit.range.end.character == 7


def test_c2_f6_refuses_rename_from_shadowed_local_comment_string_attr_or_disjoint_module(
    tmp_path: Path,
) -> None:
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    (ws1 / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    service_path = ws1 / "service.py"
    service_text = (
        "def old(): return 1\n"
        "def use(old): return old()\n"
        "# old\n"
        'text = "old"\n'
        "def attr(obj): return obj.old()\n"
    )
    service_path.write_text(service_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    service_uri = service_path.resolve().as_uri()
    _get_repo_map(server, service_uri)

    for line, char in [
        (1, 8),  # shadowed param `old`
        (1, 21),  # shadowed call `old()`
        (2, 2),  # comment `# old`
        (3, 8),  # string `"old"`
        (4, 26),  # unrelated attribute `obj.old()`
    ]:
        edit = rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=service_uri),
                position=Position(line=line, character=char),
                new_name="fresh",
            ),
        )
        assert edit is None, f"expected None at ({line}, {char}), got {edit!r}"

    ws2 = tmp_path / "disjoint"
    ws2.mkdir()
    (ws2 / "pyproject.toml").write_text("[project]\nname='disjoint'\nversion='0.1.0'\n", "utf-8")
    (ws2 / "service.py").write_text("def old(): return 1\n", encoding="utf-8")
    (ws2 / "other.py").write_text("old = lambda: 2\n", encoding="utf-8")
    consumer_path = ws2 / "other_consumer.py"
    consumer_path.write_text("from other import old\nval = old()\n", encoding="utf-8")

    server2 = TensorGrepLSPServer("test", "v1")
    consumer_uri = consumer_path.resolve().as_uri()
    _get_repo_map(server2, consumer_uri)
    disjoint_edit = rename(
        server2,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=1, character=6),
            new_name="fresh",
        ),
    )
    assert disjoint_edit is None

    pos_edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=service_uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )
    assert pos_edit is not None
    assert pos_edit.document_changes is not None and len(pos_edit.document_changes) == 1
    doc_change = pos_edit.document_changes[0]
    assert isinstance(doc_change, TextDocumentEdit)
    assert len(doc_change.edits) == 1
    assert doc_change.edits[0].range.start.line == 0
    assert doc_change.edits[0].range.start.character == 4
    assert doc_change.edits[0].range.end.character == 7
    assert doc_change.edits[0].new_text == "fresh"


@pytest.mark.parametrize(
    ("encoding", "emoji_offset"),
    [
        ("utf-16", 1),
        ("utf-8", 3),
        ("utf-32", 0),
    ],
)
def test_c2_f6_allows_emoji_prefixed_call_across_position_encodings(
    tmp_path: Path,
    encoding: str,
    emoji_offset: int,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    mod_path = tmp_path / "mod.py"
    prefix = 'label = "\U0001f600"; x = '
    mod_path.write_text(
        f"def old(n): return n  # old\n{prefix}old(1)\n",
        encoding="utf-8",
    )

    server = TensorGrepLSPServer("test", "v1")
    server._position_encoding = encoding
    uri = mod_path.resolve().as_uri()
    _get_repo_map(server, uri)

    # Same-line comment `# old` must still refuse rename.
    assert (
        rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=uri),
                position=Position(line=0, character=24),
                new_name="fresh",
            ),
        )
        is None
    )

    wire_col = len(prefix) + emoji_offset
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=1, character=wire_col),
            new_name="fresh",
        ),
    )
    assert edit is not None
    assert edit.document_changes is not None and len(edit.document_changes) == 1
    doc_change = edit.document_changes[0]
    assert isinstance(doc_change, TextDocumentEdit)
    assert [(e.range.start.line, e.range.start.character) for e in doc_change.edits] == [
        (0, 4),
        (1, wire_col),
    ]


def test_c2_f6_import_alias_and_non_python_cursor_verification(tmp_path: Path) -> None:
    py_ws = tmp_path / "py_ws"
    py_ws.mkdir()
    (py_ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    (py_ws / "service.py").write_text("def old(): return 1\n", encoding="utf-8")
    consumer = py_ws / "consumer.py"
    consumer.write_text("from service import old as alias\nval = alias()\n", encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    consumer_uri = consumer.resolve().as_uri()
    _get_repo_map(server, consumer_uri)

    # Cursor on `alias` in `from service import old as alias` must return None.
    assert (
        rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=consumer_uri),
                position=Position(line=0, character=27),
                new_name="fresh",
            ),
        )
        is None
    )
    # Cursor on `old` in `from service import old as alias` succeeds.
    alias_edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=0, character=20),
            new_name="fresh",
        ),
    )
    assert alias_edit is not None

    # Non-Python branch of build_native_rename_plan also enforces _cursor_matches_plan.
    js_ws = tmp_path / "js_ws"
    js_ws.mkdir()
    (js_ws / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
    js_file = js_ws / "app.js"
    js_file.write_text("function old() { return 1; }\n// old\nold();\n", encoding="utf-8")

    js_server = TensorGrepLSPServer("test", "v1")
    js_uri = js_file.resolve().as_uri()
    _get_repo_map(js_server, js_uri)

    assert (
        rename(
            js_server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=js_uri),
                position=Position(line=1, character=3),
                new_name="fresh",
            ),
        )
        is None
    )
    js_edit = rename(
        js_server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=2, character=0),
            new_name="fresh",
        ),
    )
    assert js_edit is not None


def _utf16_to_cp(line: str, utf16_col: int) -> int:
    units = 0
    for index, char in enumerate(line):
        if units >= utf16_col:
            return index
        units += len(char.encode("utf-16-le")) // 2
    return len(line)


def _apply_workspace_edit(edit: WorkspaceEdit, originals: dict[str, str]) -> dict[str, str]:
    results = dict(originals)
    for change in edit.document_changes or []:
        assert isinstance(change, TextDocumentEdit)
        uri = change.text_document.uri
        lines = results[uri].split("\n")
        edits = sorted(
            change.edits,
            key=lambda e: (e.range.start.line, e.range.start.character),
            reverse=True,
        )
        for current in edits:
            start, end = current.range.start, current.range.end
            head = lines[start.line][: _utf16_to_cp(lines[start.line], start.character)]
            tail = lines[end.line][_utf16_to_cp(lines[end.line], end.character) :]
            lines[start.line : end.line + 1] = [head + current.new_text + tail]
        results[uri] = "\n".join(lines)
    return results


def _write_applied_and_run_python(tmp_path: Path, files: dict[str, str], code: str) -> None:
    for name, text in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"python execution failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )


def test_c2_f14_nested_def_class_and_lambda_header_walrus_shadows_enclosing_scope(
    tmp_path: Path,
) -> None:
    ws1 = tmp_path / "ws1"
    ws1.mkdir()
    (ws1 / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    demo_path = ws1 / "demo.py"
    demo_text = "def old(): return 1\n"
    demo_path.write_text(demo_text, encoding="utf-8")

    consumer_path = ws1 / "consumer.py"
    consumer_text = (
        "from demo import old\n"
        "def use_default():\n"
        "    def f(x=(old := int)): pass\n"
        '    return old("3")\n'
        "def use_kw_default():\n"
        "    def f(*, x=(old := int)): pass\n"
        '    return old("4")\n'
        "def use_decorator():\n"
        "    @(lambda fn, _=(old := int): fn)\n"
        "    def f(): pass\n"
        '    return old("6")\n'
        "def use_class_base():\n"
        "    class Sub((old := object)): pass\n"
        "    return old\n"
        "def use_lambda_default():\n"
        "    fn = lambda x=(old := int): x\n"
        '    return old("5")\n'
        "def use_annotation():\n"
        "    def f(x: (old := int)) -> (old2 := float): pass\n"
        '    return old("7")\n'
        "def use_class_kw():\n"
        "    class Sub(metaclass=(old := type)): pass\n"
        "    return old is type\n"
        "def use_if_nested_def():\n"
        "    if True:\n"
        "        def f(x=(old := int)): pass\n"
        '    return old("8")\n'
        "def use_nested_body_positive():\n"
        "    def f():\n"
        "        (old := int)\n"
        "        return old\n"
        "    return old()\n"
    )
    consumer_path.write_text(consumer_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    demo_uri = demo_path.resolve().as_uri()
    consumer_uri = consumer_path.resolve().as_uri()
    _get_repo_map(server, demo_uri)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=demo_uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )
    assert edit is not None
    applied = _apply_workspace_edit(
        edit,
        {demo_uri: demo_text, consumer_uri: consumer_text},
    )
    new_demo = applied[demo_uri]
    new_consumer = applied[consumer_uri]

    assert "def fresh(): return 1" in new_demo
    assert "from demo import fresh" in new_consumer
    assert '    return old("3")' in new_consumer
    assert '    return old("4")' in new_consumer
    assert '    return old("6")' in new_consumer
    assert "    return old\n" in new_consumer
    assert '    return old("5")' in new_consumer
    assert '    return old("7")' in new_consumer
    assert "    return old is type" in new_consumer
    assert '    return old("8")' in new_consumer
    assert "    return fresh()\n" in new_consumer

    run_dir = tmp_path / "run_ws1"
    run_dir.mkdir()
    (run_dir / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    _write_applied_and_run_python(
        run_dir,
        {"demo.py": new_demo, "consumer.py": new_consumer},
        (
            "import consumer\n"
            "assert consumer.use_default() == 3\n"
            "assert consumer.use_kw_default() == 4\n"
            "assert consumer.use_decorator() == 6\n"
            "assert consumer.use_class_base() is object\n"
            "assert consumer.use_lambda_default() == 5\n"
            "assert consumer.use_annotation() == 7\n"
            "assert consumer.use_class_kw() is True\n"
            "assert consumer.use_if_nested_def() == 8\n"
            "assert consumer.use_nested_body_positive() == 1\n"
        ),
    )

    ws_rebind = tmp_path / "ws_rebind"
    ws_rebind.mkdir()
    (ws_rebind / "pyproject.toml").write_text(
        "[project]\nname='rebind'\nversion='0.1.0'\n", "utf-8"
    )
    rebind_path = ws_rebind / "mod.py"
    rebind_path.write_text("def old(): return 1\ndef f(x=(old := int)): pass\n", encoding="utf-8")

    server_rebind = TensorGrepLSPServer("test", "v1")
    rebind_uri = rebind_path.resolve().as_uri()
    _get_repo_map(server_rebind, rebind_uri)
    rebind_edit = rename(
        server_rebind,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=rebind_uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )
    assert rebind_edit is None


def test_c2_f13_class_scoped_type_alias_preserves_class_namespace_py311_synthetic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeTypeVar(ast.AST):
        _fields = ("name", "bound")

    class _FakeTypeAlias(ast.stmt):
        _fields = ("name", "type_params", "value")

    monkeypatch.setattr(lsp_rename_python_scopes, "_TYPE_ALIAS_TYPE", (_FakeTypeAlias,))

    source = "\n".join([
        "from demo import old",  # 0
        "class C:",  # 1
        "    old = int",  # 2
        "    A = old",  # 3: C.A -> NOT collected
        "    B = (lambda: old)",  # 4: C.B lambda -> collected
        "class C2:",  # 5
        "    A = old",  # 6: forward binding C2.A -> NOT collected
        "    old = int",  # 7
        "class C3:",  # 8
        "    old = int",  # 9
        "    A_bound = old",  # 10: C3.A[T: old] bound -> NOT collected
        "class Outer:",  # 11
        "    old = int",  # 12
        "    class Inner:",  # 13
        "        A = old",  # 14: Inner.A skips Outer -> collected
        "class C6:",  # 15
        "    old = int",  # 16
        "    m_bound = old",  # 17: C6.m[T: old] bound -> NOT collected
        "    def m(self, x: old) -> old:",  # 18: x: old, -> old -> NOT collected
        "        return old()",  # 19: body old() -> collected
    ])
    tree = ast.parse(source)

    def _to_alias(stmt: ast.stmt, type_params: list[_FakeTypeVar] | None = None) -> _FakeTypeAlias:
        assert isinstance(stmt, ast.Assign)
        target = stmt.targets[0]
        assert isinstance(target, ast.Name)
        return _FakeTypeAlias(
            name=target,
            type_params=type_params or [],
            value=stmt.value,
            lineno=stmt.lineno,
            col_offset=stmt.col_offset,
        )

    c_cls, c2_cls, c3_cls, outer_cls, c6_cls = tree.body[1:6]
    assert isinstance(c_cls, ast.ClassDef)
    assert isinstance(c2_cls, ast.ClassDef)
    assert isinstance(c3_cls, ast.ClassDef)
    assert isinstance(outer_cls, ast.ClassDef)
    assert isinstance(c6_cls, ast.ClassDef)

    c_cls.body[1] = _to_alias(c_cls.body[1])
    c_cls.body[2] = _to_alias(c_cls.body[2])
    c2_cls.body[0] = _to_alias(c2_cls.body[0])

    c3_assign = c3_cls.body[1]
    assert isinstance(c3_assign, ast.Assign)
    c3_cls.body[1] = _FakeTypeAlias(
        name=ast.Name(id="A", ctx=ast.Store(), lineno=c3_assign.lineno, col_offset=4),
        type_params=[_FakeTypeVar(name="T", bound=c3_assign.value)],
        value=ast.Name(id="list", ctx=ast.Load(), lineno=c3_assign.lineno, col_offset=4),
        lineno=c3_assign.lineno,
        col_offset=c3_assign.col_offset,
    )

    inner_cls = outer_cls.body[1]
    assert isinstance(inner_cls, ast.ClassDef)
    inner_cls.body[0] = _to_alias(inner_cls.body[0])

    c6_bound_assign = c6_cls.body.pop(1)
    assert isinstance(c6_bound_assign, ast.Assign)
    c6_m = c6_cls.body[1]
    assert isinstance(c6_m, ast.FunctionDef)
    c6_m.type_params = [_FakeTypeVar(name="T", bound=c6_bound_assign.value)]  # type: ignore[attr-defined]

    tokens = lsp_rename_python._python_token_stream(source)
    assert tokens is not None
    lines = source.split("\n")
    name_tokens_by_line = lsp_rename_python._name_token_spans_by_line(tokens, "old")
    binding = lsp_rename_python_scopes._ModuleBindingState(
        import_spans={0: [(17, 20)]},
        target_bare_bound=True,
        disjoint_bare_bound=False,
        has_disjoint_wildcard=False,
        target_module_aliases=set(),
        target_dotted_modules=set(),
        disjoint_module_aliases=set(),
        ambiguous_module_aliases=set(),
    )
    collector = lsp_rename_python_scopes._ScopedPythonSpanCollector(
        lines=lines,
        tokens=tokens,
        name_tokens_by_line=name_tokens_by_line,
        symbol="old",
        is_target_file=False,
        binding=binding,
    )
    spans = collector.collect(tree)
    assert spans == {
        0: [(17, 20)],
        4: [(17, 20)],
        14: [(12, 15)],
        19: [(15, 18)],
    }


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 requires Python 3.12+")
def test_c2_f13_pep695_class_scoped_type_aliases_py312_plus(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    demo_path = ws / "demo.py"
    demo_text = "def old(): return 1\n"
    demo_path.write_text(demo_text, encoding="utf-8")

    consumer_path = ws / "consumer.py"
    consumer_text = (
        "from demo import old\n"
        "class C:\n"
        "    old = int\n"
        "    type A = old\n"
        "class C2:\n"
        "    type A = old\n"
        "    old = int\n"
        "class C3:\n"
        "    old = int\n"
        "    type A[T: old] = list[T]\n"
        "class C4:\n"
        "    old = int\n"
        "    class Inner:\n"
        "        type A = old\n"
        "class C5:\n"
        "    old = int\n"
        "    type A = (lambda: old)\n"
        "class C6:\n"
        "    old = int\n"
        "    def m[T: old](self, x: old) -> old:\n"
        "        return old()\n"
    )
    consumer_path.write_text(consumer_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    demo_uri = demo_path.resolve().as_uri()
    consumer_uri = consumer_path.resolve().as_uri()
    _get_repo_map(server, demo_uri)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=demo_uri),
            position=Position(line=0, character=4),
            new_name="fresh",
        ),
    )
    assert edit is not None
    applied = _apply_workspace_edit(edit, {demo_uri: demo_text, consumer_uri: consumer_text})
    new_demo = applied[demo_uri]
    new_consumer = applied[consumer_uri]

    assert "def fresh(): return 1" in new_demo
    assert "from demo import fresh" in new_consumer
    assert "    type A = old\n" in new_consumer
    assert "    type A[T: old] = list[T]\n" in new_consumer
    assert "        type A = fresh\n" in new_consumer
    assert "    type A = (lambda: fresh)\n" in new_consumer
    assert "    def m[T: old](self, x: old) -> old:\n" in new_consumer
    assert "        return fresh()\n" in new_consumer

    run_dir = tmp_path / "run_ws"
    run_dir.mkdir()
    (run_dir / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    _write_applied_and_run_python(
        run_dir,
        {"demo.py": new_demo, "consumer.py": new_consumer},
        (
            "import consumer, demo\n"
            "assert consumer.C.A.__value__ is int\n"
            "assert consumer.C2.A.__value__ is int\n"
            "assert consumer.C3.A.__type_params__[0].__bound__ is int\n"
            "assert consumer.C4.Inner.A.__value__ is demo.fresh\n"
            "assert consumer.C5.A.__value__() is demo.fresh\n"
            "assert consumer.C6.m.__annotations__ == {'x': int, 'return': int}\n"
            "assert consumer.C6().m(0) == demo.fresh()\n"
        ),
    )


def _rename_raw(
    tmp_path: Path,
    files: dict[str, str],
    at: tuple[str, int, int],
    new_name: str,
    *,
    language_id: str = "python",
) -> WorkspaceEdit | None:
    if language_id == "javascript":
        (tmp_path / "package.json").write_text('{"name": "demo", "version": "0.1.0"}\n', "utf-8")
    elif language_id == "rust":
        (tmp_path / "Cargo.toml").write_text(
            '[package]\nname = "demo"\nversion = "0.1.0"\n', "utf-8"
        )
    else:
        (tmp_path / "pyproject.toml").write_text(
            "[project]\nname='demo'\nversion='0.1.0'\n", "utf-8"
        )
    paths = {name: tmp_path / name for name in files}
    for name, text in files.items():
        paths[name].parent.mkdir(parents=True, exist_ok=True)
        paths[name].write_text(text, encoding="utf-8")
    server = TensorGrepLSPServer("test", "v1")
    uris: dict[str, str] = {}
    for name, path in paths.items():
        uri = path.resolve().as_uri()
        did_open(
            server,
            DidOpenTextDocumentParams(
                text_document=TextDocumentItem(
                    uri=uri,
                    language_id=language_id,
                    version=1,
                    text=path.read_text(encoding="utf-8"),
                )
            ),
        )
        uris[name] = uri
    target_name, line, character = at
    return rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uris[target_name]),
            position=Position(line=line, character=character),
            new_name=new_name,
        ),
    )


def _rename(
    tmp_path: Path,
    files: dict[str, str],
    at: tuple[str, int, int],
    new_name: str,
    *,
    language_id: str = "python",
) -> dict[str, str]:
    edit = _rename_raw(tmp_path, files, at, new_name, language_id=language_id)
    assert edit is not None
    uris = {name: (tmp_path / name).resolve().as_uri() for name in files}
    applied = _apply_workspace_edit(edit, {uris[name]: text for name, text in files.items()})
    return {name: applied[uris[name]] for name in files}


@pytest.mark.parametrize(
    ("case_name", "files", "at", "new_name"),
    [
        (
            "param_capture",
            {"mod.py": "def old(): return 1\ndef use(fresh): return old()\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "later_local_assignment",
            {
                "mod.py": (
                    "def old(): return 1\n"
                    "def use():\n"
                    "    x = old()\n"
                    "    fresh = 2\n"
                    "    return x + fresh\n"
                )
            },
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "enclosing_closure",
            {
                "mod.py": (
                    "def old(): return 1\n"
                    "def outer(fresh):\n"
                    "    def inner(): return old()\n"
                    "    return inner()\n"
                )
            },
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "comprehension_target",
            {"mod.py": "def old(): return 1\nxs = [old() for fresh in [1]]\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "same_module_collision",
            {"mod.py": "def old(): return 1\ndef fresh(): return 2\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "same_module_conditional_collision",
            {"mod.py": "FLAG = True\ndef old(): return 1\nif FLAG:\n    fresh = 2\n"},
            ("mod.py", 1, 4),
            "fresh",
        ),
        (
            "same_module_global_declaration",
            {"mod.py": "def old(): return 1\ndef f():\n    global fresh\n    fresh = 2\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "consumer_module_collision",
            {
                "demo.py": "def old(): return 1\n",
                "consumer.py": "from demo import old\nfresh = 9\nval = old()\n",
            },
            ("demo.py", 0, 4),
            "fresh",
        ),
        (
            "builtin_reverse_capture",
            {"mod.py": "def old(x): return len(x)\n"},
            ("mod.py", 0, 4),
            "len",
        ),
        (
            "class_body_unconditional_capture",
            {"mod.py": "def old(): return 1\nclass C:\n    fresh = 1\n    x = old()\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "class_body_conditional_capture",
            {
                "mod.py": (
                    "def old(): return 1\n"
                    "class C:\n"
                    "    if True:\n"
                    "        fresh = 1\n"
                    "    x = old()\n"
                )
            },
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "invalid_keyword",
            {"mod.py": "def old(): return 1\n"},
            ("mod.py", 0, 4),
            "class",
        ),
        (
            "invalid_digit_prefix",
            {"mod.py": "def old(): return 1\n"},
            ("mod.py", 0, 4),
            "123bad",
        ),
        (
            "invalid_empty",
            {"mod.py": "def old(): return 1\n"},
            ("mod.py", 0, 4),
            "",
        ),
    ],
)
def test_c2_f7_rejects_destination_capture_collisions_reverse_capture_and_invalid_names(
    tmp_path: Path,
    case_name: str,
    files: dict[str, str],
    at: tuple[str, int, int],
    new_name: str,
) -> None:
    ws = tmp_path / case_name
    ws.mkdir()
    assert _rename_raw(ws, files, at, new_name) is None


def test_c2_f7_allows_safe_positive_controls(tmp_path: Path) -> None:
    controls: list[tuple[str, dict[str, str], tuple[str, int, int], str]] = [
        (
            "aliased_import_with_local_fresh",
            {
                "service.py": "def old(): return 1\n",
                "consumer.py": "from service import old as make_inv\ndef use(fresh): return make_inv()\n",
            },
            ("service.py", 0, 4),
            "fresh",
        ),
        (
            "module_qualified_attr",
            {
                "demo.py": "def old(): return 1\n",
                "consumer.py": "import demo as d\ndef use(fresh): return d.old()\n",
            },
            ("demo.py", 0, 4),
            "fresh",
        ),
        (
            "unrelated_function_param",
            {"mod.py": "def old(): return 1\ndef other(fresh): return fresh + 1\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "attribute_access_new_name",
            {"mod.py": "def old(): return 1\ndef use(obj): return obj.fresh + old()\n"},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "unrelated_conditional_class_body",
            {"mod.py": ("def old(): return 1\nclass D:\n    if True:\n        fresh = 1\n")},
            ("mod.py", 0, 4),
            "fresh",
        ),
        (
            "same_name_noop",
            {"mod.py": "def old(): return 1\n"},
            ("mod.py", 0, 4),
            "old",
        ),
    ]
    for case_name, files, at, new_name in controls:
        ws = tmp_path / case_name
        ws.mkdir()
        assert _rename_raw(ws, files, at, new_name) is not None, case_name


def _apply_and_verify_python(
    tmp_path: Path,
    files: dict[str, str],
    at: tuple[str, int, int],
    new_name: str,
    check_code: str,
) -> dict[str, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\nversion='0.1.0'\n", "utf-8")
    paths = {name: tmp_path / name for name in files}
    for name, text in files.items():
        paths[name].parent.mkdir(parents=True, exist_ok=True)
        paths[name].write_text(text, encoding="utf-8")
    server = TensorGrepLSPServer("test", "v1")
    uris: dict[str, str] = {}
    for name, path in paths.items():
        uri = path.resolve().as_uri()
        did_open(
            server,
            DidOpenTextDocumentParams(
                text_document=TextDocumentItem(
                    uri=uri,
                    language_id="python",
                    version=1,
                    text=path.read_text(encoding="utf-8"),
                )
            ),
        )
        uris[name] = uri
    target_name, line, character = at
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uris[target_name]),
            position=Position(line=line, character=character),
            new_name=new_name,
        ),
    )
    assert edit is not None, f"expected WorkspaceEdit for {at} in {tmp_path.name}"
    applied_uris = _apply_workspace_edit(edit, {uris[name]: text for name, text in files.items()})
    applied = {name: applied_uris[uris[name]] for name in files}
    run_dir = tmp_path.parent / f"{tmp_path.name}_run"
    run_dir.mkdir(exist_ok=True)
    _write_applied_and_run_python(run_dir, applied, check_code)
    return applied


def test_c2_f8_updates_transitive_reexports_and_package_init_consumers(tmp_path: Path) -> None:
    chain_files = {
        "demo.py": "def old(): return 1\n",
        "b.py": "from demo import old\n",
        "c.py": "from b import old\n",
        "consumer.py": "from c import old\nval = old()\n",
        "b_consumer.py": "from b import old\nval = old()\n",
        "attr_consumer.py": "import b\nval = b.old()\n",
        "other.py": "old = lambda: 99\n",
        "other_consumer.py": "from other import old\nval = old()\n",
    }
    chain_check = (
        "import demo, b, c, consumer, b_consumer, attr_consumer, other_consumer\n"
        "assert demo.fresh() == 1\n"
        "assert not hasattr(demo, 'old')\n"
        "assert b.fresh() == 1 and not hasattr(b, 'old')\n"
        "assert c.fresh() == 1 and not hasattr(c, 'old')\n"
        "assert consumer.val == 1\n"
        "assert b_consumer.val == 1\n"
        "assert attr_consumer.val == 1\n"
        "assert other_consumer.val == 99\n"
    )
    applied_chain = _apply_and_verify_python(
        tmp_path / "chain_def",
        chain_files,
        ("demo.py", 0, 4),
        "fresh",
        chain_check,
    )
    assert applied_chain["other.py"] == chain_files["other.py"]
    assert applied_chain["other_consumer.py"] == chain_files["other_consumer.py"]

    # Cursor initiated on `old()` inside transitive consumer.py.
    _apply_and_verify_python(
        tmp_path / "chain_cursor",
        chain_files,
        ("consumer.py", 1, 6),
        "fresh",
        chain_check,
    )

    pkg_files = {
        "pkg/__init__.py": "from .impl import old\n",
        "pkg/impl.py": "def old(): return 2\n",
        "consumer.py": "from pkg import old\nval = old()\n",
        "attr_consumer.py": "import pkg\nval = pkg.old()\n",
    }
    pkg_check = (
        "import pkg, consumer, attr_consumer\n"
        "assert pkg.fresh() == 2 and not hasattr(pkg, 'old')\n"
        "assert consumer.val == 2\n"
        "assert attr_consumer.val == 2\n"
    )
    _apply_and_verify_python(
        tmp_path / "pkg_def", pkg_files, ("pkg/impl.py", 0, 4), "fresh", pkg_check
    )
    _apply_and_verify_python(
        tmp_path / "pkg_cursor", pkg_files, ("consumer.py", 1, 6), "fresh", pkg_check
    )

    wildcard_files = {
        "demo.py": "def old(): return 3\n",
        "b.py": "from demo import *\n",
        "consumer.py": "from b import old\nval = old()\n",
        "attr_consumer.py": "import b\nval = b.old()\n",
    }
    _apply_and_verify_python(
        tmp_path / "wildcard",
        wildcard_files,
        ("demo.py", 0, 4),
        "fresh",
        (
            "import b, consumer, attr_consumer\n"
            "assert b.fresh() == 3 and not hasattr(b, 'old')\n"
            "assert consumer.val == 3\n"
            "assert attr_consumer.val == 3\n"
        ),
    )

    cycle_files = {
        "demo.py": "def old(): return 4\n",
        "b.py": "from demo import old\nfrom c import *\n",
        "c.py": "from b import *\n",
        "consumer.py": "from c import old\nval = old()\n",
    }
    _apply_and_verify_python(
        tmp_path / "cycle",
        cycle_files,
        ("demo.py", 0, 4),
        "fresh",
        (
            "import b, c, consumer\n"
            "assert b.fresh() == 4 and c.fresh() == 4\n"
            "assert consumer.val == 4\n"
        ),
    )


def test_c2_f8_preserves_aliased_reexport_and_fails_closed_on_conditional_or_dunder_all(
    tmp_path: Path,
) -> None:
    alias_files = {
        "demo.py": "def old(): return 5\n",
        "b.py": "from demo import old as pub\n",
        "consumer.py": "from b import pub\nval = pub()\n",
    }
    applied_alias = _apply_and_verify_python(
        tmp_path / "aliased",
        alias_files,
        ("demo.py", 0, 4),
        "fresh",
        "import b, consumer\nassert b.pub() == 5\nassert consumer.val == 5\n",
    )
    assert applied_alias["b.py"] == "from demo import fresh as pub\n"
    assert applied_alias["consumer.py"] == alias_files["consumer.py"]

    fail_closed_cases: list[tuple[str, dict[str, str]]] = [
        (
            "conditional_reexport_from",
            {
                "demo.py": "def old(): return 1\n",
                "b.py": "if True:\n    from demo import old\n",
                "consumer.py": "from b import old\nval = old()\n",
            },
        ),
        (
            "conditional_reexport_attr",
            {
                "demo.py": "def old(): return 1\n",
                "b.py": "if True:\n    from demo import old\n",
                "consumer.py": "import b\nval = b.old()\n",
            },
        ),
        (
            "conditional_wildcard_reexport",
            {
                "demo.py": "def old(): return 1\n",
                "b.py": "if True:\n    from demo import *\n",
                "consumer.py": "from b import old\nval = old()\n",
            },
        ),
        (
            "dunder_all_in_demo",
            {
                "demo.py": '__all__ = ["old"]\ndef old(): return 1\n',
                "consumer.py": "from demo import old\nval = old()\n",
            },
        ),
        (
            "dunder_all_in_reexporter",
            {
                "demo.py": "def old(): return 1\n",
                "b.py": 'from demo import old\n__all__ = ["old"]\n',
                "consumer.py": "from b import old\nval = old()\n",
            },
        ),
        (
            "intermediate_destination_collision",
            {
                "demo.py": "def old(): return 1\n",
                "b.py": "from demo import old\nfresh = 1\n",
                "consumer.py": "from b import old\nval = old()\n",
            },
        ),
    ]
    for case_name, files in fail_closed_cases:
        ws = tmp_path / case_name
        ws.mkdir()
        assert (
            _rename_raw(
                ws,
                files,
                ("demo.py", 0, 4) if "dunder_all_in_demo" not in case_name else ("demo.py", 1, 4),
                "fresh",
            )
            is None
        ), case_name


def test_c2_f9_js_rename_preserves_member_properties_and_object_keys(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_rust")

    repro = "function old(){return 1;} old(); obj.old();"
    spans = lsp_rename_spans.extract_verified_file_symbol_spans(
        repro,
        "app.js",
        "old",
        [{"line": 1, "kind": "function"}],
    )
    assert spans == {0: [(9, 12), (26, 29)]}

    ws_repro = tmp_path / "js_repro"
    ws_repro.mkdir()
    out_repro = _rename(
        ws_repro,
        {"app.js": repro},
        ("app.js", 0, 9),
        "fresh",
        language_id="javascript",
    )
    assert out_repro["app.js"] == "function fresh(){return 1;} fresh(); obj.old();"

    js_lines = "function old() { return 1; }\nold();\nobj.old();\nconst o = { old: 1 };\n"
    ws_lines = tmp_path / "js_lines"
    ws_lines.mkdir()
    out_lines = _rename(
        ws_lines,
        {"app.js": js_lines},
        ("app.js", 0, 9),
        "fresh",
        language_id="javascript",
    )
    assert out_lines["app.js"] == (
        "function fresh() { return 1; }\nfresh();\nobj.old();\nconst o = { old: 1 };\n"
    )

    rs_src = "fn old() -> i32 { 1 }\nfn main() { old(); s.old(); }\n"
    ws_rs = tmp_path / "rs_single"
    ws_rs.mkdir()
    out_rs = _rename(
        ws_rs,
        {"main.rs": rs_src},
        ("main.rs", 0, 3),
        "fresh",
        language_id="rust",
    )
    assert out_rs["main.rs"] == "fn fresh() -> i32 { 1 }\nfn main() { fresh(); s.old(); }\n"


def test_c2_f9_non_python_rename_fails_closed_on_ambiguous_constructs_and_member_cursor(
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_rust")

    cases: list[tuple[str, dict[str, str], tuple[str, int, int], str, str]] = [
        (
            "member_cursor",
            {"app.js": "function old(){return 1;}\nold();\nobj.old();\n"},
            ("app.js", 2, 4),
            "fresh",
            "javascript",
        ),
        (
            "shorthand_object_literal",
            {"app.js": "function old(){return 1;}\nconst o = { old };\n"},
            ("app.js", 0, 9),
            "fresh",
            "javascript",
        ),
        (
            "shorthand_destructuring",
            {"app.js": "function old(){return 1;}\nconst { old } = x;\n"},
            ("app.js", 0, 9),
            "fresh",
            "javascript",
        ),
        (
            "globalthis_property",
            {"app.js": "function old(){return 1;}\nglobalThis.old();\n"},
            ("app.js", 0, 9),
            "fresh",
            "javascript",
        ),
        (
            "param_shadowing",
            {"app.js": "function old(){return 1;}\nfunction use(old) { return old(); }\n"},
            ("app.js", 0, 9),
            "fresh",
            "javascript",
        ),
        (
            "destination_collision",
            {"app.js": "function old(){return 1;}\nfunction use(fresh) { return old(); }\n"},
            ("app.js", 0, 9),
            "fresh",
            "javascript",
        ),
        (
            "cross_file_js",
            {
                "a.js": "export function old(){return 1;}\n",
                "b.js": 'import { old } from "./a"; old();\n',
            },
            ("a.js", 0, 16),
            "fresh",
            "javascript",
        ),
        (
            "rust_scoped_identifier",
            {"main.rs": "fn old() -> i32 { 1 }\nfn main() { mod_a::old(); }\n"},
            ("main.rs", 0, 3),
            "fresh",
            "rust",
        ),
    ]
    for case_name, files, at, new_name, language_id in cases:
        ws = tmp_path / case_name
        ws.mkdir()
        assert _rename_raw(ws, files, at, new_name, language_id=language_id) is None, case_name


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
