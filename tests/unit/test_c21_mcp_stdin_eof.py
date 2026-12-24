"""`tg mcp` must answer requests it already received when the client closes stdin."""

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import pytest

from tensor_grep.cli import mcp_server
from tensor_grep.cli.mcp import server

_SRC = str(Path(__file__).resolve().parents[2] / "src")

# The real server plus one test-only tool that is certainly still running when stdin hits EOF.
_SLOW_TOOL_SERVER = """
import anyio
from tensor_grep.cli import mcp_server

@mcp_server.mcp.tool()
async def slow_probe() -> str:
    await anyio.sleep(3)
    return "slow-probe-finished"

mcp_server.run_mcp_server()
"""


def _frames(*messages: dict[str, Any]) -> bytes:
    return b"".join(json.dumps({"jsonrpc": "2.0", **m}).encode() + b"\n" for m in messages)


def test_request_still_running_at_eof_gets_its_real_result() -> None:
    client = {"name": "smoke", "version": "0"}
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client}
    run = subprocess.run(
        [sys.executable, "-c", _SLOW_TOOL_SERVER],
        input=_frames(
            {"id": 1, "method": "initialize", "params": params},
            {"method": "notifications/initialized"},
            {"id": 2, "method": "tools/call", "params": {"name": "slow_probe", "arguments": {}}},
        ),
        capture_output=True,
        env={**os.environ, "PYTHONPATH": _SRC},
        timeout=60,
    )
    replies = {reply["id"]: reply for reply in map(json.loads, run.stdout.splitlines())}
    assert run.returncode == 0, run.stderr
    assert "slow-probe-finished" in json.dumps(replies.get(2)), replies.get(2)


def _serve_until_read_stream_closes(
    stdin: bytes,
    *,
    reply: Any = None,
    stop_writer: bool = False,
    within: float = 2,
) -> None:
    """Feed `stdin` to the transport and require the read stream to close `within` seconds.

    Each request with id 1 is answered with `reply`, or makes the writer stop.
    """

    async def drive() -> None:
        async with mcp_server._stdio_server_accepting_content_length(
            stdin=anyio.wrap_file(io.BytesIO(stdin)), stdout=anyio.wrap_file(io.StringIO())
        ) as (read_stream, write_stream):
            async with read_stream, write_stream:
                with anyio.fail_after(within):
                    async for item in read_stream:
                        if getattr(item.message, "id", None) != 1:
                            continue
                        if reply is not None:
                            await write_stream.send(server.SessionMessage(reply))
                        if stop_writer:
                            await write_stream.aclose()

    anyio.run(drive)


_PING = {"id": 1, "method": "ping"}
_RESULT = server.types.JSONRPCResponse(jsonrpc="2.0", id=1, result={})


def test_unanswered_request_cannot_hold_the_server_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_MCP_EOF_DRAIN_SECONDS", 0.5)
    started = time.monotonic()
    _serve_until_read_stream_closes(_frames(_PING), within=10)
    assert time.monotonic() - started >= 0.4, "did not wait for the request"


def test_eof_with_nothing_outstanding_exits_promptly() -> None:
    # One request gets answered; the cancelled one never will and must not be waited for.
    stdin = _frames(
        _PING,
        {"id": 2, "method": "ping"},
        {"method": "notifications/cancelled", "params": {"requestId": 2}},
    )
    _serve_until_read_stream_closes(stdin, reply=_RESULT)


def test_open_subscription_is_not_waited_for() -> None:
    # Its response only comes when the subscription ends, so EOF is what has to end it.
    _serve_until_read_stream_closes(_frames({"id": 1, "method": "subscriptions/listen"}))


def test_error_reply_settles_the_request() -> None:
    error = server.types.ErrorData(code=-32601, message="nope")
    reply = server.types.JSONRPCError(jsonrpc="2.0", id=1, error=error)
    _serve_until_read_stream_closes(_frames(_PING), reply=reply)


def test_stopped_writer_ends_the_wait() -> None:
    _serve_until_read_stream_closes(_frames(_PING), stop_writer=True)
