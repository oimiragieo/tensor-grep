"""Regression tests for Cycle 16 Slice C core state, retrieval, checkpoint, daemon, and doctor fixes."""

from __future__ import annotations

import hashlib
import json
import struct
import threading
import warnings
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import checkpoint_store, doctor_report, session_daemon
from tensor_grep.core import (
    hybrid_rrf,
    reranker,
    retrieval_chunker,
    retrieval_fusion,
    semantic_index,
)
from tensor_grep.core.config import ConfigurationError, SearchConfig
from tensor_grep.core.pipeline import Pipeline


# 1. [HIGH] Pipeline rejects explicit gpu_device_ids when pcre2=True.
def test_pipeline_pcre2_rejects_explicit_gpu_device_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: True)
    with pytest.raises(ConfigurationError, match=r"PCRE2 \(--pcre2\) search has no GPU backend"):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="foo", pcre2=True, gpu_device_ids=[0]),
        )


def test_pipeline_pcre2_without_gpu_device_ids_selects_ripgrep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: True)
    pipeline = Pipeline(
        force_cpu=False,
        config=SearchConfig(query_pattern="foo", pcre2=True),
    )
    assert isinstance(pipeline.backend, RipgrepBackend)
    assert pipeline.selected_backend_reason == "pcre2_explicit_ripgrep"


# 2. [MEDIUM] HybridSQLiteIndex._vector_rankings rejects non-finite / overflowing query_vec norms.
@pytest.mark.parametrize(
    "query_vec",
    [
        [float("nan"), 1.0],
        [float("inf"), 1.0],
        [float("-inf"), 1.0],
        [1e200, 1e200],
    ],
)
@pytest.mark.parametrize("use_numpy", [True, False])
def test_hybrid_rrf_rejects_non_finite_or_overflowing_query_vec(
    query_vec: list[float], use_numpy: bool
) -> None:
    idx = hybrid_rrf.HybridSQLiteIndex(":memory:")
    try:
        idx.upsert_documents([
            ("d1", "alpha", [1.0, 0.0]),
            ("d2", "beta", [0.0, 1.0]),
        ])
        ctx = patch.object(hybrid_rrf, "np", None) if not use_numpy else warnings.catch_warnings()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            if use_numpy:
                assert idx._vector_rankings(query_vec, limit=10) == {}
                assert idx.search("unrelated", query_vec=query_vec, limit=10) == []
            else:
                with ctx:
                    assert idx._vector_rankings(query_vec, limit=10) == {}
                    assert idx.search("unrelated", query_vec=query_vec, limit=10) == []
        runtime_warnings = [w for w in caught if issubclass(w.category, RuntimeWarning)]
        assert runtime_warnings == []
    finally:
        idx.close()


