"""Rust rename refuses, and says where, rather than leave code that does not compile."""

import pytest

from tensor_grep.cli import lsp_rename_spans, repo_map

pytest.importorskip("tree_sitter_rust")


def _plan(root, source, symbol):
    (root / "lib.rs").write_text(source, encoding="utf-8", newline="\n")
    current = repo_map.build_repo_map(root)
    messages = []
    plan = lsp_rename_spans.build_native_rename_plan(
        workspace_root=root,
        current_repo_map=current,
        defs_payload=repo_map.build_symbol_defs_from_map(current, symbol),
        refs_payload=repo_map.build_symbol_refs_from_map(current, symbol),
        symbol=symbol,
        open_buffers={},
        new_name="renamed",
        notify=messages.append,
    )
    return plan, messages


@pytest.mark.parametrize(
    ("symbol", "source", "line"),
    [
        (
            "port",
            'fn port() -> u16 { 1 }\nfn t() { port(); }\n#[serde(default = "port")]\nstruct S;\n',
            3,
        ),
        ("Raw", 'struct Raw;\n#[serde(from = "Raw")]\nstruct C;\n', 2),
        ("Raw", 'struct Raw;\nfn t(_: Raw) {}\n#[serde(with = "Raw")]\nstruct C;\n', 3),
        (
            "port",
            "fn port() -> u16 { 1 }\nfn t() { port(); }\n"
            'struct S {\n    #[serde(default = "crate::port")]\n    p: u16,\n}\n',
            4,
        ),
        (
            "Raw",
            'struct Raw;\nfn t(_: Raw) {}\n#[serde(default = "Raw::make")]\nstruct C;\n',
            3,
        ),
        ("Raw", 'struct Raw;\nm! {\n    #[serde(from = "Raw")]\n    struct C;\n}\n', 3),
        ("helper", "fn helper() {}\n/// See [`helper`].\nstruct C;\n", 2),
    ],
    ids=["default-and-call", "from", "with", "crate-path", "type-fn", "in-macro", "doc-link"],
)
def test_rename_is_refused_and_says_where(tmp_path, symbol, source, line):
    plan, messages = _plan(tmp_path, source, symbol)

    assert plan is None
    assert len(messages) == 1
    assert f"lib.rs:{line} " in messages[0]


@pytest.mark.parametrize(
    "source",
    [
        'fn helper() {}\nfn t() { helper(); log("helper"); }\n',
        'fn helper() {}\nfn t() { log("call helper first"); }\n',
        "fn helper() {}\n",
        'fn helper() {}\nfn t() { helper(); }\n#[serde(rename = "helpers")]\nstruct S;\n',
    ],
    ids=["string-and-call", "string-only", "no-mention", "longer-word"],
)
def test_ordinary_strings_do_not_refuse_a_rename(tmp_path, source):
    plan, messages = _plan(tmp_path, source, "helper")

    assert plan is not None
    assert messages == []


def test_the_language_server_shows_the_refusal(tmp_path):
    pytest.importorskip("pygls.lsp.server")
    from lsprotocol.types import (
        DidOpenTextDocumentParams,
        Position,
        RenameParams,
        TextDocumentIdentifier,
        TextDocumentItem,
    )

    from tensor_grep.cli.lsp_server import TensorGrepLSPServer, did_open, rename

    source = 'struct Raw;\n#[serde(from = "Raw")]\nstruct C;\n'
    path = tmp_path / "lib.rs"
    path.write_text(source, encoding="utf-8", newline="\n")
    server = TensorGrepLSPServer("test", "1")
    server.provider_mode = "native"
    shown = []
    server.window_show_message = shown.append
    uri = path.resolve().as_uri()
    document = TextDocumentItem(uri=uri, language_id="rust", version=1, text=source)
    did_open(server, DidOpenTextDocumentParams(text_document=document))

    edit = rename(
        server,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=0, character=7),
            new_name="Cooked",
        ),
    )

    assert edit is None
    assert "lib.rs:2 " in shown[0].message
