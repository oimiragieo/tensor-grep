from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tensor_grep.cli.incremental_graph_sync import (
    GRAPH_SYNC_REL_PATH,
    extract_ego_subgraph,
    sync_graph_edges_from_paths,
)


def _extract(path: str, content: str) -> list[tuple[str, str]]:
    return [(line.removeprefix("import "), "import") for line in content.splitlines()]


def _garbage(content: bytes) -> bytes:
    return b"not a database"


def _empty(content: bytes) -> bytes:
    return b""


def _other_tables(content: bytes) -> bytes:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE files (name TEXT)")
    return conn.serialize()


def _damaged_pages(content: bytes) -> bytes:
    # The header page still reads as SQLite, so only an integrity check notices the damage.
    return content[:4096] + b"\xff" * (len(content) - 4096)


@pytest.mark.parametrize("damage", [_empty, _garbage, _damaged_pages, _other_tables])
def test_sync_rebuilds_a_damaged_graph_cache(tmp_path: Path, damage) -> None:
    (tmp_path / "a.py").write_text("import b.py", encoding="utf-8")
    first = sync_graph_edges_from_paths(tmp_path, ["a.py"], _extract)
    cache = tmp_path / GRAPH_SYNC_REL_PATH
    cache.write_bytes(damage(cache.read_bytes()))

    assert sync_graph_edges_from_paths(tmp_path, ["a.py"], _extract) == first
    assert extract_ego_subgraph(tmp_path, "a.py")["nodes"] == ["a.py", "b.py"]
    assert sync_graph_edges_from_paths(tmp_path, ["a.py"], _extract)["skipped"] == 1


def test_reading_a_damaged_graph_cache_reports_it(tmp_path: Path) -> None:
    cache = tmp_path / GRAPH_SYNC_REL_PATH
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"not a database")

    with pytest.raises(sqlite3.DatabaseError):
        extract_ego_subgraph(tmp_path, "a.py")
