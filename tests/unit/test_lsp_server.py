from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    ClientCapabilities,
    DefinitionParams,
    DidOpenTextDocumentParams,
    DocumentSymbolParams,
    GeneralClientCapabilities,
    InitializeParams,
    InitializeResult,
    Position,
    PositionEncodingKind,
    PrepareRenameParams,
    ReferenceContext,
    ReferenceParams,
    RenameParams,
    TextDocumentIdentifier,
    TextDocumentItem,
    WorkspaceSymbolParams,
)

import tensor_grep.cli.lsp_server as lsp_module
from tensor_grep.cli.lsp_probe_budget import scoped_timeout
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    definition,
    did_open,
    document_symbol,
    initialize,
    prepare_rename,
    references,
    rename,
    workspace_symbol,
)


def _open_document(server: TensorGrepLSPServer, path: Path, language_id: str) -> str:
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
    return uri


def _drive_initialize(server: TensorGrepLSPServer, params: InitializeParams) -> InitializeResult:
    """Pump pygls' generator-based ``lsp_initialize`` protocol method the same way
    ``pygls.protocol.json_rpc.JsonRPCProtocol._run_generator`` does over real
    transport (send each yielded handler's return value back into the generator
    until it raises ``StopIteration``), without needing a live client/asyncio
    event loop.

    This drives pygls' REAL initialize path -- including pygls' own
    position-encoding negotiation and (if registered on *this* server
    instance) the ``@server.feature(INITIALIZE)`` handler under test -- so it
    is the only way to observe the actual ``InitializeResult`` pygls would
    send back to a client (audit B13 regression coverage).
    """
    gen = server.protocol.lsp_initialize(params)
    send_value = None
    while True:
        try:
            handler, args, kwargs = gen.send(send_value)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        send_value = handler(*(args or ()), **(kwargs or {}))


def test_lsp_definition_and_references_for_python_symbol(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    service_path = tmp_path / "service.py"
    consumer_path = tmp_path / "consumer.py"
    service_path.write_text(
        "def create_invoice(total: int) -> int:\n    return total + 1\n", encoding="utf-8"
    )
    consumer_path.write_text(
        "from service import create_invoice\n\nresult = create_invoice(3)\n",
        encoding="utf-8",
    )

    server = TensorGrepLSPServer("test", "v1")
    consumer_uri = _open_document(server, consumer_path, "python")
    _open_document(server, service_path, "python")

    definition_locations = definition(
        server,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
        ),
    )
    reference_locations = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            context=ReferenceContext(include_declaration=True),
        ),
    )

    assert len(definition_locations) == 1
    assert definition_locations[0].uri == service_path.resolve().as_uri()
    assert any(location.uri == consumer_path.resolve().as_uri() for location in reference_locations)


def test_lsp_document_and_workspace_symbols_for_python_repo(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    extra_path = tmp_path / "extra.py"
    module_path.write_text(
        "class Invoice:\n    pass\n\n\ndef create_invoice() -> Invoice:\n    return Invoice()\n",
        encoding="utf-8",
    )
    extra_path.write_text("def close_invoice() -> None:\n    return None\n", encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    module_uri = _open_document(server, module_path, "python")
    _open_document(server, extra_path, "python")

    symbols = document_symbol(
        server,
        DocumentSymbolParams(text_document=TextDocumentIdentifier(uri=module_uri)),
    )
    workspace_matches = workspace_symbol(server, WorkspaceSymbolParams(query="invoice"))

    assert {symbol.name for symbol in symbols} >= {"Invoice", "create_invoice"}
    assert {symbol.name for symbol in workspace_matches} >= {
        "Invoice",
        "create_invoice",
        "close_invoice",
    }


def test_lsp_definition_and_references_for_rust_symbol(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text(
        "[package]\nname = 'demo'\nversion = '0.1.0'\nedition = '2021'\n",
        encoding="utf-8",
    )
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    lib_path = src_dir / "lib.rs"
    consumer_path = src_dir / "consumer.rs"
    lib_path.write_text("pub fn issue_invoice() -> u32 {\n    7\n}\n", encoding="utf-8")
    consumer_path.write_text(
        "use crate::issue_invoice;\n\npub fn consume() -> u32 {\n    issue_invoice()\n}\n",
        encoding="utf-8",
    )

    server = TensorGrepLSPServer("test", "v1")
    consumer_uri = _open_document(server, consumer_path, "rust")
    _open_document(server, lib_path, "rust")

    definition_locations = definition(
        server,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=3, character=6),
        ),
    )
    reference_locations = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=3, character=6),
            context=ReferenceContext(include_declaration=True),
        ),
    )

    assert len(definition_locations) == 1
    assert definition_locations[0].uri == lib_path.resolve().as_uri()
    assert any(location.uri == consumer_path.resolve().as_uri() for location in reference_locations)


def test_lsp_prepare_rename_and_rename_for_python_symbol(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    service_path = tmp_path / "service.py"
    consumer_path = tmp_path / "consumer.py"
    service_path.write_text(
        "def create_invoice(total: int) -> int:\n    return total + 1\n", encoding="utf-8"
    )
    consumer_path.write_text(
        "from service import create_invoice\n\nresult = create_invoice(3)\n",
        encoding="utf-8",
    )

    server = TensorGrepLSPServer("test", "v1")
    consumer_uri = _open_document(server, consumer_path, "python")
    _open_document(server, service_path, "python")

    prepared = prepare_rename(
        server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
        ),
    )
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            new_name="issue_invoice",
        ),
    )

    assert prepared is not None
    assert prepared.placeholder == "create_invoice"
    assert prepared.range.start.line == 2
    assert edit is not None
    assert edit.document_changes is not None
    edit_map = {change.text_document.uri: change.edits for change in edit.document_changes}
    assert service_path.resolve().as_uri() in edit_map
    assert consumer_path.resolve().as_uri() in edit_map
    assert any(
        current.new_text == "issue_invoice" for current in edit_map[service_path.resolve().as_uri()]
    )
    assert any(
        current.new_text == "issue_invoice"
        for current in edit_map[consumer_path.resolve().as_uri()]
    )


def test_lsp_external_definition_mode_prefers_external_result(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    module_path.write_text("def create_invoice() -> None:\n    return None\n", encoding="utf-8")

    class _FakeClient:
        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/definition"
            return {
                "uri": module_path.resolve().as_uri(),
                "range": {
                    "start": {"line": 0, "character": 4},
                    "end": {"line": 0, "character": 18},
                },
            }

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _FakeClient()
    )
    module_uri = _open_document(server, module_path, "python")

    definition_locations = definition(
        server,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=module_uri),
            position=Position(line=0, character=8),
        ),
    )

    assert len(definition_locations) == 1
    assert definition_locations[0].range.start.character == 4


