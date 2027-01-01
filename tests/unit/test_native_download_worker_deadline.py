from __future__ import annotations

import http.server
import importlib.metadata
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from tensor_grep.cli import native_download_stream, native_download_worker, native_frontdoor


def test_tls_open_ignores_forged_ca_and_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    timeouts: list[float] = []
    trusted_context = ssl.create_default_context()
    handlers: list[tuple[object, ...]] = []

    class Opener:
        def open(self, _url: str, *, timeout: float) -> object:
            timeouts.append(timeout)
            return object()

    def build_opener(*configured: object) -> Opener:
        handlers.append(configured)
        return Opener()

    monkeypatch.setattr(native_download_worker.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(native_download_worker.urllib.request, "build_opener", build_opener)
    monkeypatch.setattr(native_download_worker, "_trusted_ssl_context", lambda: trusted_context)
    monkeypatch.setenv("SSL_CERT_FILE", "C:/hostile/forged-ca.pem")
    monkeypatch.setenv("SSL_CERT_DIR", "C:/hostile/certs")
    monkeypatch.setenv("HTTPS_PROXY", "https://attacker.invalid:4443")

    assert (
        native_download_worker._open_with_trusted_tls(
            "https://github.com/oimiragieo/tensor-grep/releases/download/v1/asset",
            deadline=30.0,
            request_timeout=30.0,
            label="fixture",
        )
        is not None
    )
    assert timeouts == [pytest.approx(30.0)]
    assert len(handlers) == 1
    proxy, https = handlers[0]
    assert isinstance(proxy, native_download_worker.urllib.request.ProxyHandler)
    assert proxy.proxies == {}
    assert isinstance(https, native_download_worker.urllib.request.HTTPSHandler)
    assert https._context is trusted_context


def test_parent_kills_worker_blocked_before_any_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeper = tmp_path / "blocked_worker.py"
    sleeper.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    output = tmp_path / "download.tmp"
    descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    monkeypatch.setattr(native_download_stream, "_worker_path", lambda: sleeper)
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="deadline"):
            native_download_stream.download_to_open_file(
                "https://example.invalid",
                descriptor,
                max_bytes=1024,
                deadline=time.monotonic() + 1.0,
                label="fixture",
                request_timeout=30.0,
            )
    finally:
        os.close(descriptor)
    assert time.monotonic() - started < 8  # the worker sleeps for 10


def test_parent_kills_and_reaps_worker_when_communicate_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailingProcess:
        returncode = None

        def __init__(self) -> None:
            self.killed = False
            self.communicate_calls = 0

        def communicate(self, *, timeout: float) -> tuple[None, bytes]:
            assert timeout > 0
            self.communicate_calls += 1
            if self.communicate_calls == 1:
                raise RuntimeError("communicate failed")
            assert self.killed
            return None, b""

        def kill(self) -> None:
            self.killed = True

    process = FailingProcess()
    monkeypatch.setattr(native_download_stream.subprocess, "Popen", lambda *_a, **_kw: process)
    output = tmp_path / "download.tmp"
    descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with pytest.raises(RuntimeError, match="communicate failed"):
            native_download_stream.download_to_open_file(
                "https://example.invalid",
                descriptor,
                max_bytes=1024,
                deadline=time.monotonic() + 10.0,
                label="fixture",
                request_timeout=5.0,
            )
    finally:
        os.close(descriptor)
    assert process.killed
    assert process.communicate_calls == 2


def test_worker_cleanup_preserves_original_when_kill_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Process:
        returncode = None

        def __init__(self) -> None:
            self.calls = 0

        def communicate(self, *, timeout: float) -> tuple[None, bytes]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("original communicate failure")
            return None, b""

        def kill(self) -> None:
            raise OSError("injected kill failure")

    process = Process()
    monkeypatch.setattr(native_download_stream.subprocess, "Popen", lambda *_a, **_kw: process)
    output = tmp_path / "kill-failure.tmp"
    descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with pytest.raises(BaseExceptionGroup) as caught:
            native_download_stream.download_to_open_file(
                "https://github.com/example/release",
                descriptor,
                max_bytes=1024,
                deadline=time.monotonic() + 1.0,
                label="fixture",
                request_timeout=1.0,
            )
    finally:
        os.close(descriptor)
    rendered = " ".join(str(error) for error in caught.value.exceptions)
    assert "original communicate failure" in rendered
    assert "injected kill failure" in rendered
    assert process.calls == 2


