"""Tests for _python_candidate_roots memoization."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map, repo_map_lang_python
from tensor_grep.cli.repo_map_cache import _MTIME_CACHE_CLEAR_REGISTRY


def test_python_candidate_roots_memoization_and_cache_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg = tmp_path / "pkg"
    sub = pkg / "sub"
    sub.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (sub / "__init__.py").write_text("", encoding="utf-8")
    importer = sub / "mod.py"
    importer.write_text("import os\n", encoding="utf-8")

    repo_map._clear_all_source_caches()
    calls = 0
    original_hack_roots = repo_map_lang_python._python_sys_path_hack_roots

    def counting_hack_roots(path: Path, root: Path | str | None) -> tuple[Path, ...]:
        nonlocal calls
        calls += 1
        return original_hack_roots(path, root)

    monkeypatch.setattr(repo_map_lang_python, "_python_sys_path_hack_roots", counting_hack_roots)

    first = repo_map_lang_python._python_candidate_roots(importer, tmp_path)
    second = repo_map_lang_python._python_candidate_roots(importer, tmp_path)

    assert first == second
    assert first is not second
    assert calls == 1
    assert repo_map_lang_python._cached_python_candidate_roots.cache_info().hits >= 1

    assert repo_map_lang_python._cached_python_candidate_roots.cache_clear in (
        _MTIME_CACHE_CLEAR_REGISTRY
    )
    repo_map._clear_all_source_caches()
    assert repo_map_lang_python._cached_python_candidate_roots.cache_info().currsize == 0

    third = repo_map_lang_python._python_candidate_roots(importer, tmp_path)
    assert third == first
    assert calls == 2
