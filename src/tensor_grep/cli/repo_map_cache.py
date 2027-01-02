"""Path-keyed caching primitives shared by `repo_map` and its extracted sibling modules.

WHY THIS IS ITS OWN MODULE
--------------------------
`_mtime_aware_cache` is applied as a DECORATOR, i.e. it is evaluated while the module that
uses it is being imported. Decorated functions live in sibling modules that
`repo_map` imports at its top,
so those siblings cannot reach back into `repo_map` for the decorator -- `repo_map` is only
part-way through its own body at that moment and the name does not exist yet. Hoisting the
decorator into a leaf module both `repo_map` and its siblings import breaks that cycle without
any import-order subtlety.

`_mtime_key` deliberately stays in `repo_map`: the test suite monkeypatches it there, so the
wrapper reads it late through `_self` (see the Route A note below) rather than binding it at
import time.
"""

from __future__ import annotations

import importlib
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar, cast

from tensor_grep.cli.lang_registry import source_snapshot_digest

# Route A late binding, as in repo_map.py -- but pointed at `repo_map` rather than at this
# module, because that is where the test suite patches. A plain import would be circular
# (repo_map imports this module), so the runtime branch resolves through sys.modules on every
# attribute read; the TYPE_CHECKING branch never executes and exists only so mypy keeps the
# real signatures instead of collapsing everything to Any.
if TYPE_CHECKING:
    from tensor_grep.cli import repo_map as _self
else:

    class _RepoMapProxy:
        """Late-binding view of `tensor_grep.cli.repo_map`."""

        __slots__ = ()

        def __getattr__(self, name: str) -> Any:
            module = sys.modules.get("tensor_grep.cli.repo_map")
            if module is None:
                module = importlib.import_module("tensor_grep.cli.repo_map")
            return getattr(module, name)

    _self = _RepoMapProxy()

_CacheR = TypeVar("_CacheR")

# Entry cap for the shared mtime-aware source-read cache. It lives here rather than in
# repo_map because it is used as a DECORATOR ARGUMENT by extracted sibling modules, i.e. it
# is read while repo_map is still part-way through its own body and could not yet supply it.
_SOURCE_READ_CACHE_MAXSIZE = 4096


# Fix A / Guard 3: every _mtime_aware_cache-decorated function registers its cache_clear
# here so a warm daemon can sweep ALL of them in one call when a session is refreshed/detected
# stale. Without this, a same-(mtime_ns,size) edit landing between two daemon calls could keep
# serving a stale cached parse/read forever (the mtime key alone can't tell them apart).
_MTIME_CACHE_CLEAR_REGISTRY: list[Callable[[], None]] = []
_SNAPSHOT_PROMOTE_REGISTRY: list[Callable[[str, str], None]] = []


def promote_verified_snapshot(path: str, digest: str) -> None:
    """Reuse in-memory parse trees only after generation reconciliation verifies their bytes."""
    for promote in _SNAPSHOT_PROMOTE_REGISTRY:
        promote(path, digest)


# Fix B: the JS/TS import-resolution path (_js_ts_module_candidates / _js_ts_candidate_files /
# _js_ts_resolve_exported_symbol / _js_ts_import_match_details / _normalized_repo_root) calls
# Path.resolve() on the SAME handful of path strings thousands of times per caller_scan --
# profiled at ~27,669 resolve() calls / ~83,114 nt._getfinalpathname syscalls on a real repo
# (~18s of ~22s wall time), because caller_scan re-derives candidate module paths for every
# (candidate file, definition file) pair even when the underlying importer path / repo root /
# module name repeats across pairs. Memoize live resolution directly by string, but bypass that
# cache for authenticated builds, whose inputs must remain lexical under junction/symlink churn.
#
# Guard 3 (daemon safety): this is a PLAIN lru_cache, not _mtime_aware_cache -- there's no single
# file whose mtime this could key off (the input is a path STRING, not a file whose bytes we're
# reading), and a moved file / retargeted symlink mid-session could change what a given string
# resolves to. Register its cache_clear in the same _MTIME_CACHE_CLEAR_REGISTRY sweep the parse
# cache uses so a daemon session refresh/detected-staleness flushes it too.
def _resolved_path_str_live(path_str: str) -> str:
    return str(Path(path_str).resolve())


def _current_memo_owner() -> tuple[int, int | None]:
    task_id: int | None = None
    asyncio_mod = sys.modules.get("asyncio")
    if asyncio_mod is not None:
        try:
            task = asyncio_mod.current_task()
        except RuntimeError:
            task = None
        if task is not None:
            task_id = id(task)
    return (threading.get_ident(), task_id)


_REQUEST_GRAPH_MEMO: ContextVar[tuple[tuple[int, int | None], dict[str, dict[Any, Any]]] | None] = (
    ContextVar("tg_request_graph_memo", default=None)
)


def get_request_graph_memo() -> dict[str, dict[Any, Any]] | None:
    from tensor_grep.cli.symbols_cache import content_receipts_active

    if content_receipts_active():
        return None
    entry = _REQUEST_GRAPH_MEMO.get()
    if entry is None:
        return None
    owner, memo = entry
    if owner != _current_memo_owner():
        return None
    return memo