def test_hybrid_rrf_valid_query_vec_and_cosine_finiteness_controls() -> None:
    idx = hybrid_rrf.HybridSQLiteIndex(":memory:")
    try:
        idx.upsert_documents([
            ("d1", "alpha", [1.0, 0.0]),
            ("d2", "beta", [0.0, 1.0]),
        ])
        raw_nan_blob = struct.pack("<2e", float("nan"), 1.0)
        raw_inf_blob = struct.pack("<2e", float("inf"), 1.0)
        idx._conn.executemany(
            "INSERT INTO documents(doc_id, inline_content, embedding_blob, binary_blob) "
            "VALUES (?, ?, ?, NULL)",
            [
                ("bad_doc", "corrupt nan", raw_nan_blob),
                ("inf_doc", "corrupt inf", raw_inf_blob),
            ],
        )
        idx._conn.commit()

        np_rankings = idx._vector_rankings([1.0, 0.0], limit=10)
        assert np_rankings == {"d1": 1, "d2": 2}
        with patch.object(hybrid_rrf, "np", None):
            py_rankings = idx._vector_rankings([1.0, 0.0], limit=10)
        assert py_rankings == {"d1": 1, "d2": 2}
        # Overflowing doc norm in pure-Python path skips the doc instead of scoring 0.0.
        with (
            patch.object(hybrid_rrf, "np", None),
            patch.object(
                hybrid_rrf,
                "_unpack_embedding_py",
                side_effect=lambda blob: (
                    [1e200, 0.0] if blob == raw_nan_blob else struct.unpack("<2e", blob)
                ),
            ),
        ):
            overflow_rankings = idx._vector_rankings([1.0, 0.0], limit=10)
        assert "bad_doc" not in overflow_rankings
        assert "inf_doc" not in overflow_rankings
        assert overflow_rankings == {"d1": 1, "d2": 2}
    finally:
        idx.close()

    assert hybrid_rrf._cosine_similarity_py([float("nan"), 1.0], [1.0, 0.0]) == 0.0
    assert hybrid_rrf._cosine_similarity_py([float("inf"), 1.0], [1.0, 0.0]) == 0.0
    assert hybrid_rrf._cosine_similarity_py([1e200, 1e200], [1.0, 0.0]) == 0.0
    assert hybrid_rrf._cosine_similarity_py([1e155, 0.0], [1e155, 0.0]) == 0.0
    assert hybrid_rrf._cosine_similarity_py([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)


# 3. [LOW] undo_checkpoint resets overwrite_error on retry after KeyboardInterrupt/SystemExit.
def test_undo_checkpoint_clears_stale_overwrite_error_on_interrupt_retry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("v1", encoding="utf-8")
    ckpt = checkpoint_store.create_checkpoint(str(root))
    target.write_text("v2", encoding="utf-8")

    calls = {"ov": 0, "rm": 0}

    def fake_overwrites(*_args: Any, **_kwargs: Any) -> list[Path]:
        calls["ov"] += 1
        if calls["ov"] == 1:
            raise RuntimeError("stale iteration 1 overwrite error")
        return []

    def fake_removes(*_args: Any, **_kwargs: Any) -> list[Path]:
        calls["rm"] += 1
        if calls["rm"] == 1:
            raise KeyboardInterrupt("interrupt during remove rollback")
        return []

    with (
        patch.object(
            checkpoint_store, "publish_restored_file", side_effect=OSError("initial disk full")
        ),
        patch.object(checkpoint_store, "rollback_overwrites", side_effect=fake_overwrites),
        patch.object(checkpoint_store, "rollback_removes", side_effect=fake_removes),
        pytest.raises(KeyboardInterrupt, match="interrupt during remove rollback") as exc_info,
    ):
        checkpoint_store.undo_checkpoint(ckpt.checkpoint_id, str(root))

    assert calls == {"ov": 2, "rm": 2}
    assert isinstance(exc_info.value.__cause__, OSError)
    assert str(exc_info.value.__cause__) == "initial disk full"


def test_undo_checkpoint_preserves_current_iteration_overwrite_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("v1", encoding="utf-8")
    ckpt = checkpoint_store.create_checkpoint(str(root))
    target.write_text("v2", encoding="utf-8")

    with (
        patch.object(
            checkpoint_store, "publish_restored_file", side_effect=OSError("initial disk full")
        ),
        patch.object(
            checkpoint_store,
            "rollback_overwrites",
            side_effect=RuntimeError("current overwrite failure"),
        ),
        patch.object(checkpoint_store, "rollback_removes", return_value=[]),
        pytest.raises(RuntimeError, match="current overwrite failure"),
    ):
        checkpoint_store.undo_checkpoint(ckpt.checkpoint_id, str(root))


# 4. [LOW] chunk_file_structural clamps negative overlap_context instead of inverting spans.
def test_chunk_file_structural_clamps_negative_overlap_context(tmp_path: Path) -> None:
    src = tmp_path / "sample.py"
    src.write_text(
        "def foo():\n    a = 1\n    b = 2\n    c = 3\n    return a + b + c\n",
        encoding="utf-8",
    )
    clamped = retrieval_chunker.chunk_file_structural(str(src), budget=1200, overlap_context=-5)
    baseline = retrieval_chunker.chunk_file_structural(str(src), budget=1200, overlap_context=0)
    assert clamped
    assert all(c.start_line <= c.end_line and c.text for c in clamped)
    assert clamped == baseline


# 5. [LOW] rank_chunks validates/caps TG_RERANK_BUDGET_MS before spawning the worker thread.
@pytest.mark.parametrize(
    ("raw_budget", "expected_timeout_s"),
    [
        ("1000000000000", 60.0),
        ("1" + "0" * 400, 60.0),
        ("0", 2.0),
        ("-5", 2.0),
        ("nan", 2.0),
        ("inf", 2.0),
        ("500", 0.5),
    ],
)
def test_rank_chunks_clamps_and_defaults_rerank_budget_ms(
    monkeypatch: pytest.MonkeyPatch, raw_budget: str, expected_timeout_s: float
) -> None:
    monkeypatch.setenv("TG_RERANK_BUDGET_MS", raw_budget)
    chunk = retrieval_chunker.Chunk(
        file_path="a.py", start_line=1, end_line=1, text="def foo(): pass\n"
    )
    seen_timeouts: list[float | None] = []
    real_join = threading.Thread.join

    def spy_join(self: threading.Thread, timeout: float | None = None) -> None:
        if self.name == "tg-late-rerank":
            seen_timeouts.append(timeout)
        real_join(self, timeout=timeout)

    class _FakeLate:
        def rerank(self, _query: str, _texts: list[str], head: list[int]) -> list[int]:
            return head

    from tensor_grep.core.retrieval_bm25 import Bm25Index

    with patch.object(threading.Thread, "join", spy_join):
        order, reason = reranker.rank_chunks(
            "foo",
            [chunk],
            bm25_index=Bm25Index([chunk]),
            dense_index=None,
            hybrid=False,
            late_reranker=_FakeLate(),  # type: ignore[arg-type]
        )

    assert order == [0]
    assert reason is None
    assert seen_timeouts == [expected_timeout_s]


# 6. [LOW] semantic_index validates chunk field types inside try and rejects overlap < 0 on empty input.
@pytest.mark.parametrize(
    "bad_records",
    [
        [{"file_path": "a.py", "start_line": 1, "end_line": 1, "text": 123}],
        [{"file_path": 123, "start_line": 1, "end_line": 1, "text": "ok"}],
        [{"file_path": "a.py", "start_line": True, "end_line": 1, "text": "ok"}],
        [{"file_path": "a.py", "start_line": 1, "end_line": "2", "text": "ok"}],
        [{"file_path": "a.py", "start_line": 0, "end_line": 1, "text": "ok"}],
        [{"file_path": "a.py", "start_line": -1, "end_line": 1, "text": "ok"}],
        [{"file_path": "a.py", "start_line": 3, "end_line": 2, "text": "ok"}],
        ["not-a-dict"],
    ],
)
def test_semantic_index_load_or_warn_rejects_malformed_chunk_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_records: list[Any]
) -> None:
    index_dir = tmp_path / "sem_idx"
    index_dir.mkdir()
    chunks_bytes = json.dumps(bad_records).encode("utf-8")
    (index_dir / semantic_index._CHUNKS_NAME).write_bytes(chunks_bytes)
    meta = {
        "fingerprint": semantic_index.compute_fingerprint([]),
        "chunks_sha256": hashlib.sha256(chunks_bytes).hexdigest(),
        "file_count": 0,
        "chunk_count": len(bad_records),
        "version": semantic_index.INDEX_VERSION,
        "chunker_mode": semantic_index.current_chunker_mode(),
        "files": [],
    }
    (index_dir / semantic_index._META_NAME).write_text(json.dumps(meta), encoding="utf-8")

    assert semantic_index.load_or_warn(index_dir) is None
    assert "corrupt" in capsys.readouterr().err


