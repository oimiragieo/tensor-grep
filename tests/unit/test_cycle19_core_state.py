"""Cycle 19 Slice C regression tests (H-01, M-01..M-06, L-02..L-05)."""

from __future__ import annotations

import io
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli import (
    checkpoint_scope,
    lsp_external_provider,
    lsp_provider_setup,
    session_daemon,
    session_daemon_metrics_sanitize,
    session_store,
)
from tensor_grep.cli.state import daemon_metrics, daemon_server, session_serve
from tensor_grep.core import cross_encoder, registry_grounding
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError, Pipeline
from tensor_grep.core.result import MatchLine, SearchResult

# ---------------------------------------------------------------------------
# H-01: validate_scoped_paths rejects explicit null
# ---------------------------------------------------------------------------


def test_h01_validate_scoped_paths_omitted_vs_explicit_null(tmp_path: Path) -> None:
    meta_path = tmp_path / "meta.json"
    assert checkpoint_scope.validate_scoped_paths({}, meta_path) is None
    assert checkpoint_scope.validate_scoped_paths({"scoped_paths": ["a.py"]}, meta_path) == ["a.py"]
    with pytest.raises(ValueError, match="malformed"):
        checkpoint_scope.validate_scoped_paths({"scoped_paths": None}, meta_path)
    with pytest.raises(ValueError, match="malformed"):
        checkpoint_scope.validate_scoped_paths({"scoped_paths": [123]}, meta_path)


# ---------------------------------------------------------------------------
# M-01: cross_encoder_assets checks NaN/expired deadline even when assets missing
# ---------------------------------------------------------------------------


def test_m01_apply_cross_encoder_nan_deadline_fails_closed_when_assets_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_CROSS_ENCODER_DIR", str(tmp_path / "missing-assets"))
    result = SearchResult(
        matches=[MatchLine(file="a.py", line_number=1, text="def foo(): pass")],
        total_matches=1,
        total_files=1,
    )
    with pytest.raises(BackendExecutionError, match="deadline"):
        cross_encoder.apply_cross_encoder(
            result,
            "foo",
            mode="auto",
            deadline_monotonic=float("nan"),
        )


# ---------------------------------------------------------------------------
# M-02: Pipeline --ast rejects auto_hybrid_regex and engine="auto"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ast": True, "auto_hybrid_regex": True},
        {"ast": True, "engine": "auto"},
    ],
)
def test_m02_pipeline_ast_rejects_hybrid_auto_modes(kwargs: dict[str, object]) -> None:
    with pytest.raises(ConfigurationError, match="--ast"):
        Pipeline(config=SearchConfig(**kwargs))


# ---------------------------------------------------------------------------
# M-03: JSON "session_id": null does not coerce to literal "None"
# ---------------------------------------------------------------------------


def test_m03_resolve_request_session_target_handles_null_session_id() -> None:
    resolved_id, resolved_path = session_store._resolve_request_session_target(
        {"session_id": None, "path": "/repo"},
        "",
        "/repo",
    )
    assert resolved_id == ""
    assert resolved_path == "/repo"


def test_m03_daemon_server_rejects_null_session_id_stringification(tmp_path: Path) -> None:
    seen: list[str] = []

    class _FakeServer:
        def __init__(self) -> None:
            self.root = tmp_path
            self.request_count = 0
            self.inflight_requests = 0
            self._request_lock = threading.Lock()
            self._handler_deadline_lock = threading.Lock()
            self._handler_admissions: dict[object, float] = {}
            self._handler_deadlines: dict[object, float] = {}
            self.demand_metrics = daemon_metrics._DemandMetrics()

        def is_authorized(self, parsed: dict[str, object]) -> bool:
            return True

        def note_activity(self) -> None:
            pass

    handler = daemon_server._SessionDaemonHandler.__new__(daemon_server._SessionDaemonHandler)
    handler.server = _FakeServer()  # type: ignore[assignment]
    handler.rfile = io.BytesIO(
        (json.dumps({"command": "ping", "session_id": None}) + "\n").encode("utf-8")
    )
    handler.wfile = io.BytesIO()
    handler._write_response = lambda response, _deadline: (  # type: ignore[method-assign]
        seen.append(str(response.get("session_id"))) or True
    )

    with (
        patch.object(
            session_daemon,
            "_implicit_session_id_for_request",
            side_effect=lambda _s, *, command, session_id, path: session_id,
        ),
        patch.object(
            session_daemon,
            "serve_session_request",
            side_effect=lambda sid, req, path, **_kw: {"version": 1, "session_id": sid},
        ),
    ):
        handler.handle()

    assert seen == [""]


