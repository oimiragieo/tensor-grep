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


def _iter_bounded_binary_lines(stream: _BinaryChunkReader, max_bytes: int) -> Iterator[str]:
    """Stream lines from a binary stream, bounding raw bytes BEFORE decoding or line materialization."""
    if max_bytes < 0:
        raise OSError(f"decompressed input exceeds {max_bytes} bytes")
    total_bytes = 0
    pending = bytearray()
    while True:
        remaining = (max_bytes + 1) - total_bytes
        chunk = stream.read(min(_BOUNDED_READ_CHUNK_BYTES, remaining))
        if not chunk:
            if pending:
                if pending.endswith(b"\r"):
                    pending[-1:] = b"\n"
                yield _decode_line_bytes(bytes(pending))
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise OSError(f"decompressed input exceeds {max_bytes} bytes")
        pending.extend(chunk)
        buf = bytes(pending)
        pos = 0
        buf_len = len(buf)
        while pos < buf_len:
            nl_idx = buf.find(b"\n", pos)
            cr_idx = buf.find(b"\r", pos)
            if nl_idx == -1 and cr_idx == -1:
                break
            if cr_idx != -1 and (nl_idx == -1 or cr_idx < nl_idx):
                if cr_idx == buf_len - 1:
                    # Wait for the next chunk to distinguish standalone CR from CRLF.
                    break
                if buf[cr_idx + 1] == 0x0A:
                    yield _decode_line_bytes(buf[pos:cr_idx] + b"\n")
                    pos = cr_idx + 2
                else:
                    yield _decode_line_bytes(buf[pos:cr_idx] + b"\n")
                    pos = cr_idx + 1
            else:
                yield _decode_line_bytes(buf[pos : nl_idx + 1])
                pos = nl_idx + 1
        if pos:
            del pending[:pos]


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
