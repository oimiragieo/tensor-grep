"""`tg find` on a missing path, and per-file counts when a backend omits them (audit S7)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.backends.stringzilla_backend import StringZillaBackend
from tensor_grep.cli import runtime_paths
from tensor_grep.cli.main import app
from tensor_grep.core.result import MatchLine, SearchResult


@pytest.mark.parametrize("flag", [None, "--json", "--ndjson"])
def test_find_missing_path_is_an_error_exit_2(tmp_path: Path, flag: str | None) -> None:
    missing = str(tmp_path / "missing-folder")
    result = CliRunner().invoke(app, ["find", "needle", missing, *([flag] if flag else [])])
    assert result.exit_code == 2, result.output
    if flag:
        assert json.loads(result.stdout)["error"] == "path_not_found"
    else:
        assert "Path not found" in result.stderr


def test_counts_cover_files_whose_backend_result_has_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_bytes(b"needle\n")

    def fake_search(self: CPUBackend, path: str, *args: object, **kwargs: object) -> SearchResult:
        counts = {path: 1} if path.endswith("a.py") else {}
        return SearchResult(
            matches=[MatchLine(1, "needle", path)],
            matched_file_paths=[path],
            match_counts_by_file=counts,
            total_files=1,
            total_matches=1,
        )

    for backend in (RipgrepBackend, RustCoreBackend, StringZillaBackend):
        monkeypatch.setattr(backend, "is_available", lambda self: False)
    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.setattr(CPUBackend, "search", fake_search)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, ["search", "--cpu", "--json", "need.e", "."])

    assert result.exit_code == 0, result.output
    counts = json.loads(result.stdout)["match_counts_by_file"]
    assert sorted((Path(name).name, count) for name, count in counts.items()) == [
        ("a.py", 1),
        ("b.py", 1),
    ]
