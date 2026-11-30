"""Startup latency and deferred-import budget tests for the MCP server (DF3-09)."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO

import anyio
import pytest

from tensor_grep.cli import mcp_server
from tensor_grep.cli.mcp import server as mcp_runtime

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"

_FORBIDDEN_STARTUP_MODULES = (
    "tensor_grep.core.reranker",
    "tensor_grep.cli.tdad_kg_ast",
    "tensor_grep.cli.lsp_external_provider",
    "tensor_grep.cli.ast_scan",
    "tensor_grep.cli.repo_map",
    "tensor_grep.cli.main",
    "torch",
    "numpy",
    "tree_sitter",
)


def _subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("TG_MCP_LEGACY_TOOLS", None)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    if extra:
        env.update(extra)
    return env


def test_import_mcp_server_submodule_defers_heavy_modules() -> None:
    probe = (
        "import json, sys, tensor_grep.cli.mcp.server\n"
        f"forbidden = {_FORBIDDEN_STARTUP_MODULES!r}\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "print(json.dumps({'loaded': loaded}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert json.loads(proc.stdout)["loaded"] == []


def test_import_mcp_server_facade_defers_heavy_modules_and_lists_15_tools() -> None:
    probe = (
        "import asyncio, json, sys, tensor_grep.cli.mcp_server as ms\n"
        f"forbidden = {_FORBIDDEN_STARTUP_MODULES!r}\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "tools = [t.name for t in asyncio.run(ms.mcp.list_tools())]\n"
        "print(json.dumps({'loaded': loaded, 'tool_count': len(tools)}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    assert data["loaded"] == []
    assert data["tool_count"] == 15


def _start_stdout_reader(stream: IO[bytes]) -> tuple[queue.Queue[bytes], threading.Thread]:
    lines: queue.Queue[bytes] = queue.Queue()

    def _pump() -> None:
        try:
            while True:
                line = stream.readline()
                lines.put(line)
                if not line:
                    break
        except (OSError, ValueError):
            lines.put(b"")

    thread = threading.Thread(target=_pump, daemon=True)
    thread.start()
    return lines, thread


def _read_line_with_timeout(lines: queue.Queue[bytes], *, timeout: float) -> bytes:
    try:
        return lines.get(timeout=timeout)
    except queue.Empty as exc:
        raise TimeoutError(f"Timed out after {timeout:.1f}s waiting for MCP stdio line") from exc


def test_mcp_server_lazy_exports_preserve_monkeypatch_seams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    sentinel = object()
    monkeypatch.setattr(mcp_server, "build_repo_map", sentinel)
    assert mcp_server.build_repo_map is sentinel
    assert callable(mcp_server.Pipeline)

    repo_map_calls: list[tuple[str, int]] = []

    def _fake_build_repo_map(path: str, max_repo_files: int = 2000) -> dict[str, object]:
        repo_map_calls.append((path, max_repo_files))
        return {
            "root": path,
            "files": ["patched_entry.py"],
            "symbols": [],
            "imports": [],
        }

    monkeypatch.setattr(mcp_server, "build_repo_map", _fake_build_repo_map)
    repo_map_payload = json.loads(mcp_server.tg_repo_map(path=str(tmp_path), max_repo_files=42))
    assert len(repo_map_calls) == 1
    assert repo_map_calls[0][1] == 42
    assert repo_map_payload["root"] == str(tmp_path.resolve())
    assert repo_map_payload["files"] == ["patched_entry.py"]

    symbol_defs_calls: list[tuple[str, str]] = []

    def _fake_tg_symbol_defs(
        symbol: str,
        path: str = ".",
        provider: str = "native",
        max_repo_files: int = 2000,
    ) -> str:
        symbol_defs_calls.append((symbol, path))
        return json.dumps({
            "symbol": symbol,
            "provider": provider,
            "max_repo_files": max_repo_files,
        })

    monkeypatch.setattr(mcp_server, "tg_symbol_defs", _fake_tg_symbol_defs)
    nav_payload = json.loads(
        mcp_server.tg_navigate(action="defs", symbol="TargetSym", path=str(tmp_path))
    )
    assert symbol_defs_calls == [("TargetSym", str(tmp_path.resolve()))]
    assert nav_payload["symbol"] == "TargetSym"


def test_cold_mcp_stdio_initialize_and_tools_list_within_budget() -> None:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-m", "tensor_grep", "mcp"],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    stdout_lines, reader_thread = _start_stdout_reader(proc.stdout)
    try:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "startup-budget-test", "version": "1.0"},
            },
        }
        proc.stdin.write((json.dumps(init_req) + "\n").encode("utf-8"))
        proc.stdin.flush()

        init_line = _read_line_with_timeout(stdout_lines, timeout=5.0)
        init_elapsed = time.perf_counter() - t0
        assert init_line, "MCP initialize produced no output before EOF/timeout"
        init_payload = json.loads(init_line.decode("utf-8"))
        assert init_payload["id"] == 1
        assert init_payload["result"]["serverInfo"]["name"] == "tensor-grep"
        assert init_elapsed < 3.0, f"cold mcp initialize took {init_elapsed:.2f}s (budget < 3.0s)"

        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode(
                "utf-8"
            )
        )
        proc.stdin.write(
            (
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
            ).encode("utf-8")
        )
        proc.stdin.flush()
        tools_line = _read_line_with_timeout(stdout_lines, timeout=5.0)
        tools_payload = json.loads(tools_line.decode("utf-8"))
        assert tools_payload["id"] == 2
        tools = tools_payload["result"]["tools"]
        assert len(tools) == 15

        proc.stdin.close()
        exit_code = proc.wait(timeout=5.0)
        assert exit_code == 0, f"expected graceful MCP stdio exit 0, got {exit_code}"
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if proc.stdout is not None and not proc.stdout.closed:
            proc.stdout.close()
        if proc.stderr is not None and not proc.stderr.closed:
            proc.stderr.close()
        reader_thread.join(timeout=1.0)


def test_legacy_tools_env_registers_full_legacy_surface() -> None:
    probe = (
        "import asyncio, json, tensor_grep.cli.mcp_server as ms\n"
        "tools = [t.name for t in asyncio.run(ms.mcp.list_tools())]\n"
        "print(json.dumps({'tool_count': len(tools), 'tools': tools}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=_subprocess_env({"TG_MCP_LEGACY_TOOLS": "1"}),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    assert data["tool_count"] == 61
    assert data["tool_count"] > 15
    assert {"tg_repo_map", "tg_symbol_defs", "tg_rewrite_plan"}.issubset(data["tools"])


def test_warm_heavy_modules_populates_sys_modules_and_lifespan_runs_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = (
        "import json, sys, tensor_grep.cli.mcp.server as srv\n"
        "before = [m for m in srv._WARMUP_MODULES if m in sys.modules]\n"
        "srv._warm_heavy_modules()\n"
        "after = [m for m in srv._WARMUP_MODULES if m in sys.modules]\n"
        "print(json.dumps({'before': before, 'after': after, 'expected': list(srv._WARMUP_MODULES)}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    data = json.loads(proc.stdout)
    assert data["before"] == []
    assert data["after"] == data["expected"]

    warm_done = threading.Event()
    real_warm = mcp_runtime._warm_heavy_modules

    def _tracked_warm() -> None:
        try:
            real_warm()
        finally:
            warm_done.set()

    monkeypatch.setattr(mcp_runtime, "_warm_heavy_modules", _tracked_warm)

    async def _exercise_real_warmup() -> float:
        t0 = time.perf_counter()
        async with mcp_runtime._mcp_lifespan(mcp_runtime.mcp):
            entered_elapsed = time.perf_counter() - t0
            await anyio.to_thread.run_sync(warm_done.wait, 5.0)
        return entered_elapsed

    entered_elapsed = asyncio.run(_exercise_real_warmup())
    assert entered_elapsed < 0.5
    assert warm_done.is_set()


def test_mcp_lifespan_warmup_does_not_block_entry_or_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def _slow_warm() -> None:
        started.set()
        release.wait(timeout=2.0)

    monkeypatch.setattr(mcp_runtime, "_warm_heavy_modules", _slow_warm)

    async def _exercise() -> tuple[float, float]:
        t0 = time.perf_counter()
        async with mcp_runtime._mcp_lifespan(mcp_runtime.mcp):
            entered_elapsed = time.perf_counter() - t0
            await anyio.to_thread.run_sync(started.wait, 2.0)
            t_exit0 = time.perf_counter()
        exit_elapsed = time.perf_counter() - t_exit0
        return entered_elapsed, exit_elapsed

    try:
        entered_elapsed, exit_elapsed = asyncio.run(_exercise())
        assert entered_elapsed < 0.5
        assert started.is_set()
        assert exit_elapsed < 0.5
    finally:
        release.set()


def test_mcp_lifespan_shutdown_before_warmup_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = threading.Event()
    monkeypatch.setattr(mcp_runtime, "_warm_heavy_modules", lambda: called.set())

    async def _exercise() -> tuple[float, float]:
        t0 = time.perf_counter()
        async with mcp_runtime._mcp_lifespan(mcp_runtime.mcp):
            entered_elapsed = time.perf_counter() - t0
            t_exit0 = time.perf_counter()
        exit_elapsed = time.perf_counter() - t_exit0
        await asyncio.sleep(0.08)
        return entered_elapsed, exit_elapsed

    entered_elapsed, exit_elapsed = asyncio.run(_exercise())
    assert entered_elapsed < 0.5
    assert exit_elapsed < 0.5
    assert not called.is_set()
