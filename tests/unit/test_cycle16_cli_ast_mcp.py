"""Cycle 16 regression tests for CLI routing, AST workflows, MCP, and installer fixes."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import (
    agent_capsule_call_sites,
    agent_installer,
    ast_scan,
    ast_workflow_rules,
    ast_workflows,
    mcp_batch_tools,
    mcp_server,  # noqa: F401 - initializes sys.modules entry required by mcp_symbol_tools
    mcp_symbol_tools,
)
from tensor_grep.cli.incompleteness import is_positive_finite_deadline
from tensor_grep.cli.main import app
from tensor_grep.cli.mcp import context as mcp_context
from tensor_grep.cli.mcp import explore as mcp_explore
from tensor_grep.cli.mcp import query as mcp_query
from tensor_grep.cli.navigation import walker as nav_walker
from tensor_grep.core.config import SearchConfig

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


def test_rule_extract_and_reject_constrained_shapes(tmp_path: Path) -> None:
    extract = ast_workflow_rules._extract_rule_member_patterns

    # Positive controls
    assert extract({"pattern": "foo"}) == ["foo"]
    assert extract({"rule": {"pattern": "foo"}}) == ["foo"]
    assert extract({"rule": {"any": [{"pattern": "foo"}, {"rule": {"pattern": "bar"}}]}}) == [
        "foo",
        "bar",
    ]
    # Preserve standalone all:/not: drop contract from test_scan_composite_rules_m16.py
    assert extract({"rule": {"all": [{"pattern": "a"}]}}) is None
    ast_workflow_rules._reject_constrained_rule({"rule": {"all": [{"pattern": "a"}]}}, "ok-all")
    assert extract({"rule": {"not": {"pattern": "a"}}}) is None
    ast_workflow_rules._reject_constrained_rule({"rule": {"not": {"pattern": "a"}}}, "ok-not")

    constrained_cases: list[tuple[str, dict[str, object], str]] = [
        (
            "any_sibling_not",
            {
                "id": "r-any-sibling",
                "language": "python",
                "rule": {"any": [{"pattern": "foo"}], "not": {"pattern": "bar"}},
            },
            "id: r-any-sibling\nlanguage: python\nrule:\n  any:\n    - pattern: foo\n  not:\n    pattern: bar\n",
        ),
        (
            "any_member_sibling_not",
            {
                "id": "r-any-member",
                "language": "python",
                "rule": {"any": [{"pattern": "foo", "not": {"pattern": "bar"}}]},
            },
            "id: r-any-member\nlanguage: python\nrule:\n  any:\n    - pattern: foo\n      not:\n        pattern: bar\n",
        ),
        (
            "any_inner_rule_sibling_not",
            {
                "id": "r-inner-rule",
                "language": "python",
                "rule": {"any": [{"rule": {"pattern": "foo", "not": {"pattern": "bar"}}}]},
            },
            "id: r-inner-rule\nlanguage: python\nrule:\n  any:\n    - rule:\n        pattern: foo\n        not:\n          pattern: bar\n",
        ),
        (
            "any_member_rule_sibling_not",
            {
                "id": "r-member-rule-sib",
                "language": "python",
                "rule": {"any": [{"rule": {"pattern": "foo"}, "not": {"pattern": "bar"}}]},
            },
            "id: r-member-rule-sib\nlanguage: python\nrule:\n  any:\n    - rule:\n        pattern: foo\n      not:\n        pattern: bar\n",
        ),
        (
            "top_level_constraints",
            {
                "id": "r-constraints",
                "language": "python",
                "rule": {"pattern": "$A"},
                "constraints": {"A": {"regex": "^foo"}},
            },
            "id: r-constraints\nlanguage: python\nrule:\n  pattern: $A\nconstraints:\n  A:\n    regex: ^foo\n",
        ),
        (
            "top_level_pattern_plus_rule",
            {
                "id": "r-pat-and-rule",
                "language": "python",
                "pattern": "foo",
                "rule": {"not": {"pattern": "bar"}},
            },
            "id: r-pat-and-rule\nlanguage: python\npattern: foo\nrule:\n  not:\n    pattern: bar\n",
        ),
    ]

    for name, rule_dict, yaml_text in constrained_cases:
        assert extract(rule_dict) is None, name
        with pytest.raises(ValueError, match="unsupported constraints"):
            ast_scan._load_inline_rule_specs(yaml_text, default_language="python")
        case_dir = tmp_path / name
        rules_dir = case_dir / "rules"
        rules_dir.mkdir(parents=True)
        (rules_dir / "r.yml").write_text(yaml_text, encoding="utf-8")
        cfg = {"root_dir": str(case_dir), "rule_dirs": ["rules"], "language": "python"}
        with pytest.raises(ValueError, match="unsupported constraints"):
            ast_workflow_rules._load_rule_specs_and_meta(cfg)


def test_is_positive_finite_deadline_and_walker_validation() -> None:
    for good in (0.1, 1, 10.5, sys.float_info.max):
        assert is_positive_finite_deadline(good) is True
    assert nav_walker._deadline_monotonic_from_seconds(None) is None
    assert nav_walker._deadline_monotonic_from_seconds(1.5) is not None

    for bad in _INVALID_DEADLINES:
        assert is_positive_finite_deadline(bad) is False
        with pytest.raises(ValueError, match="positive finite"):
            nav_walker._deadline_monotonic_from_seconds(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_deadline", _INVALID_DEADLINES)
def test_mcp_tools_reject_invalid_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_deadline: object
) -> None:
    sample = tmp_path / "a.py"
    sample.write_text("def foo():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    responses = [
        mcp_explore.tg_explore(
            action="fast_context",
            query="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_query.tg_find(
            query="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_query.tg_query(
            action="find",
            query="foo",
            path=str(tmp_path),
            workspace_roots=[str(tmp_path)],
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_symbol_tools.tg_symbol_impact(
            symbol="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_symbol_tools.tg_symbol_refs(
            symbol="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_symbol_tools.tg_symbol_callers(
            symbol="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_symbol_tools.tg_file_importers(
            file=str(sample),
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_symbol_tools.tg_symbol_blast_radius(
            symbol="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
        mcp_context.tg_agent_capsule(
            query="foo",
            path=str(tmp_path),
            deadline=bad_deadline,  # type: ignore[arg-type]
        ),
    ]
    for raw in responses:
        payload = json.loads(raw)
        assert payload["error"]["code"] == "invalid_input"


def test_agent_capsule_call_sites_rejects_non_finite_deadline_monotonic(tmp_path: Path) -> None:
    target = {"symbol": "foo", "confidence": 0.9}
    for bad in _INVALID_DEADLINES:
        if bad in (-1, 0):
            continue
        with pytest.raises(ValueError, match="deadline_monotonic must be a finite number"):
            agent_capsule_call_sites._collect_capsule_call_site_evidence(
                "foo",
                str(tmp_path),
                target,
                include_blast_radius=True,
                max_files=2,
                max_repo_files=10,
                seed_confidence=0.9,
                deadline_monotonic=bad,  # type: ignore[arg-type]
            )

    # Positive control: finite already-past deadline clamps to 0.1s floor rather than raising.
    captured: dict[str, object] = {}

    def _fake_radius(*args: object, **kwargs: object) -> dict[str, object]:
        captured["deadline_seconds"] = kwargs.get("deadline_seconds")
        return {"no_match": True}

    with patch.object(
        agent_capsule_call_sites.repo_map, "build_symbol_blast_radius", side_effect=_fake_radius
    ):
        agent_capsule_call_sites._collect_capsule_call_site_evidence(
            "foo",
            str(tmp_path),
            target,
            include_blast_radius=True,
            max_files=2,
            max_repo_files=10,
            seed_confidence=0.9,
            deadline_monotonic=0.0,
        )
    assert captured["deadline_seconds"] == 0.1


def test_scan_command_inline_rules_rejects_empty_and_constrained(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "a.py").write_text("foo()\n", encoding="utf-8")

    rc_empty_list = ast_workflows.scan_command(
        inline_rules="[]", path=str(tmp_path), json_mode=True
    )
    assert rc_empty_list == 1
    assert "mapping documents" in capsys.readouterr().err

    rc_empty_doc = ast_workflows.scan_command(
        inline_rules="---\n", path=str(tmp_path), json_mode=True
    )
    assert rc_empty_doc == 1
    assert "No valid rules" in capsys.readouterr().err

    rc_constrained = ast_workflows.scan_command(
        inline_rules="id: r1\nlanguage: python\nrule:\n  pattern: foo\n  not:\n    pattern: bar\n",
        path=str(tmp_path),
        json_mode=True,
    )
    assert rc_constrained == 1
    assert "unsupported constraints" in capsys.readouterr().err


def test_test_command_rejects_constrained_rule_override_instead_of_fallback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rules_dir = tmp_path / "rules"
    tests_dir = tmp_path / "tests"
    rules_dir.mkdir()
    tests_dir.mkdir()
    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs: [rules]\ntestDirs: [tests]\nlanguage: python\n", encoding="utf-8"
    )
    (rules_dir / "r1.yml").write_text(
        "id: r1\nlanguage: python\nrule:\n  pattern: foo()\n", encoding="utf-8"
    )
    (tests_dir / "t1.yml").write_text(
        "id: c1\n"
        "ruleId: r1\n"
        "rule:\n"
        "  pattern: foo()\n"
        "  not:\n"
        "    pattern: bar()\n"
        "invalid:\n"
        "  - 'foo()'\n",
        encoding="utf-8",
    )

    rc = ast_workflows.test_command(str(tmp_path / "sgconfig.yml"), json_output=True)
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["failed_cases"] == 1
    assert any("unsupported constraints" in msg for msg in payload["failures"])

    # Standalone not: override alongside ruleId must also fail instead of falling back to r1.
    (tests_dir / "t1.yml").write_text(
        "id: c2\nruleId: r1\nrule:\n  not:\n    pattern: bar()\ninvalid:\n  - 'foo()'\n",
        encoding="utf-8",
    )
    rc_not = ast_workflows.test_command(str(tmp_path / "sgconfig.yml"), json_output=True)
    assert rc_not == 1
    payload_not = json.loads(capsys.readouterr().out)
    assert payload_not["failed_cases"] == 1
    assert any(
        "unsupported or invalid inline rule/pattern" in msg for msg in payload_not["failures"]
    )


def test_mcp_batch_validate_and_run_item_deadline_guards() -> None:
    queries = [{"id": "q1", "kind": "find", "query": "foo"}]
    assert len(mcp_batch_tools._validate(queries, 1.0, 10.0)) == 1

    for bad in _INVALID_DEADLINES:
        with pytest.raises(mcp_batch_tools._BatchRejected):
            mcp_batch_tools._validate(queries, bad, 10.0)  # type: ignore[arg-type]
        with pytest.raises(mcp_batch_tools._BatchRejected):
            mcp_batch_tools._validate(queries, 1.0, bad)  # type: ignore[arg-type]

    seen_deadlines: list[object] = []

    class _FakeServer:
        def tg_find(self, **kwargs: object) -> str:
            seen_deadlines.append(kwargs.get("deadline"))
            return json.dumps({"results": []})

    # Cycle 20: an invalid item deadline is refused (like sql `scan_deadline`), not replaced.
    coercible = (True, "10")  # the single tools coerce these, so a batch item does too
    for bad in (value for value in _INVALID_DEADLINES if value not in coercible):
        result = mcp_batch_tools._run_item(
            _FakeServer(),
            {"id": "q1", "kind": "find", "query": "foo", "deadline": bad},
            ".",
            remaining=2.5,
        )
        assert result["error"]["code"] == "invalid_input"
    assert seen_deadlines == []

    mcp_batch_tools._run_item(
        _FakeServer(),
        {"id": "q1", "kind": "find", "query": "foo", "deadline": 1.0},
        ".",
        remaining=2.5,
    )
    assert seen_deadlines == [1.0]


def test_ast_scan_preserves_discovery_truncation_remediation_with_unreadable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.py"
    target.write_text("eval('x')\n", encoding="utf-8")
    fake_scanner = SimpleNamespace(
        scan_truncated=True,
        scan_truncation_cause="max-scan-entries",
        gitignore_truncated=False,
        unreadable_path_count=0,
        unreadable_path_sample=[],
    )
    rules = [{"id": "re-1", "pattern": r"eval\(", "language": "python", "engine": "regex"}]
    project_cfg: dict[str, object] = {
        "config_path": "builtin:test",
        "root_dir": tmp_path,
        "language": "python",
        "public_language": "python",
        "languages": ["python"],
        "language_selection": "explicit",
        "rule_count": 1,
        "applicable_rule_count": 1,
        "scope": {},
    }
    monkeypatch.setattr(
        ast_scan,
        "_read_physical_text",
        lambda _path: (_ for _ in ()).throw(PermissionError(13, "denied", str(target))),
    )
    payload = ast_scan._run_ast_scan_payload(
        project_cfg,
        rules,
        routing_reason="ruleset",
        prepared_scope=([str(target)], fake_scanner),  # type: ignore[arg-type]
        ruleset_name="test",
    )
    assert payload["partial"] is True
    assert payload["partial_reason"] == "unreadable_path"
    remediation = str(payload["remediation"])
    assert "read attempt(s)" in remediation
    assert "Discovery or reading was incomplete" in remediation


def test_search_format_json_on_tty_skips_tty_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_dir = tmp_path / "src"
    target_dir.mkdir()
    (target_dir / "a.py").write_text("hello\n", encoding="utf-8")
    captured: list[SearchConfig] = []

    def _capture_execute(**kwargs: object) -> None:
        cfg = kwargs["config"]
        assert isinstance(cfg, SearchConfig)
        captured.append(cfg)

    monkeypatch.setattr("tensor_grep.cli.main._stdout_isatty", lambda: True)
    monkeypatch.setattr("tensor_grep.cli.routers.search._execute_search_command", _capture_execute)

    res_fmt = CliRunner().invoke(app, ["search", "--format", "json", "hello", str(target_dir)])
    assert res_fmt.exit_code == 0, res_fmt.output
    res_plain = CliRunner().invoke(app, ["search", "hello", str(target_dir)])
    assert res_plain.exit_code == 0, res_plain.output

    assert captured[0].max_columns is None
    assert captured[0].with_filename is False
    # Control arm: plain search on a TTY keeps the TTY defaults.
    assert captured[1].max_columns == 300
    assert captured[1].with_filename is True


def test_agent_installer_jsonc_bom_comment_only(tmp_path: Path) -> None:
    config = tmp_path / "mcp.json"
    config.write_bytes(b"\xef\xbb\xbf // just a comment\n")

    changed = agent_installer._update_json_mcp(config, add_entry=True, home_dir=tmp_path)
    assert changed is True
    data = json.loads(config.read_text(encoding="utf-8"))
    assert "tensor_grep" in data["mcpServers"]
