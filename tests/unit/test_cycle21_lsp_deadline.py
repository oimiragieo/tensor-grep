"""One deadline bounds every wait of an LSP operation, and a failed start stops the session."""

from __future__ import annotations

import sys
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


@pytest.fixture(autouse=True)
def _independent_of_installed_language_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    # The constructor resolves a provider binary and raises where none is installed, as in CI.
    monkeypatch.setattr(
        lsp_external_provider, "_provider_command", lambda _language: ["unused-fake-lsp"]
    )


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
            release.wait(120.0)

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
    lsp_provider._run_lsp_with_operation_budget(client, started + 2.0, operation)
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
        assert time.monotonic() - started < 60.0


def test_readiness_wait_does_not_outlast_its_deadline_on_a_held_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    started = time.monotonic()
    with _held(client._lock):
        assert client.wait_until_ready(started + 2.0) is False
        assert time.monotonic() - started < 60.0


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
        assert time.monotonic() - started < 60.0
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


# A real server process. On its first launch it stops reading stdin after the method in argv[1].
_STUB = """
import json, pathlib, sys, time

stall_after, marker = sys.argv[1], pathlib.Path(sys.argv[2])
always = stall_after.startswith("always:")
stall_after = stall_after.removeprefix("always:")
first = always or not marker.exists()
with marker.open("a") as launches:
    launches.write("x")
while True:
    length = 0
    while (line := sys.stdin.buffer.readline()) != b"\\r\\n":
        if not line:
            sys.exit()
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":")[1])
    message = json.loads(sys.stdin.buffer.read(length))
    if "id" in message and "method" in message:
        result = {"capabilities": {}} if message["method"] == "initialize" else []
        reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
        if message["method"] == "fail":
            reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -1, "message": "no"}}
        body = json.dumps(reply).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
        sys.stdout.buffer.flush()
    if first and message.get("method") == stall_after:
        time.sleep(120)
    if stall_after.startswith("busy:") and message.get("method") == "initialized":
        time.sleep(float(stall_after.removeprefix("busy:")))  # indexing: slow on EVERY launch
"""
_BIG = "x" * 4_000_000  # far past any pipe buffer, so an unread write blocks


@pytest.fixture
def stub(tmp_path: Path) -> Iterator[Callable[..., ExternalLSPClient]]:
    clients: list[ExternalLSPClient] = []

    def make(stall_after: str, **kwargs: Any) -> ExternalLSPClient:
        script = tmp_path / "stub_server.py"
        script.write_text(_STUB, encoding="utf-8")
        kwargs.setdefault("request_timeout_seconds", 60.0)
        kwargs.setdefault("initialize_timeout_seconds", 90.0)  # a loaded host starts slowly
        client = ExternalLSPClient(language="python", workspace_root=tmp_path, **kwargs)
        client.command = [sys.executable, str(script), stall_after, str(tmp_path / "launched")]
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.stop()


def test_a_write_past_its_deadline_leaves_a_provider_the_next_request_replaces(
    stub: Callable[..., ExternalLSPClient],
) -> None:
    client = stub("workspace/didChangeConfiguration", request_timeout_seconds=300.0)
    client.start()
    first = client.current_session()
    started = time.monotonic()
    with pytest.raises(LSPTransportError, match="did not complete before the deadline"):
        lsp_provider._run_lsp_with_operation_budget(
            client,
            started + 5.0,
            lambda: client.ensure_document(uri=_URI, text=_BIG, language_id="python"),
        )
    assert time.monotonic() - started < 200.0  # the 300s write timeout did not apply
    assert client.request("workspace/symbol", {"query": "x"}) == []
    assert client.current_session() is not first