# ---------------------------------------------------------------------------
# M-04: Non-finite / non-positive LSP timeouts rejected or ignored safely
# ---------------------------------------------------------------------------


def test_m04_configured_timeout_seconds_ignores_nan_inf_and_non_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad in ("nan", "inf", "-inf", "0", "-5", "not-a-number"):
        monkeypatch.setenv("TG_LSP_REQUEST_TIMEOUT_SECONDS", bad)
        assert (
            lsp_external_provider._configured_timeout_seconds("TG_LSP_REQUEST_TIMEOUT_SECONDS", 7.5)
            == 7.5
        )


@pytest.mark.parametrize(
    "bad_timeout", [float("nan"), float("inf"), float("-inf"), 0.0, -1.0, True, False]
)
def test_m04_explicit_lsp_timeouts_reject_non_finite_or_non_positive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_timeout: float
) -> None:
    monkeypatch.setattr(
        lsp_external_provider,
        "_call_provider_command",
        lambda *_a, **_kw: ["fake-pyright", "--stdio"],
    )
    with pytest.raises(ValueError):
        lsp_external_provider.ExternalLSPClient(
            language="python",
            workspace_root=tmp_path,
            request_timeout_seconds=bad_timeout,
        )
    with pytest.raises(ValueError):
        lsp_external_provider.ExternalLSPClient(
            language="python",
            workspace_root=tmp_path,
            initialize_timeout_seconds=bad_timeout,
        )
    manager = lsp_external_provider.ExternalLSPProviderManager()
    with pytest.raises(ValueError):
        manager.provider_debug_trace(
            language="python",
            workspace_root=tmp_path,
            probe_timeout_seconds=bad_timeout,
        )
    client = lsp_external_provider.ExternalLSPClient(
        language="python",
        workspace_root=tmp_path,
    )
    with pytest.raises(ValueError):
        manager._verified_provider_status(
            client=client,
            language="python",
            workspace_root=tmp_path,
            probe_timeout_seconds=bad_timeout,
        )


# ---------------------------------------------------------------------------
# M-05: Concurrent did_change sends monotonically ordered versions on wire
# ---------------------------------------------------------------------------


def test_m05_concurrent_did_change_serializes_version_and_wire_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lsp_external_provider,
        "_call_provider_command",
        lambda *_a, **_kw: ["fake-pyright", "--stdio"],
    )
    client = lsp_external_provider.ExternalLSPClient(
        language="python",
        workspace_root=tmp_path,
    )
    stdin_buf = io.BytesIO()
    session = client._session
    session.process = SimpleNamespace(stdin=stdin_buf, poll=lambda: None)  # type: ignore[assignment]
    session.initialized = True
    uri = (tmp_path / "a.py").as_uri()
    session.opened_documents[uri] = None
    session.doc_versions[uri] = 1

    workers = 6
    barrier = threading.Barrier(workers)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            client.did_change(uri=uri, text=f"x = {idx}\n", version=1)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    raw = stdin_buf.getvalue().decode("utf-8")
    versions: list[int] = []
    pos = 0
    while True:
        idx = raw.find("Content-Length: ", pos)
        if idx == -1:
            break
        header_end = raw.find("\r\n\r\n", idx)
        length = int(raw[idx + len("Content-Length: ") : header_end])
        body_start = header_end + 4
        payload = json.loads(raw[body_start : body_start + length])
        versions.append(payload["params"]["textDocument"]["version"])
        pos = body_start + length

    assert versions == list(range(2, 2 + workers))


