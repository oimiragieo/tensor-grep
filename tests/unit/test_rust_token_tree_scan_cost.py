"""The Rust token-tree scan is linear and honours --deadline."""

import subprocess
import sys
import time

import pytest

from tensor_grep.cli import repo_map, repo_map_lang_rust, repo_map_rust_modules

pytest.importorskip("tree_sitter_rust")


def _project(root, k):
    (root / "a.rs").write_text("pub fn f<T>() {}\n", encoding="utf-8", newline="\n")
    body = "f::< " * k
    (root / "b.rs").write_text(f"fn t() {{ m!({body}); }}\n", encoding="utf-8", newline="\n")
    return root


def _scan_seconds(root, k):
    path = _project(root, k) / "b.rs"
    repo_map_lang_rust._rust_references_and_calls(path, "f")  # parse once
    best = float("inf")
    for _ in range(3):
        started = time.perf_counter()
        repo_map_lang_rust._rust_references_and_calls(path, "f")
        best = min(best, time.perf_counter() - started)
    return best


def test_unmatched_angle_brackets_do_not_blow_up(tmp_path):
    for name in ("small", "large"):
        (tmp_path / name).mkdir()

    small = _scan_seconds(tmp_path / "small", 250)
    large = _scan_seconds(tmp_path / "large", 1000)

    assert large < small * 9, (small, large)  # 4x the input; cubic would be 64x


def test_refs_with_a_deadline_returns_on_a_large_token_tree(tmp_path):
    _project(tmp_path, 8000)
    script = (
        "import sys; from tensor_grep.cli import repo_map; "
        "repo_map.build_symbol_refs('f', sys.argv[1], deadline_seconds=5)"
    )

    subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=True, timeout=60)


def test_expired_deadline_stops_the_scan_inside_one_file(tmp_path, monkeypatch):
    _project(tmp_path, 1000)
    scanned = repo_map._references_and_calls_for_path
    seen = []

    def _after_deadline(*args, **kwargs):
        # The deadline passes while this one file is being scanned.
        monkeypatch.setattr(repo_map_rust_modules, "_monotonic", lambda: float("inf"))
        seen.append(scanned(*args, **kwargs))
        return seen[-1]

    monkeypatch.setattr(repo_map, "_references_and_calls_for_path", _after_deadline)

    result = repo_map.build_symbol_refs("f", tmp_path, deadline_seconds=600)

    assert result["partial"] is True
    assert seen[-1] == ([], [])
