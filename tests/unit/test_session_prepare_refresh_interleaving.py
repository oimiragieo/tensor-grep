from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import session_store
from tensor_grep.cli.main import app
from tensor_grep.cli.session_resume_service import session_prepare
from tensor_grep.cli.session_store import list_sessions, open_session, refresh_session

runner = CliRunner()

_TIMEOUT_S = 10.0


def test_refresh_does_not_clobber_a_prepare_that_races_in_after_its_initial_read(
    tmp_path: Path,
) -> None:
    """AGT-02 (docs/plans/2026-09-07-agentic-quality-simplification.md Task 02): refresh_session
    reads `existing = get_session(...)` (session_store.py) OUTSIDE its publication lock, then
    carries `existing["last_prepare"]` forward once it acquires the lock. If a concurrent
    `session_prepare` acquires the lock and publishes a NEWER decision in between refresh's
    initial read and refresh's own lock acquisition, refresh's stale `existing` snapshot
    overwrites that newer decision on write. Gate refresh immediately after its initial read
    with two threading.Events; the interleaved prepare must survive the refresh."""
    f1 = tmp_path / "calc.py"
    f1.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    open_res = runner.invoke(app, ["session", "open", str(tmp_path), "--json"])
    assert open_res.exit_code == 0
    session_id = json.loads(open_res.stdout)["session_id"]

    prep_res = runner.invoke(
        app, ["session", "prepare", session_id, "old query", str(tmp_path), "--json"]
    )
    assert prep_res.exit_code == 0

    f2 = tmp_path / "extra.py"
    f2.write_text("def noop():\n    pass\n", encoding="utf-8")

    refresh_read_done = threading.Event()
    prepare_published = threading.Event()
    real_get_session = session_store.get_session
    gate_fired = threading.Event()

    def gated_get_session(*args: object, **kwargs: object) -> dict[str, object]:
        result = real_get_session(*args, **kwargs)  # type: ignore[arg-type]
        if not gate_fired.is_set():
            gate_fired.set()
            refresh_read_done.set()
            assert prepare_published.wait(_TIMEOUT_S), "concurrent prepare never published"
        return result

    session_store.get_session = gated_get_session  # type: ignore[assignment]
    try:
        refresh_result: dict[str, Exception | None] = {"error": None}

        def run_refresh() -> None:
            try:
                refresh_session(session_id, str(tmp_path))
            except Exception as exc:  # pragma: no cover - surfaced via assertion below
                refresh_result["error"] = exc

        refresh_thread = threading.Thread(target=run_refresh)
        refresh_thread.start()

        assert refresh_read_done.wait(_TIMEOUT_S), "refresh_session never reached its initial read"
        session_prepare(session_id, "new query racing the refresh", str(tmp_path))
        prepare_published.set()

        refresh_thread.join(_TIMEOUT_S)
        assert not refresh_thread.is_alive(), "refresh_session did not finish within timeout"
        assert refresh_result["error"] is None, refresh_result["error"]
    finally:
        session_store.get_session = real_get_session  # type: ignore[assignment]

    resume_res = runner.invoke(app, ["session", "resume", session_id, str(tmp_path), "--json"])
    assert resume_res.exit_code == 0
    resume_data = json.loads(resume_res.stdout)
    last_prepare = resume_data.get("last_prepare")
    assert last_prepare is not None, "refresh must not discard the concurrently-published decision"
    assert last_prepare.get("query") == "new query racing the refresh", (
        "refresh clobbered the newer decision with the stale pre-lock snapshot it read before "
        f"acquiring its publication lock: got {last_prepare!r}"
    )


