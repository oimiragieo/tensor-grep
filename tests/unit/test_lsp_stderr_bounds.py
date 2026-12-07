from __future__ import annotations

import math
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import tensor_grep.cli.lsp_external_provider as provider_module
from tensor_grep.cli.lsp_external_provider import ExternalLSPClient
from tests.helpers.lsp_session import install_session

_READ_CHUNK_BYTES = 4096
_MAX_LINES = 50
_MAX_TEXT_BYTES = 64 * 1024
_MAX_LINE_BYTES = 8 * 1024


class _ChunkReader:
    def __init__(self, payload: bytes, chunk_bytes: int = _READ_CHUNK_BYTES) -> None:
        self.payload = payload
        self.chunk_bytes = chunk_bytes
        self.offset = 0
        self.read_sizes: list[int] = []
        self.read_bytes = 0

    def read(self, size: int = -1) -> bytes:
        self.read_sizes.append(size)
        end = min(self.offset + size, self.offset + self.chunk_bytes, len(self.payload))
        chunk = self.payload[self.offset : end]
        self.offset = end
        self.read_bytes += len(chunk)
        return chunk

    def __iter__(self):
        # The old line iterator materialized a newline-free stream as one diagnostic line.
        yield self.payload


class _BoundedTail(list[str]):
    def append(self, line: str) -> None:
        assert len(self) < _MAX_LINES
        assert sum(len(item.encode("utf-8")) for item in self) + len(line.encode("utf-8")) <= (
            _MAX_TEXT_BYTES
        )
        super().append(line)


def _client_with_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stream: Any
) -> ExternalLSPClient:
    monkeypatch.setattr(provider_module, "_provider_command", lambda _language: ["fake-lsp"])
    client = ExternalLSPClient(language="python", workspace_root=tmp_path)
    session = install_session(client, process=SimpleNamespace(stderr=stream))
    session.stderr_tail = _BoundedTail()
    client.enable_debug_trace()
    client._stderr_loop(session)
    return client


def _diagnostic_trace(client: ExternalLSPClient) -> list[dict[str, Any]]:
    return [event for event in client.debug_trace() if event["event"] == "stderr"]


def _assert_diagnostic_limits(lines: list[str], trace: list[dict[str, Any]]) -> None:
    assert len(lines) <= _MAX_LINES
    assert sum(len(line.encode("utf-8")) for line in lines) <= _MAX_TEXT_BYTES
    messages = [str(event["message"]) for event in trace]
    assert len(messages) <= _MAX_LINES
    assert sum(len(message.encode("utf-8")) for message in messages) <= _MAX_TEXT_BYTES
    assert all(len(line.encode("utf-8")) <= _MAX_LINE_BYTES for line in lines + messages)


def test_newline_free_stderr_is_drained_in_bounded_chunks_and_truncated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"x" * (1024 * 1024)
    stream = _ChunkReader(payload)

    client = _client_with_stderr(monkeypatch, tmp_path, stream)

    assert stream.read_sizes
    assert all(size <= _READ_CHUNK_BYTES for size in stream.read_sizes)
    assert stream.read_bytes == len(payload)
    assert len(stream.read_sizes) <= math.ceil(len(payload) / _READ_CHUNK_BYTES) + 1
    tail = client.stderr_tail()
    trace = _diagnostic_trace(client)
    _assert_diagnostic_limits(tail, trace)
    assert len(tail) == len(trace) == 1
    assert "[truncated]" in tail[0]
    assert trace[0]["message"] == tail[0]


