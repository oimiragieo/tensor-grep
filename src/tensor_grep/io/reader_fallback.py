import gzip
import itertools
import os
from collections.abc import Iterator
from typing import Protocol

from tensor_grep.io.base import IOBackend

_BOUNDED_READ_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024


class _BinaryChunkReader(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def _decode_line_bytes(raw_line: bytes) -> str:
    try:
        return raw_line.decode("utf-8")
    except UnicodeDecodeError:
        return raw_line.decode("latin-1")


def _iter_bounded_binary_lines(
    stream: _BinaryChunkReader,
    max_bytes: int,
    *,
    max_lines: int | None = None,
) -> Iterator[str]:
    """Stream lines from a binary stream, bounding raw bytes BEFORE decoding or line materialization."""
    if max_bytes < 0:
        raise OSError(f"decompressed input exceeds {max_bytes} bytes")
    if max_lines is not None and max_lines < 0:
        raise OSError(f"input exceeds {max_lines} lines")
    total_bytes = 0
    emitted_lines = 0
    pending = bytearray()
    scan_start = 0
    while True:
        remaining = (max_bytes + 1) - total_bytes
        chunk = stream.read(min(_BOUNDED_READ_CHUNK_BYTES, remaining))
        if not chunk:
            if pending:
                emitted_lines += 1
                if max_lines is not None and emitted_lines > max_lines:
                    raise OSError(f"input exceeds {max_lines} lines")
                if pending.endswith(b"\r"):
                    pending[-1:] = b"\n"
                yield _decode_line_bytes(bytes(pending))
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise OSError(f"decompressed input exceeds {max_bytes} bytes")
        pending.extend(chunk)
        line_start = 0
        search_pos = scan_start
        pending_len = len(pending)
        while True:
            nl_idx = pending.find(b"\n", search_pos)
            cr_idx = pending.find(b"\r", search_pos)
            if nl_idx == -1 and cr_idx == -1:
                scan_start = pending_len
                break
            if cr_idx != -1 and (nl_idx == -1 or cr_idx < nl_idx):
                if cr_idx == pending_len - 1:
                    # Wait for the next chunk to distinguish standalone CR from CRLF.
                    scan_start = cr_idx
                    break
                emitted_lines += 1
                if max_lines is not None and emitted_lines > max_lines:
                    raise OSError(f"input exceeds {max_lines} lines")
                yield _decode_line_bytes(bytes(pending[line_start:cr_idx]) + b"\n")
                line_start = cr_idx + 2 if pending[cr_idx + 1] == 0x0A else cr_idx + 1
                search_pos = line_start
            else:
                emitted_lines += 1
                if max_lines is not None and emitted_lines > max_lines:
                    raise OSError(f"input exceeds {max_lines} lines")
                yield _decode_line_bytes(bytes(pending[line_start : nl_idx + 1]))
                line_start = nl_idx + 1
                search_pos = line_start
        if line_start:
            del pending[:line_start]
            scan_start = max(0, scan_start - line_start)


class FallbackReader(IOBackend):
    def __init__(self, *, max_bytes: int | None = None) -> None:
        self._max_bytes = max_bytes

    def read_lines(self, file_path: str) -> Iterator[str]:
        if not os.path.isfile(file_path):
            return

        is_gzip = file_path.lower().endswith(".gz")
        if self._max_bytes is not None:
            if is_gzip:
                with gzip.open(file_path, "rb") as raw_gz:
                    yield from _iter_bounded_binary_lines(raw_gz, self._max_bytes)
            else:
                with open(file_path, "rb") as raw_file:
                    yield from _iter_bounded_binary_lines(raw_file, self._max_bytes)
            return

        open_func = gzip.open if is_gzip else open
        mode = "rt"

        yielded = 0
        try:
            with open_func(file_path, mode, encoding="utf-8") as f:
                for line in f:
                    yield str(line)
                    yielded += 1
        except UnicodeDecodeError:
            # Lines already yielded were valid UTF-8; resume after them, never from line 0.
            with open_func(file_path, mode, encoding="latin-1") as f:
                for line in itertools.islice(f, yielded, None):
                    yield str(line)
