"""Cycle 3 regression tests for LSP line-boundary splitting and buffer normalization (C3-F26)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    ClientCapabilities,
    DefinitionParams,
    DidChangeTextDocumentParams,
    DidOpenTextDocumentParams,
    DocumentSymbolParams,
    GeneralClientCapabilities,
    InitializeParams,
    InitializeResult,
    Position,
    PositionEncodingKind,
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
    WorkspaceSymbolParams,
)

from tensor_grep.cli import lsp_external_provider as external_provider_module
from tensor_grep.cli import lsp_rename_spans
from tensor_grep.cli import lsp_server as lsp_module
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    _position_to_offset,
    _word_cp_span_at_position,
    _word_range_at_position,
    definition,
    did_change,
    did_open,
    document_symbol,
    initialize,
    prepare_rename,
    references,
    rename,
    workspace_symbol,
)


def _apply_workspace_edit_with_offsets(
    server: TensorGrepLSPServer,
    edit: WorkspaceEdit,
    originals: dict[str, str],
) -> dict[str, str]:
    results = dict(originals)
    if edit.changes:
        for uri, edits in edit.changes.items():
            text = results[uri]
            ordered_edits = sorted(
                edits,
                key=lambda e: (e.range.start.line, e.range.start.character),
                reverse=True,
            )
            for current in ordered_edits:
                start = _position_to_offset(server, text, current.range.start)
                end = _position_to_offset(server, text, current.range.end)
                text = text[:start] + current.new_text + text[end:]
            results[uri] = text
    for change in edit.document_changes or []:
        if not isinstance(change, TextDocumentEdit):
            continue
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


def _negotiate_server_encoding(
    server: TensorGrepLSPServer,
    position_encodings: list[PositionEncodingKind],
) -> None:
    server.feature(lsp_module.INITIALIZE)(initialize)
    params = InitializeParams(
        capabilities=ClientCapabilities(
            general=GeneralClientCapabilities(position_encodings=position_encodings)
        ),
        process_id=None,
        root_uri=None,
    )
    gen = server.protocol.lsp_initialize(params)
    send_value = None
    while True:
        try:
            handler, args, kwargs = gen.send(send_value)
        except StopIteration as stop:
            result: InitializeResult = stop.value
            assert result.capabilities.position_encoding == position_encodings[0].value
            return
        send_value = handler(*(args or ()), **(kwargs or {}))


@pytest.mark.parametrize(
    ("advertised_capabilities", "expected_provider_col", "expected_provider_end"),
    [
        pytest.param({"positionEncoding": "utf-16"}, 9, 15, id="explicit_utf16"),
        pytest.param({"positionEncoding": "utf-32"}, 8, 14, id="explicit_utf32"),
        pytest.param({}, 9, 15, id="absent_defaults_utf16"),
    ],
)
def test_c3_f6_external_rename_definition_and_references_translate_utf8_editor_with_utf16_and_utf32_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    advertised_capabilities: dict[str, object],
    expected_provider_col: int,
    expected_provider_end: int,
) -> None:
    source = 's="é😀"; widget()\ndef widget():\n    return 1\n'
    server, _mod_path, uri = _setup_open_module(tmp_path, source)
    _negotiate_server_encoding(server, [PositionEncodingKind.Utf8])
    assert server._position_encoding == "utf-8"
    server.provider_mode = "lsp"

    outgoing_positions: list[tuple[str, dict[str, int]]] = []
    rename_mode = {"shape": "changes"}

    class _FakeProviderClient:
        def __init__(self) -> None:
            self.capabilities = dict(advertised_capabilities)

        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            if "position" in params:
                outgoing_positions.append((method, dict(params["position"])))  # type: ignore[arg-type]
            if method == "textDocument/definition":
                return {
                    "uri": uri,
                    "range": {
                        "start": {"line": 0, "character": expected_provider_col},
                        "end": {"line": 0, "character": expected_provider_end},
                    },
                }
            if method == "textDocument/references":
                return [
                    {
                        "uri": uri,
                        "range": {
                            "start": {"line": 0, "character": expected_provider_col},
                            "end": {"line": 0, "character": expected_provider_end},
                        },
                    },
                    {
                        "uri": uri,
                        "range": {
                            "start": {"line": 1, "character": 4},
                            "end": {"line": 1, "character": 10},
                        },
                    },
                ]
            if method == "textDocument/documentSymbol":
                return [
                    {
                        "name": "outer",
                        "kind": "function",
                        "range": {
                            "start": {"line": 0, "character": expected_provider_col},
                            "end": {"line": 1, "character": 10},
                        },
                        "selectionRange": {
                            "start": {"line": 0, "character": expected_provider_col},
                            "end": {"line": 0, "character": expected_provider_end},
                        },
                        "children": [
                            {
                                "name": "inner_widget",
                                "kind": "variable",
                                "range": {
                                    "start": {"line": 0, "character": expected_provider_col},
                                    "end": {"line": 0, "character": expected_provider_end},
                                },
                                "selectionRange": {
                                    "start": {"line": 0, "character": expected_provider_col},
                                    "end": {"line": 0, "character": expected_provider_end},
                                },
                            }
                        ],
                    }
                ]
            if method == "workspace/symbol":
                return [
                    {
                        "name": "widget",
                        "kind": "function",
                        "location": {
                            "uri": uri,
                            "range": {
                                "start": {"line": 0, "character": expected_provider_col},
                                "end": {"line": 0, "character": expected_provider_end},
                            },
                        },
                    }
                ]
            if method == "textDocument/rename":
                edit_0 = {
                    "range": {
                        "start": {"line": 0, "character": expected_provider_col},
                        "end": {"line": 0, "character": expected_provider_end},
                    },
                    "newText": "renewed",
                }
                edit_1 = {
                    "range": {
                        "start": {"line": 1, "character": 4},
                        "end": {"line": 1, "character": 10},
                    },
                    "newText": "renewed",
                }
                if rename_mode["shape"] == "changes":
                    return {"changes": {uri: [edit_0, edit_1]}}
                created_uri = (tmp_path / "created_helper.py").resolve().as_uri()
                return {
                    "documentChanges": [
                        {"kind": "create", "uri": created_uri},
                        {
                            "textDocument": {"uri": uri, "version": None},
                            "edits": [edit_0, edit_1],
                        },
                    ]
                }
            raise AssertionError(method)

    monkeypatch.setattr(
        lsp_module,
        "_external_client_for_uri",
        lambda ls, target_uri, **kwargs: _FakeProviderClient(),
    )

    editor_cursor = Position(line=0, character=12)
    defs = definition(
        server,
        DefinitionParams(text_document=TextDocumentIdentifier(uri=uri), position=editor_cursor),
    )
    assert len(defs) == 1
    assert defs[0].range.start == Position(line=0, character=12)
    assert defs[0].range.end == Position(line=0, character=18)

    refs = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=editor_cursor,
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert len(refs) == 2
    assert refs[0].range.start == Position(line=0, character=12)
    assert refs[0].range.end == Position(line=0, character=18)

    doc_syms = document_symbol(
        server,
        DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=uri)),
    )
    assert len(doc_syms) == 1
    assert doc_syms[0].selection_range.start == Position(line=0, character=12)
    assert doc_syms[0].selection_range.end == Position(line=0, character=18)
    assert doc_syms[0].children is not None and len(doc_syms[0].children) == 1
    assert doc_syms[0].children[0].range.start == Position(line=0, character=12)
    assert doc_syms[0].children[0].range.end == Position(line=0, character=18)

    ws_syms = workspace_symbol(server, WorkspaceSymbolParams(query="widget"))
    assert len(ws_syms) == 1
    assert ws_syms[0].location.range.start == Position(line=0, character=12)
    assert ws_syms[0].location.range.end == Position(line=0, character=18)

    rename_mode["shape"] = "changes"
    edit_changes = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=editor_cursor,
            new_name="renewed",
        ),
    )
    assert edit_changes is not None
    assert edit_changes.changes is not None
    assert edit_changes.changes[uri][0].range.start == Position(line=0, character=12)
    assert edit_changes.changes[uri][0].range.end == Position(line=0, character=18)
    assert _apply_workspace_edit_with_offsets(server, edit_changes, {uri: source})[uri] == (
        's="é😀"; renewed()\ndef renewed():\n    return 1\n'
    )

    rename_mode["shape"] = "documentChanges"
    edit_doc_changes = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=editor_cursor,
            new_name="renewed",
        ),
    )
    assert edit_doc_changes is not None
    assert edit_doc_changes.document_changes is not None
    assert getattr(edit_doc_changes.document_changes[0], "kind", None) == "create"
    doc_edit = edit_doc_changes.document_changes[1]
    assert isinstance(doc_edit, TextDocumentEdit)
    assert doc_edit.edits[0].range.start == Position(line=0, character=12)
    assert doc_edit.edits[0].range.end == Position(line=0, character=18)
    assert _apply_workspace_edit_with_offsets(server, edit_doc_changes, {uri: source})[uri] == (
        's="é😀"; renewed()\ndef renewed():\n    return 1\n'
    )

    assert outgoing_positions == [
        ("textDocument/definition", {"line": 0, "character": expected_provider_col}),
        ("textDocument/references", {"line": 0, "character": expected_provider_col}),
        ("textDocument/rename", {"line": 0, "character": expected_provider_col}),
        ("textDocument/rename", {"line": 0, "character": expected_provider_col}),
    ]


def test_c3_f6_external_provider_unknown_encoding_or_unconvertible_edit_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = 's="é😀"; widget()\ndef widget():\n    return 1\n'
    server, _mod_path, uri = _setup_open_module(tmp_path, source)
    _negotiate_server_encoding(server, [PositionEncodingKind.Utf8])
    server.provider_mode = "lsp"

    unknown_requests: list[str] = []

    class _UnknownEncodingClient:
        position_encoding = "utf-7"

        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            unknown_requests.append(method)
            return {}

    monkeypatch.setattr(
        lsp_module,
        "_external_client_for_uri",
        lambda ls, target_uri, **kwargs: _UnknownEncodingClient(),
    )
    editor_cursor = Position(line=0, character=12)
    assert (
        rename(
            server,
            RenameParams(
                text_document=TextDocumentIdentifier(uri=uri),
                position=editor_cursor,
                new_name="renewed",
            ),
        )
        is None
    )
    assert unknown_requests == []

    # Invalid provider edits (mid-surrogate-pair UTF-16 column, out-of-range line, missing file)
    bad_payloads: list[dict[str, object]] = [
        {
            "changes": {
                uri: [
                    {
                        "range": {
                            "start": {"line": 0, "character": 5},
                            "end": {"line": 0, "character": 15},
                        },
                        "newText": "renewed",
                    }
                ]
            }
        },
        {
            "changes": {
                uri: [
                    {
                        "range": {
                            "start": {"line": 99, "character": 0},
                            "end": {"line": 99, "character": 5},
                        },
                        "newText": "renewed",
                    }
                ]
            }
        },
        {
            "changes": {
                (tmp_path / "does_not_exist.py").resolve().as_uri(): [
                    {
                        "range": {
                            "start": {"line": 0, "character": 0},
                            "end": {"line": 0, "character": 1},
                        },
                        "newText": "renewed",
                    }
                ]
            }
        },
    ]

    for payload in bad_payloads:

        class _BadEditClient:
            position_encoding = "utf-16"

            def ensure_document(self, **kwargs: object) -> None:
                return None

            def request(
                self, method: str, params: dict[str, object], _p: object = payload
            ) -> object:
                assert method == "textDocument/rename"
                return _p

        monkeypatch.setattr(
            lsp_module,
            "_external_client_for_uri",
            lambda ls, target_uri, _c=_BadEditClient(), **kwargs: _c,
        )
        assert (
            rename(
                server,
                RenameParams(
                    text_document=TextDocumentIdentifier(uri=uri),
                    position=editor_cursor,
                    new_name="renewed",
                ),
            )
            is None
        )


def test_c3_f6_external_client_initialize_advertises_position_encodings_and_records_provider_choice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        external_provider_module,
        "_provider_command",
        lambda _language: ["fake-lsp", "--stdio"],
    )
    monkeypatch.setattr(
        external_provider_module,
        "direct_managed_node_command",
        lambda cmd, root=None: None,
    )
    monkeypatch.setattr(
        external_provider_module,
        "wrap_windows_batch_command",
        lambda cmd: list(cmd),
    )

    class _DummyProcess:
        stdin = None
        stdout = None
        stderr = None

        def poll(self) -> None:
            return None

    class _DummyThread:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            return None

    monkeypatch.setattr(
        external_provider_module,
        "spawn_contained",
        lambda *args, **kwargs: (_DummyProcess(), None),
    )
    monkeypatch.setattr(external_provider_module.threading, "Thread", _DummyThread)

    cases: list[tuple[dict[str, object], str]] = [
        ({"positionEncoding": "utf-8"}, "utf-8"),
        ({"positionEncoding": "utf-32"}, "utf-32"),
        ({}, "utf-16"),
        ({"positionEncoding": "utf-7"}, "utf-7"),
        ({"positionEncoding": 123}, "invalid"),
    ]
    for caps, expected_encoding in cases:
        captured_init_params: list[dict[str, object]] = []
        client = external_provider_module.ExternalLSPClient(
            language="python", workspace_root=tmp_path
        )

        def _fake_request(
            session: object,
            method: str,
            params: dict[str, object],
            _caps: dict[str, object] = caps,
            _captured: list[dict[str, object]] = captured_init_params,
        ) -> dict[str, object]:
            assert method == "initialize"
            _captured.append(params)
            return {"capabilities": dict(_caps)}

        monkeypatch.setattr(client, "_request", _fake_request)
        monkeypatch.setattr(client, "_notify", lambda session, method, params: None)

        client._start_locked()

        assert len(captured_init_params) == 1
        assert captured_init_params[0]["capabilities"]["general"] == {  # type: ignore[index]
            "positionEncodings": ["utf-16", "utf-8", "utf-32"]
        }
        assert client.position_encoding == expected_encoding


@pytest.mark.parametrize(
    ("editor_kind", "provider_encoding", "cursor_char", "expected_range"),
    [
        pytest.param(PositionEncodingKind.Utf8, "utf-8", 12, (12, 18), id="utf8_passthrough"),
        pytest.param(PositionEncodingKind.Utf16, "utf-16", 9, (9, 15), id="utf16_passthrough"),
    ],
)
def test_c3_f6_identical_encodings_utf8_and_utf16_passthrough_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    editor_kind: PositionEncodingKind,
    provider_encoding: str,
    cursor_char: int,
    expected_range: tuple[int, int],
) -> None:
    source = 's="é😀"; widget()\ndef widget():\n    return 1\n'
    server, _mod_path, uri = _setup_open_module(tmp_path, source)
    _negotiate_server_encoding(server, [editor_kind])
    server.provider_mode = "lsp"

    class _SameEncodingClient:
        position_encoding = provider_encoding

        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/rename"
            assert params["position"] == {"line": 0, "character": cursor_char}
            return {
                "changes": {
                    uri: [
                        {
                            "range": {
                                "start": {"line": 0, "character": expected_range[0]},
                                "end": {"line": 0, "character": expected_range[1]},
                            },
                            "newText": "renewed",
                        },
                        {
                            "range": {
                                "start": {"line": 1, "character": 4},
                                "end": {"line": 1, "character": 10},
                            },
                            "newText": "renewed",
                        },
                    ]
                }
            }

    monkeypatch.setattr(
        lsp_module,
        "_external_client_for_uri",
        lambda ls, target_uri, **kwargs: _SameEncodingClient(),
    )
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=0, character=cursor_char),
            new_name="renewed",
        ),
    )
    assert edit is not None
    assert _apply_workspace_edit_with_offsets(server, edit, {uri: source})[uri] == (
        's="é😀"; renewed()\ndef renewed():\n    return 1\n'
    )
