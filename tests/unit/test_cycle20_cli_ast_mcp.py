"""Cycle 20 regression tests: CLI, AST workflow, and MCP audit fixes."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import ast_workflow_rules, ast_workflows, mcp_batch_tools
from tensor_grep.cli.main import app
from tensor_grep.cli.routers.search_flag_resolution import resolve_search_flags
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


@pytest.mark.parametrize(
    "bad", [-5, 0, float("nan"), float("inf"), 10**400, "-1", "nan", "inf", "bad", [1]]
)
def test_mcp_batch_rejects_invalid_caller_deadline(bad: object) -> None:
    server = SimpleNamespace(tg_find=lambda **_kw: "{}")
    item = {"id": "item-1", "kind": "find", "deadline": bad}
    result = mcp_batch_tools._run_item(server, item, ".", remaining=5.0)
    assert result["error"]["code"] == "invalid_input"
    assert "deadline" in result["error"]["message"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [(2.0, 2.0), (99.0, 5.0), (None, 5.0), ("2", 2.0), ("99", 5.0), (True, 1.0)],
)
def test_mcp_batch_clamps_valid_caller_deadline(given: object, expected: float) -> None:
    seen: dict[str, object] = {}

    def tg_find(**kwargs: object) -> str:
        seen.update(kwargs)
        return "{}"

    item = {"id": "item-1", "kind": "find", "deadline": given}
    mcp_batch_tools._run_item(SimpleNamespace(tg_find=tg_find), item, ".", remaining=5.0)
    assert seen["deadline"] == expected


def _no_run(*_args: object, **_kwargs: object) -> int:
    raise AssertionError("an empty --pattern must not reach run_command")


def test_ast_workflow_empty_pattern_does_not_promote_path(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(ast_workflows, "run_command", _no_run)
    with pytest.raises(SystemExit) as exit_info:
        ast_workflow_rules.main_entry(["run", "--pattern", "", str(tmp_path)])
    assert exit_info.value.code == 2
    assert "requires --pattern" in capsys.readouterr().err


def test_typer_run_empty_pattern_does_not_promote_positional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ast_workflows, "run_command", _no_run)
    result = CliRunner().invoke(app, ["run", "--pattern", "", "no-such-dir"])
    assert result.exit_code == 2, result.output
    assert "requires --pattern" in result.output


def test_direct_invocation_without_raw_args_never_leaves_both_sides_of_a_pair_on() -> None:
    names = inspect.signature(resolve_search_flags).parameters
    kwargs: dict[str, object] = dict.fromkeys(names, True)
    kwargs.update(
        raw_search_args=None,
        color_source_name=None,
        color="auto",
        engine="default",
        encoding="latin-1",
        pre="cat",
        context_separator="===",
    )
    resolved = resolve_search_flags(**kwargs)  # type: ignore[arg-type]

    both_on = [name for name in names if f"no_{name}" in names and getattr(resolved, name) is True]
    assert both_on == []
    assert resolved.json_mode is False
    assert resolved.with_filename is False
    assert (resolved.encoding, resolved.pre, resolved.context_separator) == ("auto", None, "--")


def test_sql_query_timeout_is_labelled_deadline_not_query_error(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
    query = (
        "WITH RECURSIVE r(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM r WHERE i < 100000000) "
        "SELECT count(*) FROM r"
    )
    result = CliRunner().invoke(app, ["sql", str(tmp_path), query, "--json", "--deadline", "0.1"])
    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload["error"] == "query_deadline_exceeded"
    assert payload["incomplete_reason"] == "deadline"
