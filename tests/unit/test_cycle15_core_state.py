"""Regression tests for Cycle 15 Slice C core state, locking, retrieval, and checkpoint fixes."""

from __future__ import annotations

import ctypes
import io
import json
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tensor_grep.cli import (
    _index_lock,
    checkpoint_store,
    doctor_report,
    session_daemon,
)
from tensor_grep.core import (
    completeness,
    hybrid_rrf,
    reranker,
    retrieval_chunker,
    retrieval_dense,
    retrieval_late,
    semantic_index,
)
from tensor_grep.core.hardware.device_detect import DeviceDetector


# 1. [HIGH] _legacy_index_lock must not busy-loop when stale lock unlink fails.
def test_legacy_index_lock_stale_unlink_failure_times_out_without_spin(tmp_path: Path) -> None:
    index_path = tmp_path / "idx.sqlite"
    lock_path = _index_lock._lock_path_for(index_path)
    lock_path.write_text("99999\ndeadtoken\n", encoding="utf-8")

    unlink_calls = 0

    def fail_unlink(self: Path, missing_ok: bool = False) -> None:
        nonlocal unlink_calls
        unlink_calls += 1
        raise PermissionError("sharing violation")

    with (
        patch.object(Path, "unlink", fail_unlink),
        pytest.raises(_index_lock.IndexLockTimeoutError),
    ):
        with _index_lock._legacy_index_lock(
            index_path,
            timeout_s=0.06,
            poll_interval_s=0.03,
            stale_after_s=-1.0,
        ):
            pass

    assert 1 <= unlink_calls <= 5


# 2 & 10. [MEDIUM/LOW] DeviceDetector NVML return codes, nvmlShutdown, fallback, and out-of-range IDs.
class _FakeNvml:
    def __init__(self, *, init_rc: int = 0, count_rc: int = 0, mem_rc: int = 0) -> None:
        self.init_rc = init_rc
        self.count_rc = count_rc
        self.mem_rc = mem_rc
        self.shutdown_calls = 0

    def nvmlInit_v2(self) -> int:
        return self.init_rc

    def nvmlDeviceGetCount_v2(self, count_ref: Any) -> int:
        count_ref._obj.value = 0
        return self.count_rc

    def nvmlDeviceGetHandleByIndex_v2(self, _idx: int, _handle_ref: Any) -> int:
        return 0

    def nvmlDeviceGetMemoryInfo(self, _handle: Any, _mem_ref: Any) -> int:
        return self.mem_rc

    def nvmlShutdown(self) -> int:
        self.shutdown_calls += 1
        return 0


def test_device_detector_nvml_nonzero_falls_back_to_torch_and_shuts_down() -> None:
    fake_nvml = _FakeNvml(init_rc=0, count_rc=1, mem_rc=1)
    fake_torch = types.SimpleNamespace(
        cuda=types.SimpleNamespace(
            is_available=lambda: True,
            device_count=lambda: 2,
            get_device_properties=lambda _idx: types.SimpleNamespace(
                total_memory=4096 * 1024 * 1024
            ),
        )
    )
    detector = DeviceDetector()
    detector._has_gpu_cache = True
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch("os.path.exists", return_value=True),
        patch.object(ctypes, "WinDLL", create=True, return_value=fake_nvml),
        patch.object(ctypes, "CDLL", return_value=fake_nvml),
    ):
        assert detector.get_device_count() == 2
        assert detector.get_vram_capacity_mb(0) == 4096
    assert fake_nvml.shutdown_calls == 2


def test_device_detector_nvml_init_failure_skips_shutdown_and_falls_back() -> None:
    fake_nvml = _FakeNvml(init_rc=1)
    fake_torch = types.SimpleNamespace(
        cuda=types.SimpleNamespace(
            is_available=lambda: True,
            device_count=lambda: 3,
        )
    )
    detector = DeviceDetector()
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch("os.path.exists", return_value=True),
        patch.object(ctypes, "WinDLL", create=True, return_value=fake_nvml),
        patch.object(ctypes, "CDLL", return_value=fake_nvml),
    ):
        assert detector.has_gpu() is True
        assert detector.get_device_count() == 3
    assert fake_nvml.shutdown_calls == 0


