"""Unit and scale regression tests for MCP snapshot path remapping."""

from __future__ import annotations

import os
import time
from pathlib import Path

from tensor_grep.cli.mcp_ruleset_snapshot import (
    _ConfinedMcpSnapshot,
    _remap_embedded_snapshot_paths,
)
from tensor_grep.cli.mcp_snapshot_support import remap_mcp_snapshot_payload


def test_remap_mcp_snapshot_payload_scales_linearly_for_large_repo_maps(tmp_path: Path) -> None:
    snap = tmp_path / "tensor-grep-mcp-scan-scale"
    pub = tmp_path / "public_repo"
    path_map = {str(snap): str(pub)}
    for idx in range(2500):
        rel = Path(f"pkg_{idx // 50}") / f"mod_{idx}.py"
        path_map[str(snap / rel)] = str(pub / rel)
    snapshot = _ConfinedMcpSnapshot(scan_path=snap, path_map=path_map, is_directory=True)

    sample_a = str(snap / "pkg_0" / "mod_0.py")
    sample_b = str(snap / "pkg_1" / "mod_55.py")
    if os.name == "nt":
        embedded_a = f"{sample_a.upper()}:42 failed under {str(snap).swapcase()}"
    else:
        embedded_a = f"{sample_a}:42 failed under {snap}"
    embedded_b = f"{sample_b.replace(chr(92), '/')}#L10"

    payload: dict[str, object] = {
        "path": str(snap),
        "files": [str(snap / f"pkg_{idx // 50}" / f"mod_{idx}.py") for idx in range(2500)],
        "symbols": [
            {
                "name": f"sym_{idx}",
                "kind": "function",
                "file": str(snap / f"pkg_{(idx % 2500) // 50}" / f"mod_{idx % 2500}.py"),
            }
            for idx in range(20_000)
        ],
        "notes": [embedded_a, embedded_b, "plain_identifier"] * 500,
    }

    started = time.perf_counter()
    remapped = remap_mcp_snapshot_payload(payload, snapshot)
    elapsed = time.perf_counter() - started

    assert elapsed < 5.0, f"remap_mcp_snapshot_payload took {elapsed:.2f}s (expected < 5s)"
    assert remapped["path"] == str(pub)
    files = remapped["files"]
    assert isinstance(files, list)
    assert files[0] == str(pub / "pkg_0" / "mod_0.py")
    assert files[-1] == str(pub / "pkg_49" / "mod_2499.py")
    notes = remapped["notes"]
    assert isinstance(notes, list)
    assert f"{pub / 'pkg_0' / 'mod_0.py'}:42" in str(notes[0])
    assert str(pub) in str(notes[0])
    assert "tensor-grep-mcp-scan-" not in str(notes[0]).lower()
    assert notes[1] == f"{pub / 'pkg_1' / 'mod_55.py'}#L10"
    assert notes[2] == "plain_identifier"


def test_remap_embedded_snapshot_paths_edge_cases(tmp_path: Path) -> None:
    snap_short = tmp_path / "snap"
    snap_long = tmp_path / "snap_long"
    pub_short = tmp_path / "pub"
    pub_long = tmp_path / "pub_long"
    normalized_map = {
        str(snap_short): str(pub_short),
        str(snap_short / "my folder" / "my file.py"): str(pub_short / "my folder" / "my file.py"),
        str(snap_short / "a"): str(pub_short / "a"),
        str(snap_short / "abc" / "x.py"): str(pub_short / "abc" / "x.py"),
        str(snap_long): str(pub_long),
        str(snap_long / "nested.py"): str(pub_long / "nested.py"),
    }

    # Overlapping root names (/snap vs /snap_long) and spaces in filenames.
    text = (
        f"İstanbul {snap_long / 'nested.py'} and "
        f"{snap_short / 'my folder' / 'my file.py'}:19 and "
        f"{snap_short / 'abc' / 'other.py'}"
    )
    if os.name == "nt":
        text = text.replace(str(snap_long / "nested.py"), str(snap_long / "nested.py").upper())
    remapped = _remap_embedded_snapshot_paths(text, normalized_map)
    assert remapped.startswith("İstanbul ")
    assert str(pub_long / "nested.py") in remapped
    assert f"{pub_short / 'my folder' / 'my file.py'}:19" in remapped
    # Unmapped intermediate directory `abc` falls back to shorter prefix match `a` before root.
    assert f"{pub_short / 'a'}bc" in remapped

    if os.name != "nt":
        # POSIX remains case-sensitive so mismatched-case paths are not rewritten.
        upper_text = str(snap_long / "nested.py").upper()
        assert _remap_embedded_snapshot_paths(upper_text, normalized_map) == upper_text


