"""Bounded streaming reads for native release assets and checksum manifests."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol

_DOWNLOAD_CHUNK_BYTES = 1024 * 1024
_WORKER_CLEANUP_SECONDS = 0.5
_STALL_SECONDS = 15.0  # no new bytes for this long: the connection hangs, start again
_PROGRESS_CHECK_SECONDS = 1.0


def _trusted_windows_directory() -> Path:
    """Resolve the Windows directory without trusting caller-controlled environment values."""
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    copied = ctypes.windll.kernel32.GetWindowsDirectoryW(buffer, len(buffer))  # type: ignore[attr-defined]
    if copied <= 0 or copied >= len(buffer):
        raise OSError("Windows directory authority could not be resolved")
    return Path(buffer.value).resolve(strict=True)


def isolated_subprocess_environment(executable: str | Path) -> dict[str, str]:
    """Build the minimal environment used by trusted network and installer children."""
    executable_dir = Path(executable).resolve(strict=False).parent
    path_entries = [str(executable_dir)]
    environment: dict[str, str] = {}
    if os.name == "nt":
        windows_directory = _trusted_windows_directory()
        environment["SystemRoot"] = str(windows_directory)
        environment["WINDIR"] = str(windows_directory)
        path_entries.extend([str(windows_directory / "System32"), str(windows_directory)])
    else:
        path_entries.extend(["/usr/local/bin", "/usr/bin", "/bin"])
    environment["PATH"] = os.pathsep.join(dict.fromkeys(path_entries))
    return environment


class _ReadableResponse(Protocol):
    def read(self, size: int = -1) -> bytes: ...


def _set_response_read_timeout(response: Any, timeout: float) -> None:
    """Set the socket timeout used by the next blocking response read."""
    if isinstance(response, io.BytesIO):
        return  # in-memory file response: no blocking transport exists
    candidates = [response]
    try:
        candidates.append(response.fp)
    except AttributeError:
        pass
    try:
        candidates.append(response.fp.raw)
    except AttributeError:
        pass
    try:
        candidates.append(response.fp.raw._sock)
    except AttributeError:
        pass
    for candidate in candidates:
        try:
            settimeout = candidate.settimeout
        except AttributeError:
            continue
        settimeout(max(0.001, timeout))
        return
    raise RuntimeError("download response does not expose an adjustable read timeout")


def _response_is_closed(response: Any) -> bool:
    isclosed = getattr(response, "isclosed", None)
    return callable(isclosed) and isclosed() is True


def bounded_response_chunks(
    response: _ReadableResponse,
    *,
    max_bytes: int,
    deadline: float,
    label: str,
    read_timeout: float,
) -> Iterator[bytes]:
    """Yield response bytes under an actual-byte cap and one total monotonic deadline."""
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"{label} download exceeded its deadline")
        if _response_is_closed(response):
            return
        _set_response_read_timeout(response, min(read_timeout, remaining))
        chunk = response.read(min(_DOWNLOAD_CHUNK_BYTES, max_bytes - total + 1))
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{label} download exceeded its deadline")
        if not chunk:
            return
        total += len(chunk)
        if total > max_bytes:
            raise RuntimeError(f"{label} download exceeded {max_bytes} bytes")
        yield chunk


def _worker_path() -> Path:
    return Path(__file__).with_name("native_download_worker.py").resolve(strict=True)


class _StalledDownload(TimeoutError):
    """The worker was stopped because no data arrived; time for another try may be left."""


def download_to_open_file(
    url: str,
    descriptor: int,
    *,
    max_bytes: int,
    deadline: float,
    label: str,
    request_timeout: float,
) -> None:
    """Download within one wall-clock deadline; start again when the connection hangs."""
    while True:
        try:
            return _download_once(
                url,
                descriptor,
                max_bytes=max_bytes,
                deadline=deadline,
                label=label,
                request_timeout=request_timeout,
            )
        except _StalledDownload:
            os.lseek(descriptor, 0, os.SEEK_SET)
            os.ftruncate(descriptor, 0)


def _wait_while_data_arrives(
    process: subprocess.Popen[bytes], descriptor: int, stop_at: float, label: str
) -> bytes:
    size, grew_at = os.fstat(descriptor).st_size, time.monotonic()
    while True:
        left = max(stop_at - time.monotonic(), 0.001)
        try:
            return process.communicate(timeout=min(left, _PROGRESS_CHECK_SECONDS))[1]
        except subprocess.TimeoutExpired:
            now = time.monotonic()
            if now >= stop_at:
                raise
            previous, size = size, os.fstat(descriptor).st_size
            if size != previous:
                grew_at = now
            elif now - grew_at >= _STALL_SECONDS:
                raise _StalledDownload(f"{label} download stopped receiving data") from None


def _download_once(
    url: str,
    descriptor: int,
    *,
    max_bytes: int,
    deadline: float,
    label: str,
    request_timeout: float,
) -> None:
    """Stream through an isolated child while the parent enforces the deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{label} download exceeded its deadline")
    cleanup_seconds = min(_WORKER_CLEANUP_SECONDS, remaining / 5)
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            str(_worker_path()),
            url,
            str(max_bytes),
            str(remaining),
            str(request_timeout),
            label,
        ],
        stdin=subprocess.DEVNULL,
        stdout=descriptor,
        stderr=subprocess.PIPE,
        env=isolated_subprocess_environment(sys.executable),
    )
    try:
        stderr = _wait_while_data_arrives(process, descriptor, deadline - cleanup_seconds, label)
    except BaseException as failure:
        cleanup_failures: list[BaseException] = []
        try:
            process.kill()
        except BaseException as kill_error:
            cleanup_failures.append(kill_error)
        try:
            process.communicate(timeout=max(deadline - time.monotonic(), 0.001))
        except BaseException as reap_error:
            cleanup_failures.append(reap_error)
        if cleanup_failures:
            primary: BaseException = (
                TimeoutError(f"{label} download exceeded its deadline")
                if isinstance(failure, subprocess.TimeoutExpired)
                else failure
            )
            raise BaseExceptionGroup(
                f"{label} download worker failed and cleanup was not verified",
                [primary, *cleanup_failures],
            ) from failure
        if isinstance(failure, subprocess.TimeoutExpired):
            raise TimeoutError(f"{label} download exceeded its deadline") from None
        raise
    if time.monotonic() >= deadline:
        raise TimeoutError(f"{label} download exceeded its deadline")
    if process.returncode:
        detail = (stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(detail or f"{label} download worker failed")
    if os.fstat(descriptor).st_size > max_bytes:
        raise RuntimeError(f"{label} download exceeded {max_bytes} bytes")


def download_bytes(
    url: str,
    *,
    max_bytes: int,
    deadline: float,
    label: str,
    request_timeout: float,
) -> bytes:
    """Download a bounded small payload without exposing a reopenable temporary path."""
    with tempfile.TemporaryFile() as output:
        download_to_open_file(
            url,
            output.fileno(),
            max_bytes=max_bytes,
            deadline=deadline,
            label=label,
            request_timeout=request_timeout,
        )
        output.seek(0)
        return output.read(max_bytes + 1)