def test_semantic_index_load_or_warn_accepts_valid_line_range(tmp_path: Path) -> None:
    index_dir = tmp_path / "sem_idx"
    index_dir.mkdir()
    records = [{"file_path": "a.py", "start_line": 1, "end_line": 1, "text": "hello world"}]
    chunks_bytes = json.dumps(records).encode("utf-8")
    (index_dir / semantic_index._CHUNKS_NAME).write_bytes(chunks_bytes)
    meta = {
        "fingerprint": semantic_index.compute_fingerprint([]),
        "chunks_sha256": hashlib.sha256(chunks_bytes).hexdigest(),
        "file_count": 0,
        "chunk_count": 1,
        "version": semantic_index.INDEX_VERSION,
        "chunker_mode": semantic_index.current_chunker_mode(),
        "files": [],
    }
    (index_dir / semantic_index._META_NAME).write_text(json.dumps(meta), encoding="utf-8")

    loaded = semantic_index.load_or_warn(index_dir)
    assert loaded is not None
    assert loaded.query("hello")


def test_semantic_index_load_or_warn_catches_bm25_type_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "mod.py"
    src.write_text("def hello():\n    return 1\n", encoding="utf-8")
    index_dir = tmp_path / "sem_idx"
    semantic_index.build_and_save([str(src)], index_dir)
    assert semantic_index.load_or_warn(index_dir) is not None

    with patch.object(semantic_index, "Bm25Index", side_effect=TypeError("boom")):
        assert semantic_index.load_or_warn(index_dir) is None
    assert "corrupt" in capsys.readouterr().err


