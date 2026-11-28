"""Unit tests for DF-04 warm `tg prepare` cache acceleration."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from tensor_grep.cli import prepare_service, repo_map
from tensor_grep.cli.incremental_graph_sync import (
    GRAPH_SYNC_REL_PATH,
    sync_graph_edges,
    sync_graph_edges_from_paths,
)


def _make_sample_repo(root: Path) -> tuple[Path, Path, Path]:
    a_py = root / "alpha.py"
    b_py = root / "beta.py"
    c_py = root / "gamma.py"
    a_py.write_text(
        "from beta import helper_beta\n\n"
        "def compute_invoice_total(items):\n"
        "    return sum(helper_beta(x) for x in items)\n",
        encoding="utf-8",
    )
    b_py.write_text(
        "def helper_beta(val):\n    return val * 2\n",
        encoding="utf-8",
    )
    c_py.write_text(
        "def unrelated_gamma():\n    return 42\n",
        encoding="utf-8",
    )
    return a_py, b_py, c_py


def test_warm_prepare_reuses_cached_map_and_matches_cold_primary_target(
    tmp_path: Path, monkeypatch
) -> None:
    """Warm prepare makes 0 build_repo_map / full-parse calls and matches cold primary_target."""
    _make_sample_repo(tmp_path)

    build_calls = 0
    parse_calls: list[str] = []
    orig_build = repo_map.build_repo_map
    orig_parse = repo_map._imports_and_symbols_for_path

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    def spy_parse(path: Path, *args, **kwargs):
        parse_calls.append(str(path))
        return orig_parse(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)
    monkeypatch.setattr(repo_map, "_imports_and_symbols_for_path", spy_parse)

    # Cold run
    cold = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="invoice total calculation",
        claim=False,
    )
    assert build_calls >= 1
    assert len(parse_calls) >= 3

    # Warm run: 0 build_repo_map calls, 0 file re-parses
    build_calls = 0
    parse_calls.clear()
    warm = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="invoice total calculation",
        claim=False,
    )
    assert build_calls == 0
    assert parse_calls == []
    assert warm["primary_target"] == cold["primary_target"]
    assert "ego_nodes" in warm["blast_radius_floor"]
    assert "ego_edges" in warm["blast_radius_floor"]


def test_warm_prepare_invalidates_only_modified_file(tmp_path: Path, monkeypatch) -> None:
    """Modifying one file invalidates and re-parses only that file, updating primary_target."""
    a_py, _b_py, c_py = _make_sample_repo(tmp_path)

    # Cold run to populate signed cache
    cold = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert cold["primary_target"]["symbol"] == "compute_invoice_total"

    build_calls = 0
    parse_calls: list[str] = []
    orig_build = repo_map.build_repo_map
    orig_parse = repo_map._imports_and_symbols_for_path

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    def spy_parse(path: Path, *args, **kwargs):
        parse_calls.append(str(path))
        return orig_parse(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)
    monkeypatch.setattr(repo_map, "_imports_and_symbols_for_path", spy_parse)

    # Modify only gamma.py and bump mtime_ns explicitly to avoid coarse FS timestamp ties
    c_py.write_text(
        "def compute_invoice_total_v2(items):\n    return len(items)\n",
        encoding="utf-8",
    )
    st = c_py.stat()
    os.utime(c_py, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    warm_rm, _floors, _meta, cache_dirty = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert warm_rm is not None
    assert cache_dirty is True
    assert build_calls == 0
    assert len(parse_calls) == 1
    assert Path(parse_calls[0]).name == "gamma.py"

    parse_calls.clear()
    updated = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total_v2",
        claim=False,
    )
    assert updated["primary_target"]["symbol"] == "compute_invoice_total_v2"
    assert Path(updated["primary_target"]["file"]).name == "gamma.py"

    # Subsequent warm cache load with no further edits parses 0 files
    build_calls = 0
    parse_calls.clear()
    warm_rm2, _floors2, _meta2, cache_dirty2 = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert warm_rm2 is not None
    assert cache_dirty2 is False
    assert build_calls == 0
    assert parse_calls == []
    assert a_py.exists()


def test_warm_prepare_rejects_tampered_cache(tmp_path: Path, monkeypatch) -> None:
    """Tampering with the signed warm cache falls back cleanly to cold build_repo_map."""
    _make_sample_repo(tmp_path)

    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    cache_file = tmp_path / prepare_service._PREPARE_CACHE_REL_PATH
    assert cache_file.is_file()

    envelope = json.loads(cache_file.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    cache_file.write_text(json.dumps(envelope), encoding="utf-8")

    build_calls = 0
    orig_build = repo_map.build_repo_map

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)

    rebuilt = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert build_calls >= 1
    assert rebuilt["primary_target"]["symbol"] == "compute_invoice_total"


def test_sync_graph_edges_from_paths_skips_unchanged_without_reading(tmp_path: Path) -> None:
    """Stat+hash reconciliation skips reading unchanged files on warm runs."""
    f1 = tmp_path / "m1.py"
    f2 = tmp_path / "m2.py"
    f1.write_text("import m2\n", encoding="utf-8")
    f2.write_text("x = 1\n", encoding="utf-8")

    extracted: list[str] = []

    def extract_fn(path_str: str, _content: str) -> list[tuple[str, str]]:
        extracted.append(Path(path_str).name)
        return [("m2", "import")] if path_str.endswith("m1.py") else []

    first = sync_graph_edges_from_paths(tmp_path, [f1, f2], extract_fn)
    assert first == {
        "skipped": 0,
        "updated": 2,
        "deleted": 0,
        "incomplete_oversized": 0,
        "incomplete_unreadable": 0,
        "complete": 1,
    }
    assert sorted(extracted) == ["m1.py", "m2.py"]

    extracted.clear()
    second = sync_graph_edges_from_paths(tmp_path, [f1, f2], extract_fn)
    assert second == {
        "skipped": 2,
        "updated": 0,
        "deleted": 0,
        "incomplete_oversized": 0,
        "incomplete_unreadable": 0,
        "complete": 1,
    }
    assert extracted == []

    # Modify only f2
    f2.write_text("x = 222\n", encoding="utf-8")
    st = f2.stat()
    os.utime(f2, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    third = sync_graph_edges_from_paths(tmp_path, [f1, f2], extract_fn)
    assert third == {
        "skipped": 1,
        "updated": 1,
        "deleted": 0,
        "incomplete_oversized": 0,
        "incomplete_unreadable": 0,
        "complete": 1,
    }
    assert extracted == ["m2.py"]


def test_same_size_edit_with_restored_mtime_detected_via_ctime(tmp_path: Path, monkeypatch) -> None:
    """Same-size edit with restored mtime_ns is still detected via ctime_ns in prepare and graph sync."""
    a_py, _b_py, c_py = _make_sample_repo(tmp_path)
    orig_st = c_py.stat()
    orig_text = c_py.read_text(encoding="utf-8")
    replacement_text = "def compute_invoice_total_v9():\n    return 9\n"
    # Pad replacement to exact same byte length as original
    if len(replacement_text) < len(orig_text):
        replacement_text = replacement_text + (" " * (len(orig_text) - len(replacement_text)))
    else:
        orig_text = orig_text + (" " * (len(replacement_text) - len(orig_text)))
        c_py.write_text(orig_text, encoding="utf-8")
        os.utime(c_py, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
        orig_st = c_py.stat()

    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )

    c_py.write_text(replacement_text, encoding="utf-8")
    os.utime(c_py, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    new_st = c_py.stat()
    if new_st.st_ctime_ns == orig_st.st_ctime_ns:
        # On filesystems where ctime_ns doesn't advance within same tick, simulate ctime_ns bump
        orig_lstat = prepare_service._lstat_regular_file
        monkeypatch.setattr(
            prepare_service,
            "_lstat_regular_file",
            lambda p: (
                (orig_st.st_mtime_ns, orig_st.st_ctime_ns + 1_000_000, orig_st.st_size)
                if Path(p) == c_py
                else orig_lstat(p)
            ),
        )

    updated = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total_v9",
        claim=False,
    )
    assert updated["primary_target"]["symbol"] == "compute_invoice_total_v9"
    assert a_py.exists()


def test_oversized_files_skipped_cleanly_without_unbounded_read(
    tmp_path: Path, monkeypatch
) -> None:
    """Oversized files above _max_parse_bytes are skipped cleanly in prepare and graph sync."""
    repo1 = tmp_path / "repo1"
    repo1.mkdir()
    _make_sample_repo(repo1)
    monkeypatch.setattr(repo_map, "_max_parse_bytes", lambda: 64)

    res = prepare_service._build_prepare_payload(
        path=str(repo1),
        query="helper_beta",
        claim=False,
    )
    # beta.py is <64 bytes, alpha.py is >64 bytes
    assert res["primary_target"]["symbol"] == "helper_beta"

    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    a_py, b_py, _c_py = _make_sample_repo(repo2)
    extracted: list[str] = []
    sync_res = sync_graph_edges_from_paths(
        repo2,
        [a_py, b_py],
        lambda p, _c: extracted.append(Path(p).name) or [],
    )
    assert sync_res == {
        "skipped": 0,
        "updated": 1,
        "deleted": 0,
        "incomplete_oversized": 1,
        "incomplete_unreadable": 0,
        "complete": 0,
    }
    assert extracted == ["beta.py"]


def test_project_config_change_invalidates_warm_prepare_cache(tmp_path: Path, monkeypatch) -> None:
    """Modifying a project config file (pyproject.toml) invalidates the warm prepare cache."""
    _make_sample_repo(tmp_path)
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[project]\nname = 'sample'\n", encoding="utf-8")

    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )

    build_calls = 0
    orig_build = repo_map.build_repo_map

    def spy_build(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", spy_build)

    pyproject.write_text("[project]\nname = 'sample-v2'\n", encoding="utf-8")
    st = pyproject.stat()
    os.utime(pyproject, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert build_calls >= 1


def test_sync_graph_edges_maintains_file_stats_with_ctime(tmp_path: Path) -> None:
    """sync_graph_edges() populates file_stats including ctime_ns for disk-backed files."""
    f1 = tmp_path / "x.py"
    f1.write_text("import y\n", encoding="utf-8")

    sync_graph_edges(tmp_path, {str(f1): f1.read_bytes()}, lambda _p, _c: [("y", "import")])
    conn = sqlite3.connect(str(tmp_path / GRAPH_SYNC_REL_PATH))
    try:
        rows = conn.execute("SELECT path, mtime_ns, ctime_ns, size FROM file_stats").fetchall()
        assert len(rows) == 1
        st = f1.lstat()
        assert rows[0] == (str(f1), int(st.st_mtime_ns), int(st.st_ctime_ns), int(st.st_size))
    finally:
        conn.close()


def test_oversized_existing_file_prunes_stale_graph_rows_and_marks_incomplete(
    tmp_path: Path, monkeypatch
) -> None:
    """Sol #1/#4: existing file growing past max_bytes deletes stale rows and sets complete=0."""
    f1 = tmp_path / "m1.py"
    f1.write_text("import m2\n", encoding="utf-8")
    monkeypatch.setattr(repo_map, "_max_parse_bytes", lambda: 64)

    res1 = sync_graph_edges_from_paths(tmp_path, [f1], lambda _p, _c: [("m2", "import")])
    assert res1["complete"] == 1
    assert res1["incomplete_oversized"] == 0

    f1.write_text("import m2\n" + ("# pad\n" * 20), encoding="utf-8")
    res2 = sync_graph_edges_from_paths(tmp_path, [f1], lambda _p, _c: [("m2", "import")])
    assert res2 == {
        "skipped": 0,
        "updated": 0,
        "deleted": 0,
        "incomplete_oversized": 1,
        "incomplete_unreadable": 0,
        "complete": 0,
    }
    conn = sqlite3.connect(str(tmp_path / GRAPH_SYNC_REL_PATH))
    try:
        assert conn.execute("SELECT * FROM edges").fetchall() == []
        assert conn.execute("SELECT * FROM files").fetchall() == []
        assert conn.execute("SELECT * FROM file_stats").fetchall() == []
    finally:
        conn.close()


