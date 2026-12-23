"""Cycle 18 regression tests for Slice B CLI, AST workflow, and MCP audit fixes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import (
    agent_capsule,
    ast_workflow_rules,
    bootstrap,
    mcp_batch_tools,
    mcp_server,
)
from tensor_grep.cli.main import app
from tensor_grep.cli.mcp import capabilities as mcp_capabilities
from tensor_grep.cli.mcp import context as mcp_context
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary

_REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _disable_native_tg(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import main as cli_main_mod
    from tensor_grep.cli import runtime_paths as runtime_paths_mod
    from tensor_grep.cli.routers import search_exec as search_exec_mod

    runtime_paths_mod.resolve_native_tg_binary.cache_clear()
    monkeypatch.setattr(runtime_paths_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(search_exec_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(cli_main_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")


def _run_tg_cli(
    args: list[str],
    *,
    cwd: Path,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = _REPO_SRC
    env["TG_REEXEC_GUARD"] = "1"
    env["TG_DISABLE_NATIVE_TG"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep.cli.bootstrap", *args],
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_f01_opposing_search_flags_and_engine_last_wins(tmp_path: Path) -> None:
    if resolve_ripgrep_binary() is None:
        pytest.skip("ripgrep (rg) binary not available")

    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "data.txt").write_bytes(b"foobar\na\nb\ncrlf_hit\r\n")
    (tmp_path / "upper.TXT").write_text("glob_hit\n", encoding="utf-8")

    # 1. -P --engine default vs --no-pcre2 --engine pcre2
    res_default = _run_tg_cli(
        ["search", "-P", "--engine", "default", r"foo(?=bar)", "data.txt"], cwd=tmp_path
    )
    assert res_default.returncode == 2, res_default.stderr
    res_pcre2 = _run_tg_cli(
        ["search", "--no-pcre2", "--engine", "pcre2", r"foo(?=bar)", "data.txt"], cwd=tmp_path
    )
    assert res_pcre2.returncode == 0, res_pcre2.stderr
    assert "foobar" in res_pcre2.stdout

    # 2. --no-auto-hybrid-regex --auto-hybrid-regex vs --auto-hybrid-regex --no-auto-hybrid-regex
    res_hybrid_on = _run_tg_cli(
        [
            "search",
            "--no-auto-hybrid-regex",
            "--auto-hybrid-regex",
            r"foo(?=bar)",
            "data.txt",
        ],
        cwd=tmp_path,
    )
    assert res_hybrid_on.returncode == 0, res_hybrid_on.stderr
    res_hybrid_off = _run_tg_cli(
        [
            "search",
            "--auto-hybrid-regex",
            "--no-auto-hybrid-regex",
            r"foo(?=bar)",
            "data.txt",
        ],
        cwd=tmp_path,
    )
    assert res_hybrid_off.returncode == 2, res_hybrid_off.stderr

    # 2b. Interleaved -P/--no-pcre2 with --auto-hybrid-regex/--no-auto-hybrid-regex (non-passthrough --json)
    res_p_then_hybrid = _run_tg_cli(
        ["search", "--json", "-P", "--auto-hybrid-regex", r"foo(?=bar)", "data.txt"], cwd=tmp_path
    )
    assert res_p_then_hybrid.returncode == 0, res_p_then_hybrid.stderr
    res_nop_then_hybrid = _run_tg_cli(
        ["search", "--json", "--no-pcre2", "--auto-hybrid-regex", r"foo(?=bar)", "data.txt"],
        cwd=tmp_path,
    )
    assert res_nop_then_hybrid.returncode == 0, res_nop_then_hybrid.stderr
    res_p_then_no_hybrid = _run_tg_cli(
        ["search", "--json", "-P", "--no-auto-hybrid-regex", r"foo(?=bar)", "data.txt"],
        cwd=tmp_path,
    )
    assert res_p_then_no_hybrid.returncode == 2, res_p_then_no_hybrid.stderr

    # 3. --no-multiline -U vs -U --no-multiline
    res_ml_on = _run_tg_cli(["search", "--no-multiline", "-U", r"a\nb", "data.txt"], cwd=tmp_path)
    assert res_ml_on.returncode == 0, res_ml_on.stderr
    res_ml_off = _run_tg_cli(["search", "-U", "--no-multiline", r"a\nb", "data.txt"], cwd=tmp_path)
    assert res_ml_off.returncode == 2, res_ml_off.stderr

    # 4. --no-crlf --crlf vs --crlf --no-crlf
    res_crlf_on = _run_tg_cli(
        ["search", "--no-crlf", "--crlf", r"crlf_hit$", "data.txt"], cwd=tmp_path
    )
    assert res_crlf_on.returncode == 0, res_crlf_on.stderr
    res_crlf_off = _run_tg_cli(
        ["search", "--crlf", "--no-crlf", r"crlf_hit$", "data.txt"], cwd=tmp_path
    )
    assert res_crlf_off.returncode == 1, res_crlf_off.stderr

    # 5. --no-glob-case-insensitive --glob-case-insensitive vs reverse
    res_gci_on = _run_tg_cli(
        [
            "search",
            "--no-glob-case-insensitive",
            "--glob-case-insensitive",
            "-g",
            "*.txt",
            "glob_hit",
            ".",
        ],
        cwd=tmp_path,
    )
    assert res_gci_on.returncode == 0, res_gci_on.stderr
    res_gci_off = _run_tg_cli(
        [
            "search",
            "--glob-case-insensitive",
            "--no-glob-case-insensitive",
            "-g",
            "*.txt",
            "glob_hit",
            ".",
        ],
        cwd=tmp_path,
    )
    assert res_gci_off.returncode == 1, res_gci_off.stderr

    # 6. --no-ignore --ignore vs --ignore --no-ignore
    res_ign_on = _run_tg_cli(["search", "--no-ignore", "--ignore", "needle", "."], cwd=tmp_path)
    assert res_ign_on.returncode == 1, res_ign_on.stderr
    res_ign_off = _run_tg_cli(["search", "--ignore", "--no-ignore", "needle", "."], cwd=tmp_path)
    assert res_ign_off.returncode == 0, res_ign_off.stderr
    assert "ignored.txt" in res_ign_off.stdout


def test_f01_bootstrap_engine_parity_unit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    captured: list[object] = []

    def _fake_passthrough(self, file_path, pattern, config=None):
        captured.append(config)
        return 0

    _disable_native_tg(monkeypatch)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: True)
    monkeypatch.setattr(RipgrepBackend, "search_passthrough", _fake_passthrough)
    target = tmp_path / "f.txt"
    target.write_text("hello\n", encoding="utf-8")

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "tg",
            "search",
            "--stats",
            "--no-require-git",
            "--require-git",
            "--no-multiline-dotall",
            "--multiline-dotall",
            "-P",
            "--engine",
            "default",
            "hello",
            str(target),
        ],
    )
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.main_entry()
    assert exc_info.value.code == 0
    cfg: object = captured[-1]
    from tensor_grep.core.config import SearchConfig

    assert isinstance(cfg, SearchConfig)
    assert cfg.require_git is True
    assert cfg.no_require_git is False
    assert cfg.multiline_dotall is True
    assert cfg.no_multiline_dotall is False
    assert cfg.engine == "default"
    assert cfg.pcre2 is False


def test_f02_stdin_pattern_file_rg_passthrough(tmp_path: Path) -> None:
    if resolve_ripgrep_binary() is None:
        pytest.skip("ripgrep (rg) binary not available")

    target = tmp_path / "t.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    res_plain = _run_tg_cli(["search", "-f", "-", "t.txt"], cwd=tmp_path, stdin_text="beta\n")
    assert res_plain.returncode == 0, res_plain.stderr
    assert "beta" in res_plain.stdout

    res_stats = _run_tg_cli(
        ["search", "--stats", "-f", "-", "t.txt"], cwd=tmp_path, stdin_text="beta\n"
    )
    assert res_stats.returncode == 0, res_stats.stderr
    assert "beta" in res_stats.stdout
    assert "matched" in res_stats.stdout.lower()

    # Negative control: cannot read both -f - and search - from stdin
    res_both = _run_tg_cli(["search", "-f", "-", "-"], cwd=tmp_path, stdin_text="beta\n")
    assert res_both.returncode == 2


def test_f03_gpu_timeout_bounded_by_threading_timeout_max(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    over_max = threading.TIMEOUT_MAX + 10.0

    # 1. MCP tg_context(action="capsule") rejects > TIMEOUT_MAX cleanly
    payload = json.loads(
        mcp_context.tg_context(
            action="capsule",
            query="hello",
            path=str(tmp_path),
            gpu_timeout_s=over_max,
        )
    )
    assert payload["error"]["code"] == "invalid_input"

    # 2. CLI tg agent --gpu-timeout-s > TIMEOUT_MAX exits with code 2
    res = CliRunner().invoke(
        app, ["agent", "hello", str(tmp_path), "--gpu-timeout-s", str(over_max)]
    )
    assert res.exit_code == 2

    # 3. Defensive clamp inside agent_capsule._run_agent_gpu_json_command
    seen_timeouts: list[float] = []

    def _fake_run(*args, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    agent_capsule._run_agent_gpu_json_command(
        ["python", "-c", "pass"],
        timeout_s=over_max,
    )
    assert seen_timeouts == [threading.TIMEOUT_MAX]


def test_f04_tg_sql_deadline_validation_and_error_wrapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    (tmp_path / "a.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

    for bad_kw in ({"deadline": float("inf")}, {"scan_deadline": float("inf")}):
        payload = json.loads(mcp_capabilities.tg_sql("SELECT 1", path=str(tmp_path), **bad_kw))
        assert payload["error"]["code"] == "invalid_input"

    with patch(
        "tensor_grep.cli.mcp.capabilities.confined_mcp_scan_snapshot",
        side_effect=RuntimeError("boom"),
    ):
        err_payload = json.loads(mcp_capabilities.tg_sql("SELECT 1", path=str(tmp_path)))
    assert isinstance(err_payload["error"], dict)
    assert err_payload["error"]["code"] == "internal_error"

    batch_item = mcp_batch_tools._run_item(
        mcp_server,
        {"id": "q1", "kind": "sql", "query": "SELECT 1", "scan_deadline": float("inf")},
        str(tmp_path),
        remaining=10.0,
    )
    assert batch_item["error"]["code"] == "invalid_input"

    # Positive control
    ok_payload = json.loads(mcp_capabilities.tg_sql("SELECT 1 AS ok", path=str(tmp_path)))
    assert "error" not in ok_payload
    assert ok_payload["rows"] == [{"ok": 1}]


def test_f05_cli_deadline_options_reject_inf(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
    runner = CliRunner()

    for args in (
        ["codemap", str(tmp_path), "--deadline", "inf"],
        ["sql", str(tmp_path), "SELECT 1", "--deadline", "inf"],
        ["sql", str(tmp_path), "SELECT 1", "--scan-deadline", "inf"],
        ["blast-radius", "hello", str(tmp_path), "--deadline", "inf"],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 2, (args, res.output)

    ok_res = runner.invoke(
        app,
        [
            "sql",
            str(tmp_path),
            "SELECT 1 AS ok",
            "--deadline",
            "5",
            "--scan-deadline",
            "5",
            "--json",
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output


def test_f06_reject_constrained_rule_empty_and_non_dict() -> None:
    bad_rules = [
        {"rule": {"pattern": "", "not": {"pattern": "x"}}},
        {"rule": {"any": [{"rule": "not_a_dict"}]}},
        {"rule": {"any": [{"pattern": ""}]}},
        {"rule": {"any": [{"rule": {"pattern": ""}}]}},
    ]
    for rule_data in bad_rules:
        with pytest.raises(ValueError, match="unsupported constraints"):
            ast_workflow_rules._reject_constrained_rule(rule_data, "r1")

    # Positive control
    ast_workflow_rules._reject_constrained_rule(
        {"rule": {"any": [{"pattern": "foo($X)"}, {"rule": {"pattern": "bar($X)"}}]}},
        "r_ok",
    )
