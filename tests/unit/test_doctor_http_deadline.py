from __future__ import annotations

import json
import os
import socketserver
import sys
import threading
import time
from contextlib import contextmanager

import pytest

from tensor_grep.cli import freshness_process, native_frontdoor, process_containment, pypi_probe

_CHILD_PROBE_BUDGET_S = 8.0 if sys.platform == "win32" else 3.0


@contextmanager
def index_server(scenario):
    stopped = threading.Event()
    stalled = threading.Event()
    disconnected = threading.Event()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(2)
            request = b""
            while b"\r\n\r\n" not in request and len(request) < 8192:
                data = self.request.recv(1024)
                if not data:
                    return
                request += data
            is_json = request.split(b" ")[1] == b"/json"
            if scenario == "success" or (scenario == "best-then-body" and is_json):
                body = (
                    b'{"info":{"version":"1.0.0"}}' if is_json else b"<a>tensor_grep-1.1.0.whl</a>"
                )
                self.request.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + body
                )
                return
            stalled.set()
            prefix = (
                b"HTTP/1.1 200 OK\r\nX-Trickle: "
                if scenario == "headers"
                else b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
            )
            try:
                self.request.sendall(prefix)
                # Each byte arrives faster than the socket timeout. The finite
                # fixture lifetime also bounds regression runs on the old code.
                end = time.monotonic() + 8
                while time.monotonic() < end and not stopped.wait(0.03):
                    self.request.sendall(b"x")
            except OSError:
                pass
            finally:
                disconnected.set()

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = False

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", stalled, disconnected
    finally:
        stopped.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


@pytest.mark.parametrize(
    "scenario,expected", [("headers", None), ("body", None), ("best-then-body", "1.0.0")]
)
def test_http_worker_bounds_trickling_io_and_cleans_up(monkeypatch, scenario, expected):
    children = []
    verified_live_counts = []
    original_spawn = process_containment.spawn_contained

    def spawn(*args, **kwargs):
        pair = original_spawn(*args, **kwargs)
        containment = pair[1]
        original_survivors = containment.survivors

        def survivors(deadline):
            if containment.level == process_containment.LEVEL_JOB_OBJECT:
                assert containment._job is not None, "verify before releasing the job handle"
            failures = original_survivors(deadline)
            verified_live_counts.append(containment._alive_count())
            return failures

        monkeypatch.setattr(containment, "survivors", survivors)
        children.append(pair)
        return pair

    monkeypatch.setattr(process_containment, "spawn_contained", spawn)
    with index_server(scenario) as (base, stalled, disconnected):
        before_threads = set(threading.enumerate())
        worker = (
            "import json,sys,urllib.request\n"
            "for index,url in enumerate(sys.argv[1:]):\n"
            "    with urllib.request.urlopen(url) as response: response.read()\n"
            "    print(json.dumps({'version':'1.0.0' if index == 0 else '1.1.0'}), "
            "flush=True)\n"
        )
        started = time.monotonic()
        stdout, _stderr = freshness_process.capture_probe(
            [sys.executable, "-I", "-c", worker, base + "/json", base + "/simple"],
            _CHILD_PROBE_BUDGET_S,
            env=native_frontdoor.isolated_subprocess_environment(sys.executable),
        )
        elapsed = time.monotonic() - started
        versions = [json.loads(line)["version"] for line in stdout.splitlines()]
        result = native_frontdoor._highest_tensor_grep_version(versions)
        assert stalled.is_set(), "the fixture must reach the intended stalled HTTP operation"
        assert elapsed < _CHILD_PROBE_BUDGET_S + 1, (
            f"freshness exceeded its process budget: {elapsed:.3f}s"
        )
        assert result == expected
        assert len(children) == 1, "both indices must run in one contained child"
        process, _ = children[0]
        assert process.poll() is not None
        assert verified_live_counts == [0]
        assert disconnected.wait(timeout=1), "a killed worker must release the HTTP connection"
        assert not [
            thread
            for thread in set(threading.enumerate()) - before_threads
            if "_readerthread" in thread.name
        ]