def test_cold_save_requires_pre_build_stats_and_detects_max_parse_bytes_change(
    tmp_path: Path, monkeypatch
) -> None:
    """Daybreak #1 + Sol #2/#6/#7: cold save requires pre_build_stats; max_parse_bytes invalidates."""
    _make_sample_repo(tmp_path)
    rm = repo_map.build_repo_map(
        str(tmp_path), max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT
    )
    prepare_service._save_warm_prepare_cache(
        str(tmp_path),
        repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        rm,
        {},
        None,
        None,
        pre_build_stats=None,
    )
    assert not (tmp_path / prepare_service._PREPARE_CACHE_REL_PATH).exists()

    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert (tmp_path / prepare_service._PREPARE_CACHE_REL_PATH).exists()

    monkeypatch.setattr(repo_map, "_max_parse_bytes", lambda: 123456)
    loaded, _, _, _ = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert loaded is None


def test_graph_sync_refreshes_on_context_digest_and_rejects_incomplete_floor_reuse(
    tmp_path: Path, monkeypatch
) -> None:
    """Sol #3/#4/#5: context_digest refreshes edges; incomplete sync skips floor reuse; scan meta."""
    a_py, b_py, _c_py = _make_sample_repo(tmp_path)
    r1 = sync_graph_edges_from_paths(
        tmp_path, [a_py, b_py], lambda _p, _c: [("old", "import")], context_digest="d1"
    )
    assert r1["updated"] == 2
    r2 = sync_graph_edges_from_paths(
        tmp_path, [a_py, b_py], lambda _p, _c: [("new", "import")], context_digest="d1"
    )
    assert r2["skipped"] == 2 and r2["updated"] == 0
    r3 = sync_graph_edges_from_paths(
        tmp_path, [a_py, b_py], lambda _p, _c: [("new", "import")], context_digest="d2"
    )
    assert r3["updated"] == 2 and r3["complete"] == 1

    # Sol #5: mismatching scanned_files in cached scan_limit bypasses fast return
    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    (tmp_path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("x = 1\n", encoding="utf-8")
    warm_rm, _floors, _meta, cache_dirty = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert warm_rm is not None
    assert cache_dirty is True

    # Sol #4: complete=0 prevents reusing cached blast_radius_floor
    floor_calls = 0
    orig_floor = prepare_service._build_prepare_blast_radius_floor

    def spy_floor(**kwargs):
        nonlocal floor_calls
        floor_calls += 1
        return orig_floor(**kwargs)

    monkeypatch.setattr(prepare_service, "_build_prepare_blast_radius_floor", spy_floor)
    monkeypatch.setattr(
        "tensor_grep.cli.symbol_graph_index.sync_incremental_ego_subgraph_from_paths",
        lambda *a, **kw: {
            "nodes": [],
            "edges": [],
            "sync": {"updated": 0, "deleted": 0, "complete": 0},
        },
    )
    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert floor_calls == 1


def test_interrupted_context_digest_refresh_not_committed(tmp_path: Path) -> None:
    """Sol #18: deadline-interrupted context_digest refresh does not commit new digest."""
    a_py, b_py, _c_py = _make_sample_repo(tmp_path)
    r1 = sync_graph_edges_from_paths(
        tmp_path, [a_py, b_py], lambda _p, _c: [("old", "import")], context_digest="d1"
    )
    assert r1["complete"] == 1

    r_interrupted = sync_graph_edges_from_paths(
        tmp_path,
        [a_py, b_py],
        lambda _p, _c: [("new", "import")],
        deadline_monotonic=0.0,
        context_digest="d2",
    )
    assert r_interrupted["complete"] == 0
    assert r_interrupted["updated"] == 0

    conn = sqlite3.connect(str(tmp_path / GRAPH_SYNC_REL_PATH))
    try:
        row = conn.execute("SELECT value FROM metadata WHERE key = 'context_digest'").fetchone()
        assert row == ("d1",)
    finally:
        conn.close()

    r_resumed = sync_graph_edges_from_paths(
        tmp_path, [a_py, b_py], lambda _p, _c: [("new", "import")], context_digest="d2"
    )
    assert r_resumed["updated"] == 2
    assert r_resumed["complete"] == 1
    conn = sqlite3.connect(str(tmp_path / GRAPH_SYNC_REL_PATH))
    try:
        row = conn.execute("SELECT value FROM metadata WHERE key = 'context_digest'").fetchone()
        assert row == ("d2",)
    finally:
        conn.close()


def test_oserror_read_invalidates_stale_graph_rows_and_sets_incomplete(
    tmp_path: Path, monkeypatch
) -> None:
    """Sol #19: OSError reading a dirty file tracks incomplete_unreadable and prunes stale rows."""
    f1 = tmp_path / "m1.py"
    f1.write_text("import m2\n", encoding="utf-8")

    res1 = sync_graph_edges_from_paths(tmp_path, [f1], lambda _p, _c: [("m2", "import")])
    assert res1["complete"] == 1
    assert res1["incomplete_unreadable"] == 0

    f1.write_text("import m3\n", encoding="utf-8")
    st = f1.stat()
    os.utime(f1, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    from tensor_grep.cli import incremental_graph_sync as igs

    orig_read_confined = igs.read_confined

    def _raise_oserror(root, target, limit):
        if Path(target) == f1:
            raise OSError("simulated unreadable file")
        return orig_read_confined(root, target, limit)

    monkeypatch.setattr(igs, "read_confined", _raise_oserror)
    res2 = sync_graph_edges_from_paths(tmp_path, [f1], lambda _p, _c: [("m3", "import")])
    assert res2 == {
        "skipped": 0,
        "updated": 0,
        "deleted": 0,
        "incomplete_oversized": 0,
        "incomplete_unreadable": 1,
        "complete": 0,
    }
    conn = sqlite3.connect(str(tmp_path / GRAPH_SYNC_REL_PATH))
    try:
        assert conn.execute("SELECT * FROM edges").fetchall() == []
        assert conn.execute("SELECT * FROM files").fetchall() == []
        assert conn.execute("SELECT * FROM file_stats").fetchall() == []
    finally:
        conn.close()


def test_possibly_truncated_map_disables_cached_blast_radius_floor_reuse(
    tmp_path: Path, monkeypatch
) -> None:
    """Sol #20: rm.possibly_truncated=True disables cached blast_radius_floor reuse."""
    _make_sample_repo(tmp_path)
    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )

    orig_load = prepare_service._load_warm_prepare_cache

    def _load_truncated(*args, **kwargs):
        warm_rm, floors, meta, dirty = orig_load(*args, **kwargs)
        assert warm_rm is not None
        warm_rm = dict(warm_rm)
        warm_rm["scan_limit"] = {
            **dict(warm_rm.get("scan_limit") or {}),
            "possibly_truncated": True,
        }
        return warm_rm, floors, meta, dirty

    floor_calls = 0
    orig_floor = prepare_service._build_prepare_blast_radius_floor

    def spy_floor(**kwargs):
        nonlocal floor_calls
        floor_calls += 1
        return orig_floor(**kwargs)

    monkeypatch.setattr(prepare_service, "_load_warm_prepare_cache", _load_truncated)
    monkeypatch.setattr(prepare_service, "_build_prepare_blast_radius_floor", spy_floor)
    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert floor_calls == 1


def test_cold_prepare_persists_complete_rm_even_if_floor_hits_deadline(
    tmp_path: Path, monkeypatch
) -> None:
    """Complete rm is saved to .tg_cache even when blast_radius_floor expires the deadline."""
    _make_sample_repo(tmp_path)

    def _expired_floor(**_kwargs):
        return (
            {
                "symbol": "compute_invoice_total",
                "callers_count": 0,
                "top_callers": [],
                "source": "supplementary_blast_radius",
                "graph_trust_summary": {},
                "resolution_gaps": [],
                "possibly_incomplete": True,
            },
            True,
        )

    monkeypatch.setattr(prepare_service, "_build_prepare_blast_radius_floor", _expired_floor)
    payload = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert payload.get("partial") is True
    assert (tmp_path / prepare_service._PREPARE_CACHE_REL_PATH).exists()


def _make_larger_ranked_repo(root: Path, count: int = 72) -> tuple[Path, Path]:
    (root / ".git").mkdir()
    src = root / "src"
    tests = root / "tests"
    src.mkdir()
    tests.mkdir()
    for idx in range(count):
        (src / f"mod_{idx:03d}.py").write_text(
            f"def item_fn_{idx:03d}(x: int) -> int:\n    return x + {idx}\n",
            encoding="utf-8",
        )
    hub = src / "mod_010.py"
    hub.write_text(
        "def compute_invoice_total(items):\n    return sum(items)\n",
        encoding="utf-8",
    )
    caller = src / "mod_011.py"
    caller.write_text(
        "from src.mod_010 import compute_invoice_total\n\n"
        "def run_billing(items):\n"
        "    return compute_invoice_total(items)\n",
        encoding="utf-8",
    )
    (tests / "test_mod_010.py").write_text(
        "from src.mod_010 import compute_invoice_total\n\n"
        "def test_invoice():\n"
        "    assert compute_invoice_total([1, 2]) == 3\n",
        encoding="utf-8",
    )
    return hub, caller


def test_warm_prepare_manifest_fastpath_skips_parse_and_preserves_ranking_parity(
    tmp_path: Path, monkeypatch
) -> None:
    """Warm prepare with ready manifest skips AST parses + redundant Merkle walks with parity."""
    from tensor_grep.cli import unified_cache

    _make_larger_ranked_repo(tmp_path, count=72)

    cold = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    manifest = unified_cache.load_unified_manifest(tmp_path)
    assert manifest is not None
    assert manifest["views"]["prepare_v1"]["ready"] is True
    assert (tmp_path / ".tg_cache" / "prepare_v1" / "capsules_v1.json").is_file()

    parse_calls: list[str] = []
    merkle_walk_calls = 0
    orig_parse = repo_map._imports_and_symbols_for_path
    orig_merkle = unified_cache.resolve_prepare_merkle_contract

    def spy_parse(path: Path, *args, **kwargs):
        parse_calls.append(str(path))
        return orig_parse(path, *args, **kwargs)

    def spy_merkle(*args, **kwargs):
        nonlocal merkle_walk_calls
        merkle_walk_calls += 1
        return orig_merkle(*args, **kwargs)

    monkeypatch.setattr(repo_map, "_imports_and_symbols_for_path", spy_parse)
    monkeypatch.setattr(unified_cache, "resolve_prepare_merkle_contract", spy_merkle)

    warm = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert parse_calls == []
    assert merkle_walk_calls == 0
    assert warm["primary_target"] == cold["primary_target"]
    assert warm["alternative_targets"] == cold["alternative_targets"]
    assert warm["confidence"] == cold["confidence"]
    assert warm["blast_radius_floor"]["top_callers"] == cold["blast_radius_floor"]["top_callers"]


def test_warm_prepare_capsules_cache_invalidates_on_file_edit_and_tamper(
    tmp_path: Path, monkeypatch
) -> None:
    """File edits or tampered capsules_v1.json MAC invalidate warm capsule reuse cleanly."""
    hub, _caller = _make_larger_ranked_repo(tmp_path, count=72)
    cold = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert cold["primary_target"]["symbol"] == "compute_invoice_total"

    capsules_path = tmp_path / ".tg_cache" / "prepare_v1" / "capsules_v1.json"
    envelope = json.loads(capsules_path.read_text(encoding="utf-8"))
    envelope["mac"] = "0" * 64
    capsules_path.write_text(json.dumps(envelope), encoding="utf-8")

    rebuilt_calls = 0
    from tensor_grep.cli import agent_capsule

    orig_from_map = agent_capsule.build_agent_capsule_from_map

    def spy_from_map(*args, **kwargs):
        nonlocal rebuilt_calls
        rebuilt_calls += 1
        return orig_from_map(*args, **kwargs)

    monkeypatch.setattr(agent_capsule, "build_agent_capsule_from_map", spy_from_map)

    after_tamper = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    assert rebuilt_calls == 1
    assert after_tamper["primary_target"] == cold["primary_target"]

    # Edit hub to rename the symbol -> Merkle root changes and invalidates cached capsule.
    hub.write_text(
        "def compute_invoice_total_v2(items):\n    return sum(items)\n",
        encoding="utf-8",
    )
    st = hub.stat()
    os.utime(hub, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    rebuilt_calls = 0
    after_edit = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total_v2",
        claim=False,
    )
    assert rebuilt_calls == 1
    assert after_edit["primary_target"]["symbol"] == "compute_invoice_total_v2"


def test_prepare_capsule_cache_keys_on_context_pack_config(tmp_path: Path) -> None:
    """capsules_v1 hits on matching capsule_config and misses on any config mismatch."""
    from tensor_grep.cli import prepare_larger

    _make_larger_ranked_repo(tmp_path, count=72)
    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    warm_rm, _floors, warm_meta, dirty = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert warm_rm is not None and not dirty

    builds = 0

    def _build_stub(tag: str) -> dict:
        nonlocal builds
        builds += 1
        return {
            "version": 1,
            "schema_version": 1,
            "routing_reason": "agent-context-capsule",
            "path": str(tmp_path),
            "query": "compute_invoice_total",
            "primary_target": {"symbol": tag},
            "confidence": {"overall": 0.9},
            "validation_plan": [],
        }

    cfg_a = prepare_larger.build_prepare_capsule_config(
        max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        lazy_larger=False,
        max_parse_bytes=repo_map._max_parse_bytes(),
        lsp_confidence_boost=False,
        outbound_deps=False,
        inline_callers=False,
        rescue_call_site_evidence=True,
    )
    r1 = prepare_larger.resolve_warm_prepare_capsule(
        input_path=str(tmp_path),
        query="compute_invoice_total",
        max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        rm=warm_rm,
        cached_file_meta=warm_meta,
        can_use_warm_cache=True,
        warm_hit=True,
        cache_dirty=False,
        deadline_monotonic=None,
        capsule_config=cfg_a,
        build_capsule_fn=lambda: _build_stub("cfg_a"),
    )
    assert builds == 1
    assert r1["primary_target"]["symbol"] == "cfg_a"

    # Matching config hits cache
    r2 = prepare_larger.resolve_warm_prepare_capsule(
        input_path=str(tmp_path),
        query="compute_invoice_total",
        max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        rm=warm_rm,
        cached_file_meta=warm_meta,
        can_use_warm_cache=True,
        warm_hit=True,
        cache_dirty=False,
        deadline_monotonic=None,
        capsule_config=cfg_a,
        build_capsule_fn=lambda: _build_stub("should_not_run"),
    )
    assert builds == 1
    assert r2["primary_target"]["symbol"] == "cfg_a"

    # Changing max_files, token_budget, include_git_history, or rescue_call_site_evidence misses
    for diff_cfg in (
        {**cfg_a, "max_files": 5},
        {**cfg_a, "token_budget": 2400},
        {**cfg_a, "include_git_history": True},
        {**cfg_a, "rescue_call_site_evidence": False},
    ):
        res = prepare_larger.resolve_warm_prepare_capsule(
            input_path=str(tmp_path),
            query="compute_invoice_total",
            max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
            rm=warm_rm,
            cached_file_meta=warm_meta,
            can_use_warm_cache=True,
            warm_hit=True,
            cache_dirty=False,
            deadline_monotonic=None,
            capsule_config=diff_cfg,
            build_capsule_fn=lambda: _build_stub("diff"),
        )
        assert res["primary_target"]["symbol"] == "diff"
    assert builds == 5


def test_same_size_restored_mtime_edit_invalidates_prepare_and_capsules_without_monkeypatch(
    tmp_path: Path,
) -> None:
    """Real same-size edit + restored mtime_ns is detected in prepare, merkle_root, and capsules."""
    from tensor_grep.cli import unified_cache

    _a_py, _b_py, c_py = _make_sample_repo(tmp_path)
    orig_text = "def compute_alpha(items):\n    return len(items)\n"
    new_text = "def compute_omega(items):\n    return sum(items)\n"
    assert len(orig_text) == len(new_text)
    c_py.write_text(orig_text, encoding="utf-8")
    orig_st = c_py.stat()

    cold = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_alpha",
        claim=False,
    )
    assert cold["primary_target"]["symbol"] == "compute_alpha"
    m1 = unified_cache.load_unified_manifest(tmp_path)
    assert m1 is not None

    # Same-size edit with restored mtime_ns (no monkeypatch!)
    c_py.write_text(new_text, encoding="utf-8")
    os.utime(c_py, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    # Same query no longer finds compute_alpha in c_py, and new query finds compute_omega
    after_same_query = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_alpha",
        claim=False,
    )
    assert after_same_query["primary_target"]["symbol"] != "compute_alpha"
    m2 = unified_cache.load_unified_manifest(tmp_path)
    assert m2 is not None
    assert m2["merkle_root"] != m1["merkle_root"]

    after_new_query = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_omega",
        claim=False,
    )
    assert after_new_query["primary_target"]["symbol"] == "compute_omega"


