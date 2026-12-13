"""Cycle 3 regression tests for LSP line-boundary splitting and buffer normalization (C3-F26)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DefinitionParams,
    DidChangeTextDocumentParams,
    DidOpenTextDocumentParams,
    Position,
    PrepareRenameParams,
    PrepareRenamePlaceholder,
    ReferenceContext,
    ReferenceParams,
    RenameParams,
    TextDocumentContentChangePartial,
    TextDocumentEdit,
    TextDocumentIdentifier,
    TextDocumentItem,
    VersionedTextDocumentIdentifier,
    WorkspaceEdit,
)

from tensor_grep.cli import lsp_rename_spans
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    _position_to_offset,
    _word_cp_span_at_position,
    _word_range_at_position,
    definition,
    did_change,
    did_open,
    prepare_rename,
    references,
    rename,
)


def _apply_workspace_edit_with_offsets(
    server: TensorGrepLSPServer,
    edit: WorkspaceEdit,
    originals: dict[str, str],
) -> dict[str, str]:
    results = dict(originals)
    for change in edit.document_changes or []:
        assert isinstance(change, TextDocumentEdit)
        uri = change.text_document.uri
        text = results[uri]
        ordered_edits = sorted(
            change.edits,
            key=lambda e: (e.range.start.line, e.range.start.character),
            reverse=True,
        )
        for current in ordered_edits:
            start = _position_to_offset(server, text, current.range.start)
            end = _position_to_offset(server, text, current.range.end)
            text = text[:start] + current.new_text + text[end:]
        results[uri] = text
    return results


def _setup_open_module(
    tmp_path: Path,
    source: str,
    *,
    filename: str = "mod.py",
) -> tuple[TensorGrepLSPServer, Path, str]:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n",
        encoding="utf-8",
    )
    mod_path = tmp_path / filename
    mod_path.write_bytes(source.encode("utf-8"))
    server = TensorGrepLSPServer("test", "v1")
    uri = mod_path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(
                uri=uri,
                language_id="python",
                version=1,
                text=source,
            )
        ),
    )
    return server, mod_path, uri


@pytest.mark.parametrize(
    ("source", "target_line"),
    [
        ("# line\fextra\ndef widget(): pass\n", 1),
        ("# line\vextra\ndef widget(): pass\n", 1),
        ("# line\u2028extra\ndef widget(): pass\n", 1),
        ("# line\u2029extra\ndef widget(): pass\n", 1),
        ("# line\x85extra\ndef widget(): pass\n", 1),
        ("# a\r\n# b\rdef widget(): pass\n", 2),
    ],
)
def test_c3_f26_lsp_line_boundaries_ignore_form_feed_vtab_and_unicode_separators(
    tmp_path: Path,
    source: str,
    target_line: int,
) -> None:
    server, _mod_path, uri = _setup_open_module(tmp_path, source)
    cursor = Position(line=target_line, character=4)

    word_range = _word_range_at_position(source, cursor, server)
    assert word_range is not None
    symbol, resolved_range = word_range
    assert symbol == "widget"
    assert resolved_range.start == Position(line=target_line, character=4)
    assert resolved_range.end == Position(line=target_line, character=10)

    defs = definition(
        server,
        DefinitionParams(text_document=TextDocumentIdentifier(uri=uri), position=cursor),
    )
    assert len(defs) == 1
    assert defs[0].uri == uri
    assert defs[0].range.start.line == target_line

    prepared = prepare_rename(
        server,
        PrepareRenameParams(text_document=TextDocumentIdentifier(uri=uri), position=cursor),
    )
    assert isinstance(prepared, PrepareRenamePlaceholder)
    assert prepared.placeholder == "widget"
    assert prepared.range.start == Position(line=target_line, character=4)
    assert prepared.range.end == Position(line=target_line, character=10)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=cursor,
            new_name="renewed",
        ),
    )
    assert edit is not None
    updated = _apply_workspace_edit_with_offsets(server, edit, {uri: source})[uri]
    assert updated == source.replace("def widget(): pass", "def renewed(): pass")


def test_c3_f26_open_buffer_cr_and_crlf_line_endings_align_with_did_change_and_rename(
    tmp_path: Path,
) -> None:
    initial_source = "# first\r\n# second\rdef widget(): pass\r\nres = widget()\n"
    server, _mod_path, uri = _setup_open_module(tmp_path, initial_source)

    did_change(
        server,
        DidChangeTextDocumentParams(
            text_document=VersionedTextDocumentIdentifier(uri=uri, version=2),
            content_changes=[
                TextDocumentContentChangePartial(
                    range=_word_range_at_position(
                        initial_source, Position(line=2, character=14), server
                    )[1],  # type: ignore[index]
                    text="return 1",
                )
            ],
        ),
    )
    edited_source = server.documents_cache[uri]
    assert edited_source == "# first\r\n# second\rdef widget(): return 1\r\nres = widget()\n"

    cursor = Position(line=2, character=4)
    refs = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=cursor,
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert any(loc.uri == uri and loc.range.start.line == 3 for loc in refs)

    prepared = prepare_rename(
        server,
        PrepareRenameParams(text_document=TextDocumentIdentifier(uri=uri), position=cursor),
    )
    assert isinstance(prepared, PrepareRenamePlaceholder)
    assert prepared.placeholder == "widget"
    assert prepared.range.start == Position(line=2, character=4)
    assert prepared.range.end == Position(line=2, character=10)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=cursor,
            new_name="renewed",
        ),
    )
    assert edit is not None
    assert edit.document_changes is not None and len(edit.document_changes) == 1
    doc_change = edit.document_changes[0]
    assert isinstance(doc_change, TextDocumentEdit)
    assert [
        (e.range.start.line, e.range.start.character, e.range.end.character)
        for e in doc_change.edits
    ] == [
        (2, 4, 10),
        (3, 6, 12),
    ]
    updated = _apply_workspace_edit_with_offsets(server, edit, {uri: edited_source})[uri]
    assert updated == "# first\r\n# second\rdef renewed(): return 1\r\nres = renewed()\n"


def test_c3_f26_positive_control_lf_only_empty_and_lone_surrogate_fail_closed(
    tmp_path: Path,
) -> None:
    assert _word_cp_span_at_position("", Position(line=0, character=0)) is None
    assert _word_cp_span_at_position("a\n", Position(line=1, character=0)) is None

    source = "# standard\ndef widget(): pass\nres = widget()\n"
    server, mod_path, uri = _setup_open_module(tmp_path, source)
    cursor = Position(line=1, character=4)

    prepared = prepare_rename(
        server,
        PrepareRenameParams(text_document=TextDocumentIdentifier(uri=uri), position=cursor),
    )
    assert isinstance(prepared, PrepareRenamePlaceholder)
    assert prepared.placeholder == "widget"
    assert prepared.range.start == Position(line=1, character=4)
    assert prepared.range.end == Position(line=1, character=10)

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=cursor,
            new_name="renewed",
        ),
    )
    assert edit is not None
    updated = _apply_workspace_edit_with_offsets(server, edit, {uri: source})[uri]
    assert updated == "# standard\ndef renewed(): pass\nres = renewed()\n"

    buffers = lsp_rename_spans.collect_open_buffers(
        [(uri, "# lone\r\nsurrogate \ud800\n")],
        lambda raw: mod_path,
        tmp_path,
    )
    doc = next(iter(buffers.values()))
    assert doc.raw_bytes is None
    assert not lsp_rename_spans._consume_doc_budget(
        doc.text, file_limit=1024, remaining_bytes=[1024], raw_bytes=doc.raw_bytes
    )