def test_semantic_index_build_and_save_rejects_negative_overlap_on_empty_files(
    tmp_path: Path,
) -> None:
    index_dir = tmp_path / "sem_idx"
    with pytest.raises(ValueError, match="non-negative"):
        semantic_index.build_and_save([], index_dir, chunk_size=5, overlap=-5)

    assert semantic_index.build_and_save([], index_dir, chunk_size=5, overlap=0).chunks == []


# 7. [LOW] reciprocal_rank_fusion rejects non-finite, negative, and bool weights.
@pytest.mark.parametrize(
    "bad_weights",
    [
        [float("nan"), 1.0],
        [float("inf"), 1.0],
        [float("-inf"), 1.0],
        [-1.0],
        [True],
    ],
)
def test_reciprocal_rank_fusion_rejects_invalid_weights(bad_weights: list[Any]) -> None:
    rankings = [[0], [1]] if len(bad_weights) == 2 else [[0]]
    with pytest.raises(ValueError, match="finite and non-negative"):
        retrieval_fusion.reciprocal_rank_fusion(rankings, weights=bad_weights, combine="max")
    with pytest.raises(ValueError, match="finite and non-negative"):
        retrieval_fusion.reciprocal_rank_fusion_explained(
            rankings,
            weights=bad_weights,
            combine="max",
            leg_names=[f"leg_{i}" for i in range(len(rankings))],
        )


def test_reciprocal_rank_fusion_accepts_zero_and_positive_finite_weights() -> None:
    assert retrieval_fusion.reciprocal_rank_fusion(
        [[0], [1]], weights=[0.0, 1.5], combine="max"
    ) == [1, 0]


# 8. [LOW] _configured_lifecycle_seconds rejects nan/inf and preserves non-positive disables.
@pytest.mark.parametrize("raw", ["nan", "inf", "-inf", "not-a-number"])
def test_configured_lifecycle_seconds_rejects_non_finite(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    env = "TG_SESSION_DAEMON_IDLE_SECONDS"
    monkeypatch.setenv(env, raw)
    assert session_daemon._configured_lifecycle_seconds(env, 42.0) == 42.0


def test_configured_lifecycle_seconds_preserves_finite_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = "TG_SESSION_DAEMON_IDLE_SECONDS"
    monkeypatch.setenv(env, "0")
    assert session_daemon._configured_lifecycle_seconds(env, 42.0) == 0.0
    monkeypatch.setenv(env, "12.5")
    assert session_daemon._configured_lifecycle_seconds(env, 42.0) == 12.5


# 9. [LOW] _doctor_version_tuple requires ASCII digits.
@pytest.mark.parametrize(
    "version_text",
    [
        "\u0661.\u0660",
        "\u0662.\u0661.\u0662\u0661",
        "2.1.\u00b2",
    ],
)
def test_doctor_version_tuple_rejects_non_ascii_digits(version_text: str) -> None:
    assert doctor_report._doctor_version_tuple(version_text) is None


def test_doctor_installed_behind_pypi_rejects_non_ascii_and_accepts_ascii() -> None:
    assert (
        doctor_report._doctor_installed_behind_pypi("2.1.20", "\u0662.\u0661.\u0662\u0661") is None
    )
    assert doctor_report._doctor_installed_behind_pypi("2.1.20", "2.1.21") is True
    assert doctor_report._doctor_installed_behind_pypi("2.1.20", "2.1.20") is False