def test_hydrated_queries_not_marked_when_zero_paths_parsed(tmp_path: Path, monkeypatch) -> None:
    """hydrated_queries must not record a query if 0 paths were parsed."""
    from tensor_grep.cli import prepare_larger

    _make_larger_ranked_repo(tmp_path, count=72)
    # Build initial lazy map cleanly
    res = prepare_larger.build_larger_lazy_repo_map(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, "compute_invoice_total", None
    )
    assert res is not None
    rm, file_meta, _pre = res
    assert rm["hydrated_queries"] == ["compute_invoice_total"]

    # Force _expand_larger_ego_files to parse 0 paths on a new query -> must NOT mark hydrated
    monkeypatch.setattr(
        prepare_larger,
        "_expand_larger_ego_files",
        lambda **_kw: ([], [], [], {}, {}),
    )
    hydrated = prepare_larger.hydrate_warm_larger_repo_map(
        str(tmp_path), rm, file_meta, "mod_055", None
    )
    assert hydrated is not None
    updated_rm, _updated_meta, dirty = hydrated
    assert dirty is False
    assert "mod_055" not in updated_rm["hydrated_queries"]

    # Also test build_larger_lazy_repo_map with 0 parsed paths -> hydrated_queries is empty
    res_empty = prepare_larger.build_larger_lazy_repo_map(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, "compute_invoice_total", None
    )
    assert res_empty is not None
    assert res_empty[0]["hydrated_queries"] == []


