"""Cycle 19 regression tests for Slice B CLI, AST workflow, and MCP audit fixes."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import ast_workflow_rules, bootstrap, error_handling
from tensor_grep.cli.main import app
from tensor_grep.cli.mcp import capabilities as mcp_capabilities
from tensor_grep.cli.mcp import explore as mcp_explore
from tensor_grep.cli.routers.search_flag_resolution import resolve_search_flags
from tensor_grep.core.config import SearchConfig


def _resolve_from_raw(raw_args: list[str], *, mmap_default: bool = True, line_number: bool = False):
    return resolve_search_flags(
        raw_search_args=raw_args,
        color_source_name=None,
        invert_match="-v" in raw_args or "--invert-match" in raw_args,
        no_invert_match="--no-invert-match" in raw_args,
        hidden="-." in raw_args or "--hidden" in raw_args,
        no_hidden="--no-hidden" in raw_args,
        ignore_file_case_insensitive="--ignore-file-case-insensitive" in raw_args,
        no_ignore_file_case_insensitive="--no-ignore-file-case-insensitive" in raw_args,
        fixed_strings="-F" in raw_args or "--fixed-strings" in raw_args,
        no_fixed_strings="--no-fixed-strings" in raw_args,
        pcre2="-P" in raw_args or "--pcre2" in raw_args,
        no_pcre2="--no-pcre2" in raw_args,
        engine="default",
        auto_hybrid_regex="--auto-hybrid-regex" in raw_args,
        no_auto_hybrid_regex="--no-auto-hybrid-regex" in raw_args,
        multiline="-U" in raw_args or "--multiline" in raw_args,
        no_multiline="--no-multiline" in raw_args,
        multiline_dotall="--multiline-dotall" in raw_args,
        no_multiline_dotall="--no-multiline-dotall" in raw_args,
        crlf="--crlf" in raw_args,
        no_crlf="--no-crlf" in raw_args,
        glob_case_insensitive="--glob-case-insensitive" in raw_args,
        no_glob_case_insensitive="--no-glob-case-insensitive" in raw_args,
        ignore="--ignore" in raw_args,
        no_ignore="--no-ignore" in raw_args,
        ignore_dot="--ignore-dot" in raw_args,
        no_ignore_dot="--no-ignore-dot" in raw_args,
        ignore_exclude="--ignore-exclude" in raw_args,
        no_ignore_exclude="--no-ignore-exclude" in raw_args,
        ignore_files="--ignore-files" in raw_args,
        no_ignore_files="--no-ignore-files" in raw_args,
        ignore_global="--ignore-global" in raw_args,
        no_ignore_global="--no-ignore-global" in raw_args,
        ignore_parent="--ignore-parent" in raw_args,
        no_ignore_parent="--no-ignore-parent" in raw_args,
        ignore_vcs="--ignore-vcs" in raw_args,
        no_ignore_vcs="--no-ignore-vcs" in raw_args,
        require_git="--require-git" in raw_args,
        no_require_git="--no-require-git" in raw_args,
        ignore_case="-i" in raw_args or "--ignore-case" in raw_args,
        case_sensitive="-s" in raw_args or "--case-sensitive" in raw_args,
        smart_case="-S" in raw_args or "--smart-case" in raw_args,
        color="auto",
        search_zip="-z" in raw_args or "--search-zip" in raw_args,
        no_search_zip="--no-search-zip" in raw_args,
        mmap=mmap_default,
        no_mmap="--no-mmap" in raw_args,
        unicode="--unicode" in raw_args,
        no_unicode="--no-unicode" in raw_args,
        pcre2_unicode="--pcre2-unicode" in raw_args,
        no_pcre2_unicode="--no-pcre2-unicode" in raw_args,
        text="-a" in raw_args or "--text" in raw_args,
        no_text="--no-text" in raw_args,
        binary="--binary" in raw_args,
        no_binary="--no-binary" in raw_args,
        one_file_system="--one-file-system" in raw_args,
        no_one_file_system="--no-one-file-system" in raw_args,
        block_buffered="--block-buffered" in raw_args,
        no_block_buffered="--no-block-buffered" in raw_args,
        byte_offset="-b" in raw_args or "--byte-offset" in raw_args,
        no_byte_offset="--no-byte-offset" in raw_args,
        column="--column" in raw_args,
        no_column="--no-column" in raw_args,
        include_zero="--include-zero" in raw_args,
        no_include_zero="--no-include-zero" in raw_args,
        line_buffered="--line-buffered" in raw_args,
        no_line_buffered="--no-line-buffered" in raw_args,
        max_columns_preview="--max-columns-preview" in raw_args,
        no_max_columns_preview="--no-max-columns-preview" in raw_args,
        trim="--trim" in raw_args,
        no_trim="--no-trim" in raw_args,
        json_mode="--json" in raw_args,
        no_json="--no-json" in raw_args,
        ignore_messages="--ignore-messages" in raw_args,
        no_ignore_messages="--no-ignore-messages" in raw_args,
        messages="--messages" in raw_args,
        no_messages="--no-messages" in raw_args,
        stats="--stats" in raw_args,
        no_stats="--no-stats" in raw_args,
        encoding="auto",
        no_encoding="--no-encoding" in raw_args,
        pre=None,
        no_pre="--no-pre" in raw_args,
        context_separator="--",
        no_context_separator="--no-context-separator" in raw_args,
        with_filename="-H" in raw_args or "--with-filename" in raw_args,
        no_filename="-I" in raw_args or "--no-filename" in raw_args,
        line_number=line_number,
        line_number_explicit=False,
    )


@pytest.mark.parametrize(
    ("pos_flag", "neg_flag", "pos_attr", "neg_attr"),
    [
        ("-v", "--no-invert-match", "invert_match", "no_invert_match"),
        ("-.", "--no-hidden", "hidden", "no_hidden"),
        (
            "--ignore-file-case-insensitive",
            "--no-ignore-file-case-insensitive",
            "ignore_file_case_insensitive",
            "no_ignore_file_case_insensitive",
        ),
        ("-z", "--no-search-zip", "search_zip", "no_search_zip"),
        ("--mmap", "--no-mmap", "mmap", "no_mmap"),
        ("--unicode", "--no-unicode", "unicode", "no_unicode"),
        ("--pcre2-unicode", "--no-pcre2-unicode", "pcre2_unicode", "no_pcre2_unicode"),
        ("-a", "--no-text", "text", "no_text"),
        ("--binary", "--no-binary", "binary", "no_binary"),
        ("--one-file-system", "--no-one-file-system", "one_file_system", "no_one_file_system"),
        ("--block-buffered", "--no-block-buffered", "block_buffered", "no_block_buffered"),
        ("-b", "--no-byte-offset", "byte_offset", "no_byte_offset"),
        ("--column", "--no-column", "column", "no_column"),
        ("--include-zero", "--no-include-zero", "include_zero", "no_include_zero"),
        ("--line-buffered", "--no-line-buffered", "line_buffered", "no_line_buffered"),
        (
            "--max-columns-preview",
            "--no-max-columns-preview",
            "max_columns_preview",
            "no_max_columns_preview",
        ),
        ("--trim", "--no-trim", "trim", "no_trim"),
        ("--json", "--no-json", "json_mode", "no_json"),
        ("--ignore-messages", "--no-ignore-messages", "ignore_messages", "no_ignore_messages"),
        ("--messages", "--no-messages", "messages", "no_messages"),
        ("--stats", "--no-stats", "stats", "no_stats"),
        ("-H", "-I", "with_filename", "no_filename"),
    ],
)
def test_b01_all_opposing_pairs_last_flag_wins(
    pos_flag: str, neg_flag: str, pos_attr: str, neg_attr: str
) -> None:
    res_pos_last = _resolve_from_raw([neg_flag, pos_flag, "pat", "."])
    assert getattr(res_pos_last, pos_attr) is True
    assert getattr(res_pos_last, neg_attr) is False

    res_neg_last = _resolve_from_raw([pos_flag, neg_flag, "pat", "."])
    assert getattr(res_neg_last, pos_attr) is False
    assert getattr(res_neg_last, neg_attr) is True


def test_b01_line_number_and_value_no_value_pairs_last_flag_wins() -> None:
    # -n / -N last-wins and auto-TTY fallback when neither appears
    r_pos = _resolve_from_raw(["-N", "-n", "pat", "."], line_number=False)
    assert r_pos.line_number is True
    assert r_pos.line_number_explicit is True

    r_neg = _resolve_from_raw(["-n", "-N", "pat", "."], line_number=True)
    assert r_neg.line_number is False
    assert r_neg.line_number_explicit is True

    r_auto = _resolve_from_raw(["pat", "."], line_number=True)
    assert r_auto.line_number is True
    assert r_auto.line_number_explicit is False

    # --encoding / --no-encoding
    r_enc_off = _resolve_from_raw(["-E", "utf-8", "--no-encoding", "pat", "."])
    assert r_enc_off.encoding == "auto"
    assert r_enc_off.no_encoding is True
    r_enc_on = _resolve_from_raw(["--no-encoding", "--encoding", "latin-1", "pat", "."])
    assert r_enc_on.encoding == "latin-1"
    assert r_enc_on.no_encoding is False

    # --pre / --no-pre
    r_pre_off = _resolve_from_raw(["--pre", "cat", "--no-pre", "pat", "."])
    assert r_pre_off.pre is None
    assert r_pre_off.no_pre is True
    r_pre_on = _resolve_from_raw(["--no-pre", "--pre", "zcat", "pat", "."])
    assert r_pre_on.pre == "zcat"
    assert r_pre_on.no_pre is False

    # --context-separator / --no-context-separator
    r_sep_off = _resolve_from_raw([
        "--context-separator",
        "==",
        "--no-context-separator",
        "pat",
        ".",
    ])
    assert r_sep_off.context_separator == "--"
    assert r_sep_off.no_context_separator is True
    r_sep_on = _resolve_from_raw([
        "--no-context-separator",
        "--context-separator",
        "==",
        "pat",
        ".",
    ])
    assert r_sep_on.context_separator == "=="
    assert r_sep_on.no_context_separator is False


def test_b02_rust_first_search_gates_unsafe_flags_and_preserves_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("TG_RUST_FIRST_SEARCH", "1")
    monkeypatch.setenv("TG_FORCE_CPU", "1")
    monkeypatch.delenv("TG_REEXEC_GUARD", raising=False)

    delegated: list[list[str]] = []
    fallback_calls: list[str] = []

    monkeypatch.setattr(
        "tensor_grep.cli.bootstrap_search_guards.resolve_native_or_exit", lambda: Path("tg")
    )
    monkeypatch.setattr(
        bootstrap, "_run_native_tg_search", lambda _bin, args: delegated.append(list(args)) or 0
    )
    monkeypatch.setattr(bootstrap, "_run_full_cli", lambda: fallback_calls.append("full_cli"))
    monkeypatch.setattr(
        bootstrap, "_run_rg_passthrough", lambda _bin, _args: fallback_calls.append("rg") or 0
    )
    monkeypatch.setattr(bootstrap, "_search_args_include_guarded_broad_root", lambda _args: False)
    monkeypatch.setattr(bootstrap, "_search_args_include_unbounded_broad_scan", lambda _args: False)
    monkeypatch.setattr(
        bootstrap, "_search_args_include_obviously_invalid_regex", lambda _args: False
    )

    # Unsafe flags (-e, -f, -U, --multiline, --multiline-dotall) must NOT delegate natively
    for unsafe_args in [
        ["search", "-e", "foo", str(tmp_path)],
        ["search", "--regexp", "foo", str(tmp_path)],
        ["search", "-f", "pats.txt", str(tmp_path)],
        ["search", "--file", "pats.txt", str(tmp_path)],
        ["search", "-U", "foo", str(tmp_path)],
        ["search", "--multiline", "foo", str(tmp_path)],
        ["search", "--multiline-dotall", "foo", str(tmp_path)],
    ]:
        delegated.clear()
        fallback_calls.clear()
        monkeypatch.setattr(sys, "argv", ["tg", *unsafe_args])
        try:
            bootstrap.main_entry()
        except SystemExit:
            pass
        assert delegated == [], f"{unsafe_args} should not delegate natively"
        assert fallback_calls, f"{unsafe_args} should fall back to rg or full CLI"

    # Safe bare search with TG_RUST_FIRST_SEARCH=1 + TG_FORCE_CPU=1 delegates with --cpu injected
    delegated.clear()
    monkeypatch.setattr(sys, "argv", ["tg", "search", "foo", str(tmp_path)])
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.main_entry()
    assert exc_info.value.code == 0
    assert delegated == [["foo", str(tmp_path), "--cpu"]]


def test_b03_pcre2_inline_flag_fallback_respects_no_pcre2_and_no_auto_hybrid_regex() -> None:
    assert error_handling._eligible_for_pcre2_inline_flag_fallback(SearchConfig()) is True
    assert (
        error_handling._eligible_for_pcre2_inline_flag_fallback(SearchConfig(no_pcre2=True))
        is False
    )
    assert (
        error_handling._eligible_for_pcre2_inline_flag_fallback(
            SearchConfig(no_auto_hybrid_regex=True)
        )
        is False
    )


def test_b04_color_vs_pretty_last_wins_and_ripgrep_cmd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = RipgrepBackend()
    monkeypatch.setattr(backend, "_get_binary_name", lambda: "rg")
    target = str(tmp_path)

    # --color never -p -> -p wins, --color never dropped
    r_p_wins = _resolve_from_raw(["--color", "never", "-p", "pat", target])
    assert r_p_wins.color == "auto"
    assert r_p_wins.color_explicit is False
    cmd_p_wins = backend._build_cmd(
        "pat",
        target,
        SearchConfig(pretty=True, color=r_p_wins.color, color_explicit=r_p_wins.color_explicit),
        json_mode=False,
    )
    assert "--pretty" in cmd_p_wins
    assert "--color" not in cmd_p_wins

    # -p --color never -> --color never forwarded
    r_c_wins = _resolve_from_raw(["-p", "--color", "never", "pat", target])
    assert r_c_wins.color == "never"
    assert r_c_wins.color_explicit is True
    cmd_c_wins = backend._build_cmd(
        "pat",
        target,
        SearchConfig(pretty=True, color=r_c_wins.color, color_explicit=r_c_wins.color_explicit),
        json_mode=False,
    )
    assert "--color" in cmd_c_wins and "never" in cmd_c_wins

    # bare -p -> omits --color auto
    r_bare_p = _resolve_from_raw(["-p", "pat", target])
    cmd_bare_p = backend._build_cmd(
        "pat",
        target,
        SearchConfig(pretty=True, color=r_bare_p.color, color_explicit=r_bare_p.color_explicit),
        json_mode=False,
    )
    assert "--pretty" in cmd_bare_p
    assert "--color" not in cmd_bare_p

    # -p --color auto -> forwards --color auto
    r_p_auto = _resolve_from_raw(["-p", "--color", "auto", "pat", target])
    cmd_p_auto = backend._build_cmd(
        "pat",
        target,
        SearchConfig(pretty=True, color=r_p_auto.color, color_explicit=r_p_auto.color_explicit),
        json_mode=False,
    )
    assert "--color" in cmd_p_auto and "auto" in cmd_p_auto


def test_b05_lsp_probe_timeout_rejects_non_positive_non_finite() -> None:
    runner = CliRunner()
    for bad in ["nan", "inf", "-inf", "0", "-1"]:
        res = runner.invoke(app, ["lsp", "--debug-trace", "python", "--probe-timeout-seconds", bad])
        assert res.exit_code == 2, f"Expected exit 2 for {bad}, got {res.exit_code}: {res.output}"

    seen: dict[str, object] = {}

    class _FakeManager:
        def provider_debug_trace(
            self,
            *,
            language: str,
            workspace_root: Path,
            probe_timeout_seconds: float | None = None,
        ) -> dict[str, object]:
            seen["language"] = language
            seen["probe_timeout_seconds"] = probe_timeout_seconds
            return {"status": {"health_status": "ready"}}

    with patch("tensor_grep.cli.lsp_external_provider.ExternalLSPProviderManager", _FakeManager):
        ok_res = runner.invoke(
            app, ["lsp", "--debug-trace", "python", "--probe-timeout-seconds", "1.5"]
        )
    assert ok_res.exit_code == 0, ok_res.output
    assert seen == {"language": "python", "probe_timeout_seconds": 1.5}


def test_b01_structured_json_respects_json_no_json_last_wins(tmp_path: Path) -> None:
    runner = CliRunner()
    # --json --no-json on empty pattern must emit plain-text error (structured_json=False), not JSON
    res_off = runner.invoke(app, ["search", "--json", "--no-json", "-e", "", str(tmp_path)])
    assert res_off.exit_code == 2
    assert not res_off.output.lstrip().startswith("{"), res_off.output

    # --no-json --json on empty pattern must emit JSON error (structured_json=True)
    res_on = runner.invoke(app, ["search", "--no-json", "--json", "-e", "", str(tmp_path)])
    assert res_on.exit_code == 2
    payload = json.loads(res_on.output)
    assert payload["error"] == "empty_pattern"


def test_b06_tg_sql_validates_limits_and_deadline_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    for bad_limit in [0, -1, True]:
        payload = json.loads(
            mcp_capabilities.tg_sql("SELECT 1", path=str(tmp_path), limit=bad_limit)
        )
        assert payload["error"]["code"] == "invalid_input"

    for bad_files in [0, -5, False]:
        payload = json.loads(
            mcp_capabilities.tg_sql("SELECT 1", path=str(tmp_path), max_repo_files=bad_files)
        )
        assert payload["error"]["code"] == "invalid_input"

    def _fake_sql_timeout(**_kwargs: object) -> None:
        print(json.dumps({"error": "query_deadline_exceeded", "deadline_exceeded": True}))

    with patch("tensor_grep.cli.sql_query.sql_command", side_effect=_fake_sql_timeout):
        payload = json.loads(mcp_capabilities.tg_sql("SELECT 1", path=str(tmp_path)))
    assert payload["error"]["code"] == "deadline_exceeded"
    assert payload["incomplete"]["status"] is True


def test_b07_mcp_error_envelopes_for_discover_tools_and_devices() -> None:
    with patch(
        "tensor_grep.cli.mcp_tool_discovery.discover_mcp_tools",
        side_effect=RuntimeError("boom"),
    ):
        discover_payload = json.loads(mcp_capabilities.tg_discover_tools("search"))
    assert discover_payload["error"]["code"] == "internal_error"
    assert "mcp_contract_version" in discover_payload

    with patch(
        "tensor_grep.cli.mcp_server.collect_device_inventory", side_effect=RuntimeError("gpu fail")
    ):
        devices_payload = json.loads(mcp_explore.tg_devices(json_output=True))
    assert devices_payload["error"]["code"] == "internal_error"
    assert "mcp_contract_version" in devices_payload


def test_b08_reject_constrained_rule_validates_pattern_and_any() -> None:
    # Malformed non-string rule.pattern and malformed rule.any must raise ValueError;
    # empty-string rule.pattern is intentionally left for _empty_rule_ids() callers.
    for bad_rule in [
        {"id": "r1", "rule": {"pattern": ["a", "b"]}},
        {"id": "r2", "rule": {"pattern": None}},
        {"id": "r4", "rule": {"any": []}},
        {"id": "r5", "rule": {"any": "not-a-list"}},
    ]:
        with pytest.raises(ValueError):
            ast_workflow_rules._reject_constrained_rule(bad_rule, str(bad_rule["id"]))

    ast_workflow_rules._reject_constrained_rule(
        {"id": "r_empty", "rule": {"pattern": ""}}, "r_empty"
    )
    ast_workflow_rules._reject_constrained_rule(
        {"id": "r_space", "rule": {"pattern": "   "}}, "r_space"
    )

    # Intentional behavior preserved for rule.all and rule.not
    ast_workflow_rules._reject_constrained_rule({"id": "r_all", "rule": {"all": []}}, "r_all")
    ast_workflow_rules._reject_constrained_rule({"id": "r_not", "rule": {"not": {}}}, "r_not")


def test_b09_raw_search_args_none_fallback_engine_and_pcre2() -> None:
    res_no_pcre2 = resolve_search_flags(
        raw_search_args=None,
        color_source_name="DEFAULT",
        invert_match=False,
        no_invert_match=False,
        hidden=False,
        no_hidden=False,
        ignore_file_case_insensitive=False,
        no_ignore_file_case_insensitive=False,
        fixed_strings=False,
        no_fixed_strings=False,
        pcre2=True,
        no_pcre2=True,
        engine="pcre2",
        auto_hybrid_regex=False,
        no_auto_hybrid_regex=False,
        multiline=False,
        no_multiline=False,
        multiline_dotall=False,
        no_multiline_dotall=False,
        crlf=False,
        no_crlf=False,
        glob_case_insensitive=False,
        no_glob_case_insensitive=False,
        ignore=False,
        no_ignore=False,
        ignore_dot=False,
        no_ignore_dot=False,
        ignore_exclude=False,
        no_ignore_exclude=False,
        ignore_files=False,
        no_ignore_files=False,
        ignore_global=False,
        no_ignore_global=False,
        ignore_parent=False,
        no_ignore_parent=False,
        ignore_vcs=False,
        no_ignore_vcs=False,
        require_git=False,
        no_require_git=False,
        ignore_case=False,
        case_sensitive=False,
        smart_case=False,
        color="auto",
        search_zip=False,
        no_search_zip=False,
        mmap=True,
        no_mmap=False,
        unicode=False,
        no_unicode=False,
        pcre2_unicode=False,
        no_pcre2_unicode=False,
        text=False,
        no_text=False,
        binary=False,
        no_binary=False,
        one_file_system=False,
        no_one_file_system=False,
        block_buffered=False,
        no_block_buffered=False,
        byte_offset=False,
        no_byte_offset=False,
        column=False,
        no_column=False,
        include_zero=False,
        no_include_zero=False,
        line_buffered=False,
        no_line_buffered=False,
        max_columns_preview=False,
        no_max_columns_preview=False,
        trim=False,
        no_trim=False,
        json_mode=False,
        no_json=False,
        ignore_messages=False,
        no_ignore_messages=False,
        messages=False,
        no_messages=False,
        stats=False,
        no_stats=False,
        encoding="auto",
        no_encoding=False,
        pre=None,
        no_pre=False,
        context_separator="--",
        no_context_separator=False,
        with_filename=False,
        no_filename=False,
        line_number=False,
        line_number_explicit=False,
    )
    assert res_no_pcre2.pcre2 is False
    assert res_no_pcre2.engine == "default"


def test_l01_pcre2_unicode_help_text() -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["search", "--help"])
    assert res.exit_code == 0
    import re

    plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    normalized = re.sub(r"[│\s]+", " ", plain)
    assert "requires PCRE2-capable ripgrep" in normalized
