from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from tensor_grep.cli.incremental_graph_sync import (
    GRAPH_SYNC_REL_PATH,
    extract_ego_subgraph,
    sync_graph_edges_from_paths,
)
from tensor_grep.cli.symbol_graph_index import sync_incremental_ego_subgraph_from_paths


def _extract_imports(path: str, content: str) -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    for line in content.splitlines():
        if line.startswith("import "):
            target = line.removeprefix("import ").strip()
            edges.append((target, "import"))
    return edges


def _write(root: Path, files: dict[str, str]) -> list[Path]:
    for name, content in files.items():
        (root / name).write_text(content, encoding="utf-8")
    return [Path(name) for name in files]


def _counts(result: dict[str, int]) -> dict[str, int]:
    assert result["complete"] == 1
    return {key: result[key] for key in ("skipped", "updated", "deleted")}


def test_sync_graph_edges_skips_unchanged_and_updates_dirty(tmp_path: Path) -> None:
    calls: list[str] = []

    def tracked_extract(path: str, content: str) -> list[tuple[str, str]]:
        calls.append(path)
        return _extract_imports(path, content)

    files = _write(tmp_path, {"a.py": "import b.py\n", "b.py": "import c.py\n"})
    res1 = _counts(sync_graph_edges_from_paths(tmp_path, files, tracked_extract))
    assert res1 == {"skipped": 0, "updated": 2, "deleted": 0}
    assert sorted(calls) == ["a.py", "b.py"]

    db_path = tmp_path / GRAPH_SYNC_REL_PATH
    assert db_path.exists()
    conn = sqlite3.connect(str(db_path))
    try:
        check = conn.execute("PRAGMA quick_check").fetchone()
        assert check == ("ok",)
    finally:
        conn.close()

    # Second run with identical contents must skip all files in O(1) without calling extractor.
    calls.clear()
    res2 = _counts(sync_graph_edges_from_paths(tmp_path, files, tracked_extract))
    assert res2 == {"skipped": 2, "updated": 0, "deleted": 0}
    assert calls == []

    # A new timestamp on the same content is settled by the content hash, not by extracting again.
    os.utime(tmp_path / "a.py", ns=(0, 0))
    assert _counts(sync_graph_edges_from_paths(tmp_path, files, tracked_extract)) == res2
    assert calls == []

    # The next run modifies only a.py; b.py is skipped and a.py's old edges are replaced.
    # The size changes too, so a coarse filesystem clock cannot hide the edit from the stat check.
    _write(tmp_path, {"a.py": "import d2.py\n"})
    res3 = _counts(sync_graph_edges_from_paths(tmp_path, files, tracked_extract))
    assert res3 == {"skipped": 1, "updated": 1, "deleted": 0}
    assert calls == ["a.py"]

    sub_a = extract_ego_subgraph(tmp_path, "a.py", max_hops=1, max_nodes=16)
    assert sub_a["nodes"] == ["a.py", "d2.py"]
    assert sub_a["edges"] == [{"src": "a.py", "dst": "d2.py", "kind": "import"}]


def test_sync_graph_edges_prunes_deleted_files(tmp_path: Path) -> None:
    files = _write(tmp_path, {"a.py": "import b.py\n", "b.py": "import c.py\n"})
    sync_graph_edges_from_paths(tmp_path, files, _extract_imports)

    res = _counts(sync_graph_edges_from_paths(tmp_path, files[:1], _extract_imports))
    assert res == {"skipped": 1, "updated": 0, "deleted": 1}

    conn = sqlite3.connect(str(tmp_path / GRAPH_SYNC_REL_PATH))
    try:
        file_rows = conn.execute("SELECT path FROM files ORDER BY path").fetchall()
        edge_rows = conn.execute("SELECT src, dst FROM edges ORDER BY src, dst").fetchall()
        assert file_rows == [("a.py",)]
        assert edge_rows == [("a.py", "b.py")]
    finally:
        conn.close()


def test_extract_ego_subgraph_bounded_hops_and_nodes(tmp_path: Path) -> None:
    empty_sub = extract_ego_subgraph(tmp_path, "missing.py")
    assert empty_sub == {
        "seed": "missing.py",
        "nodes": ["missing.py"],
        "edges": [],
        "truncated": False,
    }

    with pytest.raises(ValueError, match="max_hops must be non-negative"):
        extract_ego_subgraph(tmp_path, "a.py", max_hops=-1)

    files = {
        "a.py": "import b.py\nimport e.py\n",
        "b.py": "import c.py\n",
        "c.py": "import d.py\n",
        "e.py": "import f.py\n",
    }
    sync_graph_edges_from_paths(tmp_path, _write(tmp_path, files), _extract_imports)

    hop1 = extract_ego_subgraph(tmp_path, "a.py", max_hops=1, max_nodes=32)
    assert set(hop1["nodes"]) == {"a.py", "b.py", "e.py"}
    assert hop1["truncated"] is False

    hop2 = extract_ego_subgraph(tmp_path, "a.py", max_hops=2, max_nodes=32)
    assert set(hop2["nodes"]) == {"a.py", "b.py", "e.py", "c.py", "f.py"}
    assert "d.py" not in hop2["nodes"]
    assert hop2["truncated"] is False

    capped = extract_ego_subgraph(tmp_path, "a.py", max_hops=3, max_nodes=2)
    assert len(capped["nodes"]) == 2
    assert capped["truncated"] is True


def test_sync_incremental_ego_subgraph_from_paths_returns_nodes_and_stats(
    tmp_path: Path,
) -> None:
    result = sync_incremental_ego_subgraph_from_paths(
        tmp_path,
        _write(tmp_path, {"a.py": "import b.py\n"}),
        _extract_imports,
        "a.py",
        max_hops=1,
        max_nodes=8,
    )
    assert result["nodes"] == ["a.py", "b.py"]
    assert _counts(result["sync"]) == {"skipped": 0, "updated": 1, "deleted": 0}
    assert (tmp_path / GRAPH_SYNC_REL_PATH).exists()


def test_incremental_graph_sync_rejects_symlink_or_junction_cache_paths(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    tg_cache = root / ".tg_cache"
    files = _write(root, {"a.py": "import b.py\n"})

    try:
        os.symlink(outside, tg_cache, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(tg_cache), str(outside)],
                check=True,
                capture_output=True,
            )
        else:
            pytest.skip("symlink creation unavailable")

    try:
        with pytest.raises(OSError):
            sync_graph_edges_from_paths(root, files, _extract_imports)
        with pytest.raises(OSError):
            extract_ego_subgraph(root, "a.py")
    finally:
        if os.name == "nt" and tg_cache.exists() and not tg_cache.is_symlink():
            subprocess.run(["cmd", "/c", "rmdir", str(tg_cache)], check=False)


def test_extract_ego_subgraph_handles_multiple_edge_kinds_per_dst(tmp_path: Path) -> None:
    def _multi_edges(path: str, _content: str) -> list[tuple[str, str]]:
        if path == "a.py":
            return [
                ("b.py", "import"),
                ("b.py", "call"),
                ("b.py", "type"),
                ("b.py", "ref"),
                ("c.py", "import"),
            ]
        return []

    files = _write(tmp_path, {"a.py": "1", "b.py": "2", "c.py": "3"})
    sync_graph_edges_from_paths(tmp_path, files, _multi_edges)
    sub = extract_ego_subgraph(tmp_path, "a.py", max_hops=1, max_nodes=3)
    assert sub["nodes"] == ["a.py", "b.py", "c.py"]
    assert sub["truncated"] is False
