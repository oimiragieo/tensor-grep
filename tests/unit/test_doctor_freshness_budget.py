from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import doctor_report, freshness_process, main, native_frontdoor, pypi_probe


@pytest.fixture
def clock(monkeypatch):
    value = [100.0]
    monkeypatch.delenv("TG_DOCTOR_OFFLINE", raising=False)
    # The module already imports time after the repair; adding an attribute also
    # permits running these regressions against the unmodified implementation.
    import time

    monkeypatch.setattr(native_frontdoor, "time", time, raising=False)
    monkeypatch.setattr(time, "monotonic", lambda: value[0])

    def direct_indices(timeout_seconds, headers):
        events = []
        pypi_probe.probe_indices(
            value[0] + timeout_seconds,
            [native_frontdoor._PYPI_JSON_URL, native_frontdoor._PYPI_SIMPLE_URL],
            headers,
            events.append,
        )
        return [event["version"] for event in events if event["version"] is not None]

    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pypi_indices", direct_indices)
    return value


def test_freshness_operations_share_remaining_budget(monkeypatch, clock) -> None:
    timeouts = []

    def open_index(request, timeout):
        timeouts.append(timeout)
        clock[0] += 4
        if request.full_url.endswith("/json"):
            return io.BytesIO(b'{"info":{"version":"1.0.0"}}')
        return io.BytesIO(b"<a>tensor_grep-1.1.0.whl</a>")

    def pip(timeout_seconds):
        timeouts.append(timeout_seconds)
        return ["1.2.0"]

    monkeypatch.setattr(pypi_probe, "_open_pypi_request", open_index)
    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pip_index", pip)
    assert native_frontdoor._latest_pypi_tensor_grep_version() == "1.2.0"
    assert timeouts == [15.0, 11.0, 7.0]


@pytest.mark.parametrize(
    "body,expected", [(b'{"info":{"version":"1.0.0"}}', "1.0.0"), (b"bad", None)]
)
def test_exhausted_budget_preserves_observed_version_or_unknown(monkeypatch, clock, body, expected):
    calls = []

    def open_index(request, timeout):
        calls.append(request.full_url)
        clock[0] += timeout
        return io.BytesIO(body)

    def no_pip(_timeout):
        pytest.fail("pip must not start after the shared deadline")

    monkeypatch.setattr(pypi_probe, "_open_pypi_request", open_index)
    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pip_index", no_pip)
    assert native_frontdoor._latest_pypi_tensor_grep_version() == expected
    assert len(calls) == 1


def test_offline_control_never_probes(monkeypatch) -> None:
    monkeypatch.setenv("TG_DOCTOR_OFFLINE", "1")
    monkeypatch.setattr(
        pypi_probe, "_open_pypi_request", lambda *a, **k: pytest.fail("offline network")
    )
    monkeypatch.setattr(main.subprocess, "run", lambda *a, **k: pytest.fail("offline child"))
    assert native_frontdoor._latest_pypi_tensor_grep_version() is None


def test_pip_freshness_child_is_noninteractive(monkeypatch) -> None:
    calls = []
    original_spawn = freshness_process.process_containment.spawn_contained

    def spawn(args, **kwargs):
        calls.append(kwargs)
        return original_spawn([sys.executable, "-c", "print('tensor-grep (1.0.0)')"], **kwargs)

    monkeypatch.setattr(freshness_process.process_containment, "spawn_contained", spawn)
    assert native_frontdoor._candidate_versions_from_pip_index(1) == ["1.0.0"]
    assert calls[0]["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("probe", ["_doctor_rust_binary_version", "_doctor_tg_candidate_version"])
def test_doctor_version_children_are_noninteractive(tmp_path: Path, monkeypatch, probe) -> None:
    calls = []
    candidate = tmp_path / "tg.exe"
    candidate.write_bytes(b"fake")

    if probe == "_doctor_tg_candidate_version":

        def capture(_args, *, timeout_seconds, **kwargs):
            calls.append({"timeout_seconds": timeout_seconds, **kwargs})
            return b"tensor-grep 1.0.0", b""

        monkeypatch.setattr(doctor_report, "capture_probe", capture)
    else:

        def run(args, **kwargs):
            calls.append(kwargs)
            return subprocess.CompletedProcess(args, 0, b"tensor-grep 1.0.0", b"")

        monkeypatch.setattr(main.subprocess, "run", run)
    assert getattr(doctor_report, probe)(candidate) == "tensor-grep 1.0.0"
    if probe == "_doctor_tg_candidate_version":
        assert calls[0]["timeout_seconds"] == 2
        assert calls[0]["require_success"] is True
    else:
        assert calls[0]["stdin"] == subprocess.DEVNULL


def test_doctor_candidate_version_binds_linux_proc_fd_and_fails_closed(
    tmp_path: Path, monkeypatch
) -> None:
    from tensor_grep.cli import doctor_launcher_probe

    candidate = tmp_path / "tg"
    candidate.write_bytes(b"#!/bin/sh\necho 1.0.0\n")
    fake_fd = 42
    seen_calls: list[dict[str, object]] = []

    monkeypatch.setattr(doctor_launcher_probe.sys, "platform", "linux")
    monkeypatch.setattr(doctor_launcher_probe, "_resolve_file", lambda p: p, raising=True)
    monkeypatch.setattr(
        doctor_launcher_probe, "_open_regular_nontraversing", lambda *_a, **_k: fake_fd
    )
    monkeypatch.setattr(
        doctor_launcher_probe.os,
        "fstat",
        lambda _fd: os.stat_result((0o100755, 10, 1, 1, 0, 0, 19, 0, 0, 0)),
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda _self: os.stat_result((0o100755, 10, 1, 1, 0, 0, 19, 0, 0, 0)),
    )
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    monkeypatch.setattr(doctor_launcher_probe.os, "close", lambda _fd: None)
    monkeypatch.setattr(
        doctor_report,
        "capture_probe",
        lambda argv, timeout_seconds, **kwargs: (
            seen_calls.append({"argv": argv, **kwargs}) or (b"tensor-grep 1.0.0\n", b"")
        ),
    )

    # Case 1: /proc/self/fd/<fd> exists -> binds argv[0] and pass_fds=(fd,)
    monkeypatch.setattr(
        doctor_launcher_probe.os.path,
        "exists",
        lambda p: p == f"/proc/self/fd/{fake_fd}",
    )
    assert doctor_report._doctor_tg_candidate_version(candidate) == "tensor-grep 1.0.0"
    assert seen_calls[0]["argv"] == [f"/proc/self/fd/{fake_fd}", "--version"]
    assert seen_calls[0]["pass_fds"] == (fake_fd,)

    # Case 2: /proc/self/fd/<fd> unavailable -> fail closed, never call capture_probe
    seen_calls.clear()
    monkeypatch.setattr(doctor_launcher_probe.os.path, "exists", lambda _p: False)
    assert doctor_report._doctor_tg_candidate_version(candidate) is None
    assert seen_calls == []


def test_nested_native_version_probe_is_noninteractive(monkeypatch) -> None:
    from tensor_grep.cli import runtime_paths

    calls = []

    def run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 0, b"tg 1.0.0", b"")

    monkeypatch.setattr(runtime_paths.subprocess, "run", run)
    assert runtime_paths._native_tg_version(Path("tg.exe")) == "tg 1.0.0"
    assert calls[0]["stdin"] == subprocess.DEVNULL