def test_refresh_does_not_resurrect_session_pruned_under_tg_session_max_1(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    f1 = tmp_path / "calc.py"
    f1.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    monkeypatch.setenv("TG_SESSION_MAX", "1")
    session_a = open_session(str(tmp_path)).session_id
    root = session_store._resolve_root(tmp_path)
    session_a_path = session_store._session_payload_path(root, session_a)
    assert session_a_path.exists()

    cache = session_store._SessionServeCache()
    cache.load(session_a, str(tmp_path))
    assert cache.get(session_a, str(tmp_path)) is not None

    f2 = tmp_path / "extra.py"
    f2.write_text("def noop():\n    pass\n", encoding="utf-8")

    refresh_pre_lock_ready = threading.Event()
    concurrent_open_done = threading.Event()
    gate_fired = threading.Event()
    main_thread = threading.current_thread()
    real_capture_snapshot = session_store._capture_snapshot

    def gated_capture_snapshot(*args: object, **kwargs: object) -> list[dict[str, object]]:
        result = real_capture_snapshot(*args, **kwargs)  # type: ignore[arg-type]
        if threading.current_thread() is not main_thread and not gate_fired.is_set():
            gate_fired.set()
            refresh_pre_lock_ready.set()
            assert concurrent_open_done.wait(_TIMEOUT_S), "concurrent open_session never finished"
        return result  # type: ignore[return-value]

    monkeypatch.setattr(session_store, "_capture_snapshot", gated_capture_snapshot)
    refresh_result: dict[str, Exception | None] = {"error": None}

    def run_refresh() -> None:
        try:
            refresh_session(session_a, str(tmp_path), payload_cache=cache)
        except Exception as exc:
            refresh_result["error"] = exc

    refresh_thread = threading.Thread(target=run_refresh)
    refresh_thread.start()

    assert refresh_pre_lock_ready.wait(_TIMEOUT_S), (
        "refresh_session never reached its pre-lock snapshot gate"
    )
    session_b = open_session(str(tmp_path)).session_id
    assert [record.session_id for record in list_sessions(str(tmp_path))] == [session_b]
    assert not session_a_path.exists()

    concurrent_open_done.set()
    refresh_thread.join(_TIMEOUT_S)
    assert not refresh_thread.is_alive(), "refresh_session did not finish within timeout"

    assert isinstance(refresh_result["error"], FileNotFoundError)
    assert f"Session not found: {session_a}" in str(refresh_result["error"])
    assert [record.session_id for record in list_sessions(str(tmp_path))] == [session_b]
    assert not session_a_path.exists()
    assert cache.get(session_a, str(tmp_path)) is None


def test_c2_f10_refresh_does_not_resurrect_pruned_session_when_unlink_fails_with_permission_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    f1 = tmp_path / "calc.py"
    f1.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    monkeypatch.setenv("TG_SESSION_MAX", "1")
    session_a = open_session(str(tmp_path)).session_id
    root = session_store._resolve_root(tmp_path)
    session_a_path = session_store._session_payload_path(root, session_a)
    assert session_a_path.exists()

    cache = session_store._SessionServeCache()
    cache.load(session_a, str(tmp_path))
    assert cache.get(session_a, str(tmp_path)) is not None
    session_a_bytes = session_a_path.read_bytes()

    f2 = tmp_path / "extra.py"
    f2.write_text("def noop():\n    pass\n", encoding="utf-8")

    refresh_pre_lock_ready = threading.Event()
    concurrent_open_done = threading.Event()
    gate_fired = threading.Event()
    main_thread = threading.current_thread()
    real_capture_snapshot = session_store._capture_snapshot
    real_unlink_session_payload = session_store._unlink_session_payload

    def gated_capture_snapshot(*args: object, **kwargs: object) -> list[dict[str, object]]:
        result = real_capture_snapshot(*args, **kwargs)  # type: ignore[arg-type]
        if threading.current_thread() is not main_thread and not gate_fired.is_set():
            gate_fired.set()
            refresh_pre_lock_ready.set()
            assert concurrent_open_done.wait(_TIMEOUT_S), "concurrent open_session never finished"
        return result  # type: ignore[return-value]

    def failing_unlink_session_payload(
        root_arg: Path, path: Path, *, parent_fd: int | None = None
    ) -> None:
        if path == session_a_path:
            raise PermissionError("locked")
        real_unlink_session_payload(root_arg, path, parent_fd=parent_fd)

    monkeypatch.setattr(session_store, "_capture_snapshot", gated_capture_snapshot)
    monkeypatch.setattr(session_store, "_unlink_session_payload", failing_unlink_session_payload)
    refresh_result: dict[str, Exception | None] = {"error": None}

    def run_refresh() -> None:
        try:
            refresh_session(session_a, str(tmp_path), payload_cache=cache)
        except Exception as exc:
            refresh_result["error"] = exc

    refresh_thread = threading.Thread(target=run_refresh)
    refresh_thread.start()

    assert refresh_pre_lock_ready.wait(_TIMEOUT_S), (
        "refresh_session never reached its pre-lock snapshot gate"
    )
    session_b = open_session(str(tmp_path)).session_id
    session_b_path = session_store._session_payload_path(root, session_b)
    assert [record.session_id for record in list_sessions(str(tmp_path))] == [session_b]
    assert session_a_path.exists()

    concurrent_open_done.set()
    refresh_thread.join(_TIMEOUT_S)
    assert not refresh_thread.is_alive(), "refresh_session did not finish within timeout"

    assert isinstance(refresh_result["error"], FileNotFoundError)
    assert [record.session_id for record in list_sessions(str(tmp_path))] == [session_b]
    assert session_b_path.exists()
    assert session_a_path.read_bytes() == session_a_bytes
    assert cache.get(session_a, str(tmp_path)) is None


def test_c2_f10_refresh_paused_before_initial_index_read_cannot_resurrect_pruned_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    monkeypatch.setenv("TG_SESSION_MAX", "1")
    session_a = open_session(str(tmp_path)).session_id
    root = session_store._resolve_root(tmp_path)
    path_a = session_store._session_payload_path(root, session_a)
    session_a_bytes = path_a.read_bytes()

    main = threading.current_thread()
    entered, resume = threading.Event(), threading.Event()
    real_clear = session_store._clear_all_source_caches
    real_unlink = session_store._unlink_session_payload

    def gate_clear() -> None:
        real_clear()
        if threading.current_thread() is not main and not entered.is_set():
            entered.set()
            assert resume.wait(_TIMEOUT_S), "concurrent open_session never finished"

    def keep_a(root_arg: Path, path: Path, *, parent_fd: int | None = None) -> None:
        if path == path_a:
            raise PermissionError("locked")
        real_unlink(root_arg, path, parent_fd=parent_fd)

    monkeypatch.setattr(session_store, "_clear_all_source_caches", gate_clear)
    monkeypatch.setattr(session_store, "_unlink_session_payload", keep_a)

    refresh_result: dict[str, Exception | None] = {"error": None}

    def run_refresh() -> None:
        try:
            refresh_session(session_a, str(tmp_path))
        except Exception as exc:
            refresh_result["error"] = exc

    t = threading.Thread(target=run_refresh)
    t.start()
    assert entered.wait(_TIMEOUT_S), "refresh_session never paused before initial index read"
    session_b = open_session(str(tmp_path)).session_id
    path_b = session_store._session_payload_path(root, session_b)
    resume.set()
    t.join(_TIMEOUT_S)
    assert not t.is_alive()

    assert isinstance(refresh_result["error"], FileNotFoundError)
    assert [r.session_id for r in list_sessions(str(tmp_path))] == [session_b]
    assert path_b.exists()
    assert path_a.read_bytes() == session_a_bytes


def test_c2_f10_tombstone_write_failure_aborts_before_index_publication(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    monkeypatch.setenv("TG_SESSION_MAX", "1")
    session_a = open_session(str(tmp_path)).session_id
    root = session_store._resolve_root(tmp_path)
    path_a = session_store._session_payload_path(root, session_a)

    real_write = session_store._write_session_json

    def fail_tombstone(r: Path, p: Path, payload: object, **kw: object) -> None:
        if p.name == "pruned.json":
            raise PermissionError("read-only")
        real_write(r, p, payload, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(session_store, "_write_session_json", fail_tombstone)
    with pytest.raises(PermissionError):
        open_session(str(tmp_path))
    monkeypatch.undo()

    # Index publication must have aborted before pruning A; A remains the sole indexed session.
    assert [r.session_id for r in list_sessions(str(tmp_path))] == [session_a]
    assert path_a.exists()

    # Now simulate a crash right after index publication (before unlink runs): A must already
    # be durably tombstoned so a subsequent refresh cannot resurrect A or evict B.
    monkeypatch.setenv("TG_SESSION_MAX", "1")
    monkeypatch.setattr(
        session_store,
        "_unlink_session_records",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("simulated crash before unlink")),
    )
    with pytest.raises(RuntimeError, match="simulated crash before unlink"):
        open_session(str(tmp_path))
    monkeypatch.undo()

    retained = list_sessions(str(tmp_path))
    assert len(retained) == 1 and retained[0].session_id != session_a
    session_b = retained[0].session_id
    assert path_a.exists()
    with pytest.raises(FileNotFoundError):
        refresh_session(session_a, str(tmp_path))
    assert [r.session_id for r in list_sessions(str(tmp_path))] == [session_b]


def test_c2_f10_tombstones_retain_all_present_payloads_and_gc_unlinked_ones(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    monkeypatch.setenv("TG_SESSION_MAX", "1")
    session_a = open_session(str(tmp_path)).session_id
    root = session_store._resolve_root(tmp_path)
    path_a = session_store._session_payload_path(root, session_a)
    sessions_dir = session_store._sessions_dir(root)

    # Prune A while keeping A.json on disk (unlink blocked).
    real_unlink = session_store._unlink_session_payload
    monkeypatch.setattr(
        session_store,
        "_unlink_session_payload",
        lambda r, p, **kw: (
            (_ for _ in ()).throw(PermissionError("locked"))
            if p == path_a
            else real_unlink(r, p, **kw)
        ),
    )
    session_b = open_session(str(tmp_path)).session_id
    monkeypatch.undo()
    assert path_a.exists()

    # Simulate 260 additional locked orphan payloads recorded as pruned.
    extra_locked = [f"session-20260101000000000000-p-{i:08x}" for i in range(260)]
    for sid in extra_locked:
        (sessions_dir / f"{sid}.json").write_text("{}", encoding="utf-8")
    session_store._record_pruned_session_ids(root, extra_locked)

    # A's payload is still on disk -> A's tombstone must NOT be evicted!
    pruned_now = session_store._load_pruned_session_ids(root)
    assert session_a in pruned_now
    assert len(pruned_now) == 261
    with pytest.raises(FileNotFoundError):
        refresh_session(session_a, str(tmp_path))
    assert [r.session_id for r in list_sessions(str(tmp_path))] == [session_b]

    # Once those 260 extra payloads are unlinked, the next tombstone write GCs them cleanly.
    for sid in extra_locked:
        (sessions_dir / f"{sid}.json").unlink()
    session_store._record_pruned_session_ids(root, [])
    assert session_store._load_pruned_session_ids(root) == {session_a}

    # On POSIX (os.sep == "/", os.altsep is None), backslash in root.name / session_id is a
    # single valid path segment and must NOT be dropped by tombstone retention.
    import os
    from pathlib import PurePosixPath

    monkeypatch.setattr(os, "sep", "/")
    monkeypatch.setattr(os, "altsep", None)
    monkeypatch.setattr(session_store, "Path", PurePosixPath)
    assert session_store._is_single_segment_session_id(r"session-2026-repo\name-deadbeef")
    assert not session_store._is_single_segment_session_id("a/b")
    assert not session_store._is_single_segment_session_id("..")


def test_refresh_index_repair_enforces_tg_session_max(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    f1 = tmp_path / "calc.py"
    f1.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    monkeypatch.setenv("TG_SESSION_MAX", "2")
    session_a = open_session(str(tmp_path)).session_id
    session_b = open_session(str(tmp_path)).session_id

    root = session_store._resolve_root(tmp_path)
    session_a_path = session_store._session_payload_path(root, session_a)
    session_b_path = session_store._session_payload_path(root, session_b)
    assert session_a_path.exists()
    assert session_b_path.exists()

    cache = session_store._SessionServeCache()
    cache.load(session_b, str(tmp_path))
    assert cache.get(session_b, str(tmp_path)) is not None

    # Drop session_a from index.json while leaving its valid signed payload on disk.
    index_path = session_store._index_path(root)
    records = json.loads(index_path.read_text(encoding="utf-8"))
    index_path.write_text(
        json.dumps([record for record in records if record["session_id"] == session_b], indent=2),
        encoding="utf-8",
    )

    monkeypatch.setenv("TG_SESSION_MAX", "1")
    assert [record.session_id for record in list_sessions(str(tmp_path))] == [session_b]

    refresh_session(session_a, str(tmp_path), payload_cache=cache)

    retained = list_sessions(str(tmp_path))
    assert [record.session_id for record in retained] == [session_a]
    assert session_a_path.exists()
    assert not session_b_path.exists()
    assert cache.get(session_b, str(tmp_path)) is None
    assert cache.get(session_a, str(tmp_path)) is not None


def test_session_serve_cache_eviction_is_linearizable_with_concurrent_load(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    monkeypatch.setenv("TG_SESSION_MAX", "1")
    session_a = open_session(str(tmp_path)).session_id
    cache = session_store._SessionServeCache()

    read_done = threading.Event()
    evict_done = threading.Event()
    real_get_session = session_store.get_session

    def gated_get_session(sid: str, path: str = ".") -> dict[str, object]:
        payload = real_get_session(sid, path)
        if sid == session_a:
            read_done.set()
            assert evict_done.wait(_TIMEOUT_S), "eviction never finished"
        return payload

    monkeypatch.setattr(session_store, "get_session", gated_get_session)
    load_error: dict[str, Exception | None] = {"error": None}

    def run_load() -> None:
        try:
            cache.load(session_a, str(tmp_path))
        except Exception as exc:
            load_error["error"] = exc

    loader = threading.Thread(target=run_load)
    loader.start()

    assert read_done.wait(_TIMEOUT_S), "loader never finished reading pre-eviction payload"
    open_session(str(tmp_path))
    cache.evict(session_a, str(tmp_path))
    evict_done.set()

    loader.join(_TIMEOUT_S)
    assert not loader.is_alive(), "loader did not finish within timeout"
    assert load_error["error"] is None
    assert cache.get(session_a, str(tmp_path)) is None
