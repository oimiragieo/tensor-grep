from __future__ import annotations

import os
import stat
from pathlib import Path

from tensor_grep.io.root_probe import open_regular_nontraversing_fd


def read_bounded_regular_key(path: Path, *, max_bytes: int = 4096) -> bytes:
    """Read a regular, non-reparse signing key through its validated file descriptor."""
    fd = open_regular_nontraversing_fd(path)
    if fd is None:
        raise OSError(f"Signing key not found or not a regular non-symlink file: {path}")
    try:
        with os.fdopen(fd, "rb", buffering=0) as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Signing key is not a regular file: {path}")
            if st.st_size > max_bytes:
                raise OSError(f"Signing key exceeds {max_bytes} byte limit: {path}")
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = handle.read(remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
    except OSError as exc:
        if str(path) in str(exc):
            raise
        raise OSError(f"Signing key could not be read: {path} ({exc})") from exc
    if not data:
        raise OSError(f"Signing key is empty: {path}")
    if len(data) > max_bytes:
        raise OSError(f"Signing key exceeds {max_bytes} byte limit: {path}")
    return data