def test_lsp_external_definition_request_is_operation_budgeted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    module_path.write_text("def create_invoice() -> None:\n    return None\n", encoding="utf-8")
    observed_timeouts: list[tuple[float, float]] = []

    class _FakeClient:
        request_timeout_seconds = 20.0
        initialize_timeout_seconds = 20.0

        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/definition"
            observed_timeouts.append((
                scoped_timeout(self.request_timeout_seconds),
                scoped_timeout(self.initialize_timeout_seconds),
            ))
            return {
                "uri": module_path.resolve().as_uri(),
                "range": {
                    "start": {"line": 0, "character": 4},
                    "end": {"line": 0, "character": 18},
                },
            }

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    monkeypatch.setenv("TENSOR_GREP_LSP_OPERATION_BUDGET_SECONDS", "0.25")
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _FakeClient()
    )
    module_uri = _open_document(server, module_path, "python")

    definition(
        server,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=module_uri),
            position=Position(line=0, character=8),
        ),
    )

    assert observed_timeouts
    request_timeout, initialize_timeout = observed_timeouts[0]
    assert request_timeout <= 0.25
    assert initialize_timeout <= 0.25


def test_lsp_external_document_open_uses_same_operation_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    module_path.write_text("def create_invoice() -> None:\n    return None\n", encoding="utf-8")
    observed: list[tuple[str, float, float]] = []

    class _FakeClient:
        request_timeout_seconds = 30.0
        initialize_timeout_seconds = 30.0

        def __init__(self) -> None:
            self.opened: set[str] = set()

        def ensure_document(self, *, uri: str, **kwargs: object) -> None:
            if uri in self.opened:
                return None
            self.opened.add(uri)
            observed.append((
                "ensure_document",
                scoped_timeout(self.request_timeout_seconds),
                scoped_timeout(self.initialize_timeout_seconds),
            ))
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/definition"
            observed.append((
                method,
                scoped_timeout(self.request_timeout_seconds),
                scoped_timeout(self.initialize_timeout_seconds),
            ))
            return {
                "uri": module_path.resolve().as_uri(),
                "range": {
                    "start": {"line": 0, "character": 4},
                    "end": {"line": 0, "character": 18},
                },
            }

    fake_client = _FakeClient()

    class _FakeProviders:
        def get_client(self, *, language: str, workspace_root: Path) -> _FakeClient:
            assert language == "python"
            assert workspace_root == tmp_path.resolve()
            return fake_client

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    server.external_providers = _FakeProviders()  # type: ignore[assignment]
    monkeypatch.setenv("TENSOR_GREP_LSP_OPERATION_BUDGET_SECONDS", "0.25")
    module_uri = _open_document(server, module_path, "python")

    definition(
        server,
        DefinitionParams(
            text_document=TextDocumentIdentifier(uri=module_uri),
            position=Position(line=0, character=8),
        ),
    )

    assert [current[0] for current in observed] == ["ensure_document", "textDocument/definition"]
    assert all(request_timeout <= 0.25 for _, request_timeout, _ in observed)
    assert all(initialize_timeout <= 0.25 for _, _, initialize_timeout in observed)


def test_lsp_hybrid_references_merge_external_and_native(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    service_path = tmp_path / "service.py"
    consumer_path = tmp_path / "consumer.py"
    service_path.write_text(
        "def create_invoice(total: int) -> int:\n    return total + 1\n", encoding="utf-8"
    )
    consumer_path.write_text(
        "from service import create_invoice\n\nresult = create_invoice(3)\n",
        encoding="utf-8",
    )

    class _FakeClient:
        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/references"
            return [
                {
                    "uri": service_path.resolve().as_uri(),
                    "range": {
                        "start": {"line": 0, "character": 4},
                        "end": {"line": 0, "character": 18},
                    },
                }
            ]

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "hybrid"
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _FakeClient()
    )
    consumer_uri = _open_document(server, consumer_path, "python")
    _open_document(server, service_path, "python")

    reference_locations = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            context=ReferenceContext(include_declaration=True),
        ),
    )

    uris = {location.uri for location in reference_locations}
    assert service_path.resolve().as_uri() in uris
    assert consumer_path.resolve().as_uri() in uris


def test_lsp_external_references_and_rename_are_operation_budgeted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    module_path.write_text("def create_invoice() -> None:\n    return None\n", encoding="utf-8")
    observed: list[tuple[str, float, float]] = []

    class _FakeClient:
        request_timeout_seconds = 30.0
        initialize_timeout_seconds = 30.0

        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            observed.append((
                method,
                scoped_timeout(self.request_timeout_seconds),
                scoped_timeout(self.initialize_timeout_seconds),
            ))
            if method == "textDocument/references":
                return [
                    {
                        "uri": module_path.resolve().as_uri(),
                        "range": {
                            "start": {"line": 0, "character": 4},
                            "end": {"line": 0, "character": 18},
                        },
                    }
                ]
            if method == "textDocument/rename":
                return {
                    "documentChanges": [
                        {
                            "textDocument": {
                                "uri": module_path.resolve().as_uri(),
                                "version": None,
                            },
                            "edits": [
                                {
                                    "range": {
                                        "start": {"line": 0, "character": 4},
                                        "end": {"line": 0, "character": 18},
                                    },
                                    "newText": "issue_invoice",
                                }
                            ],
                        }
                    ]
                }
            raise AssertionError(method)

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    monkeypatch.setenv("TENSOR_GREP_LSP_OPERATION_BUDGET_SECONDS", "0.5")
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _FakeClient()
    )
    module_uri = _open_document(server, module_path, "python")

    references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=module_uri),
            position=Position(line=0, character=8),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=module_uri),
            position=Position(line=0, character=8),
            new_name="issue_invoice",
        ),
    )

    assert {current[0] for current in observed} == {
        "textDocument/references",
        "textDocument/rename",
    }
    assert all(request_timeout <= 0.5 for _, request_timeout, _ in observed)
    assert all(initialize_timeout <= 0.5 for _, _, initialize_timeout in observed)


def test_lsp_external_rename_uses_provider_workspace_edit(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    module_path.write_text("def create_invoice() -> None:\n    return None\n", encoding="utf-8")

    class _FakeClient:
        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/rename"
            return {
                "documentChanges": [
                    {
                        "textDocument": {"uri": module_path.resolve().as_uri(), "version": None},
                        "edits": [
                            {
                                "range": {
                                    "start": {"line": 0, "character": 4},
                                    "end": {"line": 0, "character": 18},
                                },
                                "newText": "issue_invoice",
                            }
                        ],
                    }
                ]
            }

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _FakeClient()
    )
    module_uri = _open_document(server, module_path, "python")

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=module_uri),
            position=Position(line=0, character=8),
            new_name="issue_invoice",
        ),
    )

    assert edit is not None
    assert edit.document_changes is not None
    assert edit.document_changes[0].edits[0].new_text == "issue_invoice"