def test_http_success_retains_best_observed_and_remaining_pip_budget(monkeypatch):
    monkeypatch.delenv("TG_DOCTOR_OFFLINE", raising=False)
    timeouts = []

    def pip(timeout):
        timeouts.append(timeout)
        return ["1.2.0"]

    def indices(timeout, _headers):
        timeouts.append(timeout)
        return ["1.0.0"]

    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pypi_indices", indices)
    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pip_index", pip)
    assert native_frontdoor._latest_pypi_tensor_grep_version(3) == "1.2.0"
    assert len(timeouts) == 2 and all(0 < timeout <= 3 for timeout in timeouts)


def test_http_body_limit_is_active_before_parse(monkeypatch):
    events = []
    requested_sizes = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, size):
            requested_sizes.append(size)
            return b"x" * size

    monkeypatch.setattr(pypi_probe, "_open_pypi_request", lambda *a, **k: Response())
    pypi_probe.probe_indices(
        time.monotonic() + 3, ["http://fixture/json", "http://fixture/simple"], {}, events.append
    )
    assert requested_sizes == [pypi_probe._MAX_INDEX_BYTES + 1] * 2
    assert all(event["version"] is None and event["error"] == "ValueError" for event in events)


def test_pypi_probe_uses_trusted_tls_without_environment_proxy(monkeypatch):
    from tensor_grep.cli import native_download_worker

    trusted_context = native_download_worker._trusted_ssl_context()
    captured = {}

    class Opener:
        def open(self, request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return object()

    def build_opener(*handlers):
        captured["handlers"] = handlers
        return Opener()

    monkeypatch.setattr(native_download_worker, "_trusted_ssl_context", lambda: trusted_context)
    monkeypatch.setattr(pypi_probe.urllib.request, "build_opener", build_opener)
    request = pypi_probe.urllib.request.Request("https://pypi.org/pypi/tensor-grep/json")

    result = pypi_probe._open_pypi_request(request, 3.0)

    assert result is not None
    proxy = next(
        handler
        for handler in captured["handlers"]
        if isinstance(handler, pypi_probe.urllib.request.ProxyHandler)
    )
    assert proxy.proxies == {}
    assert captured["request"] is request
    assert captured["timeout"] == 3.0


@pytest.mark.parametrize(
    "url",
    [
        "http://pypi.org/pypi/tensor-grep/json",
        "https://attacker.invalid/pypi/tensor-grep/json",
        "https://user@pypi.org/pypi/tensor-grep/json",
    ],
)
def test_pypi_probe_refuses_non_official_endpoint_before_open(monkeypatch, url):
    monkeypatch.setattr(
        pypi_probe.urllib.request,
        "build_opener",
        lambda *_handlers: pytest.fail("untrusted endpoint must not open"),
    )

    with pytest.raises(ValueError, match=r"HTTPS pypi\.org"):
        pypi_probe._open_pypi_request(pypi_probe.urllib.request.Request(url), 3.0)


def test_pip_capture_has_a_hard_process_budget_and_keeps_completed_output(monkeypatch):
    monkeypatch.delenv("TG_DOCTOR_OFFLINE", raising=False)
    native_frontdoor._self._cli_package_version()
    monkeypatch.setattr(native_frontdoor, "_candidate_versions_from_pypi_indices", lambda *a: [])
    calls = []

    def capture(argv, timeout_seconds, **kwargs):
        calls.append(argv)
        return freshness_process.capture_probe(
            [
                sys.executable,
                "-c",
                "import time; print('tensor-grep (1.0.0)',flush=True); time.sleep(10)",
            ],
            timeout_seconds,
            **kwargs,
        )

    monkeypatch.setattr(native_frontdoor, "_capture_freshness_probe", capture)
    started = time.monotonic()
    assert native_frontdoor._latest_pypi_tensor_grep_version(_CHILD_PROBE_BUDGET_S) == "1.0.0"
    assert time.monotonic() - started < _CHILD_PROBE_BUDGET_S + 1
    from tensor_grep.cli.pip_isolation import is_config_blind_pip_command

    assert len(calls) == 1 and is_config_blind_pip_command(calls[0])
    assert "--isolated" in calls[0]
    assert "--no-input" in calls[0]
    assert "index" in calls[0] and "versions" in calls[0]


def test_kill_failure_is_reported_and_survivors_verified_before_release(monkeypatch, caplog):
    order = []
    original_spawn = process_containment.spawn_contained

    def spawn(argv, **kwargs):
        process, containment = original_spawn(
            [sys.executable, "-c", "print('completed evidence', end='', flush=True)"], **kwargs
        )
        original_kill = containment.kill
        original_survivors = containment.survivors
        original_release = containment.release

        def kill():
            order.append("kill")
            return [*original_kill(), "simulated kill failure"]

        def survivors(deadline):
            order.append("verify")
            assert "release" not in order
            return original_survivors(deadline)

        def release():
            order.append("release")
            original_release()

        monkeypatch.setattr(containment, "kill", kill)
        monkeypatch.setattr(containment, "survivors", survivors)
        monkeypatch.setattr(containment, "release", release)
        return process, containment

    monkeypatch.setattr(process_containment, "spawn_contained", spawn)
    assert freshness_process.capture_probe(["fixture"], 1) == (b"completed evidence", b"")
    assert order == ["kill", "verify", "release"]
    assert "simulated kill failure" in caplog.text


def test_captured_output_is_bounded_before_decoding(monkeypatch, caplog):
    assert freshness_process.capture_probe(
        [
            sys.executable,
            "-c",
            f"import os,sys; os.write(sys.stdout.fileno(), b'x'*{freshness_process._MAX_OUTPUT_BYTES + 1})",
        ],
        3,
    ) == (b"", b"")
    assert "output limit" in caplog.text


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_fast_output_burst_is_stopped_before_completion(stream, caplog, tmp_path):
    marker = tmp_path / "burst-completed"
    code = (
        "import os,sys\nfrom pathlib import Path\n"
        f"fd=sys.{stream}.fileno()\ndata=b'x'*(16*1024*1024)\n"
        "while data:\n    data=data[os.write(fd,data):]\n"
        f"Path({str(marker)!r}).touch()\n"
    )
    started = time.monotonic()
    assert freshness_process.capture_probe([sys.executable, "-c", code], 3) == (b"", b"")
    assert time.monotonic() - started < 4
    assert not marker.exists(), "the child must be stopped before finishing the burst"
    assert "output limit" in caplog.text


def test_nonzero_and_partial_stalled_output_is_preserved():
    assert freshness_process.capture_probe(
        [sys.executable, "-c", "import os,sys; os.write(1,b'done\\n'); sys.exit(3)"], 3
    ) == (b"done\n", b"")
    assert freshness_process.capture_probe(
        [sys.executable, "-c", "import os,time; os.write(1,b'partial\\n'); time.sleep(30)"], 1
    ) == (b"partial\n", b"")


def test_success_required_probe_discards_nonzero_output():
    assert freshness_process.capture_probe(
        [sys.executable, "-c", "import os,sys; os.write(1,b'false-green\\n'); sys.exit(3)"],
        3,
        require_success=True,
    ) == (b"", b"")


def test_descendant_holding_output_pipes_is_stopped():
    code = (
        "import os,subprocess,sys; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'], "
        "stdout=sys.stdout,stderr=sys.stderr); os.write(1,b'parent\\n')"
    )
    started = time.monotonic()
    assert freshness_process.capture_probe([sys.executable, "-c", code], 2) == (
        b"parent\n",
        b"",
    )
    assert time.monotonic() - started < 3


def test_isolated_worker_ignores_hostile_cwd_and_pythonpath(monkeypatch, tmp_path):
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    marker = tmp_path / "executed"
    (hostile / "pip.py").write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()")
    fake_package = hostile / "tensor_grep" / "cli"
    fake_package.mkdir(parents=True)
    (fake_package.parent / "__init__.py").touch()
    (fake_package / "__init__.py").touch()
    (fake_package / "pypi_probe.py").write_text(
        f"from pathlib import Path; Path({str(marker)!r}).touch()"
    )
    monkeypatch.chdir(hostile)
    monkeypatch.setenv("PYTHONPATH", str(hostile))
    stdout, stderr = freshness_process.capture_probe(
        [sys.executable, "-I", "-X", "utf8", "-m", "pip", "--version"],
        4,
        env=os.environ.copy(),
    )
    assert b"pip " in stdout or b"No module named pip" in stderr
    assert not marker.exists()

    def capture(command, timeout_seconds, env):
        assert timeout_seconds == 4
        assert "PYTHONPATH" not in env
        assert str(hostile) not in command
        return b'{"stage":"json-index","version":"1.2.3"}\n', b""

    monkeypatch.setattr(native_frontdoor, "_capture_freshness_probe", capture)
    assert native_frontdoor._candidate_versions_from_pypi_indices(4, {}) == ["1.2.3"]
    assert not marker.exists()
