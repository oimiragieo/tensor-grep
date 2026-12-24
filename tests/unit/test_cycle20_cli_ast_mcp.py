"""Cycle 20 regression tests: CLI, AST workflow, and MCP audit fixes."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig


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


@pytest.mark.parametrize(
    ("flags", "numbered"),
    [
        (["-N", "-p"], True),
        (["--no-line-number", "--pretty"], True),
        (["-p"], True),
        (["-p", "-N"], False),
    ],
)
def test_pretty_takes_part_in_line_number_last_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str], numbered: bool
) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello world\n", encoding="utf-8")
    seen: list[SearchConfig] = []

    def capture(_self: object, _paths: object, _pattern: str, config: SearchConfig) -> int:
        seen.append(config)
        return 0

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "search_passthrough", capture)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: "rg")
    result = CliRunner().invoke(app, ["search", *flags, "hello", str(target)])
    assert len(seen) == 1, result.output
    command = RipgrepBackend()._build_cmd("hello", str(target), seen[0], json_mode=False)
    assert ("-n" in command) is numbered
    assert ("--no-line-number" in command) is not numbered
