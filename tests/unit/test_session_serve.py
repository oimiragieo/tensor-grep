import json
import os
import socket
import threading
import time
from io import BytesIO, StringIO
from pathlib import Path

import pytest

import tensor_grep.cli.session_daemon as session_daemon_module
from tensor_grep.cli import session_store
from tensor_grep.cli.session_daemon import _SessionDaemonHandler, _ThreadedSessionDaemon


class _MockConnection:
    def settimeout(self, _timeout: float | None) -> None:
        pass

    def close(self) -> None:
        pass


def _write_python_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _build_project(root: Path, module_name: str, symbol_name: str) -> Path:
    project = root
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()
    _write_python_file(
        src_dir / f"{module_name}.py",
        f"def {symbol_name}():\n    return '{symbol_name}'\n",
    )
    _write_python_file(
        tests_dir / f"test_{module_name}.py",
        f"from src.{module_name} import {symbol_name}\n",
    )
    return project


def test_daemon_response_cache_handles_concurrent_access() -> None:
    cache = session_daemon_module._SessionResponseCache(max_entries=4, max_size_bytes=1024 * 1024)
    errors: list[BaseException] = []

    def _worker(worker_index: int) -> None:
        try:
            for iteration in range(100):
                key = ("context_render", f"session-{worker_index}", str(iteration % 8))
                if iteration % 2 == 0:
                    cache.put(
                        key,
                        {
                            "ok": True,
                            "session_id": f"session-{worker_index}",
                            "iteration": iteration,
                        },
                    )
                else:
                    cache.get(key)
                _ = cache.hits
                _ = cache.misses
                _ = cache.puts
                _ = cache.entry_count
                _ = cache.size_bytes
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert cache.entry_count <= 4


