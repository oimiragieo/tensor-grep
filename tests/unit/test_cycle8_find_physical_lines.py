"""Regression tests for Cycle 8 C8-14: physical LF line coordinates across tg find and chunking."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli.investigation_options import apply_semantic_zero_match_bm25_fallback
from tensor_grep.cli.routers.find import _execute_find, _find_representative_line
from tensor_grep.core.hybrid_rrf import HybridSQLiteIndex
from tensor_grep.core.result import SearchResult
from tensor_grep.core.retrieval_chunker import (
    Chunk,
    chunk_file,
    chunk_file_structural,
    split_physical_lines,
    split_physical_lines_keepends,
)
from tensor_grep.core.retrieval_symbols import _snapshot, symbol_ranking

_PHYSICAL_CASES: list[tuple[str, bytes]] = [
    ("space_control", b'value = "a b"\nneedle = 1\n'),
    ("u2028", 'value = "a\u2028b"\nneedle = 1\n'.encode()),
    ("u2029", 'value = "a\u2029b"\nneedle = 1\n'.encode()),
    ("form_feed", b'value = "a\x0cb"\nneedle = 1\n'),
    ("crlf", b'value = "ab"\r\nneedle = 1\r\n'),
    ("crlf_u2028", 'value = "a\u2028b"\r\nneedle = 1\r\n'.encode()),
    ("embedded_cr", b'value = "a\rb"\nneedle = 1\n'),
]


@pytest.fixture
def _bm25_only_find(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.core.retrieval_dense import DenseUnavailableError

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (False, "semantic ranking unavailable: test stub"),
    )

    def _raise_unavailable(*_args: object, **_kwargs: object) -> tuple[object, dict[str, object]]:
        raise DenseUnavailableError("semantic ranking unavailable: test stub")

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        _raise_unavailable,
    )


@pytest.mark.parametrize(("label", "raw_bytes"), _PHYSICAL_CASES)
@pytest.mark.parametrize("chunk_mode", ["fixed-window", "structural"])
def test_chunk_file_preserves_physical_line_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    raw_bytes: bytes,
    chunk_mode: str,
) -> None:
    if chunk_mode == "structural":
        monkeypatch.setenv("TG_CHUNKER", "structural")
    else:
        monkeypatch.delenv("TG_CHUNKER", raising=False)

    src = tmp_path / f"{label}.py"
    src.write_bytes(raw_bytes)

    chunks = chunk_file(str(src))
    assert len(chunks) == 1
    assert chunks[0].start_line == 1
    assert chunks[0].end_line == 2

    if chunk_mode == "structural":
        structural_chunks = chunk_file_structural(str(src))
        assert structural_chunks == chunks


@pytest.mark.parametrize(("label", "raw_bytes"), _PHYSICAL_CASES)
@pytest.mark.parametrize("chunk_mode", ["fixed-window", "structural"])
def test_execute_find_reports_physical_line_two_for_needle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _bm25_only_find: None,
    label: str,
    raw_bytes: bytes,
    chunk_mode: str,
) -> None:
    if chunk_mode == "structural":
        monkeypatch.setenv("TG_CHUNKER", "structural")
    else:
        monkeypatch.delenv("TG_CHUNKER", raising=False)

    src = tmp_path / f"{label}.py"
    src.write_bytes(raw_bytes)

    result = _execute_find(
        "needle",
        str(tmp_path),
        limit=10,
        max_repo_files=50,
        max_tokens=4000,
        deadline=None,
    )
    assert result.total_matches == 1
    assert result.matches[0].line_number == 2
    assert result.matches[0].text == "needle = 1"


@pytest.mark.parametrize(("label", "raw_bytes"), _PHYSICAL_CASES)
def test_representative_line_and_semantic_fallback_use_physical_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _bm25_only_find: None,
    label: str,
    raw_bytes: bytes,
) -> None:
    src = tmp_path / f"{label}.py"
    src.write_bytes(raw_bytes)

    chunks = chunk_file(str(src))
    assert len(chunks) == 1
    line_num, line_text = _find_representative_line(chunks[0], {"needle"})
    assert (line_num, line_text) == (2, "needle = 1")

    fallback_result = SearchResult()
    apply_semantic_zero_match_bm25_fallback(
        fallback_result,
        "needle",
        [str(src)],
        max_count=10,
        corpus_chunk_cap=100,
        set_fallback_reason_fn=None,
    )
    assert fallback_result.total_matches == 1
    assert fallback_result.matches[0].line_number == 2
    assert fallback_result.matches[0].text == "needle = 1"


@pytest.mark.parametrize(
    ("label", "raw_bytes"),
    [
        ("u2028", 'value = "a\u2028b"\ndef target_func():\n    return 1\n'.encode()),
        ("u2029", 'value = "a\u2029b"\ndef target_func():\n    return 1\n'.encode()),
        ("form_feed", b'value = "a\x0cb"\ndef target_func():\n    return 1\n'),
        ("crlf", b'value = "ab"\r\ndef target_func():\r\n    return 1\r\n'),
    ],
)
def test_retrieval_symbols_snapshot_avoids_inconsistent_snapshot_on_separators(
    tmp_path: Path, label: str, raw_bytes: bytes
) -> None:
    src = tmp_path / f"{label}.py"
    src.write_bytes(raw_bytes)
    chunks = chunk_file(str(src))
    assert len(chunks) == 1
    assert (chunks[0].start_line, chunks[0].end_line) == (1, 3)

    snapshot_text, reason = _snapshot(chunks)
    assert reason is None
    assert snapshot_text.count("\n") == 2

    order, evidence = symbol_ranking(chunks, "target_func")
    assert order == [0]
    assert evidence["parsed_files"] == 1
    assert evidence["skipped_files"] == {}


def test_retrieval_symbols_snapshot_preserves_embedded_cr_and_rejects_real_mismatch() -> None:
    valid_cr = [Chunk("cr.py", 1, 2, 'value = "a\rb"\nneedle = 1\n')]
    snapshot_text, reason = _snapshot(valid_cr)
    assert reason is None
    assert snapshot_text == 'value = "a\rb"\nneedle = 1'

    mismatched = [Chunk("bad.py", 1, 3, "line1\nline2\n")]
    assert _snapshot(mismatched) == ("", "inconsistent_snapshot")


@pytest.mark.parametrize(("label", "raw_bytes"), _PHYSICAL_CASES)
def test_hybrid_rrf_reconstructs_physical_lines_matching_content_hash(
    tmp_path: Path, label: str, raw_bytes: bytes
) -> None:
    src = tmp_path / f"{label}.py"
    src.write_bytes(raw_bytes)
    chunks = chunk_file(str(src))
    assert len(chunks) == 1
    chunk = chunks[0]
    db_path = tmp_path / ".tg_cache" / "hybrid_v1" / "index.sqlite3"
    with HybridSQLiteIndex(db_path) as index:
        index.upsert_documents([
            {
                "doc_id": "doc_0",
                "content": chunk.text,
                "file_path": str(src),
                "start_line": chunk.start_line,
                "end_line": chunk.end_line,
            }
        ])
        # Force disk reconstruction by clearing the in-memory content cache.
        index._content_cache.clear()
        hits = index.search("needle", limit=5)

    assert len(hits) == 1
    assert hits[0]["doc_id"] == "doc_0"
    assert hits[0]["content"] == chunk.text


def test_split_physical_lines_helpers_preserve_non_lf_separators() -> None:
    assert split_physical_lines("") == []
    assert split_physical_lines_keepends("") == []
    assert split_physical_lines("\n") == [""]
    assert split_physical_lines_keepends("\n") == ["\n"]
    assert split_physical_lines("\r\n") == [""]
    assert split_physical_lines_keepends("\r\n") == ["\r\n"]
    assert split_physical_lines("a\nb") == ["a", "b"]
    assert split_physical_lines_keepends("a\nb") == ["a\n", "b"]
    assert split_physical_lines("a\r\nb") == ["a", "b"]
    assert split_physical_lines_keepends("a\r\nb") == ["a\r\n", "b"]

    for sep in ("\u2028", "\u2029", "\x0c", "\r", "\x0b", "\x85"):
        text = f'value = "a{sep}b"\nneedle = 1\n'
        assert split_physical_lines(text) == [f'value = "a{sep}b"', "needle = 1"]
        assert split_physical_lines_keepends(text) == [f'value = "a{sep}b"\n', "needle = 1\n"]


@pytest.mark.requires_grammar
@pytest.mark.parametrize(("label", "raw_bytes"), _PHYSICAL_CASES)
def test_structural_split_and_hybrid_rrf_line2_slice_preserve_physical_coordinates(
    tmp_path: Path, label: str, raw_bytes: bytes
) -> None:
    src = tmp_path / f"{label}.py"
    src.write_bytes(raw_bytes)

    structural_chunks = chunk_file_structural(str(src), budget=10, overlap_context=0)
    assert len(structural_chunks) == 2
    assert structural_chunks[0].start_line == 1
    assert structural_chunks[0].end_line == 1
    assert structural_chunks[1].start_line == 2
    assert structural_chunks[1].end_line == 2
    assert structural_chunks[1].text == "needle = 1\n"

    line_chunks = chunk_file(str(src), chunk_size=1, overlap=0, chunk_mode="fixed-window")
    assert len(line_chunks) == 2
    assert (line_chunks[1].start_line, line_chunks[1].end_line) == (2, 2)
    assert line_chunks[1].text == "needle = 1\n"

    db_path = tmp_path / ".tg_cache" / "hybrid_v1" / "index.sqlite3"
    with HybridSQLiteIndex(db_path) as index:
        index.upsert_documents([
            {
                "doc_id": "doc_line2",
                "content": line_chunks[1].text,
                "file_path": str(src),
                "start_line": line_chunks[1].start_line,
                "end_line": line_chunks[1].end_line,
            }
        ])
        index._content_cache.clear()
        hits = index.search("needle", limit=5)

    assert len(hits) == 1
    assert hits[0]["content"] == "needle = 1\n"


def test_retrieval_symbols_maps_python_ast_bare_cr_lines_to_physical_lines(
    tmp_path: Path,
) -> None:
    src = tmp_path / "bare_cr_ast.py"
    src.write_bytes(b'"""a\rb"""\ndef target():\n    pass\n')

    chunks = chunk_file(str(src), chunk_size=1, overlap=0, chunk_mode="fixed-window")
    assert [(chunk.start_line, chunk.end_line) for chunk in chunks] == [(1, 1), (2, 2), (3, 3)]

    order, evidence = symbol_ranking(chunks, "target")
    assert order == [1]
    assert chunks[order[0]].start_line == 2
    assert chunks[order[0]].text == "def target():\n"
    assert evidence["parsed_files"] == 1
    assert evidence["skipped_files"] == {}
    assert evidence["matched_symbols"] == ["target"]
