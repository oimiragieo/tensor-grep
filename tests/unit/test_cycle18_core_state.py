"""Cycle 18 Slice C regression tests (F-01 through F-07)."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli import checkpoint_store, doctor_report, session_daemon
from tensor_grep.cli.state import daemon_cache, daemon_metrics, daemon_server
from tensor_grep.core import (
    cross_encoder,
    dependency_grounding,
    registry_grounding,
    retrieval_bm25,
    retrieval_dense,
    retrieval_scoring,
)
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError, Pipeline
from tensor_grep.core.result import MatchLine, SearchResult

# ---------------------------------------------------------------------------
# F-01: Pipeline fail-closed routing for PCRE2 / auto-hybrid / LTL / AST / GPU
# ---------------------------------------------------------------------------


def test_f01_should_try_gpu_rejects_pcre2_and_hybrid_flags() -> None:
    base_kwargs = {
        "input_total_bytes": 300 * 1024 * 1024,
        "query_pattern": "(a+)+(b+)+",
    }
    assert Pipeline._should_try_gpu(SearchConfig(**base_kwargs), False) is True
    assert Pipeline._should_try_gpu(SearchConfig(**base_kwargs, pcre2=True), False) is False
    assert (
        Pipeline._should_try_gpu(SearchConfig(**base_kwargs, auto_hybrid_regex=True), False)
        is False
    )
    assert Pipeline._should_try_gpu(SearchConfig(**base_kwargs, pcre2_unicode=True), False) is False
    assert (
        Pipeline._should_try_gpu(SearchConfig(**base_kwargs, pcre2=True, no_pcre2=True), False)
        is True
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ltl": True, "pcre2": True},
        {"ltl": True, "engine": "pcre2"},
        {"ltl": True, "auto_hybrid_regex": True},
        {"ltl": True, "pcre2_unicode": True},
        {"ast": True, "pcre2": True},
        {"ast": True, "engine": "pcre2"},
        {"ast": True, "pcre2_unicode": True},
        {"auto_hybrid_regex": True, "gpu_device_ids": [0]},
        {"pcre2_unicode": True, "gpu_device_ids": [0]},
    ],
)
def test_f01_pipeline_rejects_incompatible_pcre2_hybrid_ltl_ast_gpu(
    kwargs: dict[str, object],
) -> None:
    with pytest.raises(ConfigurationError):
        Pipeline(config=SearchConfig(query_pattern="foo", **kwargs))  # type: ignore[arg-type]


def test_f01_pcre2_unicode_requires_pcre2_capable_rg_unless_negated() -> None:
    with patch("tensor_grep.core.pipeline.RipgrepBackend") as mock_rg:
        mock_rg.return_value.is_available.return_value = True
        mock_rg.return_value.supports_pcre2.return_value = False
        with pytest.raises(ConfigurationError, match="PCRE2"):
            Pipeline(config=SearchConfig(query_pattern="foo", pcre2_unicode=True))

        # Positive control: negated flag does not require PCRE2.
        pipeline = Pipeline(
            config=SearchConfig(query_pattern="foo", pcre2_unicode=True, no_pcre2_unicode=True)
        )
        assert pipeline.backend is not None


# ---------------------------------------------------------------------------
# F-02: checkpoint_store.undo_checkpoint validates metadata["scoped_paths"]
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_scoped_paths", ["ab", 123, [123], {"a": 1}])
def test_f02_undo_checkpoint_rejects_non_list_str_scoped_paths(
    tmp_path: Path, bad_scoped_paths: object
) -> None:
    (tmp_path / ".git").mkdir()
    target = tmp_path / "a.txt"
    target.write_text("original\n", encoding="utf-8")

    created = checkpoint_store.create_checkpoint(str(tmp_path), paths=["a.txt"])
    target.write_text("modified\n", encoding="utf-8")

    meta_path = checkpoint_store._existing_metadata_path(tmp_path, created.checkpoint_id)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["scoped_paths"] = bad_scoped_paths
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    with pytest.raises(checkpoint_store.CheckpointCorruptError, match="malformed"):
        checkpoint_store.undo_checkpoint(created.checkpoint_id, str(tmp_path))

    assert target.read_text(encoding="utf-8") == "modified\n"


def test_f02_undo_checkpoint_accepts_valid_scoped_paths_positive_control(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    target = tmp_path / "a.txt"
    target.write_text("original\n", encoding="utf-8")

    created = checkpoint_store.create_checkpoint(str(tmp_path), paths=["a.txt"])
    target.write_text("modified\n", encoding="utf-8")

    checkpoint_store.undo_checkpoint(created.checkpoint_id, str(tmp_path))
    assert target.read_text(encoding="utf-8") == "original\n"


# ---------------------------------------------------------------------------
# F-03: daemon_server rejects non-dict JSON payloads cleanly before auth
# ---------------------------------------------------------------------------


def test_f03_daemon_is_authorized_and_handler_reject_non_dict_payloads() -> None:
    fake_server = SimpleNamespace(
        token="secret-token",
        root=Path("."),
        request_count=0,
        inflight_requests=0,
        _request_lock=threading.Lock(),
        _handler_deadline_lock=threading.Lock(),
        _handler_admissions={},
        _handler_deadlines={},
    )
    fake_server.is_authorized = lambda req: daemon_server._ThreadedSessionDaemon.is_authorized(
        fake_server, req
    )

    for bad in (["bad"], "bad", 123, None):
        assert daemon_server._ThreadedSessionDaemon.is_authorized(fake_server, bad) is False
    assert (
        daemon_server._ThreadedSessionDaemon.is_authorized(
            fake_server, {session_daemon._DAEMON_TOKEN_FIELD: "secret-token"}
        )
        is True
    )

    wfile = io.BytesIO()
    handler = daemon_server._SessionDaemonHandler.__new__(daemon_server._SessionDaemonHandler)
    handler.server = fake_server
    handler.request = object()
    handler.rfile = io.BytesIO(b'["not-an-object"]\n')
    handler.wfile = wfile
    handler.connection = SimpleNamespace(settimeout=lambda _t: None, close=lambda: None)

    handler.handle()
    payload = json.loads(wfile.getvalue().decode("utf-8"))
    assert payload["error"]["code"] == "unauthorized"


# ---------------------------------------------------------------------------
# F-04: _optional_positive_int and _normalize_client_pid reject bool / non-finite
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_value",
    [True, False, float("inf"), float("-inf"), float("nan"), "inf", "nan", None, ""],
)
def test_f04_optional_positive_int_and_client_pid_reject_bool_and_non_finite(
    bad_value: object,
) -> None:
    assert daemon_cache._optional_positive_int(bad_value) is None
    assert daemon_metrics._normalize_client_pid(bad_value) is None


def test_f04_optional_positive_int_and_client_pid_positive_controls() -> None:
    assert daemon_cache._optional_positive_int(42) == 42
    assert daemon_cache._optional_positive_int("42") == 42
    assert daemon_metrics._normalize_client_pid(42) == 42
    assert daemon_metrics._normalize_client_pid("42") == 42


# ---------------------------------------------------------------------------
# F-05: NaN deadline_monotonic fails closed as immediately expired
# ---------------------------------------------------------------------------


def test_f05_nan_deadline_expires_immediately(tmp_path: Path, frozen_grounding_clock) -> None:
    result = SearchResult(
        matches=[MatchLine(file="a.py", line_number=1, text="def foo(): pass")],
        total_matches=1,
    )
    with patch("tensor_grep.core.cross_encoder_assets.scorer_assets", return_value=("m", "t", "r")):
        with pytest.raises(BackendExecutionError, match="deadline exceeded"):
            cross_encoder.apply_cross_encoder(
                result,
                "foo",
                mode="cross-encoder",
                deadline_monotonic=float("nan"),
            )

    with patch.object(registry_grounding.subprocess, "run") as mock_run:
        receipts = registry_grounding.registry_receipts(
            [{"ecosystem": "pypi", "name": "requests"}],
            deadline_monotonic=float("nan"),
        )
        assert receipts["receipts"] == []
        assert receipts["omitted_requests"] == 1
        mock_run.assert_not_called()

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    grounding = dependency_grounding.dependency_grounding(
        tmp_path,
        mode="local",
        deadline_monotonic=float("nan"),
    )
    assert grounding is not None
    assert grounding["status"] == "partial"
    assert grounding["dependencies"] == []

    # Positive control: float("inf") remains valid (bounded by local cap).
    grounding_inf = dependency_grounding.dependency_grounding(
        tmp_path,
        mode="local",
        deadline_monotonic=float("inf"),
    )
    assert grounding_inf is not None
    assert grounding_inf["status"] == "complete"


# ---------------------------------------------------------------------------
# F-06: Retrieval & scoring functions guard top_k <= 0
# ---------------------------------------------------------------------------


def test_f06_retrieval_and_scoring_guard_non_positive_top_k() -> None:
    chunks = [SimpleNamespace(text="alpha beta"), SimpleNamespace(text="gamma delta")]
    bm25 = retrieval_bm25.Bm25Index(chunks)  # type: ignore[arg-type]
    assert bm25.query("alpha", top_k=-1) == []
    assert bm25.query("alpha", top_k=0) == []
    assert len(bm25.query("alpha", top_k=1)) == 1

    class _FakeModel:
        def encode(self, texts: list[str]) -> np.ndarray:
            return np.ones((len(texts), 4), dtype=np.float32)

    dense = retrieval_dense.DenseIndex(chunks, _FakeModel())  # type: ignore[arg-type]
    assert dense.query("alpha", top_k=-1) == []
    assert dense.query("alpha", top_k=0) == []
    assert len(dense.query("alpha", top_k=1)) == 1

    ranked = ["a", "b", "c"]
    relevant = {"a", "c"}
    assert retrieval_scoring.recall_at_k(ranked, relevant, top_k=-1) == 0.0
    assert retrieval_scoring.recall_at_k(ranked, relevant, top_k=0) == 0.0
    assert retrieval_scoring.recall_at_k(ranked, set(), top_k=-1) == 1.0
    assert retrieval_scoring.recall_at_k(ranked, relevant, top_k=1) == 0.5

    assert retrieval_scoring.mean_reciprocal_rank_at_k(ranked, relevant, top_k=-1) == 0.0
    assert retrieval_scoring.mean_reciprocal_rank_at_k(ranked, relevant, top_k=0) == 0.0
    assert retrieval_scoring.mean_reciprocal_rank_at_k(ranked, relevant, top_k=1) == 1.0


# ---------------------------------------------------------------------------
# F-07: _doctor_ast_cache_status handles NotADirectoryError and PermissionError
# ---------------------------------------------------------------------------


def test_f07_doctor_ast_cache_status_handles_oserror_cleanly(tmp_path: Path) -> None:
    with patch.object(Path, "lstat", side_effect=NotADirectoryError("not a dir")):
        status_nad = doctor_report._doctor_ast_cache_status(str(tmp_path), "tg.toml")
    assert status_nad["exists"] is False
    assert "stat_error" not in status_nad
    assert "remediation" in status_nad

    with patch.object(Path, "lstat", side_effect=PermissionError("denied")):
        status_perm = doctor_report._doctor_ast_cache_status(str(tmp_path), "tg.toml")
    assert status_perm["exists"] is False
    assert "denied" in status_perm["stat_error"]
    assert "remediation" in status_perm