def test_request_graph_memo_isolated_across_async_tasks_and_receipts(tmp_path: Path) -> None:
    """request_graph_memo isolates concurrent async tasks and disables memo when receipts active."""
    import asyncio

    from tensor_grep.cli.repo_map_cache import get_request_graph_memo, request_graph_memo
    from tensor_grep.cli.symbols_cache import collect_content_receipts

    async def _run_async() -> None:
        with request_graph_memo() as parent_memo:
            assert parent_memo is not None
            parent_memo["git_cochanges"][("root", "a")] = {"from_parent"}

            # Active receipts inside outer request_graph_memo must disable get_request_graph_memo
            with collect_content_receipts():
                assert get_request_graph_memo() is None
                with request_graph_memo() as inner_memo:
                    assert inner_memo is None
            assert get_request_graph_memo() is parent_memo

            async def _child(tag: str) -> set[str]:
                # Inherited ContextVar from parent task must NOT leak parent's mutable dict
                assert get_request_graph_memo() is None
                with request_graph_memo() as child_memo:
                    assert child_memo is not None
                    assert child_memo is not parent_memo
                    assert ("root", "a") not in child_memo["git_cochanges"]
                    child_memo["git_cochanges"][("root", "a")] = {tag}
                    await asyncio.sleep(0.01)
                    return set(child_memo["git_cochanges"][("root", "a")])

            r1, r2 = await asyncio.gather(_child("t1"), _child("t2"))
            assert r1 == {"t1"}
            assert r2 == {"t2"}
            assert parent_memo["git_cochanges"][("root", "a")] == {"from_parent"}

    asyncio.run(_run_async())


