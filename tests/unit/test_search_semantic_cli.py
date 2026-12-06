"""Regression tests for TG-04: `tg search --semantic` with zero literal regex matches."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app
from tensor_grep.core.pipeline import BackendExecutionError
from tensor_grep.core.retrieval_dense import DenseUnavailableError

runner = CliRunner()


class _FakeDenseModel:
    """Deterministic lightweight embedding model for offline unit tests."""

    def encode(self, texts: list[str]) -> np.ndarray:
        rows = []
        for text in texts:
            lower = text.lower()
            rows.append([
                float("tax" in lower or "sales" in lower),
                float("invoice" in lower or "subtotal" in lower),
                float("auth" in lower or "token" in lower),
                0.1,
            ])
        return np.asarray(rows, dtype=np.float32)


def _write_invoice_fixture(root: Path) -> None:
    (root / "invoice.py").write_text(
        "def create_invoice(subtotal, tax_rate):\n"
        "    # Compute sales tax for an invoice\n"
        "    tax = subtotal * tax_rate\n"
        "    return subtotal + tax\n",
        encoding="utf-8",
    )
    (root / "auth.py").write_text(
        "def verify_token(token):\n    return token == 'ok'\n",
        encoding="utf-8",
    )


def test_search_semantic_zero_regex_match_runs_hybrid_when_dense_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        lambda: (_FakeDenseModel(), {}),
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path), "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["total_matches"] >= 1
    assert payload["routing_reason"] == "semantic_hybrid_fallback"
    assert any("invoice.py" in m["file"] for m in payload["matches"])


def test_search_semantic_zero_regex_match_plain_text_not_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        lambda: (_FakeDenseModel(), {}),
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path)],
    )
    assert res.exit_code == 0, res.output
    assert "invoice.py" in res.stdout


def test_search_semantic_zero_regex_match_degrades_on_dense_unavailable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )

    def _raise_unavailable() -> tuple[Any, dict[str, Any]]:
        raise DenseUnavailableError("dense model temporarily unavailable")

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        _raise_unavailable,
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path), "--json"],
    )
    assert res.exit_code == 0, res.output
    assert "dense model temporarily unavailable" in res.stderr
    payload = json.loads(res.stdout)
    assert payload["total_matches"] >= 1
    assert payload["routing_reason"] == "semantic_bm25_fallback"
    assert payload["rank_fallback_reason"] == "dense model temporarily unavailable"


def test_search_semantic_zero_regex_match_fails_closed_on_backend_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )

    def _raise_backend_error() -> tuple[Any, dict[str, Any]]:
        raise BackendExecutionError("corrupt dense model directory")

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        _raise_backend_error,
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path)],
    )
    assert res.exit_code == 2
    assert "corrupt dense model directory" in res.stderr


def test_search_semantic_zero_regex_match_degrades_on_dense_query_time_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )

    class _QueryDimMismatchDenseModel(_FakeDenseModel):
        def __init__(self) -> None:
            self._calls = 0

        def encode(self, texts: list[str]) -> np.ndarray:
            self._calls += 1
            if self._calls > 1:
                return np.asarray([[1.0, 0.0] for _ in texts], dtype=np.float32)
            return super().encode(texts)

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        lambda: (_QueryDimMismatchDenseModel(), {}),
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path), "--json"],
    )
    assert res.exit_code == 0, res.output
    assert "dim mismatch" in res.stderr
    payload = json.loads(res.stdout)
    assert payload["total_matches"] >= 1
    assert payload["routing_reason"] == "semantic_bm25_fallback"
    assert "dim mismatch" in payload["rank_fallback_reason"]


def test_search_semantic_zero_regex_match_json_backend_error_is_structured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )

    def _raise_backend_error() -> tuple[Any, dict[str, Any]]:
        raise BackendExecutionError("corrupt dense model directory")

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        _raise_backend_error,
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path), "--json"],
    )
    assert res.exit_code == 2
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["error"] == "semantic_backend_error"
    assert "corrupt dense model directory" in payload["detail"]


def test_search_semantic_preserves_rank_chunks_fallback_and_fills_top_k_after_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [f"filler_{i} = {i}\n" for i in range(45)]
    # Line 28 (1-indexed) sits in the overlap between chunk 0 (1..30) and chunk 1 (26..45),
    # so both overlapping chunks resolve to the exact same representative line and deduplicate.
    lines[27] = "result = 'tax invoice'\n"
    (tmp_path / "a.py").write_text("".join(lines), encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "def compute_tax():\n    return 'tax invoice'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        lambda: (_FakeDenseModel(), {}),
    )

    def _fake_rank_chunks(
        query: str,
        chunks: list[Any],
        **kwargs: Any,
    ) -> tuple[list[int], str | None]:
        # Put two overlapping chunks from a.py first (which deduplicate to the same rep line),
        # followed by b.py's chunk at index >= 2; with -m 2, full fused_order must still fill 2 hits.
        a_indices = [i for i, c in enumerate(chunks) if c.file_path.endswith("a.py")]
        b_indices = [i for i, c in enumerate(chunks) if c.file_path.endswith("b.py")]
        assert len(a_indices) >= 2 and len(b_indices) >= 1
        return [a_indices[0], a_indices[1], b_indices[0]], "symbol channel degraded"

    monkeypatch.setattr("tensor_grep.core.reranker.rank_chunks", _fake_rank_chunks)

    res = runner.invoke(
        app,
        ["search", "--semantic", "-m", "2", "calculate sales tax", str(tmp_path), "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["rank_fallback_reason"] == "symbol channel degraded"
    assert payload["total_matches"] == 2
    assert any(m["file"].endswith("b.py") for m in payload["matches"])


def test_search_index_python_path_emits_disclosed_fallback_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    fake_native = tmp_path / "tg.exe"
    fake_native.write_bytes(b"native")
    monkeypatch.delenv("TG_REEXEC_GUARD", raising=False)
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: fake_native)
    monkeypatch.setattr(
        "tensor_grep.cli.main._delegate_to_native_tg_search",
        lambda *args, **kwargs: pytest.fail("inner native delegation must not drop --index"),
    )
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (False, "dense unavailable"),
    )

    # 1. Python-only combination (--index --semantic) with native binary present still discloses fallback.
    res_sem = runner.invoke(
        app,
        ["search", "--index", "--semantic", "create_invoice", str(tmp_path)],
    )
    assert res_sem.exit_code == 0, res_sem.output
    assert "falling back to unindexed search" in res_sem.stderr
    assert "create_invoice" in res_sem.stdout

    # 2. --index --json through Typer bypasses inner native delegation and discloses fallback.
    res_json = runner.invoke(
        app,
        ["search", "--index", "--json", "create_invoice", str(tmp_path)],
    )
    assert res_json.exit_code == 0, res_json.output
    assert "falling back to unindexed search" in res_json.stderr
    payload = json.loads(res_json.stdout)
    assert payload["total_matches"] >= 1

    # 3. --index --quiet suppresses match stdout but still discloses fallback on stderr.
    res_quiet = runner.invoke(
        app,
        ["search", "--index", "--quiet", "create_invoice", str(tmp_path)],
    )
    assert res_quiet.exit_code == 0, res_quiet.output
    assert res_quiet.stdout == ""
    assert "falling back to unindexed search" in res_quiet.stderr


def test_search_semantic_zero_regex_match_corpus_chunk_cap_skips_dense_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_invoice_fixture(tmp_path)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr("tensor_grep.cli.main._SEMANTIC_CORPUS_CHUNK_CAP", 1)
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (True, None),
    )
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        lambda: pytest.fail("load_preferred_dense_model must not be called past corpus_chunk_cap"),
    )
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.DenseIndex",
        lambda *args, **kwargs: pytest.fail("DenseIndex must not be called past corpus_chunk_cap"),
    )

    res = runner.invoke(
        app,
        ["search", "--semantic", "calculate sales tax", str(tmp_path), "--json"],
    )
    assert res.exit_code == 0, res.output
    assert "corpus chunk cap (1)" in res.stderr
    payload = json.loads(res.stdout)
    assert payload["total_matches"] >= 1
    assert payload["routing_reason"] == "semantic_bm25_fallback"
    assert "corpus chunk cap (1)" in payload["rank_fallback_reason"]
