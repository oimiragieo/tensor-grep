"""One deadline bounds every wait of an LSP operation, and a failed start stops the session."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tensor_grep.cli import (
    lsp_external_provider,
    repo_map,  # noqa: F401 - must import before the lsp modules
)
from tensor_grep.cli.lsp_external_provider import ExternalLSPClient, LSPTransportError
from tensor_grep.cli.navigation import lsp_provider

_URI = "file:///a.py"


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ExternalLSPClient:
    client = ExternalLSPClient(
        language="python",
        workspace_root=tmp_path,
        request_timeout_seconds=6.0,
        initialize_timeout_seconds=6.0,
    )
    process = SimpleNamespace(stdin=object(), stdout=object(), poll=lambda: None)
    client._session.process = process
    client._session.opened_documents[_URI] = None
    monkeypatch.setattr(client, "start", lambda: None)
    monkeypatch.setattr(client, "_stop", lambda *_a, **_kw: None)
    monkeypatch.setattr(client, "_write_request", lambda *_a, **_kw: None)
    monkeypatch.setattr(client, "_write_notification", lambda *_a, **_kw: None)
    return client


@contextmanager
def _held(lock: Any) -> Iterator[None]:
    """Hold ``lock`` on another thread, as the reader does while it writes."""
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with lock:
            held.set()
            release.wait(10.0)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert held.wait(5.0)
        yield
    finally:
        release.set()
        thread.join(5.0)


def _budgeted(client: ExternalLSPClient, operation: Callable[[], object]) -> float:
    started = time.monotonic()
    lsp_provider._run_lsp_with_operation_budget(client, started + 0.5, operation)
    return time.monotonic() - started


@pytest.mark.parametrize(
    ("lock", "call"),
    [
        ("_lock", "request"),
        ("_lock", "ensure_document"),
        ("_lock", "did_change"),
        ("_doc_lock", "did_change"),
    ],
)
def test_operation_budget_bounds_every_lock_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock: str, call: str
) -> None:
    client = _client(tmp_path, monkeypatch)
    operations: dict[str, Callable[[], object]] = {
        "request": lambda: client._request(client._session, "textDocument/definition", {}),
        "ensure_document": lambda: client.ensure_document(
            uri=_URI + "2", text="", language_id="python"
        ),
        "did_change": lambda: client.did_change(uri=_URI, text=""),
    }
    started = time.monotonic()
    with _held(getattr(client, lock)):
        with pytest.raises(LSPTransportError, match=r"^LSP deadline exceeded \(client lock busy\)"):
            _budgeted(client, operations[call])
        assert time.monotonic() - started < 4.0


def test_readiness_wait_does_not_outlast_its_deadline_on_a_held_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    started = time.monotonic()
    with _held(client._lock):
        assert client.wait_until_ready(started + 0.5) is False
        assert time.monotonic() - started < 4.0


def test_response_timeout_returns_while_the_client_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    reject = client._reject
    holder = _held(client._lock)

    def reject_then_contend(*args: Any, **kwargs: Any) -> LSPTransportError:
        holder.__enter__()
        return reject(*args, **kwargs)

    monkeypatch.setattr(client, "_reject", reject_then_contend)
    session = client._session
    started = time.monotonic()
    try:
        with pytest.raises(LSPTransportError, match="timeout waiting"):
            _budgeted(client, lambda: client._request(session, "textDocument/definition", {}))
        assert time.monotonic() - started < 4.0
        assert session.unusable
    finally:
        holder.__exit__(None, None, None)


def test_operation_budgets_never_rewrite_the_clients_own_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    seen: list[tuple[float, float]] = []
    _budgeted(
        client,
        lambda: seen.append((client.request_timeout_seconds, client.initialize_timeout_seconds)),
    )
    assert seen == [(6.0, 6.0)]


@pytest.mark.parametrize(
    "failing", ["initialize", "initialized", "workspace/didChangeConfiguration"]
)
def test_a_start_that_cannot_finish_stops_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    client = ExternalLSPClient(language="python", workspace_root=tmp_path)
    process = SimpleNamespace(stdin=object(), stdout=None, stderr=None, poll=lambda: None, pid=1)
    monkeypatch.setattr(
        lsp_external_provider, "spawn_contained", lambda *_a, **_kw: (process, None)
    )
    monkeypatch.setattr(client, "_reader_loop", lambda _session: None)
    monkeypatch.setattr(client, "_stderr_loop", lambda _session: None)

    def send(method: str) -> None:
        if method == failing:
            raise TimeoutError("LSP deadline exceeded (client lock busy)")

    monkeypatch.setattr(client, "_request", lambda _s, method, _p: send(method))
    monkeypatch.setattr(client, "_notify", lambda _s, method, _p: send(method))
    stopped: list[object] = []
    monkeypatch.setattr(client, "_stop", lambda session, *_a: stopped.append(session))

    with pytest.raises(TimeoutError):
        client._ensure_started()
    assert stopped == [client._session]
    assert client.disabled_until_monotonic == 0.0
