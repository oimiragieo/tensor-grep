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