# --- audit B13: position encoding negotiation (previously dead code) --------------


@pytest.mark.parametrize(
    ("position_encodings", "expected_encoding"),
    [
        pytest.param(
            [PositionEncodingKind.Utf8, PositionEncodingKind.Utf16],
            "utf-8",
            id="client_prefers_utf8",
        ),
        pytest.param(
            [PositionEncodingKind.Utf16, PositionEncodingKind.Utf8],
            "utf-16",
            id="client_prefers_utf16_over_utf8",
        ),
        pytest.param([PositionEncodingKind.Utf32], "utf-32", id="utf32_only"),
        pytest.param([PositionEncodingKind.Utf16], "utf-16", id="utf16_only"),
        pytest.param([], "utf-16", id="empty_list_defaults_utf16"),
        pytest.param(None, "utf-16", id="missing_general_capability_defaults_utf16"),
    ],
)
def test_lsp_initialize_negotiates_and_reports_position_encoding(
    position_encodings: list[PositionEncodingKind] | None,
    expected_encoding: str,
) -> None:
    """audit B13 regression: on origin/main, ``_negotiate_position_encoding`` was
    dead code (zero call sites) so ``ls._position_encoding`` stayed stuck at
    "utf-16" no matter what the client advertised. The fix registers
    ``initialize`` as a real ``@server.feature(INITIALIZE)`` handler, which
    must (a) set ``ls._position_encoding`` to the value pygls itself negotiated
    from ``general.positionEncodings`` (respecting the client's *own*
    preference order -- "client_prefers_utf16_over_utf8" would have picked
    "utf-8" under the old dead code's order-blind ``if "utf-8" in supported``
    check, which is exactly the kind of second, disagreeing negotiation this
    fix avoids), and (b) that the SAME value is what the server actually
    reports back in ``InitializeResult.capabilities.positionEncoding`` -- the
    only thing a real client trusts. Absent/empty capabilities must preserve
    today's "utf-16" default (no behavior change for existing clients).
    """
    server = TensorGrepLSPServer("test", "v1")
    server.feature(lsp_module.INITIALIZE)(initialize)
    general = (
        None
        if position_encodings is None
        else GeneralClientCapabilities(position_encodings=position_encodings)
    )
    params = InitializeParams(
        capabilities=ClientCapabilities(general=general),
        process_id=None,
        root_uri=None,
    )

    result = _drive_initialize(server, params)

    assert server._position_encoding == expected_encoding
    assert result.capabilities.position_encoding == expected_encoding


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _utf8_units(text: str) -> int:
    return len(text.encode("utf-8"))


@pytest.mark.parametrize(
    "encoding",
    [
        pytest.param("utf-16", id="utf-16"),
        pytest.param("utf-8", id="utf-8"),
        pytest.param("utf-32", id="utf-32"),
    ],
)
def test_lsp_column_conversion_correct_under_each_encoding_for_non_ascii_prefix(
    tmp_path: Path, encoding: str
) -> None:
    """audit B13 behavioral regression: a line with a non-ASCII (astral -- i.e. a
    UTF-16 surrogate pair AND a 4-byte UTF-8 sequence) character before the
    target symbol must resolve to the CORRECT symbol and round-trip to the
    CORRECT wire column under every negotiated encoding, not just "utf-16".

    On origin/main this already passed for "utf-16" (the only encoding the
    dead negotiation ever produced) but was silently WRONG for "utf-8":
    ``_to_cp_col``/``_from_cp_col`` treated any non-"utf-16" encoding as
    "already codepoints", which only holds for utf-32 (fixed-width, 1 unit per
    codepoint) -- UTF-8 is a *variable-width* byte encoding (1-4 bytes per
    codepoint), so that passthrough silently mis-converted utf-8 columns on
    any non-ASCII line, exactly the "wrong columns on definitions/references/
    rename" bug this fix closes.
    """
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    # U+1F600 is beyond the Basic Multilingual Plane: 1 codepoint, 2 UTF-16
    # code units (surrogate pair), 4 UTF-8 bytes, 1 UTF-32 code unit -- so
    # codepoint/utf-16/utf-8 wire columns for anything after it all diverge.
    prefix = '"\U0001f600"; '
    symbol = "create_invoice"
    source = f"def {symbol}(x: int) -> int:\n    return x\n{prefix}{symbol}(3)\n"
    module_path.write_text(source, encoding="utf-8")

    cp_col = len(prefix)
    wire_columns = {"utf-16": _utf16_units(prefix), "utf-8": _utf8_units(prefix), "utf-32": cp_col}
    assert wire_columns == {"utf-16": 6, "utf-8": 8, "utf-32": 5}  # sanity-check the fixture

    server = TensorGrepLSPServer("test", "v1")
    server._position_encoding = encoding
    uri = _open_document(server, module_path, "python")

    prepared = prepare_rename(
        server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=2, character=wire_columns[encoding]),
        ),
    )

    assert prepared is not None
    assert prepared.placeholder == symbol
    assert prepared.range.start.character == wire_columns[encoding]
    assert prepared.range.end.character == wire_columns[encoding] + len(symbol)


def test_lsp_same_position_yields_different_wire_columns_per_encoding(tmp_path: Path) -> None:
    """audit B13: proves the negotiated encoding actually CHANGES the conversion
    result (not merely that each encoding independently "works" in isolation).
    The same logical symbol position must be reported at three different wire
    column numbers depending on ``ls._position_encoding``.
    """
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    source = 'def create_invoice(x: int) -> int:\n    return x\n"\U0001f600"; create_invoice(3)\n'
    module_path.write_text(source, encoding="utf-8")

    reported_columns: dict[str, int] = {}
    for encoding in ("utf-16", "utf-8", "utf-32"):
        server = TensorGrepLSPServer("test", "v1")
        server._position_encoding = encoding
        uri = _open_document(server, module_path, "python")
        prepared = prepare_rename(
            server,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=uri),
                # column 8 lands inside `create_invoice` under all three encodings
                # (utf-8 byte 8 = 'c', utf-16 unit 8 = 'e', utf-32 cp 8 = 'a'), so
                # the OUTPUT wire start column reflects _from_cp_col for each encoding.
                position=Position(line=2, character=8),
            ),
        )
        assert prepared is not None
        reported_columns[encoding] = prepared.range.start.character

    assert reported_columns == {"utf-16": 6, "utf-8": 8, "utf-32": 5}
    assert len(set(reported_columns.values())) == 3  # all three differ


