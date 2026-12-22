"""Cycle 17 regression tests for Slice B CLI, AST workflow, and MCP audit fixes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import (
    ast_scan,
    ast_workflow_rules,
    mcp_server,  # noqa: F401 - initializes sys.modules entry used by mcp wrappers
)
from tensor_grep.cli.main import app
from tensor_grep.cli.mcp import context as mcp_context
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.cli.sarif import scan_payload_to_sarif
from tensor_grep.core.result import SearchResult

_INVALID_DEADLINES: tuple[object, ...] = (
    10**400,
    -(10**400),
    float("nan"),
    float("inf"),
    float("-inf"),
    -1,
    0,
    True,
    "10",
)


def _search_lines(payload: dict[str, object]) -> list[str]:
    matches = payload["matches"]
    assert isinstance(matches, list)
    return [str(m["text"]).strip() for m in matches]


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


def test_search_cpu_multi_pattern_clears_regexp_and_file_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    target = tmp_path / "t.txt"
    target.write_text("foo.bar\nfooXbar\nbaz\nFOO.BAR\n", encoding="utf-8")
    lit_file = tmp_path / "lit.pat"
    lit_file.write_text("foo.bar\nbaz\n", encoding="utf-8")
    empty_file = tmp_path / "empty.pat"
    empty_file.write_text("", encoding="utf-8")
    runner = CliRunner()

    # -F -e -S with --cpu must preserve literal escaping (no fooXbar) and match rg -F -S case rules.
    res_e_smart = runner.invoke(
        app, ["search", "--cpu", "--json", "-F", "-S", "-e", "foo.bar", "-e", "baz", str(target)]
    )
    assert res_e_smart.exit_code == 0, res_e_smart.output
    assert _search_lines(json.loads(res_e_smart.stdout)) == ["foo.bar", "baz", "FOO.BAR"]

    res_e_smart_mixed = runner.invoke(
        app, ["search", "--cpu", "--json", "-F", "-S", "-e", "foo.bar", "-e", "Baz", str(target)]
    )
    assert res_e_smart_mixed.exit_code == 0, res_e_smart_mixed.output
    assert _search_lines(json.loads(res_e_smart_mixed.stdout)) == ["foo.bar"]

    res_e_lit = runner.invoke(
        app, ["search", "--cpu", "--json", "-F", "-e", "foo.bar", "-e", "baz", str(target)]
    )
    assert res_e_lit.exit_code == 0, res_e_lit.output
    assert _search_lines(json.loads(res_e_lit.stdout)) == ["foo.bar", "baz"]

    res_f_lit = runner.invoke(
        app, ["search", "--cpu", "--json", "-F", "-f", str(lit_file), str(target)]
    )
    assert res_f_lit.exit_code == 0, res_f_lit.output
    assert _search_lines(json.loads(res_f_lit.stdout)) == ["foo.bar", "baz"]

    # Stdin pattern file (-f - --cpu) must use drained patterns rather than re-reading EOF.
    res_stdin = runner.invoke(
        app,
        ["search", "--cpu", "--json", "-f", "-", str(target)],
        input="foo.bar\n",
    )
    assert res_stdin.exit_code == 0, res_stdin.output
    assert _search_lines(json.loads(res_stdin.stdout)) == ["foo.bar", "fooXbar"]

    res_stdin_lit = runner.invoke(
        app,
        ["search", "--cpu", "--json", "-F", "-f", "-", str(target)],
        input="foo.bar\n",
    )
    assert res_stdin_lit.exit_code == 0, res_stdin_lit.output
    assert _search_lines(json.loads(res_stdin_lit.stdout)) == ["foo.bar"]

    # Empty non-stdin and stdin pattern files with -v must match all lines (keep [^\s\S]).
    res_empty_v = runner.invoke(
        app, ["search", "--cpu", "--json", "-f", str(empty_file), "-v", str(target)]
    )
    assert res_empty_v.exit_code == 0, res_empty_v.output
    assert _search_lines(json.loads(res_empty_v.stdout)) == [
        "foo.bar",
        "fooXbar",
        "baz",
        "FOO.BAR",
    ]

    res_empty_stdin_v = runner.invoke(
        app, ["search", "--cpu", "--json", "-f", "-", "-v", str(target)], input=""
    )
    assert res_empty_stdin_v.exit_code == 0, res_empty_stdin_v.output
    assert len(_search_lines(json.loads(res_empty_stdin_v.stdout))) == 4

    # Positive control: empty pattern file without -v matches nothing.
    res_empty = runner.invoke(
        app, ["search", "--cpu", "--json", "-f", str(empty_file), str(target)]
    )
    assert res_empty.exit_code == 1
    assert json.loads(res_empty.stdout)["total_matches"] == 0


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_search_non_passthrough_opposing_mode_flags_last_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    target = tmp_path / "t.txt"
    target.write_text("foo.bar\nfooXbar\nFoo.bar\nFOO.BAR\n", encoding="utf-8")
    runner = CliRunner()

    # --no-fixed-strings vs -F
    res_f = runner.invoke(
        app, ["search", "--json", "--no-fixed-strings", "-F", "foo.bar", str(target)]
    )
    assert res_f.exit_code == 0, res_f.output
    assert _search_lines(json.loads(res_f.stdout)) == ["foo.bar"]

    res_no_f = runner.invoke(
        app, ["search", "--json", "-F", "--no-fixed-strings", "foo.bar", str(target)]
    )
    assert res_no_f.exit_code == 0, res_no_f.output
    assert _search_lines(json.loads(res_no_f.stdout)) == ["foo.bar", "fooXbar"]

    # -s vs -i vs -S (matches ripgrep 15.1.0 last-wins precedence)
    res_i = runner.invoke(app, ["search", "--json", "-s", "-i", "FOO.BAR", str(target)])
    assert res_i.exit_code == 0, res_i.output
    assert len(_search_lines(json.loads(res_i.stdout))) == 4

    res_s = runner.invoke(app, ["search", "--json", "-i", "-s", "FOO.BAR", str(target)])
    assert res_s.exit_code == 0, res_s.output
    assert _search_lines(json.loads(res_s.stdout)) == ["FOO.BAR"]

    res_smart_upper = runner.invoke(app, ["search", "--json", "-i", "-S", "Foo.bar", str(target)])
    assert res_smart_upper.exit_code == 0, res_smart_upper.output
    assert _search_lines(json.loads(res_smart_upper.stdout)) == ["Foo.bar"]

    res_smart_over_i = runner.invoke(app, ["search", "--json", "-S", "-i", "foo.bar", str(target)])
    assert res_smart_over_i.exit_code == 0, res_smart_over_i.output
    assert len(_search_lines(json.loads(res_smart_over_i.stdout))) == 4

    res_smart_over_s = runner.invoke(app, ["search", "--json", "-S", "-s", "foo.bar", str(target)])
    assert res_smart_over_s.exit_code == 0, res_smart_over_s.output
    assert _search_lines(json.loads(res_smart_over_s.stdout)) == ["foo.bar", "fooXbar"]

    # --no-pcre2 vs -P
    res_p = runner.invoke(app, ["search", "--json", "--no-pcre2", "-P", r"foo(?=X)", str(target)])
    assert res_p.exit_code == 0, res_p.output
    assert _search_lines(json.loads(res_p.stdout)) == ["fooXbar"]

    res_no_p = runner.invoke(
        app, ["search", "--json", "-P", "--no-pcre2", r"foo(?=X)", str(target)]
    )
    assert res_no_p.exit_code == 2


def test_search_opposing_mode_flags_last_wins_config_without_rg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    target = tmp_path / "t.txt"
    target.write_text("foo.bar\n", encoding="utf-8")
    seen: list[object] = []

    class _FakePipeline:
        selected_backend_name = "StubBackend"
        selected_backend_reason = "test"

        def __init__(self, *, force_cpu: bool = False, config: object = None) -> None:
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[int] = []
            seen.append(config)

        def get_backend(self) -> object:
            return SimpleNamespace(
                search=lambda *_a, **_kw: SearchResult(matches=[], total_files=0, total_matches=0)
            )

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", _FakePipeline)
    monkeypatch.setattr(
        "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available", lambda self: False
    )
    runner = CliRunner()
    cases = [
        (["--no-fixed-strings", "-F"], {"fixed_strings": True, "no_fixed_strings": False}),
        (["-F", "--no-fixed-strings"], {"fixed_strings": False, "no_fixed_strings": True}),
        (["-s", "-i"], {"ignore_case": True, "case_sensitive": False, "smart_case": False}),
        (["-i", "-s"], {"ignore_case": False, "case_sensitive": True, "smart_case": False}),
        (["-i", "-S"], {"ignore_case": False, "case_sensitive": False, "smart_case": True}),
        (["-S", "-i"], {"ignore_case": True, "case_sensitive": False, "smart_case": False}),
        (["-S", "-s"], {"ignore_case": False, "case_sensitive": True, "smart_case": False}),
        (["--no-pcre2", "-P"], {"pcre2": True, "no_pcre2": False}),
        (["-P", "--no-pcre2"], {"pcre2": False, "no_pcre2": True}),
    ]
    for flags, expected in cases:
        seen.clear()
        res = runner.invoke(app, ["search", "--json", *flags, "foo.bar", str(target)])
        assert res.exit_code == 1, f"{flags}: rc={res.exit_code} out={res.output!r}"
        assert len(seen) == 1
        for field, value in expected.items():
            assert getattr(seen[0], field) is value, f"{flags}: {field}={getattr(seen[0], field)!r}"


def test_scan_config_threads_scanner_incompleteness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.py"
    target.write_text("x = 1\n", encoding="utf-8")
    rules = [{"id": "re-1", "pattern": r"eval\(", "language": "python", "engine": "regex"}]

    def _make_project_data(extra: dict[str, object]) -> tuple[object, ...]:
        project_cfg: dict[str, object] = {
            "config_path": tmp_path / "sgconfig.yml",
            "root_dir": tmp_path,
            "rule_dirs": ["rules"],
            "test_dirs": [],
            "language": "python",
            **extra,
        }
        return (project_cfg, rules, [str(target)], [], {})

    # 1. Incomplete discovery (scan_limit)
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._load_ast_project_data",
        lambda _cfg: _make_project_data({
            "scanner_incompleteness": ("scan_limit", "entry limit hit")
        }),
    )
    res_inc = CliRunner().invoke(
        app, ["scan", "--config", str(tmp_path / "sgconfig.yml"), "--json"]
    )
    assert res_inc.exit_code == 0, res_inc.output
    payload = json.loads(res_inc.stdout)
    assert payload["partial"] is True
    assert payload["partial_reason"] == "scan_limit"
    assert payload["scan_truncated"] is True
    assert "entry limit hit" in payload["remediation"]
    assert (
        not {"result_incomplete", "incomplete_reason", "incomplete_reason_class"} & payload.keys()
    )
    assert payload["findings"][0]["status"] == "incomplete"
    sarif = scan_payload_to_sarif(payload, tool_version="test", base_path=str(tmp_path))
    assert sarif["runs"][0]["invocations"][0]["executionSuccessful"] is False

    # 2. unreadable_path outranks a prior budget class and carries count/sample.
    project_cfg: dict[str, object] = {
        "config_path": tmp_path / "sgconfig.yml",
        "root_dir": tmp_path,
        "language": "python",
        "scanner_incompleteness": ("unreadable_path", "1 dir denied"),
        "scanner_unreadable_paths": {"count": 1, "sample": ["priv"]},
    }
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_rule",
        lambda *_args: SimpleNamespace(
            search=lambda *_a, **_kw: SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                result_incomplete=True,
                incomplete_reason_class="timeout",
                incomplete_reason="budget stopped",
            )
        ),
    )
    merged = ast_scan._run_ast_scan_payload(
        project_cfg,
        [{"id": "ast-1", "pattern": "eval($X)", "language": "python"}],
        routing_reason="ast-project-scan",
        candidate_files=[str(target)],
        project_scan_fast_path=True,
    )
    assert merged["partial"] is True
    assert merged["partial_reason"] == "unreadable_path"
    assert merged["unreadable_paths"] == {"count": 1, "sample": ["priv"]}
    assert "1 dir denied" in str(merged["remediation"])
    assert "budget stopped" in str(merged["remediation"])
    assert merged["findings"][0]["status"] == "incomplete"

    # 3. Positive control: clean scan reports clear and omits partial.
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._load_ast_project_data",
        lambda _cfg: _make_project_data({}),
    )
    res_clean = CliRunner().invoke(
        app, ["scan", "--config", str(tmp_path / "sgconfig.yml"), "--json"]
    )
    assert res_clean.exit_code == 0, res_clean.output
    clean_payload = json.loads(res_clean.stdout)
    assert "partial" not in clean_payload
    assert clean_payload["findings"][0]["status"] == "clear"


@pytest.mark.parametrize("bad_timeout", _INVALID_DEADLINES)
def test_mcp_agent_capsule_rejects_invalid_gpu_timeout_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_timeout: object
) -> None:
    (tmp_path / "a.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    for raw in (
        mcp_context.tg_agent_capsule(
            query="foo",
            path=str(tmp_path),
            gpu_device_ids=[0],
            gpu_timeout_s=bad_timeout,  # type: ignore[arg-type]
        ),
        mcp_context.tg_context(
            action="capsule",
            query="foo",
            path=str(tmp_path),
            gpu_device_ids=[0],
            gpu_timeout_s=bad_timeout,  # type: ignore[arg-type]
        ),
    ):
        payload = json.loads(raw)
        assert payload["error"]["code"] == "invalid_input"
        assert "gpu_timeout_s" in payload["error"]["message"]


def test_mcp_agent_capsule_accepts_positive_finite_gpu_timeout_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    with patch(
        "tensor_grep.cli.agent_capsule.build_agent_capsule",
        return_value={"query": "foo", "primary_target": None},
    ):
        raw = mcp_context.tg_agent_capsule(query="foo", path=str(tmp_path), gpu_timeout_s=5.0)
    assert "error" not in json.loads(raw)


@pytest.mark.parametrize("bad_deadline", ["inf", "1e309", "nan", "-inf", "0", "-1"])
def test_cli_deadline_option_rejects_non_finite_and_invalid_values(
    tmp_path: Path, bad_deadline: str
) -> None:
    (tmp_path / "a.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    runner = CliRunner()
    for args in (
        ["find", "foo", str(tmp_path), "--deadline", bad_deadline],
        ["map", str(tmp_path), "--deadline", bad_deadline],
        ["docs-coverage", str(tmp_path), "--deadline", bad_deadline],
        ["callers", "foo", str(tmp_path), "--deadline", bad_deadline],
    ):
        res = runner.invoke(app, args)
        assert res.exit_code == 2, f"{args}: rc={res.exit_code} out={res.output!r}"
        assert res.output.strip(), f"{args}: empty error output"
        assert res.exception is None or isinstance(res.exception, SystemExit)


def test_cli_deadline_option_accepts_positive_finite_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    seen: list[object] = []
    monkeypatch.setattr(
        "tensor_grep.cli.repo_map.build_symbol_callers",
        lambda symbol, path=".", *, deadline_seconds=None, **_kw: (
            seen.append(deadline_seconds)
            or {"symbol": symbol, "path": str(path), "callers": [], "files": []}
        ),
    )
    res = CliRunner().invoke(app, ["callers", "foo", str(tmp_path), "--deadline", "5", "--json"])
    assert res.exit_code in (0, 1), res.output
    assert seen == [5.0]


def test_reject_constrained_rule_catches_mixed_and_nested_any_members(tmp_path: Path) -> None:
    cases = [
        (
            "any_with_not_member",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - pattern: foo\n    - not:\n        pattern: bar\n",
        ),
        (
            "any_with_all_member",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - pattern: foo\n    - all:\n        - pattern: bar\n",
        ),
        (
            "any_nested_rule_any_with_not",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - rule:\n        any:\n"
            "          - pattern: foo\n            not:\n              pattern: bar\n",
        ),
        (
            "any_nested_rule_any_only",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - rule:\n        any:\n          - pattern: bar\n",
        ),
        (
            "any_nested_rule_not",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - rule:\n        not:\n          pattern: bar\n",
        ),
        (
            "any_non_dict_member",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - pattern: foo\n    - bar\n",
        ),
        (
            "any_empty_inner_rule",
            "id: ok\nlanguage: python\npattern: ok()\n---\n"
            "id: bad\nlanguage: python\nrule:\n  any:\n    - rule: {}\n",
        ),
    ]
    for name, yaml_text in cases:
        with pytest.raises(ValueError, match="unsupported constraints"):
            ast_scan._load_inline_rule_specs(yaml_text, default_language="python")
        case_dir = tmp_path / name
        rules_dir = case_dir / "rules"
        rules_dir.mkdir(parents=True)
        for idx, doc in enumerate(yaml_text.split("---\n"), start=1):
            (rules_dir / f"r{idx}.yml").write_text(doc, encoding="utf-8")
        cfg = {"root_dir": str(case_dir), "rule_dirs": ["rules"], "language": "python"}
        with pytest.raises(ValueError, match="unsupported constraints"):
            ast_workflow_rules._load_rule_specs_and_meta(cfg)

    # Positive controls: standalone top-level all:/not: remain silent drops; valid any loads cleanly.
    ast_workflow_rules._reject_constrained_rule({"rule": {"all": [{"pattern": "a"}]}}, "ok-all")
    ast_workflow_rules._reject_constrained_rule({"rule": {"not": {"pattern": "a"}}}, "ok-not")
    specs = ast_scan._load_inline_rule_specs(
        "id: good\nlanguage: python\nrule:\n  any:\n    - pattern: foo\n    - rule:\n        pattern: bar\n",
        default_language="python",
    )
    assert [s["id"] for s in specs] == ["good"]
    assert specs[0]["patterns"] == ["foo", "bar"]
