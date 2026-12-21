"""Regression tests for Cycle 13 search, scanner, citation, and MCP audit fixes."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import citations, error_handling, mcp_server
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.io.directory_scanner import DirectoryScanner

runner = CliRunner()


def test_c13_2_ripgrep_counts_parse_null_data_records() -> None:
    backend = RipgrepBackend()
    config = SearchConfig(count=True, null_data=True)
    fake_result = SimpleNamespace(
        returncode=0,
        stdout=b"README.md\x0018\x00other.md\x003\x00",
        stderr=b"",
    )
    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=fake_result
        ) as run,
    ):
        result = backend.search(["README.md", "other.md"], "needle", config=config)

    cmd = run.call_args[0][0]
    assert "-0" in cmd
    assert "--null-data" in cmd
    assert "--color" in cmd and "never" in cmd
    assert result.total_matches == 21
    assert result.total_files == 2
    assert result.matched_file_paths == ["README.md", "other.md"]
    assert result.match_counts_by_file == {"README.md": 18, "other.md": 3}


def test_c13_2_ripgrep_counts_timeout_keeps_only_complete_null_data_records() -> None:
    backend = RipgrepBackend()
    config = SearchConfig(count=True, null_data=True)
    exc = subprocess.TimeoutExpired(
        cmd=["rg"],
        timeout=1.0,
        output=b"README.md\x0018\x00partial.md\x009",
    )
    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", side_effect=exc),
    ):
        result = backend.search(["README.md", "partial.md"], "needle", config=config)

    assert result.result_incomplete is True
    assert result.total_matches == 18
    assert result.matched_file_paths == ["README.md"]
    assert result.match_counts_by_file == {"README.md": 18}


def test_c13_4_ripgrep_files_with_matches_forces_nul_and_never_color() -> None:
    backend = RipgrepBackend()
    config = SearchConfig(files_with_matches=True, null_data=True, crlf=True, color="always")
    fake_result = SimpleNamespace(
        returncode=0,
        stdout=b"first.txt\x00second.txt\x00",
        stderr=b"",
    )
    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=fake_result
        ) as run,
    ):
        result = backend.search(["first.txt", "second.txt"], "needle", config=config)

    cmd = run.call_args[0][0]
    assert "-0" in cmd
    color_idx = cmd.index("--color")
    assert cmd[color_idx + 1] == "never"
    assert result.matched_file_paths == ["first.txt", "second.txt"]
    assert result.total_files == 2


def test_c13_4_ripgrep_files_with_matches_timeout_parses_nul() -> None:
    backend = RipgrepBackend()
    config = SearchConfig(files_with_matches=True, null_data=True, crlf=True, color="always")
    exc = subprocess.TimeoutExpired(
        cmd=["rg"],
        timeout=1.0,
        output=b"first.txt\x00second.t",
    )
    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", side_effect=exc),
    ):
        result = backend.search(["first.txt", "second.txt"], "needle", config=config)

    assert result.result_incomplete is True
    assert result.matched_file_paths == ["first.txt"]


def test_c13_5_citations_refused_with_null_data() -> None:
    with pytest.raises(typer.Exit) as exc_info:
        citations.validate_search_citation_modes(
            citations=True,
            ndjson=False,
            explicit_rg_format=False,
            null_data=True,
        )
    assert exc_info.value.exit_code == 2


def test_c13_6_mcp_tg_query_ast_forwards_citations_and_returns_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sample.py"
    target.write_text("def greet():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    class AstBackend:
        def search(self, file_path: str, pattern: str, config: SearchConfig | None = None):
            return SearchResult(
                matches=[MatchLine(line_number=1, text="def greet():", file=file_path)],
                matched_file_paths=[file_path],
                match_counts_by_file={file_path: 1},
                total_files=1,
                total_matches=1,
                routing_backend="AstBackend",
                routing_reason="ast",
            )

    fake_pipeline = MagicMock()
    fake_pipeline.get_backend.return_value = AstBackend()
    fake_pipeline.selected_backend_name = "AstBackend"
    fake_pipeline.selected_backend_reason = "ast"
    fake_pipeline.selected_gpu_device_ids = []
    fake_pipeline.selected_gpu_chunk_plan_mb = []
    fake_pipeline.fallback_reason = None

    with patch.object(mcp_server, "Pipeline", return_value=fake_pipeline):
        raw = mcp_server.tg_query(
            action="ast",
            pattern="def $NAME(): $$$",
            lang="python",
            path=str(target),
            citations=True,
        )

    payload = json.loads(raw)
    assert set(payload.keys()) == {
        "version",
        "citations",
        "result_incomplete",
        "incomplete_reason",
        "omitted",
    }
    assert payload["version"] == 1
    assert len(payload["citations"]) == 1
    assert payload["citations"][0]["path"] == "sample.py"
    assert payload["citations"][0]["start_line"] == 1


def test_c13_7_directory_scanner_honors_no_hidden_over_hidden(tmp_path: Path) -> None:
    (tmp_path / "visible.txt").write_text("ok\n", encoding="utf-8")
    (tmp_path / ".secret.txt").write_text("hidden\n", encoding="utf-8")

    scanner = DirectoryScanner(SearchConfig(hidden=True, no_hidden=True))
    found = [Path(p).name for p in scanner.walk(str(tmp_path))]

    assert "visible.txt" in found
    assert ".secret.txt" not in found


def test_c13_7_cli_hidden_then_no_hidden_excludes_hidden_files(tmp_path: Path) -> None:
    (tmp_path / "visible.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / ".secret.txt").write_text("needle\n", encoding="utf-8")
    captured_configs: list[SearchConfig] = []

    class FakeBackend:
        def search(self, file_path: str, pattern: str, config: SearchConfig | None = None):
            if config is not None:
                captured_configs.append(config)
            return SearchResult(
                matches=[MatchLine(line_number=1, text="needle", file=file_path)],
                matched_file_paths=[file_path],
                match_counts_by_file={file_path: 1},
                total_files=1,
                total_matches=1,
                routing_backend="CPUBackend",
                routing_reason="fake",
            )

    fake_pipeline = MagicMock()
    fake_pipeline.get_backend.return_value = FakeBackend()
    fake_pipeline.selected_backend_name = "CPUBackend"
    fake_pipeline.selected_backend_reason = "fake"
    fake_pipeline.selected_gpu_device_ids = []
    fake_pipeline.selected_gpu_chunk_plan_mb = []
    fake_pipeline.fallback_reason = None

    with patch("tensor_grep.core.pipeline.Pipeline", return_value=fake_pipeline):
        result = runner.invoke(
            app,
            ["search", "--cpu", "--hidden", "--no-hidden", "--json", "needle", str(tmp_path)],
        )

    assert result.exit_code == 0, result.output
    assert captured_configs
    assert captured_configs[0].hidden is False
    assert captured_configs[0].no_hidden is True
    payload = json.loads(result.stdout)
    matched_names = {Path(m["file"]).name for m in payload.get("matches", [])}
    assert matched_names == {"visible.txt"}


def test_c13_8_directory_scanner_ignore_file_case_insensitive(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("*.LOG\n", encoding="utf-8")
    (tmp_path / "app.log").write_text("x\n", encoding="utf-8")
    (tmp_path / "keep.txt").write_text("x\n", encoding="utf-8")

    custom_ignore = tmp_path / "custom.ignore"
    custom_ignore.write_text("BUILD_OUT.TXT\n", encoding="utf-8")
    (tmp_path / "build_out.txt").write_text("x\n", encoding="utf-8")

    scanner_ci = DirectoryScanner(
        SearchConfig(
            ignore_file=[str(custom_ignore)],
            ignore_file_case_insensitive=True,
        )
    )
    found_ci = [Path(p).name for p in scanner_ci.walk(str(tmp_path))]
    assert "keep.txt" in found_ci
    assert "app.log" not in found_ci
    assert "build_out.txt" not in found_ci

    scanner_override = DirectoryScanner(
        SearchConfig(
            ignore_file=[str(custom_ignore)],
            ignore_file_case_insensitive=True,
            no_ignore_file_case_insensitive=True,
        )
    )
    found_cs = [Path(p).name for p in scanner_override.walk(str(tmp_path))]
    assert "app.log" in found_cs
    assert "build_out.txt" in found_cs


def test_c13_9_read_patterns_from_stdin_dash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(error_handling.sys, "stdin", io.StringIO("alpha\nbeta\n"))
    patterns = error_handling._read_patterns_from_file_list(["-"], json_mode=False)
    assert patterns == ["alpha", "beta"]


def test_c13_9_aggregate_search_reads_patterns_from_stdin(tmp_path: Path) -> None:
    target = tmp_path / "hay.txt"
    target.write_text("alpha line\ngamma line\nbeta line\n", encoding="utf-8")
    captured_patterns: list[str] = []

    class FakeBackend:
        def search(self, file_path: str, pattern: str, config: SearchConfig | None = None):
            captured_patterns.append(pattern)
            return SearchResult(
                matches=[
                    MatchLine(line_number=1, text="alpha line", file=file_path),
                    MatchLine(line_number=3, text="beta line", file=file_path),
                ],
                matched_file_paths=[file_path],
                match_counts_by_file={file_path: 2},
                total_files=1,
                total_matches=2,
                routing_backend="CPUBackend",
                routing_reason="fake",
            )

    fake_pipeline = MagicMock()
    fake_pipeline.get_backend.return_value = FakeBackend()
    fake_pipeline.selected_backend_name = "CPUBackend"
    fake_pipeline.selected_backend_reason = "fake"
    fake_pipeline.selected_gpu_device_ids = []
    fake_pipeline.selected_gpu_chunk_plan_mb = []
    fake_pipeline.fallback_reason = None

    with patch("tensor_grep.core.pipeline.Pipeline", return_value=fake_pipeline):
        result = runner.invoke(
            app,
            ["search", "--cpu", "--json", "-f", "-", str(target)],
            input="alpha\nbeta\n",
        )

    assert result.exit_code == 0, result.output
    assert captured_patterns == ["(?:(?:alpha)|(?:beta))"]
    payload = json.loads(result.stdout)
    assert payload["total_matches"] == 2


def test_c13_7_cli_no_hidden_then_dash_dot_includes_hidden_files(tmp_path: Path) -> None:
    (tmp_path / "visible.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / ".secret.txt").write_text("needle\n", encoding="utf-8")
    captured_configs: list[SearchConfig] = []

    class FakeBackend:
        def search(self, file_path: str, pattern: str, config: SearchConfig | None = None):
            if config is not None:
                captured_configs.append(config)
            return SearchResult(
                matches=[MatchLine(line_number=1, text="needle", file=file_path)],
                matched_file_paths=[file_path],
                match_counts_by_file={file_path: 1},
                total_files=1,
                total_matches=1,
                routing_backend="CPUBackend",
                routing_reason="fake",
            )

    fake_pipeline = MagicMock()
    fake_pipeline.get_backend.return_value = FakeBackend()
    fake_pipeline.selected_backend_name = "CPUBackend"
    fake_pipeline.selected_backend_reason = "fake"
    fake_pipeline.selected_gpu_device_ids = []
    fake_pipeline.selected_gpu_chunk_plan_mb = []
    fake_pipeline.fallback_reason = None

    with patch("tensor_grep.core.pipeline.Pipeline", return_value=fake_pipeline):
        result = runner.invoke(
            app,
            ["search", "--cpu", "--no-hidden", "-.", "--json", "needle", str(tmp_path)],
        )

    assert result.exit_code == 0, result.output
    assert captured_configs
    assert captured_configs[0].hidden is True
    assert captured_configs[0].no_hidden is False
    payload = json.loads(result.stdout)
    matched_names = {Path(m["file"]).name for m in payload.get("matches", [])}
    assert matched_names == {"visible.txt", ".secret.txt"}


def test_c13_10_format_json_rejects_passthru(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello\n", encoding="utf-8")

    result = runner.invoke(
        app,
        ["search", "--format", "json", "--passthru", "hello", str(target)],
    )

    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["error"] == "unsupported_flag"


@pytest.mark.parametrize(
    "extra_args",
    [
        ["--heading"],
        ["--field-match-separator", "XX"],
    ],
)
def test_c13_10_format_json_rejects_render_flags(tmp_path: Path, extra_args: list[str]) -> None:
    from tensor_grep.cli import bootstrap

    target = tmp_path / "a.txt"
    target.write_text("hello\n", encoding="utf-8")

    assert bootstrap._json_aggregate_blocks_passthrough(["--format", "json", *extra_args]) is True
    assert bootstrap._json_aggregate_blocks_passthrough(["--format=json", *extra_args]) is True
    assert bootstrap._json_aggregate_blocks_passthrough(["--format", "rg", *extra_args]) is False

    result = runner.invoke(
        app,
        ["search", "--format", "json", *extra_args, "hello", str(target)],
    )

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "unsupported_flag"