def test_m05_concurrent_stop_and_ensure_document_does_not_raise_stop_iteration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lsp_external_provider,
        "_call_provider_command",
        lambda *_a, **_kw: ["fake-pyright", "--stdio"],
    )
    client = lsp_external_provider.ExternalLSPClient(
        language="python",
        workspace_root=tmp_path,
        max_open_documents=1,
    )
    session = client._session
    session.process = SimpleNamespace(
        stdin=io.BytesIO(), poll=lambda: None, terminate=lambda: None, kill=lambda: None
    )  # type: ignore[assignment]
    session.initialized = True
    session.opened_documents[(tmp_path / "old.py").as_uri()] = None
    session.doc_versions[(tmp_path / "old.py").as_uri()] = 1

    entered_notify = threading.Event()
    release_notify = threading.Event()
    teardown_entered = threading.Event()
    stop_waiting_on_doc_lock = threading.Event()
    stop_acquired_doc_lock = threading.Event()
    reset_entered = threading.Event()
    orig_doc_lock = client._doc_lock
    orig_notify = client._notify
    orig_reset = lsp_external_provider.reset_after_stop
    stop_thread_ref: list[threading.Thread] = []

    class _SpyDocLock:
        def __enter__(self) -> bool:
            return orig_doc_lock.__enter__()

        def __exit__(self, *exc: object) -> None:
            orig_doc_lock.__exit__(*exc)  # type: ignore[arg-type]

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            is_stop = bool(stop_thread_ref) and threading.current_thread() is stop_thread_ref[0]
            if is_stop:
                stop_waiting_on_doc_lock.set()
            acquired = orig_doc_lock.acquire(blocking, timeout)
            if is_stop and acquired:
                stop_acquired_doc_lock.set()
            return acquired

        def release(self) -> None:
            orig_doc_lock.release()

    def _blocking_notify(sess: object, method: str, params: dict[str, object]) -> None:
        if method == "textDocument/didOpen":
            entered_notify.set()
            assert release_notify.wait(timeout=5.0)
        orig_notify(sess, method, params)  # type: ignore[arg-type]

    def _tracking_teardown(*_args: object, **_kwargs: object) -> list[str]:
        teardown_entered.set()
        return []

    def _tracking_reset(sess: object, sentinel: object) -> None:
        reset_entered.set()
        orig_reset(sess, sentinel)  # type: ignore[arg-type]

    client._doc_lock = _SpyDocLock()  # type: ignore[assignment]
    monkeypatch.setattr(client, "start", lambda: None)
    monkeypatch.setattr(client, "_notify", _blocking_notify)
    monkeypatch.setattr(lsp_external_provider, "teardown_provider", _tracking_teardown)
    monkeypatch.setattr(lsp_external_provider, "reset_after_stop", _tracking_reset)

    errors: list[BaseException] = []

    def _run_ensure() -> None:
        try:
            client.ensure_document(
                uri=(tmp_path / "new.py").as_uri(),
                text="x = 1\n",
                language_id="python",
            )
        except BaseException as exc:
            errors.append(exc)

    def _run_stop() -> None:
        try:
            client.stop()
        except BaseException as exc:
            errors.append(exc)

    t_ensure = threading.Thread(target=_run_ensure)
    t_ensure.start()
    assert entered_notify.wait(timeout=5.0)

    t_stop = threading.Thread(target=_run_stop)
    stop_thread_ref.append(t_stop)
    t_stop.start()
    assert teardown_entered.wait(timeout=5.0)
    assert stop_waiting_on_doc_lock.wait(timeout=5.0)
    # _stop() has reached _doc_lock.acquire() while ensure_document() holds _doc_lock,
    # so it cannot have acquired the lock or entered reset_after_stop().
    assert not stop_acquired_doc_lock.is_set()
    assert not reset_entered.is_set()
    assert t_stop.is_alive()

    release_notify.set()
    t_ensure.join(timeout=5.0)
    t_stop.join(timeout=5.0)

    assert not t_ensure.is_alive()
    assert not t_stop.is_alive()
    assert stop_acquired_doc_lock.is_set()
    assert reset_entered.is_set()
    assert not errors


# ---------------------------------------------------------------------------
# M-06: TG_LSP_DOWNLOAD_DEADLINE_S safely falls back on non-numeric / nan / inf
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_env", ["not-a-float", "nan", "inf", "-inf"])
def test_m06_download_deadline_env_falls_back_on_invalid_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad_env: str
) -> None:
    monkeypatch.setenv("TG_LSP_DOWNLOAD_DEADLINE_S", bad_env)
    seen_timeouts: list[float] = []

    def _fake_urlopen(url: str, timeout: float = 0.0) -> io.BytesIO:
        seen_timeouts.append(timeout)
        return io.BytesIO(b"ok")

    monkeypatch.setattr(lsp_provider_setup.urllib.request, "urlopen", _fake_urlopen)
    dest = tmp_path / "payload.bin"
    lsp_provider_setup._download("https://example.invalid/payload.bin", dest)
    assert seen_timeouts == [60.0]
    assert dest.read_bytes() == b"ok"