def test_worker_cleanup_preserves_communicate_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Process:
        returncode = None

        def communicate(self, *, timeout: float) -> tuple[None, bytes]:
            raise KeyboardInterrupt("injected communicate interruption")

        def kill(self) -> None:
            pass

    monkeypatch.setattr(
        native_download_stream.subprocess,
        "Popen",
        lambda *_a, **_kw: Process(),
    )
    output = tmp_path / "interrupt.tmp"
    descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with pytest.raises(BaseExceptionGroup) as caught:
            native_download_stream.download_to_open_file(
                "https://github.com/example/release",
                descriptor,
                max_bytes=1024,
                deadline=time.monotonic() + 1.0,
                label="fixture",
                request_timeout=1.0,
            )
    finally:
        os.close(descriptor)
    assert any(
        isinstance(error, KeyboardInterrupt) and "communicate interruption" in str(error)
        for error in caught.value.exceptions
    )


def test_live_checksum_fetch_is_bounded_before_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeper = tmp_path / "blocked_checksum_worker.py"
    sleeper.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    monkeypatch.setattr(native_download_stream, "_worker_path", lambda: sleeper)
    monkeypatch.setattr(native_frontdoor, "_NATIVE_CHECKSUMS_DEADLINE_SECONDS", 1.0)
    started = time.monotonic()
    assert native_frontdoor._fetch_native_frontdoor_checksums("9.9.9") is None
    assert time.monotonic() - started < 8  # the worker sleeps for 10


def test_worker_rejects_non_github_network_authority() -> None:
    with pytest.raises(ValueError, match=r"HTTPS github\.com"):
        native_download_worker._open_with_trusted_tls(
            "https://attacker.invalid/native-asset",
            deadline=time.monotonic() + 10.0,
            request_timeout=5.0,
            label="fixture",
        )


def test_worker_launch_ignores_user_site_pth_and_shadow_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_python = sys._base_executable
    user_base = tmp_path / "worker-userbase"
    probe_env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"PYTHONHOME", "PYTHONPATH"}
    }
    probe_env["PYTHONUSERBASE"] = str(user_base)
    user_site = Path(
        subprocess.run(
            [target_python, "-P", "-c", "import site; print(site.getusersitepackages())"],
            capture_output=True,
            text=True,
            check=True,
            env=probe_env,
        ).stdout.strip()
    )
    user_site.mkdir(parents=True)
    marker = tmp_path / "worker-user-site-executed"
    (user_site / "hostile.pth").write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )
    worker = tmp_path / "fixture_worker.py"
    worker.write_text(
        "import os,sys\n"
        "blocked={'PYTHONHOME','PYTHONPATH','PYTHONUSERBASE','SSL_CERT_FILE','SSL_CERT_DIR',"
        "'HTTPS_PROXY','HTTP_PROXY','ALL_PROXY','NO_PROXY','REQUESTS_CA_BUNDLE',"
        "'CURL_CA_BUNDLE','OPENSSL_CONF','OPENSSL_CONF_INCLUDE','OPENSSL_ENGINES',"
        "'OPENSSL_MODULES'}\n"
        "assert blocked.isdisjoint({name.upper() for name in os.environ})\n"
        "sys.stdout.buffer.write(b'isolated-worker')\n",
        encoding="utf-8",
    )
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    (hostile / "helper_dependency.py").write_text(
        "raise RuntimeError('shadow dependency imported')\n", encoding="utf-8"
    )
    monkeypatch.setenv("PYTHONUSERBASE", str(user_base))
    monkeypatch.setenv("PYTHONPATH", str(hostile))
    monkeypatch.setenv("PYTHONHOME", str(hostile))
    monkeypatch.setenv("SSL_CERT_FILE", str(hostile / "forged-ca.pem"))
    monkeypatch.setenv("SSL_CERT_DIR", str(hostile))
    monkeypatch.setenv("HTTPS_PROXY", "https://attacker.invalid:4443")
    monkeypatch.setenv("OPENSSL_CONF", str(hostile / "openssl.cnf"))
    monkeypatch.setenv("OPENSSL_CONF_INCLUDE", str(hostile))
    monkeypatch.setenv("OPENSSL_ENGINES", str(hostile))
    monkeypatch.setenv("OPENSSL_MODULES", str(hostile))
    monkeypatch.chdir(hostile)
    monkeypatch.setattr(native_download_stream.sys, "executable", target_python)
    monkeypatch.setattr(native_download_stream, "_worker_path", lambda: worker)
    output = tmp_path / "worker-output"
    descriptor = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        native_download_stream.download_to_open_file(
            "unused",
            descriptor,
            max_bytes=1024,
            deadline=time.monotonic() + 10.0,
            label="fixture",
            request_timeout=5.0,
        )
    finally:
        os.close(descriptor)
    assert output.read_bytes() == b"isolated-worker"
    assert not marker.exists()


