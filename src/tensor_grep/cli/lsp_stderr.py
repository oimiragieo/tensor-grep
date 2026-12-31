from __future__ import annotations

import codecs
import subprocess
import time
import unicodedata
from collections.abc import Iterator
from typing import Any

_LSP_STDERR_READ_CHUNK_BYTES = 4096
_LSP_STDERR_MAX_LINES = 50
_LSP_STDERR_MAX_TEXT_BYTES = 64 * 1024
_LSP_STDERR_MAX_LINE_BYTES = 8 * 1024
_LSP_STDERR_TRUNCATION_MARKER = "...[truncated]"
_LSP_STDERR_SUMMARY_MAX_CHARS = 300
_LSP_CLOSED_DIAGNOSTIC_WAIT_SECONDS = 0.2


def _truncate_lsp_stderr_line(text: str) -> str:
    if len(text.encode("utf-8", errors="replace")) <= _LSP_STDERR_MAX_LINE_BYTES:
        return text
    marker = _LSP_STDERR_TRUNCATION_MARKER
    prefix_budget = _LSP_STDERR_MAX_LINE_BYTES - len(marker.encode("utf-8"))
    prefix: list[str] = []
    prefix_bytes = 0
    for char in text:
        char_bytes = len(char.encode("utf-8", errors="replace"))
        if prefix_bytes + char_bytes > prefix_budget:
            break
        prefix.append(char)
        prefix_bytes += char_bytes
    return "".join(prefix) + marker


def _iter_lsp_stderr_lines(stream: Any) -> Iterator[str]:
    """Drain stderr in fixed-size reads and yield only bounded decoded lines."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    read_chunk = getattr(stream, "read1", None) or stream.read
    line_parts: list[str] = []
    line_bytes = 0
    line_truncated = False
    saw_bytes = False

    def consume(text: str) -> Iterator[str]:
        nonlocal line_parts, line_bytes, line_truncated
        while True:
            segment, separator, remainder = text.partition("\n")
            if segment and not line_truncated:
                segment_bytes = len(segment.encode("utf-8", errors="replace"))
                if line_bytes + segment_bytes > _LSP_STDERR_MAX_LINE_BYTES:
                    line = "".join(line_parts) + segment
                    line_parts = [_truncate_lsp_stderr_line(line)]
                    line_bytes = len(line_parts[0].encode("utf-8", errors="replace"))
                    line_truncated = True
                else:
                    line_parts.append(segment)
                    line_bytes += segment_bytes
            if not separator:
                return
            line = "".join(line_parts).rstrip("\r")
            if line:
                yield line
            line_parts = []
            line_bytes = 0
            line_truncated = False
            text = remainder

    while True:
        chunk = read_chunk(_LSP_STDERR_READ_CHUNK_BYTES)
        if not chunk:
            break
        if isinstance(chunk, bytes):
            saw_bytes = True
            text = decoder.decode(chunk)
        else:
            text = chunk
        yield from consume(text)
    if saw_bytes:
        yield from consume(decoder.decode(b"", final=True))
    line = "".join(line_parts).rstrip("\r")
    if line:
        yield line


def _sanitize_lsp_stderr_summary(
    lines: list[str], *, max_chars: int = _LSP_STDERR_SUMMARY_MAX_CHARS
) -> str:
    cleaned: list[str] = []
    for raw in lines:
        normalized = " ".join(
            "".join(
                " "
                if unicodedata.category(ch) == "Cc"
                else ""
                if unicodedata.category(ch) == "Cf"
                else ch
                for ch in raw
            ).split()
        )
        if normalized:
            cleaned.append(normalized)
    if not cleaned:
        return ""
    joined = " | ".join(cleaned)
    if len(joined) <= max_chars:
        return joined
    if max_chars <= 3:
        return joined[-max_chars:]
    return "..." + joined[-(max_chars - 3) :]


def format_closed_request_error(
    method: str, *, returncode: int | None, stderr_lines: list[str]
) -> str:
    base = f"LSP process closed during request: {method}"
    tail = _sanitize_lsp_stderr_summary(stderr_lines)
    if returncode is not None and tail:
        return f"{base} (exit={returncode}: {tail})"
    if returncode is not None:
        return f"{base} (exit={returncode})"
    if tail:
        return f"{base} ({tail})"
    return base


def collect_closed_request_error(
    session: Any,
    method: str,
    *,
    deadline_monotonic: float | None = None,
    wait_timeout_seconds: float = _LSP_CLOSED_DIAGNOSTIC_WAIT_SECONDS,
) -> tuple[str, int | None]:
    budget = max(float(wait_timeout_seconds), 0.0)
    if deadline_monotonic is not None:
        budget = min(budget, max(deadline_monotonic - time.monotonic(), 0.0))
    deadline = time.monotonic() + budget
    process = getattr(session, "process", None)
    returncode: int | None = None
    if process is not None:
        poll = getattr(process, "poll", None)
        if callable(poll):
            polled = poll()
            if isinstance(polled, int) and not isinstance(polled, bool):
                returncode = polled
        if returncode is None:
            wait = getattr(process, "wait", None)
            remaining = max(deadline - time.monotonic(), 0.0)
            if callable(wait) and remaining > 0.0:
                try:
                    waited = wait(timeout=remaining)
                except (subprocess.TimeoutExpired, OSError, TypeError):
                    waited = poll() if callable(poll) else None
                if isinstance(waited, int) and not isinstance(waited, bool):
                    returncode = waited
    stderr_thread = getattr(session, "stderr_thread", None)
    if stderr_thread is not None and stderr_thread.is_alive():
        remaining = max(deadline - time.monotonic(), 0.0)
        if remaining > 0.0:
            stderr_thread.join(timeout=remaining)
    stderr_lines = list(getattr(session, "stderr_tail", ()))
    reason = format_closed_request_error(method, returncode=returncode, stderr_lines=stderr_lines)
    return reason, returncode


_DOCTOR_LSP_WORKSPACE_ERROR_MARKERS = (
    "fetchworkspaceerror",
    "failed to fetch workspace",
    "workspace was not loaded",
    "no workspace folder",
    "could not load workspace",
    "rooturi",
)


def _doctor_lsp_workspace_error_lines(stderr_lines: list[str]) -> list[str]:
    """Return stderr lines that indicate a workspace/fetch failure."""
    matches: list[str] = []
    for raw in stderr_lines:
        line = str(raw)
        lowered = line.lower()
        if any(marker in lowered for marker in _DOCTOR_LSP_WORKSPACE_ERROR_MARKERS):
            matches.append(line)
    return matches