def test_lsp_initialize_to_prepare_rename_end_to_end_utf8(tmp_path: Path) -> None:
    """audit B13 end-to-end smoke test: negotiate utf-8 via a real ``initialize``
    call, then prove ``prepare_rename`` actually uses the negotiated encoding
    (not just that ``ls._position_encoding`` was set in isolation, as the
    other tests above check separately)."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    module_path = tmp_path / "module.py"
    source = 'def create_invoice(x: int) -> int:\n    return x\n"\U0001f600"; create_invoice(3)\n'
    module_path.write_text(source, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    server.feature(lsp_module.INITIALIZE)(initialize)
    result = _drive_initialize(
        server,
        InitializeParams(
            capabilities=ClientCapabilities(
                general=GeneralClientCapabilities(position_encodings=[PositionEncodingKind.Utf8])
            ),
            process_id=None,
            root_uri=None,
        ),
    )
    assert result.capabilities.position_encoding == "utf-8"
    assert server._position_encoding == "utf-8"

    uri = _open_document(server, module_path, "python")
    prepared = prepare_rename(
        server,
        PrepareRenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=2, character=8),  # UTF-8 byte offset of 'c'
        ),
    )

    assert prepared is not None
    assert prepared.placeholder == "create_invoice"
    assert prepared.range.start.character == 8
    assert prepared.range.end.character == 8 + len("create_invoice")


def _open_text(server, uri, text):
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(uri=uri, language_id="python", version=1, text=text)
        ),
    )


def _did_change(server, uri, *changes):
    from lsprotocol.types import DidChangeTextDocumentParams, VersionedTextDocumentIdentifier

    lsp_module.did_change(
        server,
        DidChangeTextDocumentParams(
            text_document=VersionedTextDocumentIdentifier(uri=uri, version=2),
            content_changes=list(changes),
        ),
    )


def _partial(sl, sc, el, ec, text):
    from lsprotocol.types import Range, TextDocumentContentChangePartial

    return TextDocumentContentChangePartial(
        range=Range(start=Position(line=sl, character=sc), end=Position(line=el, character=ec)),
        text=text,
    )


def test_did_change_applies_ranged_edit_to_cached_document(tmp_path: Path) -> None:
    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _open_text(server, uri, "def foo():\n    pass\n")
    _did_change(server, uri, _partial(0, 4, 0, 7, "bar"))
    assert server.documents_cache[uri] == "def bar():\n    pass\n"


def test_did_change_applies_multiple_edits_in_order_and_whole_document(tmp_path: Path) -> None:
    from lsprotocol.types import TextDocumentContentChangeWholeDocument

    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _open_text(server, uri, "ab\ncd\n")
    _did_change(server, uri, _partial(1, 0, 1, 2, ""), _partial(1, 0, 1, 0, "xyz"))
    assert server.documents_cache[uri] == "ab\nxyz\n"
    _did_change(server, uri, TextDocumentContentChangeWholeDocument(text="fresh\n"))
    assert server.documents_cache[uri] == "fresh\n"


def test_did_change_honors_utf16_columns_and_crlf(tmp_path: Path) -> None:
    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _open_text(server, uri, "\U0001f600 x\r\nb\r\n")
    _did_change(server, uri, _partial(0, 3, 0, 4, "y"), _partial(1, 0, 1, 1, "B"))
    assert server.documents_cache[uri] == "\U0001f600 y\r\nB\r\n"


def test_did_change_ranged_edit_on_unopened_document_never_caches_a_fragment(
    tmp_path: Path,
) -> None:
    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _did_change(server, uri, _partial(0, 0, 0, 0, "bar"))
    assert uri not in server.documents_cache


def test_did_change_unknown_base_ranged_then_whole_document_caches_the_replacement(
    tmp_path: Path,
) -> None:
    from lsprotocol.types import TextDocumentContentChangeWholeDocument

    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    assert uri not in server.documents_cache  # e.g. after LRU eviction
    _did_change(
        server,
        uri,
        _partial(0, 0, 0, 0, "bar"),
        TextDocumentContentChangeWholeDocument(text="fresh\n"),
    )
    assert server.documents_cache[uri] == "fresh\n"


def test_did_change_unknown_base_ranged_only_still_caches_nothing(tmp_path: Path) -> None:
    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _did_change(server, uri, _partial(0, 0, 0, 0, "a"), _partial(0, 1, 0, 1, "b"))
    assert uri not in server.documents_cache


def test_did_change_unknown_base_ranged_after_whole_document_applies_on_the_new_base(
    tmp_path: Path,
) -> None:
    from lsprotocol.types import TextDocumentContentChangeWholeDocument

    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _did_change(
        server,
        uri,
        _partial(0, 0, 0, 0, "ignored"),
        TextDocumentContentChangeWholeDocument(text="fresh\n"),
        _partial(0, 0, 0, 5, "FRESH"),
    )
    assert server.documents_cache[uri] == "FRESH\n"


def test_did_change_known_base_whole_document_then_ranged_applies_both_in_order(
    tmp_path: Path,
) -> None:
    from lsprotocol.types import TextDocumentContentChangeWholeDocument

    server = TensorGrepLSPServer("test", "v1")
    uri = (tmp_path / "doc.py").as_uri()
    _open_text(server, uri, "old\n")
    _did_change(
        server,
        uri,
        TextDocumentContentChangeWholeDocument(text="fresh\n"),
        _partial(0, 0, 0, 1, "F"),
    )
    assert server.documents_cache[uri] == "Fresh\n"


def test_c5_f4_open_unsaved_buffer_survives_512_lru_evictions_and_closes_cleanly(
    tmp_path: Path,
) -> None:
    from lsprotocol.types import DidCloseTextDocumentParams, TextDocumentEdit

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    doc1 = tmp_path / "doc1.py"
    disk_text = "from __future__ import annotations\ndef widget():\n    return 0\n"
    doc1.write_text(disk_text, encoding="utf-8")
    uri1 = doc1.resolve().as_uri()

    server = TensorGrepLSPServer("test", "v1")
    _open_text(server, uri1, "# unsaved\n# shifted\ndef widget():\n    return 1\n")

    # Open 512+ additional distinct documents without closing doc1
    for idx in range(lsp_module._DOCUMENTS_CACHE_MAX + 1):
        _open_text(server, (tmp_path / f"extra_{idx}.py").resolve().as_uri(), f"x_{idx} = {idx}\n")

    assert len(server.documents_cache) <= lsp_module._DOCUMENTS_CACHE_MAX
    assert uri1 not in server.documents_cache

    # Ranged didChange on doc1 must still apply against the unsaved live buffer
    _did_change(server, uri1, _partial(0, 2, 0, 9, "live"))
    expected_live = "# live\n# shifted\ndef widget():\n    return 1\n"
    assert lsp_module._document_text(server, uri1) == expected_live

    # Even if evicted from documents_cache again, _document_text and rename use live buffer
    for idx in range(lsp_module._DOCUMENTS_CACHE_MAX + 1):
        _open_text(server, (tmp_path / f"evict2_{idx}.py").resolve().as_uri(), f"y_{idx} = {idx}\n")
    assert uri1 not in server.documents_cache
    assert lsp_module._document_text(server, uri1) == expected_live

    # On disk `widget` is on line 1 (`return 1` is line 2); in the live buffer `widget` is on line 2.
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri1),
            position=Position(line=2, character=4),
            new_name="renamed_sym",
        ),
    )
    assert edit is not None
    assert edit.document_changes is not None
    doc_edit = edit.document_changes[0]
    assert isinstance(doc_edit, TextDocumentEdit)
    assert doc_edit.edits[0].range.start == Position(line=2, character=4)
    assert doc_edit.edits[0].range.end == Position(line=2, character=10)

    # Positive control: did_close drops live buffer so _document_text reads disk and ranged edit refuses
    lsp_module.did_close(
        server,
        DidCloseTextDocumentParams(text_document=TextDocumentIdentifier(uri=uri1)),
    )
    assert uri1 not in server.open_documents
    assert uri1 not in server.documents_cache
    assert lsp_module._document_text(server, uri1) == disk_text
    assert len(server.documents_cache) <= lsp_module._DOCUMENTS_CACHE_MAX

    _did_change(server, uri1, _partial(0, 0, 0, 4, "NOOP"))
    assert uri1 not in server.open_documents
    assert lsp_module._document_text(server, uri1) == disk_text


@pytest.mark.parametrize(
    ("filename", "expected_language"),
    [
        ("main.go", "go"),
        ("App.java", "java"),
        ("index.ts", "typescript"),
        ("Widget.tsx", "typescript"),
        ("index.js", "javascript"),
        ("lib.rs", "rust"),
        ("mod.py", "python"),
        ("notes.txt", None),
    ],
)
def test_c5_f5_infer_language_matches_provider_registry(
    tmp_path: Path, filename: str, expected_language: str | None
) -> None:
    uri = (tmp_path / filename).resolve().as_uri()
    assert lsp_module._infer_language(uri) == expected_language


def test_c5_f5_external_client_preserves_client_language_id_and_skips_unknown(
    tmp_path: Path,
) -> None:
    from lsprotocol.types import DidCloseTextDocumentParams

    (tmp_path / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    tsx_path = tmp_path / "Widget.tsx"
    tsx_path.write_text("export const Widget = () => <div />;\n", encoding="utf-8")
    go_path = tmp_path / "main.go"
    go_path.write_text("package main\nfunc main() {}\n", encoding="utf-8")
    txt_path = tmp_path / "notes.txt"
    txt_path.write_text("plain text\n", encoding="utf-8")

    requested_languages: list[str] = []
    opened_docs: list[tuple[str, str]] = []
    closed_uris: list[str] = []

    class _FakeClient:
        def ensure_document(self, *, uri: str, text: str, language_id: str) -> None:
            opened_docs.append((uri, language_id))

        def close_document(self, *, uri: str) -> None:
            closed_uris.append(uri)

    class _FakeProviders:
        def get_client(self, *, language: str, workspace_root: Path) -> _FakeClient:
            requested_languages.append(language)
            return _FakeClient()

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    server.external_providers = _FakeProviders()  # type: ignore[assignment]

    tsx_uri = _open_document(server, tsx_path, "typescriptreact")
    go_uri = _open_document(server, go_path, "go")
    txt_uri = _open_document(server, txt_path, "plaintext")

    assert requested_languages == ["typescript", "go"]
    assert opened_docs == [(tsx_uri, "typescriptreact"), (go_uri, "go")]
    assert lsp_module._external_client_for_uri(server, txt_uri) is None
    assert server.document_languages[tsx_uri] == "typescriptreact"

    lsp_module.did_close(
        server,
        DidCloseTextDocumentParams(text_document=TextDocumentIdentifier(uri=tsx_uri)),
    )
    assert tsx_uri not in server.document_languages
    assert closed_uris == [tsx_uri]


def test_c5_f6_references_forwards_include_declaration_and_filters_native_and_hybrid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    service_path = tmp_path / "service.py"
    consumer_path = tmp_path / "consumer.py"
    service_path.write_text(
        "def create_invoice(total: int) -> int:\n    return total + 1\n", encoding="utf-8"
    )
    consumer_path.write_text(
        "from service import create_invoice\n\nresult = create_invoice(3)\n", encoding="utf-8"
    )
    service_uri = service_path.resolve().as_uri()
    consumer_uri = consumer_path.resolve().as_uri()

    # 1. Native mode honors include_declaration=True vs False
    native_server = TensorGrepLSPServer("test", "v1")
    _open_document(native_server, consumer_path, "python")
    _open_document(native_server, service_path, "python")

    native_with_decl = references(
        native_server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    native_without_decl = references(
        native_server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert {loc.uri for loc in native_with_decl} == {service_uri, consumer_uri}
    assert {loc.uri for loc in native_without_decl} == {consumer_uri}

    # 2. External & hybrid modes forward includeDeclaration=False / True accurately
    seen_contexts: list[bool] = []

    class _FakeRefClient:
        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/references"
            ctx = params["context"]
            assert isinstance(ctx, dict)
            include_decl = bool(ctx["includeDeclaration"])
            seen_contexts.append(include_decl)
            rows = [
                {
                    "uri": consumer_uri,
                    "range": {
                        "start": {"line": 2, "character": 9},
                        "end": {"line": 2, "character": 23},
                    },
                }
            ]
            if include_decl:
                rows.insert(
                    0,
                    {
                        "uri": service_uri,
                        "range": {
                            "start": {"line": 0, "character": 4},
                            "end": {"line": 0, "character": 18},
                        },
                    },
                )
            return rows

    for mode in ("lsp", "hybrid"):
        server = TensorGrepLSPServer("test", "v1")
        server.provider_mode = mode
        monkeypatch.setattr(
            lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _FakeRefClient()
        )
        _open_document(server, consumer_path, "python")
        _open_document(server, service_path, "python")

        with_decl = references(
            server,
            ReferenceParams(
                text_document=TextDocumentIdentifier(uri=consumer_uri),
                position=Position(line=2, character=10),
                context=ReferenceContext(include_declaration=True),
            ),
        )
        without_decl = references(
            server,
            ReferenceParams(
                text_document=TextDocumentIdentifier(uri=consumer_uri),
                position=Position(line=2, character=10),
                context=ReferenceContext(include_declaration=False),
            ),
        )
        assert {loc.uri for loc in with_decl} == {service_uri, consumer_uri}
        assert [loc.uri for loc in with_decl].count(service_uri) == 1
        assert {loc.uri for loc in without_decl} == {consumer_uri}

    assert seen_contexts == [True, False, True, False]


def test_c5_f6_same_line_declaration_and_reference_preserved_in_native_and_hybrid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    mod_path = tmp_path / "mod.py"
    mod_path.write_text("def foo(x): return foo(x - 1)\n", encoding="utf-8")
    mod_uri = mod_path.resolve().as_uri()

    # 1. Native mode: include_declaration=False MUST keep the legitimate same-line reference
    native_server = TensorGrepLSPServer("test", "v1")
    _open_document(native_server, mod_path, "python")

    native_without_decl = references(
        native_server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=0, character=4),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert len(native_without_decl) == 1
    assert native_without_decl[0].uri == mod_uri
    assert native_without_decl[0].range.start.line == 0

    native_with_decl = references(
        native_server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=0, character=4),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert len(native_with_decl) == 2
    assert any(
        loc.range.start == Position(line=0, character=4)
        and loc.range.end == Position(line=0, character=7)
        for loc in native_with_decl
    )

    # 2. Hybrid mode: external same-line reference must NOT suppress native declaration
    class _SameLineRefOnlyClient:
        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/references"
            return [
                {
                    "uri": mod_uri,
                    "range": {
                        "start": {"line": 0, "character": 19},
                        "end": {"line": 0, "character": 22},
                    },
                }
            ]

    hybrid_server = TensorGrepLSPServer("test", "v1")
    hybrid_server.provider_mode = "hybrid"
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _SameLineRefOnlyClient()
    )
    _open_document(hybrid_server, mod_path, "python")

    hybrid_with_decl = references(
        hybrid_server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=0, character=4),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert any(
        loc.range.start == Position(line=0, character=4)
        and loc.range.end == Position(line=0, character=7)
        for loc in hybrid_with_decl
    )
    assert any(
        loc.range.start == Position(line=0, character=19)
        and loc.range.end == Position(line=0, character=22)
        for loc in hybrid_with_decl
    )

    hybrid_without_decl = references(
        hybrid_server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=0, character=4),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert not any(
        loc.range.start == Position(line=0, character=4)
        and loc.range.end == Position(line=0, character=7)
        for loc in hybrid_without_decl
    )
    assert any(
        loc.range.start == Position(line=0, character=19)
        and loc.range.end == Position(line=0, character=22)
        for loc in hybrid_without_decl
    )


def test_c5_f3_translate_workspace_edit_create_rename_delete_and_chained_edits() -> None:
    from lsprotocol.converters import get_converter
    from lsprotocol.types import WorkspaceEdit

    from tensor_grep.cli.lsp_position_encoding import translate_workspace_edit

    src_uri = "file:///repo/src.py"
    dst_uri = "file:///repo/dst.py"
    new_uri = "file:///repo/new.py"
    existing_uri = "file:///repo/existing.py"
    missing_uri = "file:///repo/missing.py"
    initial_texts: dict[str, str] = {
        src_uri: "😀XYZ",
        dst_uri: "abcde",
        existing_uri: "hello",
    }

    def _tde(uri: str, sc: int, ec: int, text: str) -> dict[str, object]:
        return {
            "textDocument": {"uri": uri, "version": None},
            "edits": [
                {
                    "range": {
                        "start": {"line": 0, "character": sc},
                        "end": {"line": 0, "character": ec},
                    },
                    "newText": text,
                }
            ],
        }

    # 1. Create then edit at (0, 0) -> succeeds and converts cleanly
    converted_create = translate_workspace_edit(
        {"documentChanges": [{"kind": "create", "uri": new_uri}, _tde(new_uri, 0, 0, "seed")]},
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=initial_texts.get,
    )
    assert converted_create is not None
    assert get_converter().structure(converted_create, WorkspaceEdit) is not None

    # Create existing without overwrite/ignoreIfExists fails closed;
    # overwrite resets text to ""; ignoreIfExists preserves existing text.
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "create", "uri": existing_uri},
                    _tde(existing_uri, 0, 1, "H"),
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is None
    )
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "create", "uri": existing_uri, "options": {"overwrite": True}},
                    _tde(existing_uri, 0, 1, "x"),
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is None
    )
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "create", "uri": existing_uri, "options": {"ignoreIfExists": True}},
                    _tde(existing_uri, 4, 5, "O"),
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is not None
    )

    # 2. Rename existing ("😀XYZ") to brand-new URI then edit UTF-8 [4, 5) -> UTF-16 [2, 3)
    renamed_new = translate_workspace_edit(
        {
            "documentChanges": [
                {"kind": "rename", "oldUri": src_uri, "newUri": new_uri},
                _tde(new_uri, 4, 5, "A"),
            ]
        },
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=initial_texts.get,
    )
    assert renamed_new is not None
    assert renamed_new["documentChanges"][1]["edits"][0]["range"] == {
        "start": {"line": 0, "character": 2},
        "end": {"line": 0, "character": 3},
    }

    # 3. Overwrite rename (audit repro 2): src="😀XYZ" -> dst="abcde", edit UTF-8 [4,5) -> UTF-16 [2,3)
    converted_overwrite = translate_workspace_edit(
        {
            "documentChanges": [
                {
                    "kind": "rename",
                    "oldUri": src_uri,
                    "newUri": dst_uri,
                    "options": {"overwrite": True},
                },
                _tde(dst_uri, 4, 5, "Q"),
            ]
        },
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=initial_texts.get,
    )
    assert converted_overwrite is not None
    assert converted_overwrite["documentChanges"][1]["edits"][0]["range"] == {
        "start": {"line": 0, "character": 2},
        "end": {"line": 0, "character": 3},
    }
    assert get_converter().structure(converted_overwrite, WorkspaceEdit) is not None

    # Rename conflict without overwrite fails closed; ignoreIfExists preserves dst ("abcde")
    assert (
        translate_workspace_edit(
            {"documentChanges": [{"kind": "rename", "oldUri": src_uri, "newUri": dst_uri}]},
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is None
    )
    ignore_rename = translate_workspace_edit(
        {
            "documentChanges": [
                {
                    "kind": "rename",
                    "oldUri": src_uri,
                    "newUri": dst_uri,
                    "options": {"ignoreIfExists": True},
                },
                _tde(dst_uri, 4, 5, "E"),
            ]
        },
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=initial_texts.get,
    )
    assert ignore_rename is not None
    assert ignore_rename["documentChanges"][1]["edits"][0]["range"] == {
        "start": {"line": 0, "character": 4},
        "end": {"line": 0, "character": 5},
    }

    # 4. Delete existing then edit -> fails closed; delete missing without ignoreIfNotExists -> fails closed
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "delete", "uri": existing_uri},
                    _tde(existing_uri, 0, 1, "x"),
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is None
    )
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "delete", "uri": missing_uri},
                    {"kind": "create", "uri": missing_uri},
                    _tde(missing_uri, 0, 0, "ok"),
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is None
    )
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {"kind": "delete", "uri": missing_uri, "options": {"ignoreIfNotExists": True}},
                    {"kind": "create", "uri": missing_uri},
                    _tde(missing_uri, 0, 0, "ok"),
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is not None
    )

    # 5. Chained TextDocumentEdits on same URI + overlapping edit refusal
    chained = translate_workspace_edit(
        {"documentChanges": [_tde(existing_uri, 0, 0, "😀"), _tde(existing_uri, 4, 5, "H")]},
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=initial_texts.get,
    )
    assert chained is not None
    assert chained["documentChanges"][1]["edits"][0]["range"] == {
        "start": {"line": 0, "character": 2},
        "end": {"line": 0, "character": 3},
    }
    assert (
        translate_workspace_edit(
            {
                "documentChanges": [
                    {
                        "textDocument": {"uri": existing_uri, "version": None},
                        "edits": [
                            {
                                "range": {
                                    "start": {"line": 0, "character": 0},
                                    "end": {"line": 0, "character": 3},
                                },
                                "newText": "x",
                            },
                            {
                                "range": {
                                    "start": {"line": 0, "character": 2},
                                    "end": {"line": 0, "character": 4},
                                },
                                "newText": "y",
                            },
                        ],
                    }
                ]
            },
            src_encoding="utf-8",
            dst_encoding="utf-16",
            load_text=initial_texts.get,
        )
        is None
    )


def test_c5_f3_translate_workspace_edit_canonicalizes_uri_aliases_and_preserves_originals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lsprotocol.types import TextDocumentEdit

    from tensor_grep.cli.lsp_position_encoding import translate_workspace_edit

    src_uri = "file:///repo/src.py"
    dst_uri = "file:///repo/B.py"
    dst_pct_alias = "file:///repo/%42.py"
    win_src = "file:///C:/Repo/Src.py"
    win_dst = "file:///C:/Repo/Target.py"
    win_alias = "file:///c:/repo/sub/../target.py"

    texts = {
        src_uri: "😀XYZ",
        dst_uri: "abcde",
        dst_pct_alias: "abcde",
        win_src: "😀XYZ",
        win_dst: "abcde",
        win_alias: "abcde",
    }

    pct_result = translate_workspace_edit(
        {
            "documentChanges": [
                {
                    "kind": "rename",
                    "oldUri": src_uri,
                    "newUri": dst_uri,
                    "options": {"overwrite": True},
                },
                {
                    "textDocument": {"uri": dst_pct_alias, "version": None},
                    "edits": [
                        {
                            "range": {
                                "start": {"line": 0, "character": 4},
                                "end": {"line": 0, "character": 5},
                            },
                            "newText": "Q",
                        }
                    ],
                },
            ]
        },
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=texts.get,
    )
    assert pct_result is not None
    assert pct_result["documentChanges"][1]["textDocument"]["uri"] == dst_pct_alias
    assert pct_result["documentChanges"][1]["edits"][0]["range"] == {
        "start": {"line": 0, "character": 2},
        "end": {"line": 0, "character": 3},
    }

    win_result = translate_workspace_edit(
        {
            "documentChanges": [
                {
                    "kind": "rename",
                    "oldUri": win_src,
                    "newUri": win_dst,
                    "options": {"overwrite": True},
                },
                {
                    "textDocument": {"uri": win_alias, "version": None},
                    "edits": [
                        {
                            "range": {
                                "start": {"line": 0, "character": 4},
                                "end": {"line": 0, "character": 5},
                            },
                            "newText": "Q",
                        }
                    ],
                },
            ]
        },
        src_encoding="utf-8",
        dst_encoding="utf-16",
        load_text=texts.get,
        uri_canonicalizer=lambda raw: (
            raw.replace("file:///", "file:").replace("/sub/../", "/").replace("\\", "/").lower()
        ),
    )
    assert win_result is not None
    assert win_result["documentChanges"][1]["textDocument"]["uri"] == win_alias
    assert win_result["documentChanges"][1]["edits"][0]["range"] == {
        "start": {"line": 0, "character": 2},
        "end": {"line": 0, "character": 3},
    }

    # End-to-end server wiring: lsp_server.rename uses _canonical_document_uri_key
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
    )
    src_file = tmp_path / "src.py"
    dst_file = tmp_path / "B.py"
    src_file.write_text("😀XYZ\n", encoding="utf-8")
    dst_file.write_text("abcde\n", encoding="utf-8")
    real_src_uri = src_file.resolve().as_uri()
    real_dst_uri = dst_file.resolve().as_uri()
    real_pct_alias = real_dst_uri.replace("/B.py", "/%42.py")

    class _AliasProviderClient:
        position_encoding = "utf-8"

        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/rename"
            return {
                "documentChanges": [
                    {
                        "kind": "rename",
                        "oldUri": real_src_uri,
                        "newUri": real_dst_uri,
                        "options": {"overwrite": True},
                    },
                    {
                        "textDocument": {"uri": real_pct_alias, "version": None},
                        "edits": [
                            {
                                "range": {
                                    "start": {"line": 0, "character": 4},
                                    "end": {"line": 0, "character": 5},
                                },
                                "newText": "Q",
                            }
                        ],
                    },
                ]
            }

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = "lsp"
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _AliasProviderClient()
    )
    _open_document(server, src_file, "python")
    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=real_src_uri),
            position=Position(line=0, character=2),
            new_name="Q",
        ),
    )
    assert edit is not None and edit.document_changes is not None
    doc_edit = edit.document_changes[1]
    assert isinstance(doc_edit, TextDocumentEdit)
    assert doc_edit.text_document.uri == real_pct_alias
    assert doc_edit.edits[0].range == lsp_module.Range(
        start=Position(line=0, character=2), end=Position(line=0, character=3)
    )


def test_c5_f6_same_line_ref_preceding_declaration_keeps_ref_and_excludes_decl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    (tmp_path / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    js_path = tmp_path / "app.js"
    js_path.write_text("foo(); function foo() {}\n", encoding="utf-8")
    js_uri = js_path.resolve().as_uri()

    # Verify explicit parser column metadata is also honored on definition entries
    srv = TensorGrepLSPServer("test", "v1")
    _open_document(srv, js_path, "javascript")
    explicit_loc = lsp_module._definition_location_from_entry(
        srv, {"file": str(js_path), "line": 1, "name": "foo", "column": 16}
    )
    assert explicit_loc.range == lsp_module.Range(
        start=Position(line=0, character=16), end=Position(line=0, character=19)
    )

    # 1. Native mode: include_declaration=False keeps 0-3 and excludes 16-19; True includes both
    without_decl = references(
        srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=0, character=1),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [loc.range for loc in without_decl] == [
        lsp_module.Range(start=Position(line=0, character=0), end=Position(line=0, character=3))
    ]

    with_decl = references(
        srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=0, character=1),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {(loc.range.start.character, loc.range.end.character) for loc in with_decl} == {
        (0, 3),
        (16, 19),
    }

    # 2. Hybrid mode: deduplicates cleanly and keeps 0-3 / 16-19 distinct
    class _JsRefOnlyClient:
        def ensure_document(self, **kwargs: object) -> None:
            return None

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "textDocument/references"
            return [
                {
                    "uri": js_uri,
                    "range": {
                        "start": {"line": 0, "character": 0},
                        "end": {"line": 0, "character": 3},
                    },
                }
            ]

    hybrid_srv = TensorGrepLSPServer("test", "v1")
    hybrid_srv.provider_mode = "hybrid"
    monkeypatch.setattr(
        lsp_module, "_external_client_for_uri", lambda ls, uri, **kwargs: _JsRefOnlyClient()
    )
    _open_document(hybrid_srv, js_path, "javascript")

    hybrid_without = references(
        hybrid_srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=0, character=1),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert {(loc.range.start.character, loc.range.end.character) for loc in hybrid_without} == {
        (0, 3)
    }

    hybrid_with = references(
        hybrid_srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=0, character=1),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {(loc.range.start.character, loc.range.end.character) for loc in hybrid_with} == {
        (0, 3),
        (16, 19),
    }


def test_c5_f6_comment_and_string_preceding_declaration_and_reference_spans(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli.lsp_position_encoding import (
        find_definition_name_span,
        find_reference_name_span,
    )

    comment_def_line = "foo(); /* function foo */ function foo() {}"
    string_def_line = 'foo(); const s = "function foo"; function foo() {}'
    comment_ref_line = "/* foo */ foo(); function foo() {}"

    assert find_definition_name_span(comment_def_line, "foo") == (35, 38)
    assert find_definition_name_span(string_def_line, "foo") == (42, 45)
    decl_span = find_definition_name_span(comment_ref_line, "foo")
    assert decl_span == (26, 29)
    assert find_reference_name_span(comment_ref_line, "foo", excluded_spans={decl_span}) == (10, 13)

    pytest.importorskip("tree_sitter_javascript")
    (tmp_path / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
    js_path = tmp_path / "masked.js"
    js_path.write_text(
        f"{comment_def_line}\n{string_def_line}\n{comment_ref_line}\n",
        encoding="utf-8",
    )
    js_uri = js_path.resolve().as_uri()
    srv = TensorGrepLSPServer("test", "v1")
    _open_document(srv, js_path, "javascript")

    without_decl = references(
        srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=2, character=11),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in without_decl
    ] == [(0, 0, 3), (1, 0, 3), (2, 10, 13)]

    with_decl = references(
        srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=js_uri),
            position=Position(line=2, character=11),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in with_decl
    } == {
        (0, 0, 3),
        (0, 35, 38),
        (1, 0, 3),
        (1, 42, 45),
        (2, 10, 13),
        (2, 26, 29),
    }


def test_c5_f6_multiline_comment_template_interpolation_and_rust_lifetimes(
    tmp_path: Path,
) -> None:
    pytest.importorskip("tree_sitter_javascript")
    pytest.importorskip("tree_sitter_rust")

    def _js_repo(name: str, filename: str, content: str) -> tuple[TensorGrepLSPServer, str]:
        repo_dir = tmp_path / name
        repo_dir.mkdir()
        (repo_dir / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
        js_file = repo_dir / filename
        js_file.write_text(content, encoding="utf-8")
        srv = TensorGrepLSPServer("test", "v1")
        _open_document(srv, js_file, "javascript")
        return srv, js_file.resolve().as_uri()

    # 1. Multi-line block comment continuation before declaration
    srv1, decl_uri = _js_repo("c1", "decl.js", "/*\nfunction foo */ function foo() {}\nfoo();\n")
    with_decl = references(
        srv1,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=decl_uri),
            position=Position(line=2, character=1),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in with_decl
    } == {(1, 25, 28), (2, 0, 3)}

    # 2. Multi-line block comment continuation before reference
    srv2, ref_uri = _js_repo("c2", "ref.js", "/*\nfoo */ foo(); function foo() {}\n")
    ref_without = references(
        srv2,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=ref_uri),
            position=Position(line=1, character=8),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in ref_without
    ] == [(1, 7, 10)]
    ref_with = references(
        srv2,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=ref_uri),
            position=Position(line=1, character=8),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in ref_with
    } == {(1, 7, 10), (1, 23, 26)}

    # 3. JS template literal interpolation preserves executable call inside ${foo()}
    srv3, tpl_uri = _js_repo("c3", "tpl.js", "const s = `${foo()}`; function foo() {}\n")
    tpl_without = references(
        srv3,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=tpl_uri),
            position=Position(line=0, character=14),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [(loc.range.start.character, loc.range.end.character) for loc in tpl_without] == [
        (13, 16)
    ]
    tpl_with = references(
        srv3,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=tpl_uri),
            position=Position(line=0, character=14),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {(loc.range.start.character, loc.range.end.character) for loc in tpl_with} == {
        (13, 16),
        (31, 34),
    }

    # 4. Rust lifetime apostrophes do not mask foo() or fn foo()
    rs_dir = tmp_path / "rust_pkg"
    rs_dir.mkdir()
    (rs_dir / "Cargo.toml").write_text('[package]\nname="d"\nversion="0.1.0"\n', encoding="utf-8")
    lib_rs = rs_dir / "lib.rs"
    lib_rs.write_text("fn bar<'a, 'b>(x: &'a str) { foo(); } fn foo() {}\n", encoding="utf-8")
    rs_uri = lib_rs.resolve().as_uri()
    srv4 = TensorGrepLSPServer("test", "v1")
    _open_document(srv4, lib_rs, "rust")
    rs_without = references(
        srv4,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=rs_uri),
            position=Position(line=0, character=30),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [(loc.range.start.character, loc.range.end.character) for loc in rs_without] == [
        (29, 32)
    ]
    rs_with = references(
        srv4,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=rs_uri),
            position=Position(line=0, character=30),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {(loc.range.start.character, loc.range.end.character) for loc in rs_with} == {
        (29, 32),
        (41, 44),
    }

    # 5. Stateful multi-line fallback when no AST parser is available
    from tensor_grep.cli.lsp_position_encoding import resolve_symbol_location_and_span

    fb_decl = resolve_symbol_location_and_span(
        {"name": "foo", "line": 2},
        lsp_module.Location(
            uri="file:///repo/notes.txt",
            range=lsp_module.Range(start=Position(1, 0), end=Position(1, 3)),
        ),
        text="/*\nfunction foo */ function foo() {}",
        encoding="utf-16",
        is_definition=True,
    )
    assert fb_decl[1] == (25, 28)
    fb_ref = resolve_symbol_location_and_span(
        {"name": "foo", "line": 2},
        lsp_module.Location(
            uri="file:///repo/notes.txt",
            range=lsp_module.Range(start=Position(1, 0), end=Position(1, 3)),
        ),
        text="/*\nfoo */ foo(); function foo() {}",
        encoding="utf-16",
        is_definition=False,
        excluded_spans_by_line={("file:///repo/notes.txt", 1): {(23, 26)}},
    )
    assert fb_ref[1] == (7, 10)