def test_stderr_incrementally_decodes_split_and_malformed_utf8(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = b"ready \xe2\x82\xac\xff\r\npartial \xe2\x82"
    stream = _ChunkReader(payload, chunk_bytes=1)

    client = _client_with_stderr(monkeypatch, tmp_path, stream)

    expected = [part.rstrip("\r") for part in payload.decode("utf-8", errors="replace").split("\n")]
    assert client.stderr_tail() == expected
    assert [event["message"] for event in _diagnostic_trace(client)] == expected
    assert stream.read_bytes == len(payload)
    assert all(size <= _READ_CHUNK_BYTES for size in stream.read_sizes)


def test_multibyte_line_limit_counts_encoded_utf8_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _client_with_stderr(monkeypatch, tmp_path, _ChunkReader(("é" * 8192).encode("utf-8")))

    line = client.stderr_tail()[0]
    assert len(line.encode("utf-8")) == _MAX_LINE_BYTES
    assert line.endswith("[truncated]")
    assert _diagnostic_trace(client)[0]["message"] == line


def test_many_short_stderr_lines_bound_the_tail_and_debug_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    payload = "".join(f"diagnostic {index:04d}\n" for index in range(1000)).encode()
    client = _client_with_stderr(monkeypatch, tmp_path, _ChunkReader(payload))

    tail = client.stderr_tail()
    trace = _diagnostic_trace(client)
    _assert_diagnostic_limits(tail, trace)
    assert tail == [f"diagnostic {index:04d}" for index in range(950, 1000)]
    assert [event["message"] for event in trace] == [
        f"diagnostic {index:04d}" for index in range(_MAX_LINES)
    ]
    for index in range(75):
        client._record_debug_trace(event="send_request", request_id=index)
    assert len([event for event in client.debug_trace() if event["event"] == "send_request"]) == 75


def test_total_text_budget_bounds_tail_and_stderr_trace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    expected = [chr(ord("a") + index) * _MAX_LINE_BYTES for index in range(10)]
    payload = ("\n".join(expected) + "\n").encode("utf-8")
    client = _client_with_stderr(monkeypatch, tmp_path, _ChunkReader(payload))

    tail = client.stderr_tail()
    trace = _diagnostic_trace(client)
    _assert_diagnostic_limits(tail, trace)
    assert tail == expected[-8:]
    assert [event["message"] for event in trace] == expected[:8]


def test_real_provider_captures_short_stderr_while_running_and_stops_promptly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = textwrap.dedent(
        """
        import json
        import sys

        sys.stderr.buffer.write(b"provider ready\\n")
        sys.stderr.buffer.flush()

        def read_message():
            header = bytearray()
            while not header.endswith(b"\\r\\n\\r\\n"):
                byte = sys.stdin.buffer.read(1)
                if not byte:
                    return None
                header.extend(byte)
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\\r\\n")
                if line.lower().startswith(b"content-length:")
            )
            return json.loads(sys.stdin.buffer.read(length))

        def send(message):
            body = json.dumps(message, separators=(",", ":")).encode()
            sys.stdout.buffer.write(b"Content-Length: " + str(len(body)).encode() + b"\\r\\n\\r\\n" + body)
            sys.stdout.buffer.flush()

        while True:
            message = read_message()
            if message is None:
                break
            method = message.get("method")
            if method == "initialize":
                send({"jsonrpc": "2.0", "id": message["id"], "result": {"capabilities": {}}})
            elif method == "shutdown":
                send({"jsonrpc": "2.0", "id": message["id"], "result": None})
            elif method == "exit":
                break
        """
    )
    monkeypatch.setattr(provider_module, "_provider_command", lambda _language: ["fake-lsp"])
    client = ExternalLSPClient(
        language="python",
        workspace_root=tmp_path,
        request_timeout_seconds=1.5,
        initialize_timeout_seconds=1.5,
    )
    client.command = [sys.executable, "-u", "-c", server]
    client.stop_grace_seconds = 1.0
    client.enable_debug_trace()

    stderr_seen = threading.Event()
    record_debug_trace = ExternalLSPClient._record_debug_trace

    def observe_stderr(self: ExternalLSPClient, **kwargs: Any) -> None:
        record_debug_trace(self, **kwargs)
        if kwargs.get("event") == "stderr":
            stderr_seen.set()

    monkeypatch.setattr(ExternalLSPClient, "_record_debug_trace", observe_stderr)
    try:
        client.start()
        session = client.current_session()
        assert stderr_seen.wait(timeout=1.0), "stderr was not read while the provider stayed live"
        assert session.stderr_tail == ["provider ready"]
        assert client.status()["running"] is True
        started = time.monotonic()
        client.stop()
        assert time.monotonic() - started < 2.0
        assert client.status()["running"] is False
        _assert_diagnostic_limits(session.stderr_tail, _diagnostic_trace(client))
    finally:
        client.stop()


def test_early_exit_during_initialize_reports_exit_code_and_stderr_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = textwrap.dedent(
        """
        import sys

        sys.stdin.buffer.read(1)
        sys.stderr.write("error: component 'rust-analyzer' is not installed\\n")
        sys.stderr.write("hint: run rustup component add rust-analyzer\\n")
        sys.stderr.flush()
        sys.exit(1)
        """
    )
    monkeypatch.setattr(provider_module, "_provider_command", lambda _language: ["fake-lsp"])
    client = ExternalLSPClient(
        language="rust",
        workspace_root=tmp_path,
        request_timeout_seconds=2.0,
        initialize_timeout_seconds=2.0,
    )
    client.command = [sys.executable, "-u", "-c", server]

    captured_sessions: list[Any] = []
    original_stop = ExternalLSPClient._stop

    def capture_stop(
        self: ExternalLSPClient, session: Any, grace_seconds: float | None = None
    ) -> None:
        captured_sessions.append((session, session.reader_thread, session.stderr_thread))
        original_stop(self, session, grace_seconds)

    monkeypatch.setattr(ExternalLSPClient, "_stop", capture_stop)
    try:
        with pytest.raises(provider_module.LSPTransportError) as exc_info:
            client.start()
        error_text = str(exc_info.value)
        assert error_text.startswith("LSP process closed during request: initialize")
        assert client.last_error == error_text
        assert "exit=1" in error_text
        assert "component 'rust-analyzer' is not installed" in error_text
        assert "rustup component add rust-analyzer" in error_text
        assert "\n" not in error_text
        assert client.status()["running"] is False
        assert captured_sessions
        _, reader_thread, stderr_thread = captured_sessions[-1]
        assert reader_thread is None or not reader_thread.is_alive()
        assert stderr_thread is None or not stderr_thread.is_alive()
    finally:
        client.stop()


def test_early_exit_stderr_flood_is_bounded_and_never_deadlocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    server = textwrap.dedent(
        """
        import os, sys

        sys.stdin.buffer.read(1)
        for idx in range(500):
            sys.stderr.write(f"flood diagnostic line {idx:04d} " + ("x" * 40) + "\\n")
        sys.stderr.write("FINAL_FLOOD_MARKER_999\\n")
        sys.stderr.flush()
        os._exit(2)
        """
    )
    monkeypatch.setattr(provider_module, "_provider_command", lambda _language: ["fake-lsp"])
    client = ExternalLSPClient(
        language="rust",
        workspace_root=tmp_path,
        request_timeout_seconds=10.0,
        initialize_timeout_seconds=10.0,
    )
    client.command = [sys.executable, "-u", "-c", server]

    captured_threads: list[tuple[Any, Any]] = []
    original_stop = ExternalLSPClient._stop

    def capture_stop(
        self: ExternalLSPClient, session: Any, grace_seconds: float | None = None
    ) -> None:
        captured_threads.append((session.reader_thread, session.stderr_thread))
        original_stop(self, session, grace_seconds)

    monkeypatch.setattr(ExternalLSPClient, "_stop", capture_stop)
    try:
        started = time.monotonic()
        with pytest.raises(provider_module.LSPTransportError) as exc_info:
            client.start()
        assert time.monotonic() - started < 12.0
        error_text = str(exc_info.value)
        expected_prefixes = (
            (
                "LSP process closed during request: initialize (exit=2: ",
                "LSP process closed during request: initialize (exit=1: ",
            )
            if sys.platform == "win32"
            else ("LSP process closed during request: initialize (exit=2: ",)
        )
        matched_prefix = next((p for p in expected_prefixes if error_text.startswith(p)), None)
        assert matched_prefix is not None, error_text
        assert error_text.endswith(")")
        summary = error_text[len(matched_prefix) : -1]
        assert len(summary) <= 300
        assert summary.startswith("...")
        assert "FINAL_FLOOD_MARKER_999" in summary
        assert "\n" not in error_text
        assert client.last_error == error_text
        assert captured_threads
        reader_thread, stderr_thread = captured_threads[-1]
        assert reader_thread is None or not reader_thread.is_alive()
        assert stderr_thread is None or not stderr_thread.is_alive()
    finally:
        client.stop()


def test_stderr_summary_strips_c1_controls_and_unicode_bidi_overrides() -> None:
    from tensor_grep.cli.lsp_stderr import format_closed_request_error

    raw = [
        "err\u009b31mred\x1b[0m\x7f",
        "safe\u202ereversed\u2066isolated\u200btext",
    ]
    formatted = format_closed_request_error("initialize", returncode=1, stderr_lines=raw)
    for forbidden in ("\u009b", "\x1b", "\x7f", "\u202e", "\u2066", "\u200b"):
        assert forbidden not in formatted
    assert "safereversedisolatedtext" in formatted


def test_closed_ordinary_request_bounds_diagnostic_wait_by_request_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(provider_module, "_provider_command", lambda _language: ["fake-lsp"])
    client = ExternalLSPClient(
        language="python",
        workspace_root=tmp_path,
        request_timeout_seconds=0.05,
        initialize_timeout_seconds=0.05,
    )
    assert client.deadline_monotonic is None

    session = install_session(
        client,
        process=SimpleNamespace(stdin=object(), stdout=object(), poll=lambda: None),
    )
    monkeypatch.setattr(client, "_write_request", lambda *_args, **_kwargs: None)
    session.orphan_responses[1] = provider_module._CLOSED_SENTINEL

    observed_deadlines: list[float | None] = []

    def fake_collect(
        _session: Any,
        _method: str,
        *,
        deadline_monotonic: float | None = None,
        wait_timeout_seconds: float = 0.2,
    ) -> tuple[str, int | None]:
        observed_deadlines.append(deadline_monotonic)
        return ("LSP process closed during request: textDocument/definition", 1)

    monkeypatch.setattr(provider_module, "collect_closed_request_error", fake_collect)
    started = time.monotonic()
    with pytest.raises(provider_module.LSPTransportError):
        client._request(session, "textDocument/definition", {})

    assert len(observed_deadlines) == 1
    assert observed_deadlines[0] is not None
    assert observed_deadlines[0] <= started + 0.15
