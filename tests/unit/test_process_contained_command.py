import io
import subprocess
import sys
import time

import pytest

from tensor_grep.cli import managed_runtime_candidate, process_containment


def test_run_contained_command_retains_bounded_noisy_output(monkeypatch) -> None:
    monkeypatch.setattr(process_containment, "_COMMAND_OUTPUT_LIMIT_BYTES", 32 * 1024)
    payload_bytes = 128 * 1024
    code = f"import os; os.write(1,b'o'*{payload_bytes}); os.write(2,b'e'*{payload_bytes})"

    result = process_containment.run_contained_command(
        [sys.executable, "-I", "-c", code],
        timeout=10,
        check=True,
    )

    assert result.stdout.startswith("o" * (32 * 1024))
    assert result.stderr.startswith("e" * (32 * 1024))
    assert "stdout truncated; omitted 98304 bytes" in result.stdout
    assert "stderr truncated; omitted 98304 bytes" in result.stderr
    assert len(result.stdout) < 33 * 1024
    assert len(result.stderr) < 33 * 1024


def test_run_contained_command_cleans_tree_when_output_drain_fails(monkeypatch, tmp_path) -> None:
    marker = tmp_path / "drain-error-descendant-survived"
    descendant = (
        "import time; from pathlib import Path; time.sleep(1.0); "
        f"Path({str(marker)!r}).write_text('survived')"
    )
    parent = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable,'-I','-c',{descendant!r}]); "
        "time.sleep(10)"
    )

    def refuse_read(_stream, _size):
        raise OSError("injected output drain failure")

    monkeypatch.setattr(process_containment, "_read_command_output_chunk", refuse_read)
    with pytest.raises(RuntimeError, match="output drain failure"):
        process_containment.run_contained_command(
            [sys.executable, "-I", "-c", parent],
            timeout=0.5,
        )

    time.sleep(1.1)
    assert not marker.exists()


def test_run_contained_command_preserves_wait_error_with_cleanup_detail(monkeypatch) -> None:
    events: list[str] = []

    class Process:
        stdin = None
        stdout = io.BytesIO(b"")
        stderr = io.BytesIO(b"")
        returncode = None

        def wait(self, timeout=None):
            raise ValueError(f"injected wait failure after {timeout}")

    class Containment:
        def release(self):
            events.append("release")

    monkeypatch.setattr(
        process_containment,
        "spawn_contained",
        lambda *_args, **_kwargs: (Process(), Containment()),
    )
    monkeypatch.setattr(
        process_containment,
        "teardown_provider",
        lambda *_args, **_kwargs: events.append("teardown") or ["injected cleanup detail"],
    )

    with pytest.raises(ValueError, match="injected wait failure") as caught:
        process_containment.run_contained_command(["fixture"], timeout=1)

    assert events == ["teardown", "release"]
    assert "injected cleanup detail" in "\n".join(getattr(caught.value, "__notes__", []))


def test_full_tree_requirement_refuses_posix_before_spawn(monkeypatch) -> None:
    spawned: list[list[str]] = []
    monkeypatch.setattr(process_containment.sys, "platform", "linux")
    monkeypatch.setattr(
        process_containment,
        "spawn_contained",
        lambda argv, **_kwargs: spawned.append(argv) or pytest.fail("process was launched"),
    )

    with pytest.raises(process_containment.ContainmentUnavailableError, match="refusing to launch"):
        process_containment.run_contained_command(
            ["hostile-installer"],
            timeout=1,
            require_full_tree=True,
        )

    assert spawned == []


def test_managed_import_probe_requires_capped_whole_tree_runner(monkeypatch) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(process_containment, "run_contained_command", run)

    result = managed_runtime_candidate._run_managed_probe(["python", "-I", "-c", "probe"])

    assert result.stdout == "{}"
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command == ["python", "-I", "-c", "probe"]
    assert kwargs["timeout"] == 180
    assert kwargs["check"] is True
    assert kwargs["require_full_tree"] is True
    assert set(kwargs["env"]) <= {"PATH", "SystemRoot", "WINDIR"}
