"""Unit tests for cAST structural chunking (arXiv:2506.15655) and identifier-aware BM25 (arXiv:2611.20455)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.core.reranker import rerank_by_bm25, rerank_hybrid
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.core.retrieval_bm25 import Bm25Index
from tensor_grep.core.retrieval_chunker import (
    Chunk,
    chunk_file,
    chunk_file_structural,
    current_chunker_mode,
)
from tensor_grep.core.retrieval_lexical import score_term_overlap, split_terms


def _non_ws_len(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


@pytest.mark.parametrize(
    ("filename", "source", "fn_a", "fn_b"),
    [
        (
            "handlers.py",
            (
                "def alpha_handler(x: int) -> int:\n"
                "    step = x + 1\n"
                "    return step * 2\n\n"
                "def beta_handler(y: int) -> int:\n"
                "    step = y + 3\n"
                "    return step * 4\n"
            ),
            "alpha_handler",
            "beta_handler",
        ),
        (
            "handlers.ts",
            (
                "export function alphaHandler(x: number): number {\n"
                "  const step = x + 1;\n"
                "  return step * 2;\n"
                "}\n\n"
                "export function betaHandler(y: number): number {\n"
                "  const step = y + 3;\n"
                "  return step * 4;\n"
                "}\n"
            ),
            "alphaHandler",
            "betaHandler",
        ),
        (
            "handlers.rs",
            (
                "pub fn alpha_handler(x: i32) -> i32 {\n"
                "    let step = x + 1;\n"
                "    step * 2\n"
                "}\n\n"
                "pub fn beta_handler(y: i32) -> i32 {\n"
                "    let step = y + 3;\n"
                "    step * 4\n"
                "}\n"
            ),
            "alpha_handler",
            "beta_handler",
        ),
        (
            "handlers.go",
            (
                "package main\n\n"
                "func alphaHandler(x int) int {\n"
                "\tstep := x + 1\n"
                "\treturn step * 2\n"
                "}\n\n"
                "func betaHandler(y int) int {\n"
                "\tstep := y + 3\n"
                "\treturn step * 4\n"
                "}\n"
            ),
            "alphaHandler",
            "betaHandler",
        ),
        (
            "Handlers.java",
            (
                "class Handlers {\n"
                "    int alphaHandler(int x) {\n"
                "        int step = x + 1;\n"
                "        return step * 2;\n"
                "    }\n\n"
                "    int betaHandler(int y) {\n"
                "        int step = y + 3;\n"
                "        return step * 4;\n"
                "    }\n"
                "}\n"
            ),
            "alphaHandler",
            "betaHandler",
        ),
        (
            "handlers.c",
            (
                "int alpha_handler(int x) {\n"
                "    int step = x + 1;\n"
                "    return step * 2;\n"
                "}\n\n"
                "int beta_handler(int y) {\n"
                "    int step = y + 3;\n"
                "    return step * 4;\n"
                "}\n"
            ),
            "alpha_handler",
            "beta_handler",
        ),
    ],
)
def test_cast_preserves_intact_scopes_across_languages(
    tmp_path: Path,
    filename: str,
    source: str,
    fn_a: str,
    fn_b: str,
) -> None:
    path = tmp_path / filename
    path.write_text(source, encoding="utf-8")

    # Budget fits each function independently, never both together.
    fn_a_end = source.index(fn_b)
    budget = max(_non_ws_len(source[:fn_a_end]), _non_ws_len(source[fn_a_end:])) + 4
    chunks = chunk_file_structural(str(path), budget=budget)

    assert len(chunks) >= 2
    assert any(fn_a in c.text and fn_b not in c.text for c in chunks)
    assert any(fn_b in c.text and fn_a not in c.text for c in chunks)
    for c in chunks:
        assert isinstance(c, Chunk)
        assert c.start_line >= 1
        assert c.end_line >= c.start_line


def test_cast_oversized_follower_does_not_pollute_preceding_intact_function(
    tmp_path: Path,
) -> None:
    small_fn = "def small_helper(x: int) -> int:\n    return x + 1\n"
    big_body = "".join(f"    item_{i} = {i} * 2\n" for i in range(25))
    big_fn = (
        f"def oversized_pipeline(arg_one: int, arg_two: int) -> int:\n{big_body}    return item_0\n"
    )
    src = tmp_path / "mixed.py"
    src.write_text(f"{small_fn}\n{big_fn}", encoding="utf-8")

    # Budget fits small_helper + signature of oversized_pipeline, but NOT oversized_pipeline whole.
    budget = _non_ws_len(small_fn) + 80
    chunks = chunk_file_structural(str(src), budget=budget)

    assert len(chunks) >= 3
    assert "small_helper" in chunks[0].text
    assert "oversized_pipeline" not in chunks[0].text
    assert "oversized_pipeline" in chunks[1].text


def test_cast_greedy_sibling_merge_and_chunk_mode_contracts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "module.py"
    src.write_text(
        "def f1(alpha_value):\n    return alpha_value + 100001\n\n"
        "def f2(beta_value):\n    return beta_value + 200002\n\n"
        "def f3(gamma_value):\n    return gamma_value + 300003\n",
        encoding="utf-8",
    )

    monkeypatch.delenv("TG_CHUNKER", raising=False)
    assert current_chunker_mode() == "fixed-window"
    assert current_chunker_mode("auto") == "fixed-window"
    assert current_chunker_mode("structural") == "structural"
    assert current_chunker_mode("fixed-window") == "fixed-window"

    # Explicit structural opt-in works even when TG_CHUNKER is unset (budget=80 fits each
    # ~42-char function alone, never two together).
    structural = chunk_file(str(src), chunk_size=2, overlap=0, chunk_mode="structural")
    assert len(structural) == 3
    assert "f1" in structural[0].text and "f2" not in structural[0].text

    # Default / auto stays byte-identical to fixed-window when TG_CHUNKER is unset.
    assert chunk_file(str(src), chunk_size=2, overlap=0) == chunk_file(
        str(src), chunk_size=2, overlap=0, chunk_mode="auto"
    )
    assert chunk_file(str(src), chunk_size=2, overlap=0, chunk_mode="fixed-window") == chunk_file(
        str(src), chunk_size=2, overlap=0
    )

    # Larger budget merges small adjacent siblings back into one chunk.
    merged = chunk_file_structural(str(src), budget=500)
    assert len(merged) == 1


def test_cast_reranker_structural_opt_in_and_fallbacks(tmp_path: Path) -> None:
    py_file = tmp_path / "ops.py"
    py_file.write_text(
        "def verify_jwt_signature(token: str) -> bool:\n"
        "    return bool(token)\n\n"
        "def render_dashboard(title: str) -> str:\n"
        "    return title\n",
        encoding="utf-8",
    )
    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("plain text fallback\nsecond line\n", encoding="utf-8")

    # Unsupported suffix falls back gracefully to line windows.
    assert chunk_file(str(txt_file), chunk_mode="structural") == chunk_file(
        str(txt_file), chunk_mode="fixed-window"
    )

    result = SearchResult(
        matches=[
            MatchLine(line_number=5, text="    return title", file=str(py_file)),
            MatchLine(line_number=2, text="    return bool(token)", file=str(py_file)),
        ],
        total_matches=2,
    )
    bm25_ranked = rerank_by_bm25(
        result,
        "verify jwt signature",
        [str(py_file)],
        chunk_size=2,
        overlap=0,
        chunk_mode="structural",
    )
    assert bm25_ranked.matches[0].line_number == 2

    hybrid_ranked = rerank_hybrid(
        result,
        "verify jwt signature",
        [str(py_file)],
        chunk_size=2,
        overlap=0,
        chunk_mode="structural",
    )
    assert hybrid_ranked.matches[0].line_number == 2


def test_identifier_aware_tokenization_and_bm25_exact_match_priority() -> None:
    assert split_terms("parseHTTPResponse") == ["parsehttpresponse", "parse", "http", "response"]
    assert split_terms("parse_invoice_total") == [
        "parse_invoice_total",
        "parse",
        "invoice",
        "total",
    ]
    assert split_terms("pkg.HttpClient.sendRequest") == [
        "pkg.httpclient.sendrequest",
        "pkg",
        "httpclient",
        "http",
        "client",
        "sendrequest",
        "send",
        "request",
    ]
    assert split_terms("crate::net::TcpStream") == [
        "crate::net::tcpstream",
        "crate",
        "net",
        "tcpstream",
        "tcp",
        "stream",
    ]
    assert split_terms("plain") == ["plain"]
    assert score_term_overlap(["http", "response"], "def parseHTTPResponse(): pass") == 2

    chunks = [
        Chunk(
            file_path="shuffled.py",
            start_line=1,
            end_line=1,
            text="def invoice_total_parse(): pass",
        ),
        Chunk(
            file_path="split.py",
            start_line=1,
            end_line=1,
            text="def helper(): parse(invoice, total)",
        ),
        Chunk(
            file_path="exact.py", start_line=1, end_line=1, text="def parse_invoice_total(): pass"
        ),
        Chunk(
            file_path="namespaced.rs", start_line=1, end_line=1, text="use crate::net::TcpStream;"
        ),
    ]
    bm25 = Bm25Index(chunks)

    # Exact identifier query must rank exact match strictly highest.
    exact_hits = bm25.query("parse_invoice_total", top_k=4)
    assert exact_hits[0][0] == 2
    assert exact_hits[0][1] > exact_hits[1][1]

    # Sub-token semantic query still matches all relevant identifier styles.
    sub_hits = bm25.query("tcp stream", top_k=4)
    assert sub_hits and sub_hits[0][0] == 3

    # Namespaced exact match hits first.
    ns_hits = bm25.query("crate::net::TcpStream", top_k=4)
    assert ns_hits and ns_hits[0][0] == 3


@pytest.mark.parametrize(
    ("filename", "source"),
    [
        (
            "compact.js",
            (
                "function alpha(x){return x+1;} function beta(y){\n"
                "  const a = y + 1;\n"
                "  const b = a + 2;\n"
                "  return b;\n"
                "}\n"
            ),
        ),
        (
            "compact.ts",
            (
                "export function f1(x: number): number { return x; } export function f2(y: number): number {\n"
                "  const step1 = y + 10;\n"
                "  const step2 = step1 * 2;\n"
                "  return step2;\n"
                "}\n"
            ),
        ),
        (
            "compact.rs",
            (
                "pub fn f1(x: i32) -> i32 { x + 1 } pub fn f2(y: i32) -> i32 {\n"
                "    let a = y + 2;\n"
                "    let b = a + 3;\n"
                "    b\n"
                "}\n"
            ),
        ),
        (
            "compact.c",
            (
                "int f1(int x) { return x + 1; } int f2(int y) {\n"
                "    int a = y + 2;\n"
                "    int b = a + 3;\n"
                "    return b;\n"
                "}\n"
            ),
        ),
    ],
)
def test_cast_compact_same_line_code_has_zero_duplicate_line_spans(
    tmp_path: Path, filename: str, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.core import retrieval_chunker

    def _fail_fallback(*_args: object, **_kwargs: object) -> list[object]:
        raise AssertionError("expected structural chunking, not fixed-window fallback")

    monkeypatch.setattr(retrieval_chunker, "_chunk_file_line_windows", _fail_fallback)

    path = tmp_path / filename
    path.write_text(source, encoding="utf-8")

    # Small budget forces splitting of the second multi-line function while first shares line 1.
    chunks = chunk_file_structural(str(path), budget=35, overlap_context=0)
    assert len(chunks) >= 2, f"expected multi-chunk structural split, got {chunks}"

    seen_spans: set[tuple[int, int]] = set()
    for idx, chunk in enumerate(chunks):
        span = (chunk.start_line, chunk.end_line)
        assert span not in seen_spans, f"duplicate line span {span} in {chunks}"
        seen_spans.add(span)
        if idx > 0:
            assert chunk.start_line > chunks[idx - 1].end_line, (
                f"overlapping line span at {idx}: {chunks[idx - 1]} vs {chunk}"
            )


def test_cast_pre_read_size_cap_and_depth_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.core import retrieval_chunker

    oversized = tmp_path / "huge.py"
    oversized.write_text("def a():\n    return 1\n" * 10, encoding="utf-8")
    monkeypatch.setattr(retrieval_chunker, "MAX_CHUNK_FILE_BYTES", 32)
    assert chunk_file_structural(str(oversized)) == []
    assert chunk_file(str(oversized)) == []

    # Deep nesting > MAX_CAST_DEPTH falls back cleanly to bounded line slicing without RecursionError.
    monkeypatch.undo()
    nested = tmp_path / "deep.py"
    lines = ["def deep(x):\n"]
    for i in range(40):
        lines.append(f"    if x > {i}:\n")
        lines.append(f"        x = x + {i}\n")
    lines.append("    return x\n")
    nested.write_text("".join(lines), encoding="utf-8")
    monkeypatch.setattr(retrieval_chunker, "MAX_CAST_DEPTH", 3)
    deep_chunks = chunk_file_structural(str(nested), budget=80, overlap_context=0)
    assert len(deep_chunks) >= 2
    assert any("def deep" in c.text for c in deep_chunks)
    assert any("return x" in c.text for c in deep_chunks)
