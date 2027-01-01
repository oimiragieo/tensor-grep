import hashlib
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import BinaryIO

_CONTENT_FINGERPRINT_CHUNK_BYTES = 1024 * 1024
_PERSISTED_SEARCH_CACHE_MAX_BYTES = 256 * 1024 * 1024


_cache_writes_allowed: ContextVar[bool] = ContextVar("_cache_writes_allowed", default=True)


@contextmanager
def no_persisted_search_cache() -> Iterator[None]:
    """Write no cache for a temporary copy: it would keep the text and never be used again."""
    token = _cache_writes_allowed.set(False)
    try:
        yield
    finally:
        _cache_writes_allowed.reset(token)


def content_fingerprint(stream: BinaryIO) -> str:
    """Return a stable digest for an already-open file without buffering it whole."""
    digest = hashlib.sha256()
    while chunk := stream.read(_CONTENT_FINGERPRINT_CHUNK_BYTES):
        digest.update(chunk)
    return digest.hexdigest()


def lexical_absolute_path(path: str | Path) -> Path:
    """Make a stable absolute spelling without resolving caller-controlled links."""
    return Path(os.path.abspath(path))


def read_persisted_search_cache(path: Path) -> bytes:
    from tensor_grep.io.confined import read_confined

    path = lexical_absolute_path(path)
    return read_confined(
        path.parent,
        path,
        _PERSISTED_SEARCH_CACHE_MAX_BYTES,
        require_single_link=True,
    )


def write_persisted_search_cache(path: Path, data: bytes) -> bool:
    """Atomically publish a bounded cache without following or truncating existing links."""
    if not _cache_writes_allowed.get() or len(data) > _PERSISTED_SEARCH_CACHE_MAX_BYTES:
        return False
    from tensor_grep.io.confined import prepare_directory, publish_confined

    path = lexical_absolute_path(path)
    root = path.parent
    try:
        prepare_directory(Path(root.anchor), root)
        try:
            read_persisted_search_cache(path)
            replace = True
        except FileNotFoundError:
            replace = False
        except OSError:
            return False
        publish_confined(root, path, data, only_if_missing=not replace)
    except OSError:
        return False
    return True
