"""Incremental sync and ego-subgraph extraction over the repository code graph."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from tensor_grep.cli.incremental_graph_sync import (
    extract_ego_subgraph,
    sync_graph_edges_from_paths,
)
from tensor_grep.cli.repo_map_fast_cache import resolve_canonical_cache_root


def sync_incremental_ego_subgraph_from_paths(
    cache_root: Path,
    file_paths: Iterable[str | Path],
    extract_edges_fn: Callable[[str, str], list[tuple[str, str]]],
    seed_file: str,
    *,
    max_hops: int = 2,
    max_nodes: int = 32,
    deadline_monotonic: float | None = None,
    force_refresh: bool = False,
    context_digest: str | None = None,
) -> dict[str, Any]:
    """Incrementally sync file edges via stat+hash reconciliation and extract an ego subgraph."""
    scope_root = Path(cache_root).expanduser().resolve()
    canonical_root = resolve_canonical_cache_root(scope_root)
    sync_stats = sync_graph_edges_from_paths(
        canonical_root,
        file_paths,
        extract_edges_fn,
        deadline_monotonic=deadline_monotonic,
        force_refresh=force_refresh,
        context_digest=context_digest,
        scope_root=scope_root,
    )
    subgraph = extract_ego_subgraph(
        canonical_root,
        seed_file,
        max_hops=max_hops,
        max_nodes=max_nodes,
    )
    return {**subgraph, "sync": sync_stats}
