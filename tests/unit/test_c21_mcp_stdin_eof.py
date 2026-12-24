"""`tg mcp` must answer requests it already received when the client closes stdin."""

import io
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import pytest

from tensor_grep.cli import mcp_server
from tensor_grep.cli.mcp import server

_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _frames(*messages: dict[str, Any]) -> bytes:
    return b"".join(json.dumps({"jsonrpc": "2.0", **m}).encode() + b"\n" for m in messages)


def test_requests_piped_before_eof_are_all_answered() -> None:
    client = {"name": "smoke", "version": "0"}
    params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client}
    stdin = _frames(
        {"id": 1, "method": "initialize", "params": params},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
    )
    env = {**os.environ, "PYTHONPATH": _SRC}

    def run_once(attempt: int) -> tuple[int, int, list[int]]:
        run = subprocess.run(
            [sys.executable, "-m", "tensor_grep", "mcp"],
            input=stdin,
            capture_output=True,
            env=env,
            timeout=60,
        )
        replies = [json.loads(line) for line in run.stdout.splitlines()]
        return attempt, run.returncode, sorted(r["id"] for r in replies if "result" in r)

    # The bug is a race, hence 15 runs; 3 at a time keeps the test near 30 s.
    with ThreadPoolExecutor(3) as pool:
        failures = [r for r in pool.map(run_once, range(15)) if r[1:] != (0, [1, 2])]
    assert not failures, f"{len(failures)}/15 runs lost a reply: {failures}"


def _serve_until_read_stream_closes(stdin: bytes, replies: int) -> None:
    async def drive() -> None:
        with anyio.fail_after(10):
            async with mcp_server._stdio_server_accepting_content_length(
                stdin=anyio.wrap_file(io.BytesIO(stdin)), stdout=anyio.wrap_file(io.StringIO())
            ) as (read_stream, write_stream):
                async with read_stream, write_stream:
                    for _ in range(replies):
                        request = (await read_stream.receive()).message
                        response = server.types.JSONRPCResponse(
                            jsonrpc="2.0", id=request.id, result={}
                        )
                        await write_stream.send(server.SessionMessage(response))
                    with anyio.fail_after(2 if replies else 10):
                        async for _ in read_stream:
                            pass

    anyio.run(drive)


def test_unanswered_request_cannot_hold_the_server_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server, "_MCP_EOF_DRAIN_SECONDS", 0.5)
    started = time.monotonic()
    _serve_until_read_stream_closes(_frames({"id": 1, "method": "ping"}), replies=0)
    assert time.monotonic() - started >= 0.4, "did not wait for the request"


def test_eof_with_nothing_outstanding_exits_promptly() -> None:
    # One request gets answered; the cancelled one never will and must not be waited for.
    stdin = _frames(
        {"id": 1, "method": "ping"},
        {"id": 2, "method": "ping"},
        {"method": "notifications/cancelled", "params": {"requestId": 2}},
    )

    async def drive() -> None:
        async with mcp_server._stdio_server_accepting_content_length(
            stdin=anyio.wrap_file(io.BytesIO(stdin)), stdout=anyio.wrap_file(io.StringIO())
        ) as (read_stream, write_stream):
            async with read_stream, write_stream:
                with anyio.fail_after(2):
                    async for item in read_stream:
                        if getattr(item.message, "id", None) == 1:
                            response = server.types.JSONRPCResponse(jsonrpc="2.0", id=1, result={})
                            await write_stream.send(server.SessionMessage(response))

    anyio.run(drive)