def test_resolved_path_str_clears_across_prepare_when_symlink_retargeted(tmp_path: Path) -> None:
    """Retargeting a symlink/junction between prepare requests never serves stale path resolution."""
    import pytest

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "mod.py").write_text("def fn_a(): return 1\n", encoding="utf-8")
    (dir_b / "mod.py").write_text("def fn_b(): return 2\n", encoding="utf-8")

    link = tmp_path / "link_repo"
    try:
        link.symlink_to(dir_a, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")

    res_a = prepare_service._build_prepare_payload(path=str(link), query="fn_a", claim=False)
    assert res_a["primary_target"]["symbol"] == "fn_a"
    assert (
        Path(repo_map._resolved_path_str(str(link / "mod.py"))).resolve()
        == (dir_a / "mod.py").resolve()
    )

    # Retarget symlink to dir_b and run prepare on the SAME link_repo -> must see dir_b, NOT dir_a
    link.unlink()
    link.symlink_to(dir_b, target_is_directory=True)
    res_b = prepare_service._build_prepare_payload(path=str(link), query="fn_b", claim=False)
    assert res_b["primary_target"]["symbol"] == "fn_b"
    res_b_for_a = prepare_service._build_prepare_payload(path=str(link), query="fn_a", claim=False)
    assert res_b_for_a["primary_target"]["symbol"] != "fn_a"

    assert (
        Path(repo_map._resolved_path_str(str(link / "mod.py"))).resolve()
        == (dir_b / "mod.py").resolve()
    )


def test_hydrate_warm_larger_does_not_mark_already_parsed_seed_query(
    tmp_path: Path, monkeypatch
) -> None:
    """When all seed_files are already in parsed_files, zero-parse hydration must not mark hydrated_queries."""
    from tensor_grep.cli import prepare_larger

    hub, _caller = _make_larger_ranked_repo(tmp_path, count=72)
    res = prepare_larger.build_larger_lazy_repo_map(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, "compute_invoice_total", None
    )
    assert res is not None
    rm, file_meta, _pre = res
    assert str(hub) in rm["parsed_files"]

    monkeypatch.setattr(
        prepare_larger,
        "_seed_larger_candidates",
        lambda *_a, **_kw: ([hub], True),
    )
    hydrated = prepare_larger.hydrate_warm_larger_repo_map(
        str(tmp_path), rm, file_meta, "brand_new_zero_parse_query", None
    )
    assert hydrated is not None
    updated_rm, _updated_meta, dirty = hydrated
    assert dirty is False
    assert "brand new zero parse query" not in updated_rm["hydrated_queries"]
    assert "brand_new_zero_parse_query" not in updated_rm["hydrated_queries"]


def test_prepare_larger_rejects_unknown_view_and_malformed_capsules(tmp_path: Path) -> None:
    """Unknown view_name or malformed prepare capsules are rejected on both save and load."""
    from tensor_grep.cli import prepare_larger

    _make_larger_ranked_repo(tmp_path, count=72)
    prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_invoice_total",
        claim=False,
    )
    warm_rm, _floors, warm_meta, dirty = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert warm_rm is not None and not dirty

    valid_prepare = {
        "version": 1,
        "schema_version": 1,
        "routing_reason": "agent-context-capsule",
        "path": str(tmp_path),
        "query": "compute_invoice_total",
        "primary_target": {"symbol": "compute_invoice_total"},
        "confidence": {"overall": 0.9},
        "validation_plan": [],
    }
    assert prepare_larger._is_valid_cached_capsule(
        "prepare_v1", valid_prepare, query="compute_invoice_total"
    )
    assert not prepare_larger._is_valid_cached_capsule(
        "unknown_view", valid_prepare, query="compute_invoice_total"
    )
    missing_schema = {k: v for k, v in valid_prepare.items() if k != "schema_version"}
    missing_routing = {k: v for k, v in valid_prepare.items() if k != "routing_reason"}
    assert not prepare_larger._is_valid_cached_capsule(
        "prepare_v1", missing_schema, query="compute_invoice_total"
    )
    assert not prepare_larger._is_valid_cached_capsule(
        "prepare_v1", missing_routing, query="compute_invoice_total"
    )

    unknown_rel = Path(".tg_cache") / "unknown_v1" / "capsules_v1.json"
    out_unknown = prepare_larger.resolve_warm_prepare_capsule(
        input_path=str(tmp_path),
        query="compute_invoice_total",
        max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        rm=warm_rm,
        cached_file_meta=warm_meta,
        can_use_warm_cache=True,
        warm_hit=True,
        cache_dirty=False,
        deadline_monotonic=None,
        view_name="unknown_v1",
        capsules_rel_path=unknown_rel,
        build_capsule_fn=lambda: dict(valid_prepare),
    )
    assert out_unknown == valid_prepare
    assert not (tmp_path / unknown_rel).exists()

    malformed_rel = Path(".tg_cache") / "prepare_v1" / "malformed_capsules_v1.json"
    out_malformed = prepare_larger.resolve_warm_prepare_capsule(
        input_path=str(tmp_path),
        query="compute_invoice_total",
        max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        rm=warm_rm,
        cached_file_meta=warm_meta,
        can_use_warm_cache=True,
        warm_hit=True,
        cache_dirty=False,
        deadline_monotonic=None,
        view_name="prepare_v1",
        capsules_rel_path=malformed_rel,
        build_capsule_fn=lambda: dict(missing_schema),
    )
    assert out_malformed == missing_schema
    assert not (tmp_path / malformed_rel).exists()

    # Even if a validly-signed capsules_v1.json contains a malformed entry, load rejects it.
    ctx = prepare_service._prepare_cache_context(str(tmp_path))
    assert ctx is not None
    root, _cache_root, signing_key = ctx
    from tensor_grep.cli.unified_cache import build_source_address_contract_from_meta

    contract = build_source_address_contract_from_meta(root, warm_meta)
    assert contract is not None
    norm_cfg = prepare_larger._normalize_capsule_config(
        "prepare_v1", "compute_invoice_total", repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    entry_key = prepare_larger._capsule_entry_key(norm_cfg)
    payload_json = json.dumps(
        {
            "version": 1,
            "view_name": "prepare_v1",
            "artifact_rel_path": malformed_rel.as_posix(),
            "merkle_root": contract[0],
            "scope": str(root),
            "max_repo_files": repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
            "capsules": {entry_key: {"config": norm_cfg, "capsule": missing_routing}},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    signed_env = json.dumps({
        "payload": payload_json,
        "mac": prepare_larger._sign_capsules(
            signing_key,
            payload_json,
            view_name="prepare_v1",
            capsules_rel_path=malformed_rel,
        ),
    })
    (tmp_path / malformed_rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / malformed_rel).write_text(signed_env, encoding="utf-8")
    rebuilt = prepare_larger.resolve_warm_prepare_capsule(
        input_path=str(tmp_path),
        query="compute_invoice_total",
        max_repo_files=repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT,
        rm=warm_rm,
        cached_file_meta=warm_meta,
        can_use_warm_cache=True,
        warm_hit=True,
        cache_dirty=False,
        deadline_monotonic=None,
        view_name="prepare_v1",
        capsules_rel_path=malformed_rel,
        build_capsule_fn=lambda: dict(valid_prepare),
    )
    assert rebuilt == valid_prepare


def test_windows_missing_changetime_fails_closed_without_ctime_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    """When Windows ChangeTime APIs return None, prepare re-hashes and Merkle hashes file bytes."""
    import pytest

    from tensor_grep.cli import unified_cache

    if os.name != "nt":
        pytest.skip("Windows ChangeTime fail-closed test requires os.name == 'nt'")

    _a_py, _b_py, c_py = _make_sample_repo(tmp_path)
    orig_text = "def compute_alpha(items):\n    return len(items)\n"
    new_text = "def compute_omega(items):\n    return sum(items)\n"
    assert len(orig_text) == len(new_text)
    c_py.write_text(orig_text, encoding="utf-8")
    orig_st = c_py.stat()

    monkeypatch.setattr(unified_cache, "_windows_change_time_ns_from_handle", lambda _h: None)
    monkeypatch.setattr(unified_cache, "_windows_change_time_ns_for_path", lambda _p: None)

    cold = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_alpha",
        claim=False,
    )
    assert cold["primary_target"]["symbol"] == "compute_alpha"
    m1_root, _m1_addr = unified_cache.build_source_address_contract(tmp_path, [c_py], strict=True)

    # Even with NO edit, unavailable ChangeTime must NOT trust warm stat metadata without re-hashing
    _warm_rm, _floors, _meta, clean_dirty = prepare_service._load_warm_prepare_cache(
        str(tmp_path), repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT, None
    )
    assert clean_dirty is True

    # Same-size edit with restored mtime_ns (ChangeTime API still returning None) -> must detect!
    c_py.write_text(new_text, encoding="utf-8")
    os.utime(c_py, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))

    m2_root, _m2_addr = unified_cache.build_source_address_contract(tmp_path, [c_py], strict=True)
    assert m2_root != m1_root

    after_edit = prepare_service._build_prepare_payload(
        path=str(tmp_path),
        query="compute_omega",
        claim=False,
    )
    assert after_edit["primary_target"]["symbol"] == "compute_omega"
