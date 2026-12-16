"""Cycle 6 regression tests for LSP rename reload, same-line refs, and workspace roots."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    ClientCapabilities,
    DidChangeTextDocumentParams,
    DidOpenTextDocumentParams,
    InitializeParams,
    InitializeResult,
    Position,
    ReferenceContext,
    ReferenceParams,
    RenameParams,
    TextDocumentContentChangeWholeDocument,
    TextDocumentEdit,
    TextDocumentIdentifier,
    TextDocumentItem,
    VersionedTextDocumentIdentifier,
    WorkspaceFolder,
    WorkspaceSymbolParams,
)

from tensor_grep.cli import lsp_server as lsp_module
from tensor_grep.cli.lsp_position_encoding import build_native_reference_locations
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    _resolve_workspace_root,
    did_change,
    did_open,
    initialize,
    references,
    rename,
    workspace_symbol,
)


def _drive_initialize(server: TensorGrepLSPServer, params: InitializeParams) -> InitializeResult:
    server.feature(lsp_module.INITIALIZE)(initialize)
    gen = server.protocol.lsp_initialize(params)
    send_value = None
    while True:
        try:
            handler, args, kwargs = gen.send(send_value)
        except StopIteration as stop:
            return stop.value  # type: ignore[no-any-return]
        send_value = handler(*(args or ()), **(kwargs or {}))


def _open_python(server: TensorGrepLSPServer, path: Path, text: str) -> str:
    uri = path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(uri=uri, language_id="python", version=1, text=text)
        ),
    )
    return uri


def _apply_edits(edit: object, texts_by_uri: dict[str, str]) -> dict[str, str]:
    updated = dict(texts_by_uri)
    for change in getattr(edit, "document_changes", None) or []:
        if not isinstance(change, TextDocumentEdit):
            continue
        uri = change.text_document.uri
        lines = updated[uri].splitlines(keepends=True)
        for text_edit in sorted(
            change.edits,
            key=lambda e: (e.range.start.line, e.range.start.character),
            reverse=True,
        ):
            line_idx = text_edit.range.start.line
            line_text = lines[line_idx]
            start_col = text_edit.range.start.character
            end_col = text_edit.range.end.character
            lines[line_idx] = line_text[:start_col] + text_edit.new_text + line_text[end_col:]
        updated[uri] = "".join(lines)
    return updated


def test_c6_03_rename_reloads_closed_file_after_external_disk_edit(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    service = tmp_path / "service.py"
    consumer = tmp_path / "consumer.py"
    service.write_text(
        "def create_invoice(total: int) -> int:\n    return total + 1\n",
        encoding="utf-8",
    )
    consumer_text = "from service import create_invoice\n\nresult = create_invoice(3)\n"
    consumer.write_text(consumer_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    consumer_uri = _open_python(server, consumer, consumer_text)
    service_uri = service.resolve().as_uri()

    # Warm documents_cache with the closed service.py via references().
    refs = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert any(loc.uri == service_uri for loc in refs)
    assert service_uri in server.documents_cache
    assert service_uri not in server.open_documents

    # Modify the closed file on disk (shifting column offset by +2).
    modified_service = "def   create_invoice(total: int) -> int:\n    return total + 1\n"
    service.write_text(modified_service, encoding="utf-8")

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=consumer_uri),
            position=Position(line=2, character=10),
            new_name="issue_invoice",
        ),
    )
    assert edit is not None
    applied = _apply_edits(edit, {service_uri: modified_service, consumer_uri: consumer_text})
    assert applied[service_uri] == (
        "def   issue_invoice(total: int) -> int:\n    return total + 1\n"
    )
    assert applied[consumer_uri] == (
        "from service import issue_invoice\n\nresult = issue_invoice(3)\n"
    )


def test_c6_03_negative_control_unsaved_open_buffer_wins_over_disk(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    service = tmp_path / "service.py"
    disk_text = "def create_invoice(total: int) -> int:\n    return total + 1\n"
    service.write_text(disk_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    service_uri = _open_python(server, service, disk_text)
    unsaved_text = "def    create_invoice(total: int) -> int:\n    return total + 1\n"
    did_change(
        server,
        DidChangeTextDocumentParams(
            text_document=VersionedTextDocumentIdentifier(uri=service_uri, version=2),
            content_changes=[TextDocumentContentChangeWholeDocument(text=unsaved_text)],
        ),
    )

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=service_uri),
            position=Position(line=0, character=7),
            new_name="issue_invoice",
        ),
    )
    assert edit is not None
    applied = _apply_edits(edit, {service_uri: unsaved_text})
    assert applied[service_uri] == (
        "def    issue_invoice(total: int) -> int:\n    return total + 1\n"
    )


def test_c6_03_external_loaders_ignore_stale_documents_cache(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    service = tmp_path / "service.py"
    service.write_text("def fresh_name():\n    return 1\n", encoding="utf-8")
    service_uri = service.resolve().as_uri()

    server = TensorGrepLSPServer("test", "v1")
    server.documents_cache[service_uri] = "def stale_cached():\n    return 0\n"
    load_text, load_kind = lsp_module._external_confined_resource_loaders(server, tmp_path)
    assert load_kind(service_uri) == "file"
    assert load_text(service_uri) == "def fresh_name():\n    return 1\n"


def test_c6_16_references_expand_same_line_occurrences_without_false_matches(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    mod = tmp_path / "mod.py"
    mod_text = 'def foo(): return 1\nfoo(); s = "foo()"; foo() # foo()\n'
    mod.write_text(mod_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    mod_uri = _open_python(server, mod, mod_text)

    refs_without = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=1, character=0),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in refs_without
    ] == [(1, 0, 3), (1, 20, 23)]

    refs_with = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=1, character=0),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in refs_with
    } == {(0, 4, 7), (1, 0, 3), (1, 20, 23)}


def test_c6_16_same_line_decl_utf16_and_non_ast_fallback(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    mod = tmp_path / "same_line.py"
    mod_text = 'def foo(): pass\nfoo("\U0001f600"); foo()\n'
    mod.write_text(mod_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    mod_uri = _open_python(server, mod, mod_text)

    refs_without = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=1, character=0),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    # "\U0001f600" is 2 UTF-16 code units, so second foo starts at col 11 (not 10).
    assert [
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in refs_without
    ] == [(1, 0, 3), (1, 11, 14)]

    # Negative control: parameter `foo` on a line with calls must not be matched by regex fallback.
    param_dir = tmp_path / "param_ws"
    param_dir.mkdir()
    (param_dir / "pyproject.toml").write_text("[project]\nname='param'\n", encoding="utf-8")
    param_mod = param_dir / "param_mod.py"
    param_text = "def foo(): pass\ndef bar(foo): foo(); foo()\n"
    param_mod.write_text(param_text, encoding="utf-8")
    param_srv = TensorGrepLSPServer("test", "v1")
    param_uri = _open_python(param_srv, param_mod, param_text)
    param_refs = references(
        param_srv,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=param_uri),
            position=Position(line=1, character=14),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [
        (loc.range.start.line, loc.range.start.character, loc.range.end.character)
        for loc in param_refs
    ] == [(1, 14, 17), (1, 21, 24)]

    # Non-AST fallback path also expands repeated occurrences on the same line.
    plain_uri = "file:///repo/notes.txt"
    plain_text = 'foo(); foo(); "foo()"'
    plain_locs = build_native_reference_locations(
        [],
        [{"file": "/repo/notes.txt", "line": 1, "name": "foo"}],
        fallback_for_entry=lambda e: lsp_module.Location(
            uri=plain_uri,
            range=lsp_module.Range(start=Position(0, 0), end=Position(0, len(plain_text))),
        ),
        text_for_uri=lambda _u: plain_text,
        encoding="utf-16",
        include_declaration=False,
        ast_spans_for_entry=None,
    )
    assert [(loc.range.start.character, loc.range.end.character) for loc in plain_locs] == [
        (0, 3),
        (7, 10),
    ]


def test_c6_17_workspace_symbol_anchors_initialized_roots_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent_dir = tmp_path / "parent"
    parent_dir.mkdir()
    (parent_dir / "pyproject.toml").write_text("[project]\nname='parent'\n", encoding="utf-8")
    (parent_dir / "parent_only.py").write_text(
        "def parent_only():\n    return 0\n", encoding="utf-8"
    )

    repo = parent_dir / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='repo'\n", encoding="utf-8")
    (repo / "alpha.py").write_text("def alpha_target():\n    return 1\n", encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    # 1. root_uri on initialize resolves repo (not parent_dir and not outside cwd).
    srv_uri = TensorGrepLSPServer("test", "v1")
    _drive_initialize(
        srv_uri,
        InitializeParams(capabilities=ClientCapabilities(), root_uri=repo.as_uri()),
    )
    assert _resolve_workspace_root(srv_uri, None) == repo.resolve()
    syms = workspace_symbol(srv_uri, WorkspaceSymbolParams(query="alpha_target"))
    assert [s.name for s in syms] == ["alpha_target"]
    assert workspace_symbol(srv_uri, WorkspaceSymbolParams(query="parent_only")) == []

    # 2. workspace_folders on initialize resolves repo.
    srv_folders = TensorGrepLSPServer("test", "v1")
    _drive_initialize(
        srv_folders,
        InitializeParams(
            capabilities=ClientCapabilities(),
            workspace_folders=[WorkspaceFolder(uri=repo.as_uri(), name="repo")],
        ),
    )
    assert _resolve_workspace_root(srv_folders, None) == repo.resolve()
    assert [
        s.name for s in workspace_symbol(srv_folders, WorkspaceSymbolParams(query="alpha_target"))
    ] == ["alpha_target"]

    # 3. Direct initialize() with root_path resolves repo.
    srv_path = TensorGrepLSPServer("test", "v1")
    initialize(
        srv_path,
        InitializeParams(capabilities=ClientCapabilities(), root_path=str(repo)),
    )
    assert _resolve_workspace_root(srv_path, None) == repo.resolve()

    # 4. Negative/fallback control: uninitialized server with cwd == repo resolves repo, not parent_dir.
    monkeypatch.chdir(repo)
    srv_cwd = TensorGrepLSPServer("test", "v1")
    assert _resolve_workspace_root(srv_cwd, None) == repo.resolve()
    assert [
        s.name for s in workspace_symbol(srv_cwd, WorkspaceSymbolParams(query="alpha_target"))
    ] == ["alpha_target"]

    # 5. Non-file URI in initialize is ignored fail-closed, falling back to cwd (repo).
    srv_bad = TensorGrepLSPServer("test", "v1")
    initialize(
        srv_bad,
        InitializeParams(capabilities=ClientCapabilities(), root_uri="http://evil.example/repo"),
    )
    assert _resolve_workspace_root(srv_bad, None) == repo.resolve()


def test_c6_17_initialized_workspace_beats_open_and_cached_docs_and_searches_all_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a_sub = ws_a / "pkg"
    ws_a_sub.mkdir(parents=True)
    ws_b.mkdir()
    (ws_a / "pyproject.toml").write_text("[project]\nname='ws_a'\n", encoding="utf-8")
    (ws_b / "pyproject.toml").write_text("[project]\nname='ws_b'\n", encoding="utf-8")

    (ws_a / "a_mod.py").write_text("def shared_target_alpha():\n    return 1\n", encoding="utf-8")
    (ws_a_sub / "a_sub.py").write_text(
        "def shared_target_alpha_sub():\n    return 2\n", encoding="utf-8"
    )
    b_mod = ws_b / "b_mod.py"
    b_text = "def shared_target_beta():\n    return 3\n"
    b_mod.write_text(b_text, encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    # (a1) Server initialized for ws_a with an unrelated open doc in ws_b still searches ws_a.
    srv_open_b = TensorGrepLSPServer("test", "v1")
    _drive_initialize(
        srv_open_b,
        InitializeParams(capabilities=ClientCapabilities(), root_uri=ws_a.as_uri()),
    )
    _open_python(srv_open_b, b_mod, b_text)
    assert _resolve_workspace_root(srv_open_b, None) == ws_a.resolve()
    assert [
        s.name for s in workspace_symbol(srv_open_b, WorkspaceSymbolParams(query="shared_target"))
    ] == ["shared_target_alpha", "shared_target_alpha_sub"]

    # (a2) Server initialized for ws_a with a stale closed-file cache entry from ws_b searches ws_a.
    srv_cached_b = TensorGrepLSPServer("test", "v1")
    _drive_initialize(
        srv_cached_b,
        InitializeParams(capabilities=ClientCapabilities(), root_uri=ws_a.as_uri()),
    )
    srv_cached_b.documents_cache[b_mod.resolve().as_uri()] = b_text
    assert _resolve_workspace_root(srv_cached_b, None) == ws_a.resolve()
    assert [
        s.name for s in workspace_symbol(srv_cached_b, WorkspaceSymbolParams(query="shared_target"))
    ] == ["shared_target_alpha", "shared_target_alpha_sub"]

    # (b) Multi-folder workspace_folders=[ws_a, ws_a_sub, ws_b] searches all folders & dedupes.
    srv_multi = TensorGrepLSPServer("test", "v1")
    _drive_initialize(
        srv_multi,
        InitializeParams(
            capabilities=ClientCapabilities(),
            workspace_folders=[
                WorkspaceFolder(uri=ws_a.as_uri(), name="a"),
                WorkspaceFolder(uri=ws_a_sub.as_uri(), name="a_sub"),
                WorkspaceFolder(uri=ws_b.as_uri(), name="b"),
            ],
        ),
    )
    multi_names = [
        s.name for s in workspace_symbol(srv_multi, WorkspaceSymbolParams(query="shared_target"))
    ]
    assert multi_names == [
        "shared_target_alpha",
        "shared_target_alpha_sub",
        "shared_target_beta",
    ]

    # (c) Uninitialized fallback prefers live open buffer over stale documents_cache.
    srv_uninit = TensorGrepLSPServer("test", "v1")
    srv_uninit.documents_cache[b_mod.resolve().as_uri()] = b_text
    _open_python(srv_uninit, ws_a / "a_mod.py", "def shared_target_alpha():\n    return 1\n")
    assert _resolve_workspace_root(srv_uninit, None) == ws_a.resolve()
    assert [
        s.name for s in workspace_symbol(srv_uninit, WorkspaceSymbolParams(query="shared_target"))
    ] == ["shared_target_alpha", "shared_target_alpha_sub"]


@pytest.mark.parametrize("mode", ["hybrid", "lsp"])
@pytest.mark.parametrize("ws_a_behavior", ["empty", "none_payload", "no_client"])
def test_c6_17_multi_root_external_and_hybrid_fallback_per_workspace_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    ws_a_behavior: str,
) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "pyproject.toml").write_text("[project]\nname='ws_a'\n", encoding="utf-8")
    (ws_b / "pyproject.toml").write_text("[project]\nname='ws_b'\n", encoding="utf-8")

    a_mod = ws_a / "a_mod.py"
    b_mod = ws_b / "b_mod.py"
    a_mod.write_text("def shared_target_alpha():\n    return 1\n", encoding="utf-8")
    b_mod.write_text("def shared_target_beta():\n    return 2\n", encoding="utf-8")

    class _FakeClient:
        position_encoding = "utf-16"

        def __init__(self, payload: object) -> None:
            self._payload = payload

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "workspace/symbol"
            return self._payload

    b_ext_payload = [
        {
            "name": "shared_target_beta_ext",
            "kind": 12,
            "location": {
                "uri": b_mod.resolve().as_uri(),
                "range": {
                    "start": {"line": 0, "character": 4},
                    "end": {"line": 0, "character": 22},
                },
            },
        }
    ]

    def _fake_external_client(
        _ls: TensorGrepLSPServer, uri: str, **kwargs: object
    ) -> _FakeClient | None:
        if lsp_module._uri_within_root(uri, ws_b.resolve()):
            return _FakeClient(b_ext_payload)
        if ws_a_behavior == "no_client":
            return None
        return _FakeClient([] if ws_a_behavior == "empty" else None)

    monkeypatch.setattr(lsp_module, "_external_client_for_uri", _fake_external_client)

    server = TensorGrepLSPServer("test", "v1")
    server.provider_mode = mode
    _drive_initialize(
        server,
        InitializeParams(
            capabilities=ClientCapabilities(),
            workspace_folders=[
                WorkspaceFolder(uri=ws_a.as_uri(), name="a"),
                WorkspaceFolder(uri=ws_b.as_uri(), name="b"),
            ],
        ),
    )

    syms = workspace_symbol(server, WorkspaceSymbolParams(query="shared_target"))
    assert [s.name for s in syms] == ["shared_target_beta_ext", "shared_target_alpha"]


def test_c6_17_multi_root_invalid_external_payload_respects_mode_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "pyproject.toml").write_text("[project]\nname='ws_a'\n", encoding="utf-8")
    (ws_b / "pyproject.toml").write_text("[project]\nname='ws_b'\n", encoding="utf-8")
    (ws_a / "a_mod.py").write_text("def shared_target_alpha():\n    return 1\n", encoding="utf-8")
    b_mod = ws_b / "b_mod.py"
    b_mod.write_text("def shared_target_beta():\n    return 2\n", encoding="utf-8")

    class _FakeClient:
        position_encoding = "utf-16"

        def __init__(self, payload: object) -> None:
            self._payload = payload

        def request(self, method: str, params: dict[str, object]) -> object:
            assert method == "workspace/symbol"
            return self._payload

    bad_payload = [
        {
            "name": "bad_kind",
            "kind": 999,
            "location": {
                "uri": (ws_a / "a_mod.py").resolve().as_uri(),
                "range": {"start": {"line": 0, "character": 4}, "end": {"line": 0, "character": 8}},
            },
        }
    ]
    b_payload = [
        {
            "name": "shared_target_beta_ext",
            "kind": 12,
            "location": {
                "uri": b_mod.resolve().as_uri(),
                "range": {
                    "start": {"line": 0, "character": 4},
                    "end": {"line": 0, "character": 22},
                },
            },
        }
    ]

    monkeypatch.setattr(
        lsp_module,
        "_external_client_for_uri",
        lambda _ls, uri, **kwargs: _FakeClient(
            b_payload if lsp_module._uri_within_root(uri, ws_b.resolve()) else bad_payload
        ),
    )

    server = TensorGrepLSPServer("test", "v1")
    _drive_initialize(
        server,
        InitializeParams(
            capabilities=ClientCapabilities(),
            workspace_folders=[
                WorkspaceFolder(uri=ws_a.as_uri(), name="a"),
                WorkspaceFolder(uri=ws_b.as_uri(), name="b"),
            ],
        ),
    )

    server.provider_mode = "lsp"
    assert workspace_symbol(server, WorkspaceSymbolParams(query="shared_target")) == []

    server.provider_mode = "hybrid"
    assert [
        s.name for s in workspace_symbol(server, WorkspaceSymbolParams(query="shared_target"))
    ] == ["shared_target_beta_ext", "shared_target_alpha"]