def test_daemon_start_lock_prevents_duplicate_exclusive_creation(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    assert session_daemon_module._try_acquire_daemon_start_lock(root) is True
    assert session_daemon_module._try_acquire_daemon_start_lock(root) is False
    session_daemon_module._release_daemon_start_lock(root)
    assert session_daemon_module._try_acquire_daemon_start_lock(root) is True
    session_daemon_module._release_daemon_start_lock(root)


def test_daemon_start_lock_recovers_stale_lock_file(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    lock_path = session_daemon_module._daemon_start_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("stale\n", encoding="utf-8")
    stale_time = time.time() - session_daemon_module._DAEMON_START_LOCK_STALE_SECONDS - 1
    os.utime(lock_path, (stale_time, stale_time))

    assert session_daemon_module._try_acquire_daemon_start_lock(root) is True

    session_daemon_module._release_daemon_start_lock(root)


def test_session_store_writes_index_atomically(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    records = [
        session_store.SessionRecord(
            version=session_store._SESSION_VERSION,
            session_id="session-1",
            root=str(root),
            created_at="2026-01-01T00:00:00+00:00",
            file_count=1,
            symbol_count=1,
        )
    ]
    session_store._write_index(root, records)
    index_path = session_store._index_path(root)
    assert index_path.exists()
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    assert payload[0]["session_id"] == "session-1"
    assert not list(index_path.parent.glob(f".{index_path.name}.*.tmp"))


def test_session_serve_cache_handles_concurrent_lru_and_stats_reads(tmp_path: Path) -> None:
    cache = session_store._SessionServeCache(max_entries=4)
    roots = []
    for index in range(3):
        root = tmp_path / f"repo_{index}"
        root.mkdir()
        roots.append(root)
    errors: list[BaseException] = []

    def _worker(worker_index: int) -> None:
        try:
            for iteration in range(100):
                root = roots[(worker_index + iteration) % len(roots)]
                session_id = f"session-{worker_index}-{iteration % 8}"
                payload = {
                    "session_id": session_id,
                    "root": str(root),
                    "repo_map": {"files": [str(root / "sample.py")], "symbols": []},
                }
                cache.put(session_id, str(root), payload)
                cache.get(session_id, str(root))
                cache.record_refresh()
                _ = cache.sessions
                _ = cache.root_count
                _ = cache.size_bytes
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert cache.session_count <= 4
    assert cache.size_bytes >= 0
    assert cache.hits >= 0
    assert cache.misses >= 0
    assert cache.refreshes == 800


def test_session_serve_payload_cache_obeys_byte_cap(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    cache = session_store._SessionServeCache(max_entries=8, max_size_bytes=60)

    cache.put("one", str(root), {"payload": "a" * 20})
    cache.put("two", str(root), {"payload": "b" * 20})

    assert cache.session_count == 1
    assert cache.size_bytes <= cache.max_size_bytes
    assert cache.get("one", str(root)) is None
    assert cache.get("two", str(root)) == {"payload": "b" * 20}

    cache.put("stable", str(root), {"payload": "ok"})
    cache.put("stable", str(root), {"payload": "c" * 80})
    assert cache.get("stable", str(root)) is None
    assert cache.size_bytes <= cache.max_size_bytes


def test_session_serve_payload_cache_invalid_byte_env_uses_default(monkeypatch) -> None:
    monkeypatch.setenv("TENSOR_GREP_SESSION_PAYLOAD_CACHE_MAX_BYTES", "not-an-int")

    cache = session_store._SessionServeCache()

    assert cache.max_size_bytes == session_store._DEFAULT_SESSION_SERVE_CACHE_MAX_BYTES


class _MutatingRequestStream:
    def __init__(self, lines: list[str], before_line_index: int, mutate) -> None:
        self._lines = lines
        self._before_line_index = before_line_index
        self._mutate = mutate
        self._index = 0

    def __iter__(self) -> "_MutatingRequestStream":
        return self

    def __next__(self) -> str:
        if self._index == self._before_line_index:
            self._mutate()
        if self._index >= len(self._lines):
            raise StopIteration
        line = self._lines[self._index]
        self._index += 1
        return line


def test_session_serve_uses_in_memory_cache_after_first_request(
    tmp_path: Path, monkeypatch
) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    session_id = session_store.open_session(str(project)).session_id

    original_get_session = session_store.get_session
    calls: list[tuple[str, str]] = []

    def tracking_get_session(session_id: str, path: str = ".") -> dict[str, object]:
        calls.append((session_id, path))
        return original_get_session(session_id, path)

    monkeypatch.setattr(session_store, "get_session", tracking_get_session)

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "repo_map"}),
                json.dumps({"command": "repo_map"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert len(calls) == 1
    assert responses[0]["files"] == responses[1]["files"]


def test_session_serve_stats_reports_cache_size_uptime_and_request_count(tmp_path: Path) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    session_id = session_store.open_session(str(project)).session_id

    stdout = StringIO()
    session_store.serve_session_stream(
        session_id,
        str(project),
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "repo_map"}),
                json.dumps({"command": "stats"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    stats = responses[1]
    assert stats["ok"] is True
    assert stats["version"] == 1
    assert stats["session_count"] == 1
    assert stats["cache_size_bytes"] > 0
    assert stats["request_count"] == 2
    assert isinstance(stats["uptime_seconds"], float)
    assert stats["uptime_seconds"] >= 0
    assert stats["response_cache_stale_detection"] == "snapshot_content_sha256"
    assert stats["response_cache_added_file_detection"] is False
    assert "refresh_on_stale" in stats["response_cache_refresh_hint"]


def test_session_serve_can_hold_sessions_from_multiple_roots(tmp_path: Path) -> None:
    project_a = _build_project(tmp_path / "project_a", "payments", "create_invoice")
    project_b = _build_project(tmp_path / "project_b", "billing", "settle_invoice")

    session_a = session_store.open_session(str(project_a)).session_id
    session_b = session_store.open_session(str(project_b)).session_id

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_a,
        str(project_a),
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "defs", "symbol": "create_invoice"}),
                json.dumps({
                    "session_id": session_b,
                    "path": str(project_b),
                    "command": "defs",
                    "symbol": "settle_invoice",
                }),
                json.dumps({"command": "stats"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 3
    assert responses[0]["session_id"] == session_a
    assert responses[0]["definitions"][0]["name"] == "create_invoice"
    assert responses[1]["session_id"] == session_b
    assert responses[1]["definitions"][0]["name"] == "settle_invoice"
    assert responses[2]["session_count"] == 2


def test_session_serve_refresh_updates_in_memory_cache_entry(tmp_path: Path, monkeypatch) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    module_path = project / "src" / "payments.py"
    session_id = session_store.open_session(str(project)).session_id

    original_get_session = session_store.get_session
    calls: list[tuple[str, str]] = []

    def tracking_get_session(session_id: str, path: str = ".") -> dict[str, object]:
        calls.append((session_id, path))
        return original_get_session(session_id, path)

    monkeypatch.setattr(session_store, "get_session", tracking_get_session)

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=True,
        input_stream=_MutatingRequestStream(
            [
                json.dumps({"command": "defs", "symbol": "create_invoice"}) + "\n",
                json.dumps({"command": "defs", "symbol": "settle_invoice"}) + "\n",
                json.dumps({"command": "defs", "symbol": "settle_invoice"}) + "\n",
            ],
            before_line_index=1,
            mutate=lambda: _write_python_file(
                module_path,
                "def create_invoice():\n    return 'create_invoice'\n\n"
                "def settle_invoice():\n    return create_invoice()\n",
            ),
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 3
    assert responses[1]["definitions"][0]["name"] == "settle_invoice"
    assert responses[2]["definitions"][0]["name"] == "settle_invoice"
    assert len(calls) == 2


def test_session_serve_refresh_on_stale_detects_added_files(tmp_path: Path) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    module_path = project / "src" / "refunds.py"
    session_id = session_store.open_session(str(project)).session_id

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=True,
        input_stream=_MutatingRequestStream(
            [
                json.dumps({"command": "defs", "symbol": "create_invoice"}) + "\n",
                json.dumps({"command": "defs", "symbol": "issue_refund"}) + "\n",
            ],
            before_line_index=1,
            mutate=lambda: _write_python_file(
                module_path,
                "def issue_refund():\n    return 'issue_refund'\n",
            ),
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert responses[1]["definitions"][0]["name"] == "issue_refund"


def test_serve_session_stream_honors_request_level_refresh_on_stale_when_stream_default_false(
    tmp_path: Path,
) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    session_id = session_store.open_session(str(project)).session_id

    # Make the session stale via a newly added file before line 1.
    _write_python_file(
        project / "src" / "refunds.py",
        "def issue_refund():\n    return 'issue_refund'\n",
    )

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=False,
        input_stream=_MutatingRequestStream(
            [
                json.dumps({"command": "defs", "symbol": "issue_refund", "refresh_on_stale": True})
                + "\n",
                json.dumps({"command": "defs", "refresh_on_stale": True}) + "\n",
                json.dumps({"command": "stats"}) + "\n",
            ],
            before_line_index=1,
            mutate=lambda: _write_python_file(
                project / "src" / "payments.py",
                "def create_invoice():\n    return 'updated'\n",
            ),
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 3
    assert len(responses) == 3
    assert "error" not in responses[0]
    assert responses[0]["definitions"][0]["name"] == "issue_refund"
    assert responses[1]["error"]["code"] == "invalid_request"
    assert responses[2]["ok"] is True
    assert responses[2]["request_count"] == 3
    assert responses[2]["refresh_count"] == 2


def test_session_daemon_returns_invalid_request_for_malformed_json(tmp_path: Path) -> None:
    # PR-B census (2026-08-01): token="tok" added for uniformity with the rest of this
    # file's constructions. The request itself is malformed JSON, so json.loads() raises
    # BEFORE server.is_authorized() is ever reached (verified by reading
    # _SessionDaemonHandler.handle) -- this test's expected envelope (invalid_request,
    # not unauthorized) is unaffected by the fail-closed policy reversal either way.
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    server = _ThreadedSessionDaemon(project, ("127.0.0.1", 0), token="tok")
    try:
        handler = _SessionDaemonHandler.__new__(_SessionDaemonHandler)
        handler.server = server
        handler.request = handler.connection = _MockConnection()
        handler.rfile = BytesIO(b'{"command":"context"\n')
        handler.wfile = BytesIO()

        _SessionDaemonHandler.handle(handler)

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        assert payload["error"]["code"] == "invalid_request"
    finally:
        server.server_close()


def test_session_daemon_treats_disappearing_metadata_as_stale(tmp_path: Path, monkeypatch) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    metadata_path = session_daemon_module._daemon_metadata_path(project)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text('{"port": 1}', encoding="utf-8")

    original_read_text = Path.read_text

    def _missing_on_read(self: Path, *args: object, **kwargs: object) -> str:
        if self == metadata_path:
            raise FileNotFoundError(self)
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _missing_on_read)

    assert session_daemon_module._read_daemon_metadata(project) is None


def test_session_daemon_retries_initial_missing_session_payload(
    tmp_path: Path, monkeypatch
) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    server = _ThreadedSessionDaemon(project, ("127.0.0.1", 0), token="tok")
    calls = {"count": 0}
    session_payload = {
        "repo_map": {
            "path": str(project),
            "files": [str((project / "src" / "payments.py").resolve())],
            "symbols": [],
        }
    }

    def _flaky_load_with_status(session_id: str, path: str) -> tuple[dict[str, object], str]:
        calls["count"] += 1
        if calls["count"] == 1:
            raise FileNotFoundError(f"Session not found: {session_id}")
        return session_payload, "miss"

    monkeypatch.setattr(server.payload_cache, "load_with_status", _flaky_load_with_status)
    monkeypatch.setattr(
        session_daemon_module,
        "serve_session_request",
        lambda session_id, request, path, payload=None, **kwargs: {
            "version": 1,
            "session_id": session_id,
            "routing_reason": "session-context",
            "files": payload["repo_map"]["files"],
        },
    )
    monkeypatch.setattr(session_daemon_module.time, "sleep", lambda _seconds: None)

    try:
        opened = session_store.open_session(str(project))
        handler = _SessionDaemonHandler.__new__(_SessionDaemonHandler)
        handler.server = server
        handler.request = handler.connection = _MockConnection()
        handler.rfile = BytesIO(
            (
                json.dumps({
                    "command": "context",
                    "session_id": opened.session_id,
                    "path": str(project),
                    "query": "invoice",
                    "token": "tok",
                })
                + "\n"
            ).encode("utf-8")
        )
        handler.wfile = BytesIO()

        _SessionDaemonHandler.handle(handler)

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        assert payload["session_id"] == opened.session_id
        assert payload["routing_reason"] == "session-context"
        assert calls["count"] == 2
    finally:
        server.server_close()


def test_session_daemon_resolves_relative_request_path_against_daemon_root(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    opened = session_store.open_session(str(project))
    server = _ThreadedSessionDaemon(project.resolve(), ("127.0.0.1", 0), token="tok")
    monkeypatch.chdir(other_cwd)

    try:
        handler = _SessionDaemonHandler.__new__(_SessionDaemonHandler)
        handler.server = server
        handler.request = handler.connection = _MockConnection()
        handler.rfile = BytesIO(
            (
                json.dumps({
                    "command": "context",
                    "session_id": opened.session_id,
                    "path": ".",
                    "query": "invoice",
                    "token": "tok",
                })
                + "\n"
            ).encode("utf-8")
        )
        handler.wfile = BytesIO()

        _SessionDaemonHandler.handle(handler)

        payload = json.loads(handler.wfile.getvalue().decode("utf-8").strip())
        assert payload["session_id"] == opened.session_id
        assert payload["routing_reason"] == "session-context"
        assert payload["files"] == [str((project / "src" / "payments.py").resolve())]
    finally:
        server.server_close()


def test_daemon_request_separates_connect_and_response_timeouts(monkeypatch) -> None:
    seen_timeouts: list[float | None] = []

    class _Reader:
        def readline(self) -> str:
            return '{"ok": true}\n'

    class _Connection:
        def __enter__(self) -> "_Connection":
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def settimeout(self, timeout: float | None) -> None:
            seen_timeouts.append(timeout)

        def sendall(self, _payload: bytes) -> None:
            return None

        def makefile(self, *_args: object, **_kwargs: object) -> _Reader:
            return _Reader()

    def _fake_create_connection(
        address: tuple[str, int],
        timeout: float | None = None,
    ) -> _Connection:
        assert address == ("127.0.0.1", 12345)
        seen_timeouts.append(timeout)
        return _Connection()

    monkeypatch.setattr(socket, "create_connection", _fake_create_connection)

    response = session_daemon_module._daemon_request(
        "127.0.0.1",
        12345,
        {"command": "edit-plan"},
    )

    assert response == {"ok": True}
    assert seen_timeouts[0] == session_daemon_module._DAEMON_CONNECT_TIMEOUT_SECONDS
    assert seen_timeouts[1] == session_daemon_module._DAEMON_RESPONSE_TIMEOUT_SECONDS
    assert seen_timeouts[1] > seen_timeouts[0]


def test_daemon_served_symbol_commands_thread_requested_provider(monkeypatch) -> None:
    """capability P0-4: every daemon-served symbol command must forward the requested engine.

    Before the fix, all 7 branches called build_symbol_*_from_map with NO semantic_provider kwarg,
    silently pinning daemon-routed refs/callers/impact/blast-radius to native even when the client
    asked for lsp/hybrid. The builders are monkeypatched via the name AS IMPORTED INTO session_store.
    """
    monkeypatch.setattr(session_store, "_ensure_session_not_stale", lambda *a, **k: None)

    recorded: dict[str, str] = {}

    def _spy(_repo_map, _symbol, *, semantic_provider="native", **_kwargs):
        recorded["provider"] = semantic_provider
        return {"symbol": _symbol}

    cases = [
        ("defs", "build_symbol_defs_from_map"),
        ("impact", "build_symbol_impact_from_map"),
        ("refs", "build_symbol_refs_from_map"),
        ("callers", "build_symbol_callers_from_map"),
        ("blast_radius", "build_symbol_blast_radius_from_map"),
        ("blast_radius_render", "build_symbol_blast_radius_render_from_map"),
        ("blast_radius_plan", "build_symbol_blast_radius_plan_from_map"),
    ]
    for command, builder_name in cases:
        recorded.clear()
        monkeypatch.setattr(session_store, builder_name, _spy)
        session_store._serve_session_request_from_payload(
            "sid",
            {"command": command, "symbol": "foo", "provider": "lsp"},
            {"repo_map": {}},
        )
        assert recorded.get("provider") == "lsp", (
            f"{command} dropped semantic_provider (forced native)"
        )


def test_c2_f16_session_serve_cache_evicts_deleted_and_reloads_externally_refreshed_payload(
    tmp_path: Path,
) -> None:
    project = _build_project(tmp_path / "project", "payments", "create_invoice")
    session_id = session_store.open_session(str(project)).session_id
    cache = session_store._SessionServeCache()

    _, first_status = cache.load_with_status(session_id, str(project))
    _, second_status = cache.load_with_status(session_id, str(project))
    assert (first_status, second_status) == ("miss", "hit")

    _write_python_file(
        project / "src" / "refunds.py",
        "def issue_refund():\n    return 'issue_refund'\n",
    )
    refreshed = session_store.refresh_session(session_id, str(project))
    third_payload, third_status = cache.load_with_status(session_id, str(project))
    assert third_status == "miss"
    assert third_payload["refreshed_at"] == refreshed.refreshed_at

    session_store._session_payload_path(project.resolve(), session_id).unlink()
    with pytest.raises(FileNotFoundError):
        cache.load_with_status(session_id, str(project))
    assert cache.get(session_id, str(project)) is None
    assert cache.session_count == 0


def test_c2_f16_session_serve_cache_rejects_parent_junction_or_symlink_swap(
    tmp_path: Path,
) -> None:
    import os
    import subprocess

    project = _build_project(tmp_path / "project_swap", "payments", "create_invoice")
    session_id = session_store.open_session(str(project)).session_id
    cache = session_store._SessionServeCache()
    _, first_status = cache.load_with_status(session_id, str(project))
    assert first_status == "miss"

    sessions = project / ".tensor-grep" / "sessions"
    moved = tmp_path / "moved-sessions"
    sessions.rename(moved)
    try:
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(sessions), str(moved)],
                check=True,
                capture_output=True,
            )
        else:
            sessions.symlink_to(moved, target_is_directory=True)

        with pytest.raises(session_store.SessionStaleError):
            cache.load_with_status(session_id, str(project))
        assert cache.get(session_id, str(project)) is None
    finally:
        if os.name == "nt":
            if sessions.exists() or sessions.is_symlink():
                subprocess.run(["cmd", "/c", "rmdir", str(sessions)], check=False)
        elif sessions.is_symlink():
            sessions.unlink()


def test_serve_session_stream_refresh_on_stale_invalid_request_does_not_terminate_stream(
    tmp_path: Path,
) -> None:
    project = _build_project(tmp_path / "project_stale_invalid", "payments", "create_invoice")
    module_path = project / "src" / "payments.py"
    session_id = session_store.open_session(str(project)).session_id
    _write_python_file(
        module_path,
        "def create_invoice():\n    return 'updated'\n",
    )

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=True,
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "defs"}),
                json.dumps({"command": "stats"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert len(responses) == 2
    assert responses[0]["session_id"] == session_id
    assert responses[0]["error"]["code"] == "invalid_request"
    assert responses[1]["ok"] is True
    assert responses[1]["request_count"] == 2


def test_serve_session_stream_refresh_on_stale_second_stale_error_emits_stale_session_and_continues(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = _build_project(tmp_path / "project_second_stale", "payments", "create_invoice")
    module_path = project / "src" / "payments.py"
    session_id = session_store.open_session(str(project)).session_id
    _write_python_file(
        module_path,
        "def create_invoice():\n    return 'updated'\n",
    )

    original_serve_session_request = session_store.serve_session_request
    calls = {"count": 0}

    def _stale_on_retry(
        req_session_id: str,
        request: dict[str, object],
        path: str = ".",
        *,
        payload: dict[str, object] | None = None,
        deadline_monotonic: float | None = None,
    ) -> dict[str, object]:
        calls["count"] += 1
        if calls["count"] == 2:
            raise session_store.SessionStaleError("changed again")
        return original_serve_session_request(
            req_session_id,
            request,
            path,
            payload=payload,
            deadline_monotonic=deadline_monotonic,
        )

    monkeypatch.setattr(session_store, "serve_session_request", _stale_on_retry)

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=True,
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "defs", "symbol": "create_invoice"}),
                json.dumps({"command": "stats"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert calls["count"] == 2
    assert len(responses) == 2
    assert responses[0]["session_id"] == session_id
    assert responses[0]["error"] == {"code": "stale_session", "message": "changed again"}
    assert responses[1]["ok"] is True
    assert responses[1]["request_count"] == 2


def test_serve_session_stream_refresh_on_stale_valid_request_retries_and_succeeds(
    tmp_path: Path,
) -> None:
    project = _build_project(tmp_path / "project_stale_valid", "payments", "create_invoice")
    module_path = project / "src" / "payments.py"
    session_id = session_store.open_session(str(project)).session_id
    _write_python_file(
        module_path,
        "def create_invoice():\n    return 'updated'\n",
    )

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=True,
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "defs", "symbol": "create_invoice"}),
                json.dumps({"command": "stats"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert len(responses) == 2
    assert responses[0]["definitions"][0]["name"] == "create_invoice"
    assert responses[1]["ok"] is True
    assert responses[1]["refresh_count"] == 1


def test_serve_session_stream_refresh_on_stale_refresh_error_does_not_terminate_stream(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = _build_project(tmp_path / "project_refresh_oserror", "payments", "create_invoice")
    module_path = project / "src" / "payments.py"
    session_id = session_store.open_session(str(project)).session_id
    _write_python_file(
        module_path,
        "def create_invoice():\n    return 'updated'\n",
    )

    def _failing_refresh(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk read failed")

    monkeypatch.setattr(session_store, "refresh_session", _failing_refresh)

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        refresh_on_stale=True,
        input_stream=StringIO(
            "\n".join([
                json.dumps({"command": "defs", "symbol": "create_invoice"}),
                json.dumps({"command": "stats"}),
            ])
            + "\n"
        ),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert len(responses) == 2
    assert responses[0]["session_id"] == session_id
    assert responses[0]["error"] == {"code": "invalid_request", "message": "disk read failed"}
    assert responses[1]["ok"] is True
    assert responses[1]["request_count"] == 2


@pytest.mark.parametrize(
    ("command", "builder_name", "limit_attr"),
    [
        (
            "context_edit_plan",
            "build_context_edit_plan_from_map",
            "_DEFAULT_SESSION_EDIT_PLAN_REPO_MAP_LIMIT",
        ),
        (
            "context_render",
            "build_context_render_from_map",
            "_DEFAULT_SESSION_CONTEXT_RENDER_REPO_MAP_LIMIT",
        ),
    ],
)
@pytest.mark.parametrize("omitted_first", [True, False])
def test_serve_response_cache_distinguishes_omitted_and_null_max_repo_files(
    tmp_path: Path,
    monkeypatch,
    command: str,
    builder_name: str,
    limit_attr: str,
    omitted_first: bool,
) -> None:
    project = tmp_path / "project_cache_repo_limit"
    for name in ("alpha", "beta", "gamma"):
        _write_python_file(
            project / "src" / f"{name}.py",
            f"def {name}_task():\n    return '{name}'\n",
        )
    session_id = session_store.open_session(str(project)).session_id
    monkeypatch.setattr(session_store, limit_attr, 1)

    original_builder = getattr(session_store, builder_name)
    seen_file_counts: list[int] = []

    def _recording_builder(repo_map: dict[str, object], *args: object, **kwargs: object) -> dict:
        files = repo_map.get("files")
        seen_file_counts.append(len(files) if isinstance(files, list) else -1)
        return original_builder(repo_map, *args, **kwargs)

    monkeypatch.setattr(session_store, builder_name, _recording_builder)

    omitted_req: dict[str, object] = {"command": command, "query": "alpha"}
    null_req: dict[str, object] = {
        "command": command,
        "query": "alpha",
        "max_repo_files": None,
    }
    requests = [omitted_req, null_req] if omitted_first else [null_req, omitted_req]
    expected_counts = [1, 3] if omitted_first else [3, 1]

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        input_stream=StringIO("\n".join(json.dumps(req) for req in requests) + "\n"),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 2
    assert len(responses) == 2
    assert responses[0]["serve_response_cache"]["status"] == "miss"
    assert responses[1]["serve_response_cache"]["status"] == "miss"
    assert seen_file_counts == expected_counts


def test_serve_response_cache_hits_on_omitted_and_explicit_default_max_repo_files(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = tmp_path / "project_cache_default_hit"
    for name in ("alpha", "beta", "gamma"):
        _write_python_file(
            project / "src" / f"{name}.py",
            f"def {name}_task():\n    return '{name}'\n",
        )
    session_id = session_store.open_session(str(project)).session_id
    monkeypatch.setattr(session_store, "_DEFAULT_SESSION_EDIT_PLAN_REPO_MAP_LIMIT", 1)
    monkeypatch.setattr(session_store, "_DEFAULT_SESSION_CONTEXT_RENDER_REPO_MAP_LIMIT", 1)

    requests = [
        {"command": "context_edit_plan", "query": "alpha"},
        {"command": "context_edit_plan", "query": "alpha", "max_repo_files": 1},
        {"command": "context_render", "query": "alpha"},
        {"command": "context_render", "query": "alpha", "max_repo_files": 1},
        {"command": "context_render", "query": "beta"},
        {"command": "context_render", "query": "beta", "max_sources": 5},
    ]

    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        input_stream=StringIO("\n".join(json.dumps(req) for req in requests) + "\n"),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 6
    assert len(responses) == 6
    assert [r["serve_response_cache"]["status"] for r in responses] == [
        "miss",
        "hit",
        "miss",
        "hit",
        "miss",
        "hit",
    ]


def _assert_incomplete_response_not_cached(
    tmp_path: Path,
    monkeypatch,
    *,
    command: str,
    builder_name: str,
    incomplete_flag: str,
    extra_incomplete_fields: dict[str, object] | None = None,
) -> None:
    project = _build_project(
        tmp_path / f"project_{incomplete_flag}_{command}",
        "payments",
        "create_invoice",
    )
    session_id = session_store.open_session(str(project)).session_id
    calls = {"count": 0}

    def _fake_builder(*_args: object, **_kwargs: object) -> dict[str, object]:
        calls["count"] += 1
        if calls["count"] == 1:
            payload: dict[str, object] = {
                "version": 1,
                "query": "create_invoice",
                incomplete_flag: True,
                "rendered_context": "incomplete",
            }
            if extra_incomplete_fields:
                payload.update(extra_incomplete_fields)
            return payload
        return {
            "version": 1,
            "query": "create_invoice",
            incomplete_flag: False,
            "rendered_context": "complete",
        }

    monkeypatch.setattr(session_store, builder_name, _fake_builder)

    request_line = json.dumps({"command": command, "query": "create_invoice"})
    stdout = StringIO()
    served = session_store.serve_session_stream(
        session_id,
        str(project),
        input_stream=StringIO("\n".join([request_line, request_line, request_line]) + "\n"),
        output_stream=stdout,
    )

    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert served == 3
    assert len(responses) == 3
    assert calls["count"] == 2
    assert responses[0][incomplete_flag] is True
    assert responses[0]["serve_response_cache"]["status"] == "miss"
    assert responses[0]["serve_response_cache"]["entries"] == 0
    assert responses[1][incomplete_flag] is False
    assert responses[1]["rendered_context"] == "complete"
    assert responses[1]["serve_response_cache"]["status"] == "miss"
    assert responses[1]["serve_response_cache"]["entries"] == 1
    assert responses[2][incomplete_flag] is False
    assert responses[2]["rendered_context"] == "complete"
    assert responses[2]["serve_response_cache"]["status"] == "hit"
    assert responses[2]["serve_response_cache"]["entries"] == 1


@pytest.mark.parametrize(
    ("command", "builder_name"),
    [
        ("context_render", "build_context_render_from_map"),
        ("context_edit_plan", "build_context_edit_plan_from_map"),
    ],
)
def test_serve_session_stream_does_not_cache_partial_deadline_context_response(
    tmp_path: Path,
    monkeypatch,
    command: str,
    builder_name: str,
) -> None:
    _assert_incomplete_response_not_cached(
        tmp_path,
        monkeypatch,
        command=command,
        builder_name=builder_name,
        incomplete_flag="partial",
        extra_incomplete_fields={"partial_reason": "deadline"},
    )


@pytest.mark.parametrize("incomplete_flag", ["deadline_exceeded", "result_incomplete"])
@pytest.mark.parametrize(
    ("command", "builder_name"),
    [
        ("context_render", "build_context_render_from_map"),
        ("context_edit_plan", "build_context_edit_plan_from_map"),
    ],
)
def test_serve_session_stream_does_not_cache_deadline_exceeded_or_result_incomplete_response(
    tmp_path: Path,
    monkeypatch,
    incomplete_flag: str,
    command: str,
    builder_name: str,
) -> None:
    _assert_incomplete_response_not_cached(
        tmp_path,
        monkeypatch,
        command=command,
        builder_name=builder_name,
        incomplete_flag=incomplete_flag,
    )