def test_remap_search_result_paths_remaps_mixed_case_and_nested_anchors(tmp_path: Path) -> None:
    from tensor_grep.cli.mcp_ruleset_snapshot import remap_search_result_paths
    from tensor_grep.core.result import MatchLine, SearchResult

    snap = tmp_path / "tensor-grep-mcp-scan-sr"
    pub = tmp_path / "public_sr"
    snap_file = str(snap / "src" / "app.py")
    pub_file = str(pub / "src" / "app.py")
    path_map = {str(snap): str(pub), snap_file: pub_file}

    match_file = snap_file.upper() if os.name == "nt" else snap_file
    other_case_file = snap_file.lower() if os.name == "nt" else snap_file
    result = SearchResult(
        matches=[
            MatchLine(
                line_number=7,
                text="def main(): pass",
                file=match_file,
                range={"file": f"{match_file}#L7", "start": 7},
                meta_variables={"TARGET": f"{match_file}:7"},
                container={"origin": f"{str(snap).swapcase() if os.name == 'nt' else snap}"},
            )
        ],
        matched_file_paths=[match_file],
        match_counts_by_file=(
            {match_file: 2, other_case_file: 1}
            if match_file != other_case_file
            else {match_file: 3}
        ),
        total_files=1,
        total_matches=3,
        incomplete_reason=f"partial read in {match_file}",
        fallback_reason=f"fallback from {snap}",
    )

    remapped = remap_search_result_paths(result, path_map)
    assert remapped.matches[0].file == pub_file
    assert remapped.matches[0].range == {"file": f"{pub_file}#L7", "start": 7}
    assert remapped.matches[0].meta_variables == {"TARGET": f"{pub_file}:7"}
    assert remapped.matches[0].container == {"origin": str(pub)}
    assert remapped.matched_file_paths == [pub_file]
    assert remapped.match_counts_by_file == {pub_file: 3}
    assert remapped.incomplete_reason == f"partial read in {pub_file}"
    assert remapped.fallback_reason == f"fallback from {pub}"


def test_remap_mcp_snapshot_payload_handles_relative_paths_when_cwd_in_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    snap = tmp_path / "tensor-grep-mcp-scan-cwd"
    pub = tmp_path / "public_cwd"
    snap.mkdir()
    (snap / "file.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(snap)

    snapshot = _ConfinedMcpSnapshot(
        scan_path=snap,
        path_map={
            str(snap): str(pub),
            str(snap / "file.py"): str(pub / "file.py"),
        },
        is_directory=True,
    )
    payload: dict[str, object] = {
        "exact": "file.py",
        "hash_anchor": "file.py#L10",
        "colon_anchor": "file.py:42",
        "unmapped_descendant": "sub/missing.py",
        "plain_symbol": "function",
        "plain_label": "foo:bar",
    }

    remapped = remap_mcp_snapshot_payload(payload, snapshot)
    assert remapped["exact"] == str(pub / "file.py")
    assert remapped["hash_anchor"] == f"{pub / 'file.py'}#L10"
    assert remapped["colon_anchor"] == f"{pub / 'file.py'}:42"
    assert remapped["unmapped_descendant"] == str(pub / "sub" / "missing.py")
    assert remapped["plain_symbol"] == "function"
    assert remapped["plain_label"] == "foo:bar"