@contextmanager
def request_graph_memo() -> Iterator[dict[str, dict[Any, Any]] | None]:
    """Activate an isolated per-request graph/import-resolution memo when receipts are inactive."""
    from tensor_grep.cli.symbols_cache import content_receipts_active

    if content_receipts_active():
        token = _REQUEST_GRAPH_MEMO.set(None)
        try:
            yield None
        finally:
            _REQUEST_GRAPH_MEMO.reset(token)
        return
    owner = _current_memo_owner()
    existing = _REQUEST_GRAPH_MEMO.get()
    if existing is not None and existing[0] == owner:
        yield existing[1]
        return
    memo: dict[str, dict[Any, Any]] = {
        "py_candidates": {},
        "candidate_evidence": {},
        "confirm_edges": {},
        "git_cochanges": {},
        "vendored_subtrees": {},
        "resolved_raw_imports": {},
        "resolved_paths": {},
        "dir_listings": {},
        "sys_path_hacks": {},
    }
    token = _REQUEST_GRAPH_MEMO.set((owner, memo))
    try:
        yield memo
    finally:
        _REQUEST_GRAPH_MEMO.reset(token)


class _ResolvedPathCacheInfo(NamedTuple):
    hits: int
    misses: int
    maxsize: int | None
    currsize: int


class _ResolvedPathStr:
    def __call__(self, path_str: str) -> str:
        from tensor_grep.cli.repo_map_input_provenance import resolved_input_path
        from tensor_grep.cli.symbols_cache import (
            authenticated_content_sizes_active,
            authenticated_scan_paths,
        )

        if authenticated_content_sizes_active() or authenticated_scan_paths() is not None:
            return str(resolved_input_path(path_str))
        memo = get_request_graph_memo()
        if memo is not None:
            resolved_cache = memo["resolved_paths"]
            stats = memo.setdefault("_resolved_path_stats", {"hits": 0, "misses": 0})
            cached = resolved_cache.get(path_str)
            if cached is None:
                stats["misses"] = int(stats.get("misses", 0)) + 1
                cached = _resolved_path_str_live(path_str)
                resolved_cache[path_str] = cached
            else:
                stats["hits"] = int(stats.get("hits", 0)) + 1
            return str(cached)
        return _resolved_path_str_live(path_str)

    def cache_clear(self) -> None:
        memo = get_request_graph_memo()
        if memo is not None:
            memo["resolved_paths"].clear()
            memo.pop("_resolved_path_stats", None)

    def cache_info(self) -> _ResolvedPathCacheInfo:
        memo = get_request_graph_memo()
        if memo is None:
            return _ResolvedPathCacheInfo(0, 0, 0, 0)
        stats = memo.get("_resolved_path_stats") or {}
        return _ResolvedPathCacheInfo(
            int(stats.get("hits", 0)),
            int(stats.get("misses", 0)),
            None,
            len(memo["resolved_paths"]),
        )


_resolved_path_str = _ResolvedPathStr()


_MTIME_CACHE_CLEAR_REGISTRY.append(_resolved_path_str.cache_clear)


def _mtime_aware_cache(
    maxsize: int = 256,
) -> Callable[[Callable[..., _CacheR]], Callable[..., _CacheR]]:
    """Decorator: like @lru_cache but includes file mtime+size in the key.

    The decorated function must take the file path (str) as its first
    positional argument.  All remaining arguments must be hashable. Generic over the
    return type so decorated functions keep their precise signature for type-checking.
    """

    def decorator(fn: Callable[..., _CacheR]) -> Callable[..., _CacheR]:
        cache: dict[tuple[Any, ...], _CacheR] = {}
        lock = threading.Lock()

        @wraps(fn)
        def wrapper(path_str: str, /, *args: Any, **kwargs: Any) -> _CacheR:
            # A session prepare must receipt the bytes observed by THIS build. Cached products
            # carry no proof that the current pathname still names those bytes, so execute the
            # receipt-aware reader while collection is active. Normal daemon calls retain the
            # process-global cache behavior unchanged.
            from tensor_grep.cli.symbols_cache import content_receipts_active

            if content_receipts_active():
                return fn(path_str, *args, **kwargs)
            mtime_key = _self._mtime_key(path_str)
            cache_key = (
                path_str,
                mtime_key,
                source_snapshot_digest(path_str),
                args,
                tuple(sorted(kwargs.items())),
            )
            with lock:
                if cache_key in cache:
                    return cache[cache_key]
            result = fn(path_str, *args, **kwargs)
            with lock:
                # Evict oldest entry when the cache is full.
                if len(cache) >= maxsize:
                    try:
                        oldest = next(iter(cache))
                        del cache[oldest]
                    except StopIteration:
                        pass
                cache[cache_key] = result
            return result

        def cache_clear() -> None:
            with lock:
                cache.clear()

        def promote(path: str, digest: str) -> None:
            with lock:
                verified = [
                    (key, value)
                    for key, value in cache.items()
                    if key[0] == path and key[2] == digest
                ]
                for key, value in verified:
                    cache[(key[0], key[1], None, key[3], key[4])] = value
                while len(cache) > maxsize:
                    del cache[next(iter(cache))]

        wrapper.cache_clear = cache_clear  # type: ignore[attr-defined]
        _MTIME_CACHE_CLEAR_REGISTRY.append(cache_clear)
        _SNAPSHOT_PROMOTE_REGISTRY.append(promote)
        return cast("Callable[..., _CacheR]", wrapper)

    return decorator
