"""Cycle 15 regression tests for CLI routing, AST workflows, MCP, installer, and launcher."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from tensor_grep.cli import agent_installer, ast_workflow_rules, ast_workflows, windows_launcher
from tensor_grep.cli.bootstrap_search_guards import explicit_json_format, explicit_rg_format
from tensor_grep.cli.mcp import explore as mcp_explore
from tensor_grep.cli.mcp_tool_discovery import _META_ACTIONS_MAP, discover_mcp_tools
from tensor_grep.core.result import MatchLine, SearchResult


def _run_tg(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["TG_DISABLE_NATIVE_TG"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep", *args],
        input=input_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )


def test_explicit_format_guards_use_last_wins() -> None:
    assert explicit_rg_format(["--format", "json", "--format", "rg"]) is True
    assert explicit_rg_format(["--format", "rg", "--format", "json"]) is False
    assert explicit_rg_format(["--format=json", "--format=rg"]) is True
    assert explicit_rg_format(["--format=rg", "--format=json"]) is False
    assert explicit_rg_format(["--format", "rg", "--format"]) is False

    assert explicit_json_format(["--format", "rg", "--format", "json"]) is True
    assert explicit_json_format(["--format", "json", "--format", "rg"]) is False
    assert explicit_json_format(["--format=rg", "--format=json"]) is True
    assert explicit_json_format(["--format=json", "--format=rg"]) is False
    assert explicit_json_format(["--format", "json", "--format"]) is False


def test_repeated_format_flags_enforce_json_contract(tmp_path: Path) -> None:
    target = tmp_path / "a.py"
    target.write_text("hello world\n", encoding="utf-8")

    # --format rg --format json --json -l -> last wins is json, so -l must refuse exit 2
    proc_l = _run_tg(
        "search", "--format", "rg", "--format", "json", "--json", "-l", "hello", str(target)
    )
    assert proc_l.returncode == 2
    payload_l = json.loads(proc_l.stdout)
    assert payload_l["error"] == "unsupported_flag"

    # --format rg --format json --json -b -> last wins is json, so -b must refuse exit 2
    proc_b = _run_tg(
        "search", "--format", "rg", "--format", "json", "--json", "-b", "hello", str(target)
    )
    assert proc_b.returncode == 2
    payload_b = json.loads(proc_b.stdout)
    assert payload_b["error"] == "unsupported_flag"


def test_format_json_emits_structured_error_envelope(tmp_path: Path) -> None:
    existing = tmp_path / "a.py"
    existing.write_text("hello\n", encoding="utf-8")
    missing = tmp_path / "missing.py"

    for args, expected_code in (
        (("search", "--format", "json", "hello", str(missing)), "path_not_found"),
        (("search", "--format", "json", "", str(existing)), "empty_pattern"),
        (("search", "--format", "json", "[", str(existing)), "invalid_regex"),
    ):
        proc = _run_tg(*args)
        assert proc.returncode == 2
        payload = json.loads(proc.stdout)
        assert payload["error"] == expected_code


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows launcher test")
def test_windows_stale_com_bridges_skips_missing_parent_dir(tmp_path: Path) -> None:
    missing_dir = tmp_path / "nonexistent_bin"
    missing_tg = missing_dir / "tg.exe"
    native_tg = tmp_path / "native" / "tg.exe"
    native_tg.parent.mkdir(parents=True)
    native_tg.write_bytes(b"")

    with (
        patch.object(windows_launcher, "_managed_native_frontdoor_path", return_value=native_tg),
        patch.object(
            windows_launcher,
            "_windows_managed_compat_shim_dirs",
            return_value={windows_launcher._windows_path_part_key(str(missing_dir))},
        ),
        patch.object(
            windows_launcher,
            "_windows_report_only_path_tg_candidates",
            return_value=[missing_tg],
        ),
        patch.dict(os.environ, {"PATH": f"{missing_dir};{native_tg.parent}"}),
    ):
        result = windows_launcher._windows_stale_tensor_grep_com_bridges("2.1.20", native_tg)
    assert result == []


def test_search_refuses_stdin_patterns_and_stdin_target() -> None:
    proc = _run_tg("search", "--json", "-f", "-", "-", input_text="hello\n")
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["error"] == "unsupported_flag"
    assert "stdin" in payload["detail"].lower()


def test_search_cpu_refuses_stdin_target_explicitly() -> None:
    proc = _run_tg("search", "--cpu", "--json", "hello", "-", input_text="hello world\n")
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["error"] == "unsupported_flag"
    assert "stdin" in payload["detail"].lower()


def test_agent_installer_toml_triple_quoted_inline_table(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    original = (
        'mcp_servers = { other = { args = ["""a"b,tensor_grep=1}"""] }, '
        'tensor_grep = { command = "old" } }\n'
    )
    config.write_text(original, encoding="utf-8")

    changed = agent_installer._update_toml_codex(config, add_entry=True, home_dir=tmp_path)
    assert changed is True
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert "other" in parsed["mcp_servers"]
    assert parsed["mcp_servers"]["other"]["args"] == ['a"b,tensor_grep=1}']
    assert "tensor_grep" in parsed["mcp_servers"]

    removed = agent_installer._update_toml_codex(config, add_entry=False, home_dir=tmp_path)
    assert removed is True
    parsed_after = tomllib.loads(config.read_text(encoding="utf-8"))
    assert "other" in parsed_after["mcp_servers"]
    assert "tensor_grep" not in parsed_after["mcp_servers"]