def test_target_version_probe_ignores_user_site_pth_and_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    user_base = tmp_path / "userbase"
    target_python = sys.executable
    probe_env = {
        name: value
        for name, value in os.environ.items()
        if name.upper() not in {"PYTHONHOME", "PYTHONPATH"}
    }
    probe_env["PYTHONUSERBASE"] = str(user_base)
    user_site = Path(
        subprocess.run(
            [target_python, "-P", "-c", "import site; print(site.getusersitepackages())"],
            capture_output=True,
            text=True,
            check=True,
            env=probe_env,
        ).stdout.strip()
    )
    package = user_site / "tensor_grep"
    metadata = user_site / "tensor_grep-0.0.0-user.dist-info"
    package.mkdir(parents=True)
    metadata.mkdir()
    (package / "__init__.py").write_text("SOURCE = 'trusted'\n", encoding="utf-8")
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: tensor-grep\nVersion: 0.0.0-user\n",
        encoding="utf-8",
    )
    marker = tmp_path / "version-user-site-executed"
    (user_site / "hostile.pth").write_text(
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('executed')\n",
        encoding="utf-8",
    )
    hostile = tmp_path / "hostile"
    hostile_package = hostile / "tensor_grep"
    hostile_package.mkdir(parents=True)
    (hostile_package / "__init__.py").write_text("raise RuntimeError('shadowed')\n")
    monkeypatch.setenv("PYTHONUSERBASE", str(user_base))
    monkeypatch.setenv("PYTHONPATH", str(hostile))
    monkeypatch.setenv("PYTHONHOME", str(hostile))
    monkeypatch.chdir(hostile)

    assert native_frontdoor._verify_target_python_tensor_grep_version(
        target_python
    ) == importlib.metadata.version("tensor-grep")
    assert not marker.exists()


def test_target_version_probe_reports_its_subprocess_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def timeout(_command: object, **kwargs: object) -> object:
        assert kwargs["timeout"] == native_frontdoor._TARGET_VERSION_PROBE_TIMEOUT_SECONDS
        raise subprocess.TimeoutExpired("target-python", kwargs["timeout"])

    monkeypatch.setattr(native_frontdoor._self.subprocess, "run", timeout)

    with pytest.raises(RuntimeError, match="30s deadline"):
        native_frontdoor._verify_target_python_tensor_grep_version(sys.executable)


def test_download_worker_and_stream_handle_http_response_closing_fp_at_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    from types import SimpleNamespace

    class _ClosingHTTPResponse:
        """Mimics CPython http.client.HTTPResponse clearing fp=None when reaching EOF."""

        def __init__(self, payload: bytes) -> None:
            self._payload = payload
            self._consumed = False
            self.timeouts: list[float] = []
            self.fp: object | None = SimpleNamespace(
                raw=SimpleNamespace(_sock=SimpleNamespace(settimeout=self.timeouts.append))
            )

        def __enter__(self) -> _ClosingHTTPResponse:
            return self

        def __exit__(self, *_: object) -> None:
            self.fp = None

        def isclosed(self) -> bool:
            return self.fp is None

        def read(self, _size: int = -1) -> bytes:
            if self._consumed:
                return b""
            self._consumed = True
            self.fp = None
            return self._payload

        read1 = read

    payload = b"a" * 64 + b"  tg-windows-amd64-cpu.exe\n"

    # 1. Worker path
    worker_resp = _ClosingHTTPResponse(payload)
    monkeypatch.setattr(
        native_download_worker,
        "_open_with_trusted_tls",
        lambda *_args, **_kwargs: worker_resp,
    )
    out = io.BytesIO()
    native_download_worker._download(
        "https://github.com/oimiragieo/tensor-grep/releases/download/v2.1.5/CHECKSUMS.txt",
        out,
        max_bytes=1024,
        deadline_seconds=10.0,
        request_timeout=5.0,
        label="Native checksums",
    )
    assert out.getvalue() == payload
    assert len(worker_resp.timeouts) == 1

    # 2. Stream helper path
    stream_resp = _ClosingHTTPResponse(payload)
    chunks = list(
        native_download_stream.bounded_response_chunks(
            stream_resp,
            max_bytes=1024,
            deadline=time.monotonic() + 10.0,
            label="Native checksums",
            read_timeout=5.0,
        )
    )
    assert b"".join(chunks) == payload
    assert len(stream_resp.timeouts) == 1

    # 3. Fail-closed control: open response without settimeout still raises
    class _OpenNoTimeoutResponse:
        fp = None

        def isclosed(self) -> bool:
            return False

        def read(self, _size: int = -1) -> bytes:
            return b"data"

    with pytest.raises(RuntimeError, match="adjustable read timeout"):
        list(
            native_download_stream.bounded_response_chunks(
                _OpenNoTimeoutResponse(),
                max_bytes=1024,
                deadline=time.monotonic() + 10.0,
                label="Native checksums",
                read_timeout=5.0,
            )
        )


