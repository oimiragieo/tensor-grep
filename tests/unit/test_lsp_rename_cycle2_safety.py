"""Cycle 2 safety regression tests for native LSP rename."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    Position,
    RenameParams,
    TextDocumentEdit,
    TextDocumentIdentifier,
)

from tensor_grep.cli import lsp_rename_spans
from tensor_grep.cli.lsp_server import TensorGrepLSPServer, _get_repo_map, rename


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