def test_a_handshake_write_that_fails_stops_the_session(
    stub: Callable[..., ExternalLSPClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def settings(language: str) -> dict[str, Any]:
        calls.append(language)  # small for initialize, huge for the push the server never reads
        return {"settings": _BIG if len(calls) == 2 else {}}

    monkeypatch.setattr(lsp_external_provider, "_configuration_settings", settings)
    client = stub("initialized", request_timeout_seconds=5.0)
    _noisy_teardown(monkeypatch)
    with pytest.raises(LSPTransportError, match="write failed"):
        client.start()
    assert client.process is None
    assert "write failed" in str(client.status()["last_error"])
    client.start()
    assert client.initialized


def test_the_start_lock_wait_ends_at_the_operation_deadline(
    stub: Callable[..., ExternalLSPClient],
) -> None:
    client = stub("never")
    started = time.monotonic()
    with _held(client._start_lock):
        with pytest.raises(LSPTransportError, match="client lock busy"):
            _budgeted(client, client.start)
        assert time.monotonic() - started < 60.0
    assert client.process is None


def test_a_nested_budget_cannot_extend_the_outer_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    started = time.monotonic()

    def nested() -> None:
        lsp_provider._run_lsp_with_operation_budget(
            client, time.monotonic() + 60.0, lambda: client.did_change(uri=_URI, text="")
        )

    with _held(client._lock):
        with pytest.raises(LSPTransportError, match="client lock busy"):
            _budgeted(client, nested)
        assert time.monotonic() - started < 60.0


def test_a_deadline_during_eviction_keeps_the_bookkeeping_matched_to_the_server(
    stub: Callable[..., ExternalLSPClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = stub("never", max_open_documents=1)
    client.ensure_document(uri=_URI, text="", language_id="python")
    notify, holder = client._notify, _held(client._lock)

    def notify_then_contend(session: Any, method: str, params: dict[str, Any]) -> None:
        notify(session, method, params)
        if method == "textDocument/didOpen":
            holder.__enter__()

    monkeypatch.setattr(client, "_notify", notify_then_contend)
    try:
        lsp_provider._run_lsp_with_operation_budget(
            client,
            time.monotonic() + 20.0,
            lambda: client.ensure_document(uri=_URI + "2", text="", language_id="py"),
        )
    finally:
        holder.__exit__(None, None, None)
    assert list(client._opened_documents) == list(client._doc_versions) == [_URI, _URI + "2"]


def test_a_huge_operation_budget_does_not_overflow_the_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(tmp_path, monkeypatch)
    client._session.index_ready = True
    deadline = time.monotonic() + 1e18
    lsp_provider._run_lsp_with_operation_budget(
        client, deadline, lambda: client.did_change(uri=_URI, text="")
    )
    assert client.wait_until_ready(deadline)


def _noisy_teardown(monkeypatch: pytest.MonkeyPatch) -> None:
    # A busy machine can time out cleanup; that must not replace why the session failed.
    real = lsp_external_provider.teardown_provider
    monkeypatch.setattr(
        lsp_external_provider,
        "teardown_provider",
        lambda *args, **kwargs: [*real(*args, **kwargs), "cleanup timed out"],
    )


def _big_open(client: ExternalLSPClient) -> None:
    lsp_provider._run_lsp_with_operation_budget(
        client,
        time.monotonic() + 5.0,
        lambda: client.ensure_document(uri=_URI, text=_BIG, language_id="python"),
    )


def test_a_server_that_stalls_every_time_cools_down_after_the_second_restart(
    stub: Callable[..., ExternalLSPClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _noisy_teardown(monkeypatch)
    client = stub("always:workspace/didChangeConfiguration", retry_cooldown_seconds=600.0)
    for _ in range(2):
        client.start()
        with pytest.raises(LSPTransportError, match="did not complete"):
            _big_open(client)
        assert "did not complete" in str(client.status()["last_error"])
    for _ in range(2):
        with pytest.raises(LSPTransportError, match="did not complete"):
            client.start()
    assert (tmp_path / "launched").read_text() == "xx"


def test_a_request_never_reaches_a_replacement_server_without_its_document(
    stub: Callable[..., ExternalLSPClient],
) -> None:
    client = stub("never")
    client.ensure_document(uri=_URI, text="", language_id="python")
    process = client.process
    process.kill()
    process.wait(timeout=60)
    params = {"textDocument": {"uri": _URI}}
    with pytest.raises(LSPTransportError, match="without this document"):
        client.request("textDocument/documentSymbol", params)
    with pytest.raises(LSPTransportError, match="without this document"):  # a second caller
        client.request("textDocument/references", params)
    client.ensure_document(uri=_URI, text="", language_id="python")
    assert client.request("textDocument/documentSymbol", params) == []


def test_a_skipped_did_close_leaves_the_document_open_and_is_sent_again(
    stub: Callable[..., ExternalLSPClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    client = stub("never", max_open_documents=1)
    client.ensure_document(uri=_URI, text="", language_id="python")
    notify, sent = client._notify, []

    def skip_first_close(session: Any, method: str, params: dict[str, Any]) -> None:
        if method == "textDocument/didClose" and "skipped" not in sent:
            sent.append("skipped")
            raise TimeoutError("LSP deadline exceeded (client lock busy)")
        notify(session, method, params)
        sent.append(f"{method.rsplit('/', 1)[1]} {params['textDocument']['uri']}")

    monkeypatch.setattr(client, "_notify", skip_first_close)
    client.ensure_document(uri=_URI + "2", text="", language_id="python")
    client.ensure_document(uri=_URI, text="", language_id="python")  # never closed: no reopen
    assert sent == [f"didOpen {_URI}2", "skipped"]
    client.ensure_document(uri=_URI + "3", text="", language_id="python")
    client.ensure_document(uri=_URI + "4", text="", language_id="python")
    assert sent[2:] == [
        f"didOpen {_URI}3",
        f"didClose {_URI}2",
        f"didOpen {_URI}4",
        f"didClose {_URI}",
    ]
    assert list(client._opened_documents) == [_URI + "3", _URI + "4"]


def test_an_error_reply_resets_the_dead_transport_count(
    stub: Callable[..., ExternalLSPClient],
) -> None:
    client = stub("never")
    client.start()
    client._dead_transports = 1
    with pytest.raises(LSPTransportError, match="no"):
        client.request("fail", {})
    assert client._dead_transports == 0


def test_a_stall_after_initialize_cools_down_the_second_time(
    stub: Callable[..., ExternalLSPClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        lsp_external_provider,
        "_configuration_settings",
        lambda _language: {"settings": _BIG},  # the server never reads the push
    )
    client = stub("always:initialize", request_timeout_seconds=5.0, retry_cooldown_seconds=600.0)
    for _ in range(3):
        with pytest.raises(LSPTransportError):
            client.start()
    assert (tmp_path / "launched").read_text() == "xx"


def test_a_lock_held_only_briefly_does_not_keep_a_client_unusable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FreedWhileWaiting:  # as when the old session's reader lets go an instant later
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            return blocking

        def release(self) -> None:
            pass

    client = _client(tmp_path, monkeypatch)
    client._lock = _FreedWhileWaiting()  # type: ignore[assignment]
    assert not client._lifecycle_locks_busy()


def test_a_client_is_usable_again_once_the_lock_that_blocked_teardown_is_free(
    stub: Callable[..., ExternalLSPClient],
) -> None:
    client = stub("never", request_timeout_seconds=5.0)
    client.start()
    with _held(client._lock):
        client.stop(grace_seconds=0.5)
        assert client.unusable
        with pytest.raises(LSPTransportError, match="unusable"):
            client.start()
    client.start()
    assert not client.unusable
    assert client.request("workspace/symbol", {"query": "x"}) == []


def test_a_server_that_is_busy_on_every_launch_still_receives_a_late_write(
    stub: Callable[..., ExternalLSPClient],
) -> None:
    client = stub("busy:30", request_timeout_seconds=300.0)
    client.start()  # indexing begins now, outside the operation budget

    def operation() -> None:
        time.sleep(18.0)  # most of the budget is gone and the server is still indexing
        client.ensure_document(uri=_URI, text=_BIG, language_id="python")

    lsp_provider._run_lsp_with_operation_budget(client, time.monotonic() + 24.0, operation)
    assert client.current_session().writer.dead is False
    assert client.request("workspace/symbol", {"query": "x"}) == []