_COUNTING_WORKER = """
import sys, time
from pathlib import Path
runs = Path(__file__).with_name("runs")
runs.write_text((runs.read_text() if runs.exists() else "") + "x")
def send(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
"""


def _run_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, *, stall: float
) -> tuple[bytes, int]:
    worker = tmp_path / "worker.py"
    worker.write_text(_COUNTING_WORKER + body, encoding="utf-8")
    monkeypatch.setattr(native_download_stream, "_worker_path", lambda: worker)
    monkeypatch.setattr(native_download_stream, "_STALL_SECONDS", stall)
    data = native_download_stream.download_bytes(
        "https://example.invalid",
        max_bytes=1024,
        deadline=time.monotonic() + 60.0,
        label="fixture",
        request_timeout=30.0,
    )
    return data, len((tmp_path / "runs").read_text())


def test_a_download_that_hangs_is_started_again_from_the_beginning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = """
if len(runs.read_text()) == 1:
    send(b"half of the first try")
    time.sleep(100)
send(b"asset")
"""
    data, runs = _run_worker(tmp_path, monkeypatch, body, stall=3.0)
    assert data == b"asset"
    assert runs >= 2


def test_a_slow_download_that_still_moves_is_not_restarted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = """
for _ in range(24):
    send(b"x")
    time.sleep(0.5)
"""
    assert _run_worker(tmp_path, monkeypatch, body, stall=8.0) == (b"x" * 24, 1)


def test_a_refused_download_is_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RuntimeError, match="HTTP Error 404"):
        _run_worker(tmp_path, monkeypatch, 'sys.exit("HTTP Error 404")\n', stall=30.0)
    assert (tmp_path / "runs").read_text() == "x"


def test_the_worker_writes_each_piece_as_it_arrives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The parent takes a file that does not grow for a hanging connection.
    output = tmp_path / "download.tmp"
    seen: list[int] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "20")
            self.end_headers()
            self.wfile.write(b"first half")
            give_up = time.monotonic() + 10
            while output.stat().st_size < 10 and time.monotonic() < give_up:
                time.sleep(0.02)
            seen.append(output.stat().st_size)
            self.wfile.write(b"other half")

        def log_message(self, *_args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(
        native_download_worker,
        "_open_with_trusted_tls",
        lambda url, **_kw: urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            url, timeout=30
        ),
    )
    try:
        with output.open("wb") as stream:
            native_download_worker._download(
                f"http://127.0.0.1:{server.server_address[1]}/asset",
                stream,
                max_bytes=1024,
                deadline_seconds=60.0,
                request_timeout=30.0,
                label="fixture",
            )
    finally:
        server.shutdown()
        server.server_close()
    assert output.read_bytes() == b"first halfother half"
    assert seen == [10]


class _ScriptedWorkers:
    """Workers on a controlled clock: each writes one byte at once, then hangs or finishes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, finishing_run: int | None) -> None:
        self.clock = 0.0
        self.started_at: list[float] = []
        self.reaped = 0
        workers = self

        class Worker:
            def __init__(self, _command: list[str], *, stdout: int, **_kw: object) -> None:
                workers.started_at.append(workers.clock)
                self.stdout = stdout
                self.finishes = len(workers.started_at) == finishing_run
                self.wrote = self.killed = False
                self.returncode = 0

            def communicate(self, timeout: float) -> tuple[None, bytes]:
                if self.killed:
                    workers.reaped += 1
                    return None, b""
                if not self.wrote:
                    os.write(self.stdout, b"x")
                    self.wrote = True
                if self.finishes:
                    return None, b""
                workers.clock += timeout
                raise subprocess.TimeoutExpired("worker", timeout)

            def kill(self) -> None:
                self.killed = True

        monkeypatch.setattr(
            native_download_stream, "time", SimpleNamespace(monotonic=lambda: self.clock)
        )
        monkeypatch.setattr(native_download_stream.subprocess, "Popen", Worker)

    def download(self) -> bytes:
        return native_download_stream.download_bytes(
            "https://example.invalid",
            max_bytes=1024,
            deadline=30.0,
            label="fixture",
            request_timeout=30.0,
        )


def test_a_download_that_hangs_after_its_first_bytes_is_retried_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workers = _ScriptedWorkers(monkeypatch, finishing_run=2)
    assert workers.download() == b"x"
    assert len(workers.started_at) == 2
    assert 15.0 <= workers.started_at[1] <= 17.0


def test_retries_do_not_extend_the_total_time(monkeypatch: pytest.MonkeyPatch) -> None:
    workers = _ScriptedWorkers(monkeypatch, finishing_run=None)
    with pytest.raises(TimeoutError, match="fixture download exceeded its deadline"):
        workers.download()
    assert len(workers.started_at) == 2
    assert workers.reaped == 2
    assert workers.clock <= 30.0