def test_ast_binary_probe_is_noninteractive(monkeypatch) -> None:
    from tensor_grep.backends import ast_wrapper_backend

    calls = []

    def run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 0, b"ast-grep 0.39.0", b"")

    monkeypatch.setattr(ast_wrapper_backend.subprocess, "run", run)
    assert ast_wrapper_backend._is_ast_grep_sg_binary("sg") is True
    assert calls[0]["stdin"] == subprocess.DEVNULL


def test_doctor_gpu_probe_child_is_noninteractive(monkeypatch, tmp_path) -> None:
    calls = []
    candidate = tmp_path / "tg.exe"
    candidate.touch()

    def run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(
            args, 0, b'{"routing_backend":"NativeGpuBackend","sidecar_used":false}', b""
        )

    monkeypatch.setattr(main.subprocess, "run", run)
    monkeypatch.setattr(main, "is_cross_domain_native_binary", lambda _: False)
    assert doctor_report._doctor_gpu_search_runtime_probe(candidate)["status"] == "supported"
    assert calls[0]["stdin"] == subprocess.DEVNULL


def test_latest_pypi_probe_uses_pip_index_when_json_and_simple_are_stale(monkeypatch):
    import time

    from tensor_grep.cli import native_frontdoor, pypi_probe

    class _FakeResponse:
        def __init__(self, body: str) -> None:
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _size=-1) -> bytes:
            return self.body.encode("utf-8")

    stale_json = json.dumps({
        "info": {"version": "0.33.0"},
        "releases": {
            "0.32.0": [{"yanked": False}],
            "0.33.0": [{"yanked": False}],
        },
    })
    stale_simple = """
    <a href="tensor_grep-0.33.0-py3-none-any.whl">tensor_grep-0.33.0-py3-none-any.whl</a>
    """
    calls: list[list[str]] = []

    def _fake_urlopen(request, timeout=None):
        url = request.get_full_url()
        if url.endswith("/json"):
            return _FakeResponse(stale_json)
        if url.endswith("/simple/tensor-grep/"):
            return _FakeResponse(stale_simple)
        raise AssertionError(f"unexpected url: {url}")

    def _fake_run(cmd, **_kwargs):
        calls.append([str(part) for part in cmd])
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                "tensor-grep (0.34.0)\n"
                "Available versions: 0.34.0, 0.33.0, 0.32.0\n"
                "  LATEST:    0.34.0\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(pypi_probe, "_open_pypi_request", _fake_urlopen)

    def direct_indices(timeout_seconds, headers):
        events = []
        pypi_probe.probe_indices(
            time.monotonic() + timeout_seconds,
            [native_frontdoor._PYPI_JSON_URL, native_frontdoor._PYPI_SIMPLE_URL],
            headers,
            events.append,
        )
        return [event["version"] for event in events if event["version"] is not None]

    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pypi_indices", direct_indices)

    def capture(args, timeout_seconds, **kwargs):
        result = _fake_run(args, **kwargs)
        return result.stdout, result.stderr

    monkeypatch.setattr(native_frontdoor, "_capture_freshness_probe", capture)
    # The autouse _doctor_offline fixture sets TG_DOCTOR_OFFLINE=1; this test exercises the REAL
    # probe, so clear it (raising=False: absent in some collection orders).
    monkeypatch.delenv("TG_DOCTOR_OFFLINE", raising=False)

    assert main._latest_pypi_tensor_grep_version(timeout_seconds=1.0) == "0.34.0"
    assert calls
    from tensor_grep.cli.pip_isolation import is_config_blind_pip_command

    assert is_config_blind_pip_command(calls[0])
    assert calls[0][-5:] == ["--isolated", "--no-input", "index", "versions", "tensor-grep"] or (
        "--isolated" in calls[0]
        and "--no-input" in calls[0]
        and "index" in calls[0]
        and "versions" in calls[0]
    )
    assert "--no-cache-dir" in calls[0]
