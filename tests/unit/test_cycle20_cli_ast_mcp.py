"""Cycle 20 regression tests: CLI, AST workflow, and MCP audit fixes."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from tensor_grep.cli.main import app


def test_search_forwards_resolved_json_and_stats(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello world\n", encoding="utf-8")
    runner = CliRunner()

    no_json = runner.invoke(app, ["search", "--json", "--no-json", "--rank", "hello", str(target)])
    assert no_json.exit_code == 0, no_json.output
    assert "hello world" in no_json.output
    assert '"schema_version"' not in no_json.output

    no_stats = runner.invoke(
        app, ["search", "--stats", "--no-stats", "--rank", "hello", str(target)]
    )
    assert no_stats.exit_code == 0, no_stats.output
    assert "hello world" in no_stats.output
    assert "[stats]" not in no_stats.output