def test_device_detector_out_of_range_explicit_ids_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detector = DeviceDetector()
    detector._device_count_cache = 1
    monkeypatch.setenv("TENSOR_GREP_DEVICE_IDS", "99")
    assert detector.get_device_ids() == []


# 3. [MEDIUM] _daemon_response_timeout rejects non-finite values.
@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "0", "-5", "bad"])
def test_daemon_response_timeout_rejects_invalid(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv(session_daemon._DAEMON_RESPONSE_TIMEOUT_ENV, raw)
    assert (
        session_daemon._daemon_response_timeout() == session_daemon._DAEMON_RESPONSE_TIMEOUT_SECONDS
    )


def test_daemon_response_timeout_accepts_positive_finite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(session_daemon._DAEMON_RESPONSE_TIMEOUT_ENV, "12.5")
    assert session_daemon._daemon_response_timeout() == 12.5


# 4. [MEDIUM] _scopes_from_index_paths skips corrupt/unreadable roots.
def test_scopes_from_index_paths_skips_corrupt_root(tmp_path: Path) -> None:
    bad_root = tmp_path / "bad"
    good_root = tmp_path / "good"
    bad_index = bad_root / ".tg_checkpoints" / "checkpoints" / "index.json"
    good_index = good_root / ".tg_checkpoints" / "checkpoints" / "index.json"
    bad_index.parent.mkdir(parents=True)
    good_index.parent.mkdir(parents=True)
    bad_index.write_text("{corrupt", encoding="utf-8")
    good_record = checkpoint_store.CheckpointRecord(
        version=1,
        checkpoint_id="ckpt-1",
        mode="filesystem-snapshot",
        root=str(good_root),
        created_at="2026-01-01T00:00:00+00:00",
        file_count=1,
    )

    def fake_load_index(root: Path) -> list[checkpoint_store.CheckpointRecord]:
        if root == bad_root:
            raise json.JSONDecodeError("bad", "{", 0)
        return [good_record]

    with patch.object(checkpoint_store, "_load_index", side_effect=fake_load_index):
        scopes = checkpoint_store._scopes_from_index_paths({bad_index, good_index})

    assert [s.root for s in scopes] == [str(good_root)]


def test_scopes_from_index_paths_skips_malformed_entry_shape(tmp_path: Path) -> None:
    bad_root = tmp_path / "bad"
    good_root = tmp_path / "good"
    bad_index = (
        bad_root
        / checkpoint_store._CHECKPOINT_DIRNAME
        / checkpoint_store._CHECKPOINTS_SUBDIR
        / checkpoint_store._INDEX_FILE
    )
    good_index = (
        good_root
        / checkpoint_store._CHECKPOINT_DIRNAME
        / checkpoint_store._CHECKPOINTS_SUBDIR
        / checkpoint_store._INDEX_FILE
    )
    bad_index.parent.mkdir(parents=True)
    good_index.parent.mkdir(parents=True)
    bad_index.write_text(json.dumps(["bad"]), encoding="utf-8")
    good_index.write_text(
        json.dumps([
            {
                "version": 1,
                "checkpoint_id": "ckpt-good",
                "mode": "filesystem-snapshot",
                "root": str(good_root),
                "created_at": "2026-01-01T00:00:00+00:00",
                "file_count": 1,
            }
        ]),
        encoding="utf-8",
    )

    scopes = checkpoint_store._scopes_from_index_paths({bad_index, good_index})

    assert [s.root for s in scopes] == [str(good_root)]


# 5. [MEDIUM] undo_checkpoint runs rollback_removes on non-OSError and survives rmdir OSError.
def test_undo_checkpoint_runs_rollback_removes_on_non_oserror(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("v1", encoding="utf-8")
    ckpt = checkpoint_store.create_checkpoint(str(root))
    target.write_text("v2", encoding="utf-8")

    removed_called = False

    def boom_overwrites(*_args: Any, **_kwargs: Any) -> list[Path]:
        raise RuntimeError("unexpected overwrite rollback error")

    def track_removes(*_args: Any, **_kwargs: Any) -> list[Path]:
        nonlocal removed_called
        removed_called = True
        return []

    def boom_publish(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    with (
        patch.object(checkpoint_store, "publish_restored_file", side_effect=boom_publish),
        patch.object(checkpoint_store, "rollback_overwrites", side_effect=boom_overwrites),
        patch.object(checkpoint_store, "rollback_removes", side_effect=track_removes),
        pytest.raises(RuntimeError, match="unexpected overwrite rollback error"),
    ):
        checkpoint_store.undo_checkpoint(ckpt.checkpoint_id, str(root))

    assert removed_called is True


def test_undo_checkpoint_reports_rollback_remove_failures_with_overwrite_error(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    target = root / "a.txt"
    target.write_text("v1", encoding="utf-8")
    ckpt = checkpoint_store.create_checkpoint(str(root))
    target.write_text("v2", encoding="utf-8")

    unrestored = root / "unrestored.py"

    def boom_overwrites(*_args: Any, **_kwargs: Any) -> list[Path]:
        raise RuntimeError("unexpected overwrite rollback error")

    def fail_removes(*_args: Any, **_kwargs: Any) -> list[Path]:
        return [unrestored]

    def boom_publish(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    with (
        patch.object(checkpoint_store, "publish_restored_file", side_effect=boom_publish),
        patch.object(checkpoint_store, "rollback_overwrites", side_effect=boom_overwrites),
        patch.object(checkpoint_store, "rollback_removes", side_effect=fail_removes),
        pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match=r"unrestored\.py"),
    ):
        checkpoint_store.undo_checkpoint(ckpt.checkpoint_id, str(root))


def test_undo_checkpoint_post_commit_cleanup_oserror_still_refreshes(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    sub = root / "sub"
    sub.mkdir()
    f1 = root / "a.txt"
    f1.write_text("base", encoding="utf-8")
    ckpt = checkpoint_store.create_checkpoint(str(root))
    f2 = sub / "extra.txt"
    f2.write_text("extra", encoding="utf-8")

    refreshed: list[Path] = []
    orig_rmdir = Path.rmdir

    def rmdir_fail_sub(self: Path) -> None:
        if self == sub:
            raise OSError("busy")
        orig_rmdir(self)

    with (
        patch.object(Path, "rmdir", rmdir_fail_sub),
        patch.object(
            checkpoint_store,
            "_refresh_bounded_discovery_caches_for_root",
            side_effect=refreshed.append,
        ),
    ):
        result = checkpoint_store.undo_checkpoint(ckpt.checkpoint_id, str(root))

    assert result.checkpoint_id == ckpt.checkpoint_id
    assert refreshed == [root.resolve()]


# 6. [MEDIUM] reranker.rank_chunks preserves hybrid_reason when late rerank lock is busy.
def test_rank_chunks_preserves_hybrid_reason_when_late_rerank_busy() -> None:
    chunk = retrieval_chunker.Chunk(
        file_path="a.py", start_line=1, end_line=1, text="def foo(): pass\n"
    )

    class _FakeLate:
        def rerank(self, *_args: Any, **_kwargs: Any) -> list[int]:
            return [0]

    def fake_hybrid_rerank(
        _query: str,
        _chunks: list[Any],
        *,
        telemetry: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> list[int]:
        if telemetry is not None:
            telemetry["hybrid_index_rebuilt_reason"] = "corrupt_index"
        return [0]

    assert reranker._LATE_RERANK_IN_FLIGHT.acquire(blocking=False)
    try:
        with patch.object(reranker, "hybrid_rerank", side_effect=fake_hybrid_rerank):
            _order, reason = reranker.rank_chunks(
                [chunk],
                "foo",
                bm25_index=None,  # type: ignore[arg-type]
                dense_index=None,
                hybrid=True,
                late_reranker=_FakeLate(),  # type: ignore[arg-type]
                cache_root=Path("."),
            )
    finally:
        reranker._LATE_RERANK_IN_FLIGHT.release()

    assert reason is not None
    assert "hybrid_index_rebuilt_reason=corrupt_index" in reason
    assert "another rerank is in progress" in reason


# 7. [MEDIUM] hybrid_rrf NaN idf_weight, pure-Python _vector_rankings, and CRLF reload.
@pytest.mark.parametrize("bad_weight", [float("nan"), float("inf"), float("-inf")])
def test_adaptive_idf_rrf_score_rejects_non_finite_weight(bad_weight: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        hybrid_rrf.adaptive_idf_rrf_score(1, 2, idf_weight=bad_weight)


def test_hybrid_rrf_pure_python_vector_rankings_zero_norm_and_dim_mismatch() -> None:
    idx = hybrid_rrf.HybridSQLiteIndex(":memory:")
    try:
        idx.upsert_documents([
            ("d2", "two dim", [1.0, 0.0]),
            ("d3", "three dim", [1.0, 0.0, 0.0]),
        ])
        with patch.object(hybrid_rrf, "np", None):
            assert idx._vector_rankings([0.0, 0.0], limit=10) == {}
            ranks = idx._vector_rankings([1.0, 0.0], limit=10)
            assert "d2" in ranks
            assert "d3" not in ranks
    finally:
        idx.close()


def test_hybrid_rrf_crlf_content_survives_cache_eviction(tmp_path: Path) -> None:
    src = tmp_path / "sample.py"
    src.write_bytes(b"line1 = 1\r\nline2 = 2\r\n")
    idx = hybrid_rrf.HybridSQLiteIndex(tmp_path / "hybrid.db")
    try:
        idx.upsert_documents([
            {
                "doc_id": "crlf1",
                "content": "line1 = 1\r\nline2 = 2\r\n",
                "file_path": str(src),
                "start_line": 1,
                "end_line": 2,
            }
        ])
        idx._content_cache.clear()
        hits = idx.search("line1", limit=5)
        assert hits
        assert hits[0]["content"] == "line1 = 1\nline2 = 2\n"
    finally:
        idx.close()


# 8. [MEDIUM] retrieval_chunker rejects negative overlap and propagates fallback params.
def test_chunk_file_with_status_rejects_negative_overlap(tmp_path: Path) -> None:
    p = tmp_path / "a.txt"
    p.write_text("\n".join(f"line {i}" for i in range(20)), encoding="utf-8")
    with pytest.raises(ValueError, match="non-negative"):
        retrieval_chunker.chunk_file_with_status(
            str(p), chunk_size=5, overlap=-1, chunk_mode="line_window"
        )


def test_chunk_file_with_status_structural_fallback_preserves_size_and_overlap(
    tmp_path: Path,
) -> None:
    p = tmp_path / "notes.txt"
    p.write_text("\n".join(f"line {i}" for i in range(1, 25)) + "\n", encoding="utf-8")
    outcome = retrieval_chunker.chunk_file_with_status(
        str(p), chunk_size=7, overlap=2, chunk_mode="structural"
    )
    spans = [(c.start_line, c.end_line) for c in outcome.chunks]
    assert spans[0] == (1, 7)
    assert spans[1] == (6, 12)


# 9. [LOW] Non-finite / non-positive timeout env vars fall back to defaults.
@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "0", "-1", "bad"])
def test_doctor_lsp_probe_timeout_rejects_invalid(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(doctor_report._self._DOCTOR_LSP_PROBE_TIMEOUT_ENV, raw)
    timeout = doctor_report._doctor_lsp_probe_timeout_seconds()
    assert timeout > 0
    assert timeout != float("inf")


@pytest.mark.parametrize("raw", ["inf", "nan", "0", "-1", "not-a-number"])
def test_download_bounded_rejects_invalid_deadline(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    class _FakeResp(io.BytesIO):
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    monkeypatch.setenv("TG_SEMANTIC_FETCH_DEADLINE_S", raw)
    monkeypatch.setenv("TG_RERANK_FETCH_DEADLINE_S", raw)
    with (
        patch("urllib.request.urlopen", return_value=_FakeResp(b"hello")),
    ):
        assert (
            retrieval_dense._download_bounded(
                "https://example.invalid/a", max_bytes=1024, timeout_s=5.0
            )
            == b"hello"
        )
    with (
        patch("urllib.request.urlopen", return_value=_FakeResp(b"world")),
    ):
        assert (
            retrieval_late._download_bounded(
                "https://example.invalid/b", max_bytes=1024, timeout_s=5.0
            )
            == b"world"
        )


# 11. [LOW] _doctor_ast_cache_status handles lstat FileNotFoundError race.
def test_doctor_ast_cache_status_handles_lstat_race(tmp_path: Path) -> None:
    with patch.object(Path, "lstat", side_effect=FileNotFoundError("vanished")):
        status = doctor_report._doctor_ast_cache_status(str(tmp_path), "")
    assert status["exists"] is False


# 12. [LOW] semantic_index load_or_warn handles corrupt JSON and build_and_save leaves no temps.
def test_semantic_index_load_or_warn_corrupt_meta_and_chunks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index_dir = tmp_path / "sem_idx"
    index_dir.mkdir()
    (index_dir / semantic_index._CHUNKS_NAME).write_text("[]", encoding="utf-8")
    (index_dir / semantic_index._META_NAME).write_text("{bad json", encoding="utf-8")
    assert semantic_index.load_or_warn(index_dir) is None
    assert "corrupt" in capsys.readouterr().err

    (index_dir / semantic_index._META_NAME).write_text("[]", encoding="utf-8")
    assert semantic_index.load_or_warn(index_dir) is None
    assert "invalid shape" in capsys.readouterr().err


def test_semantic_index_build_and_save_atomic_no_leftover_tmp(tmp_path: Path) -> None:
    src = tmp_path / "mod.py"
    src.write_text("def hello():\n    return 1\n", encoding="utf-8")
    index_dir = tmp_path / "sem_idx"
    semantic_index.build_and_save([str(src)], index_dir)
    names = sorted(p.name for p in index_dir.iterdir())
    assert names == sorted([semantic_index._CHUNKS_NAME, semantic_index._META_NAME])
    assert semantic_index.load_or_warn(index_dir) is not None


def test_semantic_index_build_and_save_rolls_back_chunks_on_meta_replace_failure(
    tmp_path: Path,
) -> None:
    import os

    src1 = tmp_path / "first.py"
    src1.write_text("def alpha_initial():\n    return 1\n", encoding="utf-8")
    src2 = tmp_path / "second.py"
    src2.write_text("def beta_second():\n    return 2\n", encoding="utf-8")
    index_dir = tmp_path / "sem_idx"
    semantic_index.build_and_save([str(src1)], index_dir)

    real_replace = os.replace
    meta_path = index_dir / semantic_index._META_NAME

    def fail_meta_replace(src: Any, dst: Any) -> None:
        if Path(dst) == meta_path:
            raise OSError("simulated meta replace failure")
        real_replace(src, dst)

    with (
        patch.object(semantic_index.os, "replace", side_effect=fail_meta_replace),
        pytest.raises(OSError, match="simulated meta replace failure"),
    ):
        semantic_index.build_and_save([str(src1), str(src2)], index_dir)

    names = sorted(p.name for p in index_dir.iterdir())
    assert names == sorted([semantic_index._CHUNKS_NAME, semantic_index._META_NAME])
    loaded = semantic_index.load_or_warn(index_dir)
    assert loaded is not None
    assert [c.file_path for c in loaded.chunks] == [str(src1)]


def test_semantic_index_build_and_save_preserves_backup_when_restore_also_fails(
    tmp_path: Path,
) -> None:
    import os

    src1 = tmp_path / "first.py"
    src1.write_text("def alpha_initial():\n    return 1\n", encoding="utf-8")
    src2 = tmp_path / "second.py"
    src2.write_text("def beta_second():\n    return 2\n", encoding="utf-8")
    index_dir = tmp_path / "sem_idx"
    semantic_index.build_and_save([str(src1)], index_dir)
    original_chunks = (index_dir / semantic_index._CHUNKS_NAME).read_bytes()

    real_replace = os.replace
    meta_path = index_dir / semantic_index._META_NAME
    chunks_path = index_dir / semantic_index._CHUNKS_NAME

    def fail_meta_and_restore(src: Any, dst: Any) -> None:
        if Path(dst) == meta_path:
            raise OSError("simulated meta replace failure")
        if Path(dst) == chunks_path and Path(src).name.endswith(".bak"):
            raise OSError("simulated backup restore failure")
        real_replace(src, dst)

    with (
        patch.object(semantic_index.os, "replace", side_effect=fail_meta_and_restore),
        pytest.raises(OSError, match=r"retained backup at .*\.bak") as exc_info,
    ):
        semantic_index.build_and_save([str(src1), str(src2)], index_dir)

    assert "simulated meta replace failure" in str(exc_info.value)
    assert "simulated backup restore failure" in str(exc_info.value)
    backups = list(index_dir.glob(f".{semantic_index._CHUNKS_NAME}.*.bak"))
    assert len(backups) == 1
    assert str(backups[0]) in str(exc_info.value)
    assert backups[0].read_bytes() == original_chunks


def test_semantic_index_build_and_save_reports_missing_backup_and_interrupt(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    src1 = tmp_path / "first.py"
    src1.write_text("def alpha_initial():\n    return 1\n", encoding="utf-8")
    src2 = tmp_path / "second.py"
    src2.write_text("def beta_second():\n    return 2\n", encoding="utf-8")
    index_dir = tmp_path / "sem_idx"
    semantic_index.build_and_save([str(src1)], index_dir)
    real_replace = os.replace
    meta_path = index_dir / semantic_index._META_NAME
    chunks_path = index_dir / semantic_index._CHUNKS_NAME
    captured_bak: list[Path] = []

    def vanish_backup(src: Any, dst: Any) -> None:
        if Path(dst) == meta_path:
            raise OSError("meta boom")
        if Path(dst) == chunks_path and Path(src).name.endswith(".bak"):
            captured_bak.append(Path(src))
            Path(src).unlink()
            raise FileNotFoundError("backup vanished")
        real_replace(src, dst)

    with (
        patch.object(semantic_index.os, "replace", side_effect=vanish_backup),
        pytest.raises(OSError, match="backup missing at") as exc_missing,
    ):
        semantic_index.build_and_save([str(src1), str(src2)], index_dir)
    assert captured_bak and str(captured_bak[0]) in str(exc_missing.value)
    assert "retained backup" not in str(exc_missing.value)

    def interrupt_meta_fail_restore(src: Any, dst: Any) -> None:
        if Path(dst) == meta_path:
            raise KeyboardInterrupt("stop")
        if Path(dst) == chunks_path and Path(src).name.endswith(".bak"):
            raise OSError("restore denied")
        real_replace(src, dst)

    with (
        patch.object(semantic_index.os, "replace", side_effect=interrupt_meta_fail_restore),
        pytest.raises(KeyboardInterrupt, match="stop"),
    ):
        semantic_index.build_and_save([str(src1), str(src2)], index_dir)
    err = capsys.readouterr().err
    backups = list(index_dir.glob(f".{semantic_index._CHUNKS_NAME}.*.bak"))
    assert len(backups) == 1
    assert f"retained backup at {backups[0]}" in err

    with (
        patch.object(semantic_index.os, "replace", side_effect=interrupt_meta_fail_restore),
        patch("builtins.print", side_effect=OSError("broken stderr")),
        pytest.raises(KeyboardInterrupt, match="stop"),
    ):
        semantic_index.build_and_save([str(src1), str(src2)], index_dir)


# 13. [LOW] create_checkpoint_with_owner reads datetime.now(UTC) once.
def test_create_checkpoint_uses_single_timestamp(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("hi", encoding="utf-8")
    t1 = datetime(2026, 5, 1, 12, 0, 0, 999000, tzinfo=UTC)
    t2 = datetime(2026, 5, 1, 12, 0, 1, 1000, tzinfo=UTC)
    calls = 0

    class _FakeDatetime:
        @staticmethod
        def now(_tz: Any = None) -> datetime:
            nonlocal calls
            calls += 1
            return t1 if calls == 1 else t2

    with patch.object(checkpoint_store, "datetime", _FakeDatetime):
        meta = checkpoint_store.create_checkpoint(str(root))

    assert calls == 1
    assert meta.created_at == t1.isoformat()
    assert meta.checkpoint_id.startswith("ckpt-20260501120000-")


# 14. [LOW] completeness.from_legacy_envelope handles unhashable truthy cause.
def test_completeness_from_legacy_envelope_unhashable_cause() -> None:
    ev = completeness.from_legacy_envelope({"status": True, "cause": ["a"]})
    assert ev.scan_state == completeness.ScanState.INCOMPLETE
    assert ev.cause == completeness.Cause.UNKNOWN
    assert ev.unknown_cause_text == "['a']"