# ---------------------------------------------------------------------------
# L-02: _flush_demand_metrics_if_dirty restores _dirty on write failure
# ---------------------------------------------------------------------------


def test_l02_flush_demand_metrics_restores_dirty_on_failure(tmp_path: Path) -> None:
    metrics = daemon_metrics._DemandMetrics()
    metrics.record(command="search", client_pid=123, request={"path": str(tmp_path)})
    server = SimpleNamespace(root=tmp_path, demand_metrics=metrics)

    with patch.object(
        daemon_metrics.session_daemon,
        "_write_demand_metrics",
        side_effect=OSError("disk full"),
    ):
        daemon_metrics._flush_demand_metrics_if_dirty(server)  # type: ignore[arg-type]

    assert metrics.consume_dirty() is True


# ---------------------------------------------------------------------------
# L-03: session_daemon_metrics_sanitize rejects bool, non-finite float, < 0
# ---------------------------------------------------------------------------


def test_l03_sanitize_metrics_rejects_bool_non_finite_and_negative() -> None:
    counts = session_daemon_metrics_sanitize._sanitize_metrics_counts({
        "ok": 5,
        "bool_true": True,
        "bool_false": False,
        "neg": -3,
        "nan": float("nan"),
        "inf": float("inf"),
        "bad_str": "abc",
    })
    assert counts == {"ok": 5}

    days = session_daemon_metrics_sanitize._sanitize_metrics_days({
        "2026-12-23": {
            "requests": True,
            "expensive_requests": -10,
            "distinct_client_pids": float("nan"),
            "max_concurrent_distinct_clients": 4,
            "overlap_events": "bad",
            "dup_requests": 2,
            "dup_targets": {"t1": True, "t2": 3, "t3": -1},
            "by_command": {"search": 7, "ping": False},
        }
    })
    bucket = days["2026-12-23"]
    assert bucket["requests"] == 0
    assert bucket["expensive_requests"] == 0
    assert bucket["distinct_client_pids"] == 0
    assert bucket["max_concurrent_distinct_clients"] == 4
    assert bucket["overlap_events"] == 0
    assert bucket["dup_requests"] == 2
    assert bucket["dup_targets"] == {"t2": 3}
    assert bucket["by_command"] == {"search": 7}


# ---------------------------------------------------------------------------
# L-04: session_serve rejects non-dict JSON payloads cleanly
# ---------------------------------------------------------------------------


def test_l04_session_serve_rejects_non_dict_json_payload(tmp_path: Path) -> None:
    stream_in = io.StringIO("[1, 2, 3]\n")
    stream_out = io.StringIO()
    count = session_serve.serve_session_stream(
        "sess-1",
        str(tmp_path),
        input_stream=stream_in,
        output_stream=stream_out,
    )
    assert count == 1
    response = json.loads(stream_out.getvalue().strip())
    assert response["error"]["code"] == "invalid_request"
    assert "JSON object" in response["error"]["message"]


# ---------------------------------------------------------------------------
# L-05: registry_grounding re-checks deadline before spawning subprocess
# ---------------------------------------------------------------------------


def test_l05_registry_grounding_does_not_spawn_when_deadline_expired_during_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_REGISTRY_CACHE_DIR", str(tmp_path))
    ticks = iter([100.0, 100.1, 200.0])  # initial min(), loop check, pre-spawn check
    monkeypatch.setattr(registry_grounding.time, "monotonic", lambda: next(ticks))

    def _forbid_run(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("subprocess.run must not be called after deadline")

    monkeypatch.setattr(subprocess, "run", _forbid_run)

    out = registry_grounding.registry_receipts(
        [{"ecosystem": "pypi", "name": "pytest"}],
        deadline_monotonic=105.0,
    )
    assert len(out["receipts"]) == 1
    assert out["receipts"][0]["status"] == "unavailable"
    assert out["receipts"][0]["reason"] == "shared_deadline"
