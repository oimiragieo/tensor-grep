"""Regression tests for Cycle 17 Slice C core state, retrieval, checkpoint, daemon, and doctor fixes."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.cli import checkpoint_store, doctor_report, session_daemon
from tensor_grep.core import (
    cross_encoder,
    cross_encoder_assets,
    hybrid_rrf,
    registry_grounding,
    retrieval_dense,
    retrieval_late,
)
from tensor_grep.core.config import ConfigurationError, SearchConfig
from tensor_grep.core.pipeline import Pipeline
from tensor_grep.core.result import MatchLine, SearchResult


# 1. [HIGH] Pipeline honors engine="pcre2" and engine="auto" consistently with pcre2=True.
@pytest.mark.parametrize(
    ("kwargs", "expected_reason_fragment"),
    [
        ({"engine": "pcre2", "gpu_device_ids": [0]}, r"PCRE2 \(--engine pcre2\) search has no GPU"),
        ({"engine": "PCRE2", "gpu_device_ids": [0]}, r"PCRE2 \(--engine pcre2\) search has no GPU"),
        (
            {"engine": "auto", "gpu_device_ids": [0]},
            r"hybrid regex \(--engine auto\) search has no GPU",
        ),
        (
            {"engine": "AUTO", "gpu_device_ids": [0]},
            r"hybrid regex \(--engine auto\) search has no GPU",
        ),
    ],
)
def test_pipeline_engine_pcre2_and_auto_reject_explicit_gpu_device_ids(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, object],
    expected_reason_fragment: str,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: True)
    with pytest.raises(ConfigurationError, match=expected_reason_fragment):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="a(?=b)", **kwargs),  # type: ignore[arg-type]
        )


def test_pipeline_engine_pcre2_requires_pcre2_capable_rg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: False)
    with pytest.raises(ConfigurationError, match="PCRE2 requested"):
        Pipeline(
            force_cpu=False,
            config=SearchConfig(query_pattern="a(?=b)", engine="pcre2"),
        )


def test_pipeline_engine_pcre2_force_cpu_selects_pcre2_explicit_ripgrep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "supports_pcre2", lambda _self: True)
    pipeline = Pipeline(
        force_cpu=True,
        config=SearchConfig(query_pattern="a(?=b)", engine="pcre2"),
    )
    assert isinstance(pipeline.backend, RipgrepBackend)
    assert pipeline.selected_backend_reason == "pcre2_explicit_ripgrep"


def test_pipeline_engine_auto_without_rg_never_routes_to_heuristic_gpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)
    monkeypatch.setattr(RustCoreBackend, "is_available", lambda _self: True)
    cfg = SearchConfig(
        query_pattern=r"(ERROR|WARN).*timeout\s+\d+",
        engine="auto",
        input_total_bytes=512 * 1024 * 1024,
    )
    with pytest.raises(BackendExecutionError, match=r"--engine"):
        Pipeline(force_cpu=False, config=cfg)


def test_pipeline_engine_auto_with_rg_selects_ripgrep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    pipeline = Pipeline(
        force_cpu=False,
        config=SearchConfig(query_pattern="foo", engine="auto"),
    )
    assert isinstance(pipeline.backend, RipgrepBackend)
    assert pipeline.selected_backend_reason == "rg_default_fast_path"


# 2. [MEDIUM] _write_daemon_metadata_windows unlinks secret-bearing temp file on replace failure.
def test_write_daemon_metadata_windows_unlinks_temp_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sessions" / "daemon.json"
    monkeypatch.setattr(session_daemon, "_restrict_windows_file_to_current_user", lambda _p: None)
    monkeypatch.setattr(
        session_daemon,
        "replace_with_retry",
        lambda _src, _dst: (_ for _ in ()).throw(PermissionError("target locked")),
    )
    with pytest.raises(PermissionError, match="target locked"):
        session_daemon._write_daemon_metadata_windows(path, {"token": "super-secret"})
    assert list(path.parent.glob("*.tmp")) == []
    assert not path.exists()

    # An unlink failure during cleanup must not mask the original replace error.
    orig_unlink = Path.unlink

    def _fail_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.endswith(".tmp"):
            raise OSError("unlink locked")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _fail_unlink)
    with pytest.raises(PermissionError, match="target locked"):
        session_daemon._write_daemon_metadata_windows(path, {"token": "super-secret"})


def test_write_daemon_metadata_windows_publishes_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "sessions" / "daemon.json"
    monkeypatch.setattr(session_daemon, "_restrict_windows_file_to_current_user", lambda _p: None)
    session_daemon._write_daemon_metadata_windows(path, {"token": "super-secret"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"token": "super-secret"}
    assert list(path.parent.glob("*.tmp")) == []


# 3. [MEDIUM] _doctor_rust_binary_remediation refuses None == None version comparisons.
def test_doctor_rust_binary_remediation_rejects_unparseable_versions() -> None:
    remediation = doctor_report._doctor_rust_binary_remediation(
        rust_binary_version_status="mismatch",
        native_tg_binary_kind="standalone-executable",
        python_package_version_status="stale_editable",
        rust_binary_version="2.1.20-rc1",
        source_version="3.0.0-alpha1",
    )
    assert remediation is not None
    assert "up to date" not in remediation

    up_to_date = doctor_report._doctor_rust_binary_remediation(
        rust_binary_version_status="ok",
        native_tg_binary_kind="in-tree-release",
        python_package_version_status="stale_editable",
        rust_binary_version="2.1.20",
        source_version="2.1.20",
    )
    assert up_to_date is not None
    assert "up to date" in up_to_date


# 4. [LOW] HybridSQLiteIndex.upsert_documents updates binary_blob on same-batch duplicate doc_id.
def test_hybrid_rrf_updates_binary_blob_for_duplicate_doc_in_single_batch() -> None:
    idx = hybrid_rrf.HybridSQLiteIndex(":memory:")
    try:
        idx.upsert_documents([
            ("d1", "alpha", [float("nan"), 1.0]),
            ("d1", "alpha", [0.0, 1.0]),
        ])
        row = idx._conn.execute(
            "SELECT binary_blob FROM documents WHERE doc_id = ?",
            ("d1",),
        ).fetchone()
        assert row is not None
        assert hybrid_rrf.unpack_heaviside_1bit(row[0]) == [1, 1]

        idx.upsert_documents([("d1", "alpha", [float("nan"), 1.0])])
        row_after = idx._conn.execute(
            "SELECT binary_blob FROM documents WHERE doc_id = ?",
            ("d1",),
        ).fetchone()
        assert row_after is not None
        assert hybrid_rrf.unpack_heaviside_1bit(row_after[0]) == [0, 1]
    finally:
        idx.close()


def test_hybrid_rrf_quantize_only_duplicate_doc_in_single_batch() -> None:
    idx = hybrid_rrf.HybridSQLiteIndex(":memory:")
    try:
        idx.upsert_documents(
            [
                ("d1", "alpha", [float("nan"), 1.0]),
                ("d1", "alpha", [0.0, 1.0]),
            ],
            quantize_only=True,
        )
        row = idx._conn.execute(
            "SELECT embedding_blob, binary_blob FROM documents WHERE doc_id = ?",
            ("d1",),
        ).fetchone()
        assert row is not None
        assert row[0] is None
        assert hybrid_rrf.unpack_heaviside_1bit(row[1]) == [1, 1]
    finally:
        idx.close()


# 5. [LOW] apply_cross_encoder and registry_receipts honor deadline_monotonic=0.0.
@pytest.mark.parametrize("deadline", [0.0, -1.0])
def test_cross_encoder_honors_zero_and_negative_deadline(
    monkeypatch: pytest.MonkeyPatch, deadline: float
) -> None:
    from tensor_grep import rust_core

    called = False

    def score(*_args: object) -> list[float]:
        nonlocal called
        called = True
        return [1.0]

    monkeypatch.setattr(rust_core, "cross_encoder_scores", score, raising=False)
    monkeypatch.setattr(
        cross_encoder_assets,
        "scorer_assets",
        lambda _root, **_kwargs: (Path("m"), Path("t"), Path("r")),
    )
    res = SearchResult(matches=[MatchLine(1, "alpha", "a.py")])
    with pytest.raises(BackendExecutionError, match="deadline exceeded"):
        cross_encoder.apply_cross_encoder(res, "alpha", "auto", deadline_monotonic=deadline)
    assert called is False


def test_cross_encoder_allows_none_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep import rust_core

    seen_budgets: list[object] = []

    def score(*args: object) -> list[float]:
        seen_budgets.append(args[-1])
        return [1.0]

    monkeypatch.setattr(rust_core, "cross_encoder_scores", score, raising=False)
    monkeypatch.setattr(
        cross_encoder_assets,
        "scorer_assets",
        lambda _root, **_kwargs: (Path("m"), Path("t"), Path("r")),
    )
    res = SearchResult(matches=[MatchLine(1, "alpha", "a.py")])
    cross_encoder.apply_cross_encoder(res, "alpha", "auto", deadline_monotonic=None)
    assert seen_budgets == [10.0]


@pytest.mark.parametrize("deadline", [0.0, -1.0])
def test_registry_receipts_honors_zero_and_negative_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deadline: float
) -> None:
    monkeypatch.setattr(registry_grounding, "_cache_root", lambda: tmp_path)
    with patch.object(registry_grounding.subprocess, "run") as mock_run:
        out = registry_grounding.registry_receipts(
            [{"ecosystem": "pypi", "name": "requests"}],
            deadline_monotonic=deadline,
        )
    assert mock_run.call_count == 0
    assert out["receipts"] == []


def test_registry_receipts_allows_future_and_none_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(registry_grounding, "_cache_root", lambda: tmp_path)
    completed = SimpleNamespace(returncode=1, stdout="", stderr="")
    with patch.object(registry_grounding.subprocess, "run", return_value=completed) as mock_run:
        registry_grounding.registry_receipts(
            [{"ecosystem": "pypi", "name": "requests"}],
            deadline_monotonic=time.monotonic() + 2.0,
        )
    assert mock_run.call_count == 1


# 6. [LOW] _rebuild_index_from_checkpoint_metadata skips malformed version/file_count entries.
@pytest.mark.parametrize(
    "bad_fields",
    [
        {"file_count": "oops"},
        {"file_count": -1},
        {"version": 0},
        {"version": -1},
        {"version": "oops"},
        {"file_count": True},
        {"version": False},
        {"file_count": []},
    ],
)
def test_rebuild_index_skips_malformed_version_and_file_count(
    tmp_path: Path, bad_fields: dict[str, object]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("hello", encoding="utf-8")
    good = checkpoint_store.create_checkpoint(str(root))
    bad_dir = root / ".tensor-grep" / "checkpoints" / "bad-meta"
    bad_dir.mkdir(parents=True)
    bad_payload: dict[str, object] = {
        "checkpoint_id": "bad-meta",
        "created_at": "2026-01-01T00:00:00+00:00",
        "version": 1,
        "file_count": 1,
        "mode": "filesystem-snapshot",
        "root": str(root),
    }
    bad_payload.update(bad_fields)
    (bad_dir / "metadata.json").write_text(json.dumps(bad_payload), encoding="utf-8")
    checkpoint_store._index_path(root).unlink()

    rebuilt = checkpoint_store._rebuild_index_from_checkpoint_metadata(root)
    assert rebuilt is not None
    records = checkpoint_store._load_index(root)
    assert [r.checkpoint_id for r in records] == [good.checkpoint_id]


# 7. [LOW] undo_checkpoint raises CheckpointCorruptError on non-dict or entries-less metadata.json.
@pytest.mark.parametrize(
    "raw_json",
    [
        "[]",
        '"bad"',
        '{"mode": "filesystem-snapshot"}',
        '{"entries": []}',
        '{"entries": {"a.txt": null}}',
        '{"entries": {"a.txt": 1}}',
    ],
)
def test_undo_checkpoint_rejects_malformed_metadata_shape(tmp_path: Path, raw_json: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("v1", encoding="utf-8")
    ckpt = checkpoint_store.create_checkpoint(str(root))
    meta_path = checkpoint_store._existing_metadata_path(root, ckpt.checkpoint_id)
    meta_path.write_text(raw_json, encoding="utf-8")

    with pytest.raises(checkpoint_store.CheckpointCorruptError, match="malformed"):
        checkpoint_store.undo_checkpoint(ckpt.checkpoint_id, str(root))
    assert (root / "a.txt").read_text(encoding="utf-8") == "v1"


# 8. [LOW] L2 normalization avoids float32 overflow; late encoder rejects non-finite outputs.
def test_l2_normalize_preserves_large_and_zero_float32_rows() -> None:
    large = np.asarray([[1e20, 1e20], [0.0, 0.0], [3.0, 4.0]], dtype=np.float32)
    expected_diag = np.float32(1.0 / np.sqrt(2.0))
    for fn in (retrieval_dense._l2_normalize, retrieval_late._l2_normalize_rows):
        out = fn(large)
        assert out.dtype == np.float32
        assert np.allclose(out[0], [expected_diag, expected_diag], rtol=1e-6)
        assert np.array_equal(out[1], np.asarray([0.0, 0.0], dtype=np.float32))
        assert np.allclose(out[2], [0.6, 0.8], rtol=1e-6)
        assert fn(np.zeros((0, 2), dtype=np.float32)).shape == (0, 2)


def test_retrieval_late_encode_tokens_rejects_non_finite_rows() -> None:
    class _FakeTokenizer:
        def enable_truncation(self, *, max_length: int) -> None:
            _ = max_length

        def encode(self, _text: str) -> SimpleNamespace:
            return SimpleNamespace(ids=[1, 2], attention_mask=[1, 1])

    class _BadSession:
        def __init__(self, row: list[list[float]]) -> None:
            self._row = row

        def run(self, _outputs: object, _feeds: object) -> list[np.ndarray]:
            return [np.asarray([self._row], dtype=np.float32)]

    bad_model = retrieval_late.LateModel(
        session=_BadSession([[float("nan"), 1.0]]),
        tokenizer=_FakeTokenizer(),
        query_prefix="",
        document_prefix="",
        query_length=16,
        document_length=16,
        embedding_dim=2,
    )
    with pytest.raises(BackendExecutionError, match="non-finite"):
        retrieval_late._encode_tokens(bad_model, "hello", is_query=True)

    good_model = retrieval_late.LateModel(
        session=_BadSession([[1e20, 1e20]]),
        tokenizer=_FakeTokenizer(),
        query_prefix="",
        document_prefix="",
        query_length=16,
        document_length=16,
        embedding_dim=2,
    )
    encoded = retrieval_late._encode_tokens(good_model, "hello", is_query=True)
    expected = np.float32(1.0 / np.sqrt(2.0))
    assert np.allclose(encoded[0], [expected, expected], rtol=1e-6)
