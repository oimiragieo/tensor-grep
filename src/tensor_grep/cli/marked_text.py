"""Search files that start with an encoding mark (BOM) the way ripgrep does.

The engines other than ripgrep read raw bytes: they take UTF-16 for binary data and keep a UTF-8
mark as part of the first line. For such a file they search a temporary UTF-8 copy instead.
"""

from __future__ import annotations

import codecs
import dataclasses
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import SearchResult

_UTF16_MARKS = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def _utf8_bytes(file_path: str, config: SearchConfig) -> bytes | None:
    """The text of a marked file as UTF-8 without the mark; None for every other file."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    if config.encoding != "auto":
        return None
    try:
        with _open_search_file(
            Path(file_path), follow_symlinks=bool(config.follow and not config.no_follow)
        ) as handle:
            start = handle.read(3)
            if not start.startswith((codecs.BOM_UTF8, *_UTF16_MARKS)):
                return None
            data = start + handle.read()
    except OSError:
        return None  # the engine opens the file itself and reports the error
    if data.startswith(codecs.BOM_UTF8):
        return data[len(codecs.BOM_UTF8) :]
    return data.decode("utf-16", errors="replace").encode("utf-8")


def search_decoded(
    search: Callable[[str], SearchResult], file_path: str, config: SearchConfig
) -> SearchResult:
    """Run ``search`` on ``file_path``, or on a UTF-8 copy that the result never mentions."""
    data = _utf8_bytes(file_path, config)
    if data is None:
        return search(file_path)
    with tempfile.TemporaryDirectory(prefix="tg-text-") as folder:
        copy = os.path.join(os.path.realpath(folder), "text")
        with open(copy, "wb") as handle:
            handle.write(data)
        result = search(copy)

    def name(path: str) -> str:
        return file_path if path == copy else path

    result.matches = [dataclasses.replace(match, file=name(match.file)) for match in result.matches]
    result.matched_file_paths = [name(path) for path in result.matched_file_paths]
    result.match_counts_by_file = {
        name(path): count for path, count in result.match_counts_by_file.items()
    }
    return result
