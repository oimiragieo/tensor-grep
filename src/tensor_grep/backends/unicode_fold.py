"""When is a Python-side case-insensitive match EXACT? Only on pure ASCII.

rg folds case with Unicode simple case folding. Python's ``str.lower()`` (StringZilla paths) and
``re.IGNORECASE`` (CPU Python loop) do not agree with it outside ASCII; measured against rg:

* ``lower()``: final sigma ``\\u03c2`` is not folded to ``\\u03c3`` (rg matches, ``lower()`` misses).
* ``re.IGNORECASE``: ``\\u0130`` / ``\\u0131`` match ``i`` in Python but not in rg.

An ASCII pattern is therefore necessary but NOT sufficient (the file can hold non-ASCII case
variants such as ``\\u017f`` for ``s`` or the Kelvin sign for ``k``), so the only provably exact
domain is: pattern ASCII AND file content ASCII. Outside it, the search is handed to rg, or
refused when rg is unavailable.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from tensor_grep.backends.base import BackendExecutionError

if TYPE_CHECKING:
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import SearchResult

_CHUNK = 1 << 16


def file_is_ascii(path: str, *, follow_symlinks: bool = False) -> bool:
    """Chunked scan; an unreadable or link-swapped file raises (fail closed)."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    try:
        with (
            _open_search_file(Path(path), follow_symlinks=True)
            if follow_symlinks
            else _open_search_file(Path(path))
        ) as handle:
            while chunk := handle.read(_CHUNK):
                if not chunk.isascii():
                    return False
    except OSError as exc:
        raise BackendExecutionError(f"cannot read {path!r} to check its encoding: {exc}") from exc
    return True


def ascii_fold_exact(pattern: str, path: str, *, follow_symlinks: bool = False) -> bool:
    """True when ``lower()``/``re.IGNORECASE`` provably equal rg's case folding for this search."""
    return pattern.isascii() and (
        file_is_ascii(path, follow_symlinks=True) if follow_symlinks else file_is_ascii(path)
    )


def delegate_to_rg(path: str, pattern: str, config: SearchConfig | None) -> SearchResult:
    """Run the search on rg, the only engine whose Unicode case folding is authoritative."""
    from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    if not (
        config and getattr(config, "follow", False) and not getattr(config, "no_follow", False)
    ):
        _verify_no_link_ancestry(Path(path))
    rg = RipgrepBackend()
    if not rg.is_available():
        raise BackendExecutionError(
            "a case-insensitive search over non-ASCII text needs rg's Unicode case folding and "
            "the 'rg' backend is unavailable; refusing to return a count that may differ"
        )
    return rg.search(path, pattern, config)
