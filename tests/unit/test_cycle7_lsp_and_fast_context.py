"""Cycle 7 regression tests for C7-13 (multiline LSP refs) and C7-14 (fast_context lines)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DidOpenTextDocumentParams,
    Position,
    ReferenceContext,
    ReferenceParams,
    TextDocumentIdentifier,
    TextDocumentItem,
)

from tensor_grep.cli.fast_context import run_fast_context_explore
from tensor_grep.cli.lsp_server import TensorGrepLSPServer, did_open, references


def _open_python(server: TensorGrepLSPServer, path: Path, text: str) -> str:
    uri = path.resolve().as_uri()
    did_open(
        server,
        DidOpenTextDocumentParams(
            text_document=TextDocumentItem(uri=uri, language_id="python", version=1, text=text)
        ),
    )
    return uri


def test_c7_13_multiline_method_chain_references_point_to_attribute_lines(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    mod = tmp_path / "chain.py"
    mod_text = "class C:\n    def foo(self): return self\n(C()\n    .foo()\n    .foo())\n"
    mod.write_text(mod_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    mod_uri = _open_python(server, mod, mod_text)

    refs_without = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=1, character=8),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [
        (
            loc.range.start.line,
            loc.range.start.character,
            loc.range.end.line,
            loc.range.end.character,
        )
        for loc in refs_without
    ] == [(3, 5, 3, 8), (4, 5, 4, 8)]

    refs_with = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=3, character=5),
            context=ReferenceContext(include_declaration=True),
        ),
    )
    assert {
        (
            loc.range.start.line,
            loc.range.start.character,
            loc.range.end.line,
            loc.range.end.character,
        )
        for loc in refs_with
    } == {(1, 8, 1, 11), (3, 5, 3, 8), (4, 5, 4, 8)}


def test_c7_13_multiline_call_arguments_point_to_attribute_line(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    mod = tmp_path / "multiline_args.py"
    mod_text = "class C:\n    def foo(self, x): return self\n(C()\n    .foo(\n        1,\n    ))\n"
    mod.write_text(mod_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    mod_uri = _open_python(server, mod, mod_text)

    refs_without = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=1, character=8),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert [
        (
            loc.range.start.line,
            loc.range.start.character,
            loc.range.end.line,
            loc.range.end.character,
        )
        for loc in refs_without
    ] == [(3, 5, 3, 8)]


def test_c7_13_same_line_method_chain_control(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    mod = tmp_path / "same_line_chain.py"
    mod_text = "class C:\n    def foo(self): return self\n\nC().foo().foo()\n"
    mod.write_text(mod_text, encoding="utf-8")

    server = TensorGrepLSPServer("test", "v1")
    mod_uri = _open_python(server, mod, mod_text)

    refs_without = references(
        server,
        ReferenceParams(
            text_document=TextDocumentIdentifier(uri=mod_uri),
            position=Position(line=1, character=8),
            context=ReferenceContext(include_declaration=False),
        ),
    )
    assert sorted(
        (
            loc.range.start.line,
            loc.range.start.character,
            loc.range.end.line,
            loc.range.end.character,
        )
        for loc in refs_without
    ) == [(3, 4, 3, 7), (3, 10, 3, 13)]


@pytest.mark.parametrize(
    ("case_name", "source", "needle"),
    [
        ("u2028", 'value = "a\u2028b"\nneedle_u2028_target = 1\n', "needle_u2028_target"),
        ("u2029", 'value = "a\u2029b"\nneedle_u2029_target = 2\n', "needle_u2029_target"),
        ("form_feed", 'value = "\x0c"\nneedle_ff_target = 3\n', "needle_ff_target"),
        ("crlf", "x = 1\r\nneedle_crlf_target = 4\r\n", "needle_crlf_target"),
        ("cr", "x = 1\rneedle_cr_target = 5\r", "needle_cr_target"),
    ],
)
def test_c7_14_fast_context_matches_python_ast_line_coordinates(
    tmp_path: Path,
    case_name: str,
    source: str,
    needle: str,
) -> None:
    case_dir = tmp_path / case_name
    case_dir.mkdir()
    target_file = case_dir / f"{case_name}_mod.py"
    target_file.write_bytes(source.encode("utf-8"))

    # Match Python's physical source newline normalization (PEP 278).
    tree = ast.parse(source.replace("\r\n", "\n").replace("\r", "\n"))
    needle_ast_lines = [
        node.lineno for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == needle
    ]
    assert needle_ast_lines == [2]

    result = run_fast_context_explore(query=needle, path=str(case_dir), max_turns=2)
    assert Path(result["primary_target"]["file"]) == target_file
    assert result["primary_target"]["line"] == 2
    assert len(result["spans"]) == 1
    span = result["spans"][0]
    assert span["start_line"] == 1
    assert span["end_line"] == 2
    assert span["matched_lines"] == [2]
    assert [entry["line"] for entry in span["line_map"]] == [1, 2]
    assert span["line_map"][1]["text"].startswith(f"{needle} = ")


def test_c7_14_negative_control_trailing_newline_no_phantom_blank_line(tmp_path: Path) -> None:
    case_dir = tmp_path / "trailing_nl"
    case_dir.mkdir()
    target_file = case_dir / "mod.py"
    target_file.write_bytes(b"x = 1\r\nneedle_trailing_nl = 6\r\n")

    result = run_fast_context_explore(
        query="needle_trailing_nl",
        path=str(case_dir),
        max_turns=2,
    )
    span = result["spans"][0]
    assert span["start_line"] == 1
    assert span["end_line"] == 2
    assert [entry["line"] for entry in span["line_map"]] == [1, 2]
    assert all("\r" not in entry["text"] for entry in span["line_map"])