def test_agent_installer_toml_multiline_inline_table_fails_loudly(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        'mcp_servers = {\n  other = { command = "a" },\n  tensor_grep = { command = "old" }\n}\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="inline or multiline"):
        agent_installer._update_toml_codex(config, add_entry=True, home_dir=tmp_path)
    with pytest.raises(ValueError, match="inline or multiline"):
        agent_installer._update_toml_codex(config, add_entry=False, home_dir=tmp_path)


def test_agent_installer_toml_multiline_triple_quoted_strings_in_inline_table(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    original = (
        "# header comment\n"
        'mcp_servers = { other = { args = ["""line1\n'
        'line2 \\"quoted\\", tensor_grep = 1 }"""] }, '
        "lit = { args = ['''C:\\dir\\\n"
        "next'''] }, "
        'tensor_grep = { command = "old" } } # trailing comment\n'
        "\n"
        "[features]\n"
        "enabled = true\n"
    )
    parsed_original = tomllib.loads(original)
    config.write_text(original, encoding="utf-8")

    changed = agent_installer._update_toml_codex(config, add_entry=True, home_dir=tmp_path)
    assert changed is True
    installed_text = config.read_text(encoding="utf-8")
    assert "# header comment" in installed_text
    assert "# trailing comment" in installed_text
    parsed = tomllib.loads(installed_text)
    assert parsed["features"] == {"enabled": True}
    assert parsed["mcp_servers"]["other"] == parsed_original["mcp_servers"]["other"]
    assert parsed["mcp_servers"]["lit"] == parsed_original["mcp_servers"]["lit"]
    assert "tensor_grep" in parsed["mcp_servers"]
    assert parsed["mcp_servers"]["tensor_grep"]["args"] == ["mcp"]

    removed = agent_installer._update_toml_codex(config, add_entry=False, home_dir=tmp_path)
    assert removed is True
    removed_text = config.read_text(encoding="utf-8")
    assert "# header comment" in removed_text
    assert "# trailing comment" in removed_text
    parsed_after = tomllib.loads(removed_text)
    assert parsed_after["features"] == {"enabled": True}
    assert parsed_after["mcp_servers"]["other"] == parsed_original["mcp_servers"]["other"]
    assert parsed_after["mcp_servers"]["lit"] == parsed_original["mcp_servers"]["lit"]
    assert "tensor_grep" not in parsed_after["mcp_servers"]


def test_agent_installer_toml_multiline_trailing_quotes_and_unclosed_string(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    original = (
        'mcp_servers = { other = { args = ["""line1\n'
        'end""""", """x\n'
        'y\\""""] }, '
        "lit = { args = ['''a\n"
        "b''''' , '''c\n"
        "d\\'''] }, "
        'tensor_grep = { command = "old" } }\n'
    )
    parsed_original = tomllib.loads(original)
    config.write_text(original, encoding="utf-8")

    assert agent_installer._update_toml_codex(config, add_entry=True, home_dir=tmp_path) is True
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["other"] == parsed_original["mcp_servers"]["other"]
    assert parsed["mcp_servers"]["lit"] == parsed_original["mcp_servers"]["lit"]
    assert "tensor_grep" in parsed["mcp_servers"]

    assert agent_installer._update_toml_codex(config, add_entry=False, home_dir=tmp_path) is True
    parsed_after = tomllib.loads(config.read_text(encoding="utf-8"))
    assert "tensor_grep" not in parsed_after["mcp_servers"]
    assert parsed_after["mcp_servers"]["other"] == parsed_original["mcp_servers"]["other"]
    assert parsed_after["mcp_servers"]["lit"] == parsed_original["mcp_servers"]["lit"]

    unclosed = tmp_path / "unclosed.toml"
    unclosed.write_text(
        'mcp_servers = { other = { args = ["""line1\nunclosed } }\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="inline or multiline"):
        agent_installer._update_toml_codex(unclosed, add_entry=True, home_dir=tmp_path)
    with pytest.raises(ValueError, match="inline or multiline"):
        agent_installer._update_toml_codex(unclosed, add_entry=False, home_dir=tmp_path)


def test_agent_installer_json_bom_whitespace_only(tmp_path: Path) -> None:
    config = tmp_path / "mcp.json"
    config.write_bytes(b"\xef\xbb\xbf   ")

    changed = agent_installer._update_json_mcp(config, add_entry=True, home_dir=tmp_path)
    assert changed is True
    data = json.loads(config.read_text(encoding="utf-8"))
    assert "tensor_grep" in data["mcpServers"]


def test_extract_rule_member_patterns_rejects_sibling_constraints(tmp_path: Path) -> None:
    assert ast_workflow_rules._extract_rule_member_patterns({"rule": {"pattern": "foo"}}) == ["foo"]
    assert (
        ast_workflow_rules._extract_rule_member_patterns({
            "rule": {"pattern": "foo", "not": {"pattern": "bar"}}
        })
        is None
    )
    assert (
        ast_workflow_rules._extract_rule_member_patterns({
            "rule": {"pattern": "foo", "inside": {"pattern": "baz"}}
        })
        is None
    )

    from tensor_grep.cli import ast_scan

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "mixed.yml").write_text(
        "rules:\n"
        "  - id: simple\n"
        "    language: python\n"
        "    pattern: foo()\n"
        "  - id: constrained\n"
        "    language: python\n"
        "    rule:\n"
        "      pattern: bar()\n"
        "      not:\n"
        "        pattern: baz()\n",
        encoding="utf-8",
    )
    cfg = {"root_dir": str(tmp_path), "rule_dirs": ["rules"], "language": "python"}
    with pytest.raises(ValueError, match=r"constrained.*unsupported constraints.*not"):
        ast_workflow_rules._load_rule_specs_and_meta(cfg)
    with pytest.raises(ValueError, match=r"constrained.*unsupported constraints.*not"):
        ast_scan._load_inline_rule_specs(
            (rules_dir / "mixed.yml").read_text(encoding="utf-8"),
            default_language="python",
        )


def test_scan_composite_evidence_deduplicated_and_inline_skips_search_project(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("foo()\n", encoding="utf-8")
    (tmp_path / "sgconfig.yml").write_text("ruleDirs: [rules]\n", encoding="utf-8")
    (tmp_path / "rules").mkdir()

    class AstGrepWrapperBackend:
        def search_project(self, root: str, cfg_path: str) -> dict[str, SearchResult]:
            raise AssertionError("search_project must not be called for inline_rules")

        def search_many(
            self, paths: list[str], pattern: str, config: object = None
        ) -> SearchResult:
            return SearchResult(
                matches=[
                    MatchLine(
                        file=str(sample),
                        line_number=1,
                        text="foo()",
                        start_byte=0,
                        end_byte=5,
                    )
                ],
                total_files=1,
                total_matches=1,
                matched_file_paths=[str(sample)],
            )

    fake_wrapper = AstGrepWrapperBackend()
    inline_yaml = (
        "id: dup-composite\n"
        "language: python\n"
        "rule:\n"
        "  any:\n"
        "    - pattern: foo()\n"
        "    - pattern: $FN()\n"
    )
    with (
        patch.object(ast_workflows, "_get_cached_backend", return_value=fake_wrapper),
        patch.object(ast_workflows, "_select_ast_backend_for_rule", return_value=fake_wrapper),
        patch.object(ast_workflows, "_rule_member_patterns", return_value=["foo()", "$FN()"]),
    ):
        rc = ast_workflows.scan_command(
            inline_rules=inline_yaml,
            path=str(tmp_path),
            json_mode=True,
        )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["findings"]) == 1
    finding = payload["findings"][0]
    assert finding["matches"] == 1
    assert finding["evidence"][0]["match_count"] == 1


def test_run_command_allows_empty_string_rewrite_in_interactive_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = tmp_path / "a.py"
    sample.write_text("x = 1\n", encoding="utf-8")
    rc = ast_workflows.run_command(
        pattern="nonexistent_symbol_xyz()",
        path=str(tmp_path),
        rewrite="",
        interactive=True,
        lang="python",
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "--interactive requires --rewrite" not in err


def test_mcp_tool_discovery_includes_fast_context() -> None:
    assert "fast_context" in _META_ACTIONS_MAP["tg_explore"]
    discovered = json.loads(discover_mcp_tools("fast context explore", limit=5))
    assert any(item["name"] == "tg_explore" for item in discovered["tools"])


@pytest.mark.parametrize(
    "bad_deadline",
    [float("nan"), float("inf"), float("-inf"), 0, -1, True, 10**400, -(10**400)],
)
def test_mcp_explore_fast_context_rejects_invalid_deadline(
    tmp_path: Path, bad_deadline: object
) -> None:
    raw = mcp_explore.tg_explore(
        action="fast_context",
        query="hello",
        path=str(tmp_path),
        deadline=bad_deadline,  # type: ignore[arg-type]
    )
    payload = json.loads(raw)
    assert payload["error"]["code"] == "invalid_input"
