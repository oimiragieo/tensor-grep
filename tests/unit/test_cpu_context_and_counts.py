"""TDD regression tests for Cycle 6 PR 5: C6-05, C6-09, C6-10."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli.formatters.json_fmt import JsonFormatter, NdjsonFormatter
from tensor_grep.cli.formatters.ripgrep_fmt import RipgrepFormatter
from tensor_grep.cli.main import app
from tensor_grep.cli.rg_post_process import post_process_matches
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine, SearchResult

_runner = CliRunner()


def _disable_rg_and_native(monkeypatch: pytest.MonkeyPatch) -> None:
    import tensor_grep.cli.main as cli_main_mod
    import tensor_grep.cli.routers.search_exec as search_exec_mod
    import tensor_grep.cli.runtime_paths as runtime_paths_mod

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: False)
    monkeypatch.setattr(runtime_paths_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(search_exec_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(cli_main_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")


def test_c6_05_post_process_extracts_full_match_and_replaces_before_losing_span() -> None:
    line = MatchLine(line_number=1, text="quickstart", file="README.md", citation_matched=True)
    ctx_before = MatchLine(
        line_number=0, text="quickstart", file="README.md", citation_matched=False
    )
    rg_ctx = MatchLine(line_number=2, text="quickstart", file="README.md", rg_kind="context")
    rg_match = MatchLine(line_number=3, text="already", file="README.md", rg_kind="match")

    # 1. -o with capturing group must emit group(0), not group(1).
    cfg_capture = SearchConfig(query_pattern="quick(start)", only_matching=True)
    assert [m.text for m in post_process_matches([line], "quick(start)", cfg_capture, True)] == [
        "quickstart"
    ]

    # 2. -o -r X must replace the matched span instead of replacing first then failing to re-match.
    cfg_replace = SearchConfig(query_pattern="quickstart", only_matching=True, replace_str="X")
    assert [m.text for m in post_process_matches([line], "quickstart", cfg_replace, True)] == ["X"]

    # 3. -o -r '[$1]' with capture group must expand capture from original span.
    cfg_group_replace = SearchConfig(
        query_pattern="quick(start)", only_matching=True, replace_str="[$1]"
    )
    assert [
        m.text for m in post_process_matches([line], "quick(start)", cfg_group_replace, True)
    ] == ["[start]"]

    # 4. -o -r '' with fixed_strings emits empty replacement string for each match.
    cfg_empty_replace = SearchConfig(
        query_pattern="quickstart", fixed_strings=True, only_matching=True, replace_str=""
    )
    assert [
        m.text for m in post_process_matches([line], "quickstart", cfg_empty_replace, True)
    ] == [""]

    # 5. Alternation where first group does not participate must still emit group(0).
    alt_line = MatchLine(line_number=1, text="bar", file="a.txt", citation_matched=True)
    cfg_alt = SearchConfig(query_pattern="(foo)|bar", only_matching=True)
    assert [m.text for m in post_process_matches([alt_line], "(foo)|bar", cfg_alt, True)] == ["bar"]

    # 6. CPU context rows (citation_matched=False) and rg-rendered rows pass through untouched.
    out = post_process_matches(
        [ctx_before, line, rg_ctx, rg_match], "quickstart", cfg_replace, True
    )
    assert [m.text for m in out] == ["quickstart", "X", "quickstart", "already"]
    assert out[0].citation_matched is False


def test_c6_05_cli_python_fallback_only_matching_and_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_rg_and_native(monkeypatch)
    target = tmp_path / "sample.md"
    target.write_text("before\nquickstart\nafter\n", encoding="utf-8", newline="\n")

    res_capture = _runner.invoke(
        app, ["search", "--cpu", "--json", "-o", "quick(start)", str(target)]
    )
    assert res_capture.exit_code == 0, res_capture.output
    doc_capture = json.loads(res_capture.stdout)
    assert [m["text"] for m in doc_capture["matches"]] == ["quickstart"]
    assert doc_capture["total_matches"] == 1

    res_replace = _runner.invoke(
        app, ["search", "--cpu", "--json", "-o", "-r", "X", "quickstart", str(target)]
    )
    assert res_replace.exit_code == 0, res_replace.output
    doc_replace = json.loads(res_replace.stdout)
    assert [m["text"] for m in doc_replace["matches"]] == ["X"]
    assert doc_replace["total_matches"] == 1

    res_group = _runner.invoke(
        app, ["search", "--cpu", "--json", "-o", "-r", "[$1]", "quick(start)", str(target)]
    )
    assert res_group.exit_code == 0, res_group.output
    doc_group = json.loads(res_group.stdout)
    assert [m["text"] for m in doc_group["matches"]] == ["[start]"]
    assert doc_group["total_matches"] == 1

    # With -C 1, context rows pass through untouched without altering match counts.
    res_ctx_only = _runner.invoke(
        app,
        ["search", "--cpu", "--json", "-o", "-C", "1", "quickstart", str(target)],
    )
    assert res_ctx_only.exit_code == 0, res_ctx_only.output
    doc_ctx_only = json.loads(res_ctx_only.stdout)
    assert doc_ctx_only["total_matches"] == 1
    assert doc_ctx_only["total_files"] == 1
    assert doc_ctx_only["match_counts_by_file"] == {str(target): 1}
    assert [
        (m["line"], m["text"], m.get("kind"), "column" in m) for m in doc_ctx_only["matches"]
    ] == [
        (1, "before", "context", False),
        (2, "quickstart", None, True),
        (3, "after", "context", False),
    ]

    res_ctx = _runner.invoke(
        app,
        ["search", "--cpu", "--json", "-o", "-r", "X", "-C", "1", "quickstart", str(target)],
    )
    assert res_ctx.exit_code == 0, res_ctx.output
    doc_ctx = json.loads(res_ctx.stdout)
    assert doc_ctx["total_matches"] == 1
    assert doc_ctx["total_files"] == 1
    assert doc_ctx["match_counts_by_file"] == {str(target): 1}
    assert [(m["line"], m["text"], m.get("kind")) for m in doc_ctx["matches"]] == [
        (1, "before", "context"),
        (2, "X", None),
        (3, "after", "context"),
    ]


def test_c6_09_is_context_match_contract() -> None:
    from tensor_grep.core.result import is_context_match

    assert is_context_match(MatchLine(line_number=1, text="a", file="f", rg_kind="context")) is True
    assert is_context_match(MatchLine(line_number=1, text="a", file="f", rg_kind="match")) is False
    assert (
        is_context_match(MatchLine(line_number=1, text="a", file="f", citation_matched=False))
        is True
    )
    assert (
        is_context_match(MatchLine(line_number=1, text="a", file="f", citation_matched=True))
        is False
    )
    assert is_context_match(MatchLine(line_number=1, text="a", file="f")) is False


def test_c6_09_cpu_context_counts_json_ndjson_and_plain_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_rg_and_native(monkeypatch)
    target = tmp_path / "README.md"
    target.write_text("before\nquickstart here\nafter\n", encoding="utf-8", newline="\n")

    res_json = _runner.invoke(
        app, ["search", "--cpu", "--json", "-C", "1", "quickstart", str(target)]
    )
    assert res_json.exit_code == 0, res_json.output
    doc = json.loads(res_json.stdout)
    assert doc["total_matches"] == 1
    assert doc["match_counts_by_file"] == {str(target): 1}
    assert [(m["line"], m["text"], m.get("kind"), "column" in m) for m in doc["matches"]] == [
        (1, "before", "context", False),
        (2, "quickstart here", None, True),
        (3, "after", "context", False),
    ]

    res_count = _runner.invoke(app, ["search", "--cpu", "-c", "-C", "1", "quickstart", str(target)])
    assert res_count.exit_code == 0, res_count.output
    assert res_count.stdout.strip() == "1"

    # Direct formatter checks on CPUBackend output (where match_counts_by_file is empty).
    cpu_cfg = SearchConfig(query_pattern="quickstart", context=1, line_number=True, column=True)
    cpu_result = CPUBackend().search(str(target), "quickstart", config=cpu_cfg)
    assert cpu_result.total_matches == 1
    assert RipgrepFormatter(cpu_cfg).format(cpu_result).splitlines() == [
        "1-before",
        "2:1:quickstart here",
        "3-after",
    ]
    assert RipgrepFormatter(SearchConfig(count=True, context=1)).format(cpu_result) == "1"

    ndjson_rows = [json.loads(line) for line in NdjsonFormatter().format(cpu_result).splitlines()]
    assert [(r["line"], r.get("kind"), "column" in r) for r in ndjson_rows] == [
        (1, "context", False),
        (2, None, False),
        (3, "context", False),
    ]
    # Also verify JsonFormatter directly with a context line whose text matches the pattern.
    tricky = SearchResult(
        matches=[
            MatchLine(line_number=1, text="quickstart", file=str(target), citation_matched=False),
            MatchLine(line_number=2, text="quickstart", file=str(target), citation_matched=True),
        ],
        total_files=1,
        total_matches=1,
        match_counts_by_file={str(target): 1},
    )
    tricky_doc = json.loads(
        JsonFormatter(SearchConfig(query_pattern="quickstart", context=1)).format(tricky)
    )
    assert [(m.get("kind"), "column" in m) for m in tricky_doc["matches"]] == [
        ("context", False),
        (None, True),
    ]


@pytest.mark.parametrize(
    ("cli_flags", "cfg_kwargs", "expected_lines"),
    [
        (["-C", "2", "-B", "1"], {"context": 2, "before_context": 1}, [3, 4, 5, 6]),
        (["-C", "2", "-A", "1"], {"context": 2, "after_context": 1}, [2, 3, 4, 5]),
        (["-C", "1", "-A", "0"], {"context": 1, "after_context": 0}, [3, 4]),
        (["-C", "1", "-B", "0"], {"context": 1, "before_context": 0}, [4, 5]),
        (["-C", "0", "-A", "2"], {"context": 0, "after_context": 2}, [4, 5, 6]),
        (
            ["-C", "2", "-B", "0", "-A", "0"],
            {"context": 2, "before_context": 0, "after_context": 0},
            [4],
        ),
    ],
)
def test_c6_10_cpu_directional_context_precedence_matches_ripgrep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_flags: list[str],
    cfg_kwargs: dict[str, int],
    expected_lines: list[int],
) -> None:
    target = tmp_path / "lines.txt"
    target.write_text(
        "line1\nline2\nline3\nquickstart\nline5\nline6\nline7\n",
        encoding="utf-8",
        newline="\n",
    )

    # Compare against real ripgrep when rg is installed.
    rg_bin = resolve_ripgrep_binary()
    if rg_bin is not None:
        rg_proc = subprocess.run(
            [str(rg_bin), "--no-config", "-n", *cli_flags, "quickstart", str(target)],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        rg_lines = [
            int(line.split(":", 1)[0].split("-", 1)[0]) for line in rg_proc.stdout.splitlines()
        ]
        assert rg_lines == expected_lines

    cpu_res = CPUBackend().search(str(target), "quickstart", config=SearchConfig(**cfg_kwargs))
    assert [m.line_number for m in cpu_res.matches] == expected_lines
    assert cpu_res.total_matches == 1

    _disable_rg_and_native(monkeypatch)
    cli_res = _runner.invoke(
        app, ["search", "--cpu", "--json", *cli_flags, "quickstart", str(target)]
    )
    assert cli_res.exit_code == 0, cli_res.output
    doc = json.loads(cli_res.stdout)
    assert [m["line"] for m in doc["matches"]] == expected_lines
    assert doc["total_matches"] == 1
    assert doc["match_counts_by_file"] == {str(target): 1}


def test_c6_post_process_invert_match_and_zero_width_unit() -> None:
    inverted = MatchLine(line_number=1, text="alpha", file="sample.txt", citation_matched=True)
    inv_ctx = MatchLine(
        line_number=2, text="function foo", file="sample.txt", citation_matched=False
    )
    rg_inv_ctx = MatchLine(line_number=3, text="function", file="sample.txt", rg_kind="context")
    cfg_invert_o = SearchConfig(query_pattern="function", invert_match=True, only_matching=True)
    out_inv_o = post_process_matches(
        [inverted, inv_ctx, rg_inv_ctx], "function", cfg_invert_o, True
    )
    assert [(m.text, m.citation_matched, m.rg_kind) for m in out_inv_o] == [
        ("alpha", True, None),
        ("function", False, None),
        ("function", None, "context"),
    ]

    cfg_invert_or = SearchConfig(
        query_pattern="function", invert_match=True, only_matching=True, replace_str="X"
    )
    out_inv_or = post_process_matches([inverted, inv_ctx], "function", cfg_invert_or, True)
    assert [(m.text, m.citation_matched, m.rg_kind) for m in out_inv_or] == [
        ("alpha", True, None),
        ("X", False, None),
    ]

    cfg_invert_r = SearchConfig(query_pattern="function", invert_match=True, replace_str="X")
    out_inv_r = post_process_matches([inverted, inv_ctx], "function", cfg_invert_r, False)
    assert [(m.text, m.citation_matched, m.rg_kind) for m in out_inv_r] == [
        ("alpha", True, None),
        ("X foo", False, None),
    ]

    # When --no-invert-match negates -v, -o extraction still runs.
    cfg_no_invert = SearchConfig(
        query_pattern="al", invert_match=True, no_invert_match=True, only_matching=True
    )
    assert [m.text for m in post_process_matches([inverted], "al", cfg_no_invert, True)] == ["al"]

    # Zero-width matches: plain -o keeps empty span, -o -r X expands to X, -o 'a*' skips
    # empty spans immediately after a non-empty match (matching Rust regex / ripgrep).
    assert [
        m.text
        for m in post_process_matches(
            [inverted], "^", SearchConfig(query_pattern="^", only_matching=True), True
        )
    ] == [""]
    assert [
        m.text
        for m in post_process_matches(
            [inverted],
            "^",
            SearchConfig(query_pattern="^", only_matching=True, replace_str="X"),
            True,
        )
    ] == ["X"]
    assert [
        m.text
        for m in post_process_matches(
            [inverted],
            "^",
            SearchConfig(query_pattern="^", only_matching=True, replace_str=""),
            True,
        )
    ] == [""]
    assert [
        m.text
        for m in post_process_matches(
            [inverted], "a*", SearchConfig(query_pattern="a*", only_matching=True), True
        )
    ] == ["a", "", "", "a"]
    assert [
        m.text
        for m in post_process_matches(
            [inverted],
            "a*",
            SearchConfig(query_pattern="a*", only_matching=True, replace_str="X"),
            True,
        )
    ] == ["X", "X", "X", "X"]

    # Zero-width alternation: Rust regex advances +1 after empty match, so '^|function' at pos 0
    # emits only the empty match on 'function foo', while 'xx function' emits '' then 'function'.
    fn_start = MatchLine(
        line_number=1, text="function foo", file="sample.txt", citation_matched=True
    )
    fn_later = MatchLine(
        line_number=2, text="xx function", file="sample.txt", citation_matched=True
    )
    cfg_alt_zw = SearchConfig(query_pattern="^|function", only_matching=True)
    assert [m.text for m in post_process_matches([fn_start], "^|function", cfg_alt_zw, True)] == [
        ""
    ]
    assert [m.text for m in post_process_matches([fn_later], "^|function", cfg_alt_zw, True)] == [
        "",
        "function",
    ]
    cfg_alt_zw_r = SearchConfig(query_pattern="^|function", only_matching=True, replace_str="X")
    assert [m.text for m in post_process_matches([fn_start], "^|function", cfg_alt_zw_r, True)] == [
        "X"
    ]
    assert [m.text for m in post_process_matches([fn_later], "^|function", cfg_alt_zw_r, True)] == [
        "X",
        "X",
    ]


@pytest.mark.parametrize(
    ("cli_args", "pattern"),
    [
        (["-v", "-o"], "beta"),
        (["-n", "-v", "-o"], "beta"),
        (["-v", "-o", "-r", "X"], "beta"),
        (["-v", "-r", "X"], "beta"),
        (["-n", "-v", "-o", "-C", "1"], "function"),
        (["-n", "-v", "-o", "-r", "X", "-C", "1"], "function"),
        (["-n", "-v", "-r", "X", "-C", "1"], "function"),
        (["-o"], "^"),
        (["-n", "-o"], "^"),
        (["-o", "-r", "X"], "^"),
        (["-n", "-o", "-r", "X"], "^"),
        (["-o", "-r", ""], "^"),
        (["-o"], "a*"),
        (["-o", "-r", "X"], "a*"),
        (["-o"], "^|function"),
        (["-o", "-r", "X"], "^|function"),
    ],
)
def test_c6_cli_cpu_fallback_invert_and_zero_width_matches_ripgrep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_args: list[str],
    pattern: str,
) -> None:
    target = tmp_path / "sample.txt"
    target.write_text(
        "alpha\nbeta\nfunction foo\ngamma\nxx function\n", encoding="utf-8", newline="\n"
    )

    rg_bin = resolve_ripgrep_binary()
    rg_stdout: str | None = None
    rg_rc: int | None = None
    if rg_bin is not None:
        rg_proc = subprocess.run(
            [str(rg_bin), "--no-config", *cli_args, pattern, str(target)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        rg_stdout = rg_proc.stdout
        rg_rc = rg_proc.returncode

    _disable_rg_and_native(monkeypatch)
    cli_res = _runner.invoke(app, ["search", "--cpu", *cli_args, pattern, str(target)])
    assert cli_res.exit_code == 0, cli_res.output
    if rg_stdout is not None and rg_rc is not None:
        assert cli_res.exit_code == rg_rc
        assert cli_res.stdout == rg_stdout


def test_c6_cli_cpu_fallback_invert_and_zero_width_json_and_no_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_rg_and_native(monkeypatch)
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\ngamma\n", encoding="utf-8", newline="\n")

    res_inv = _runner.invoke(app, ["search", "--cpu", "--json", "-v", "-o", "beta", str(target)])
    assert res_inv.exit_code == 0, res_inv.output
    doc_inv = json.loads(res_inv.stdout)
    assert doc_inv["total_matches"] == 2
    assert doc_inv["total_files"] == 1
    assert doc_inv["match_counts_by_file"] == {str(target): 2}
    assert [(m["line"], m["text"]) for m in doc_inv["matches"]] == [(1, "alpha"), (3, "gamma")]

    # When -v eliminates every line, -v -o still exits 1 with 0 matches.
    only_beta = tmp_path / "only_beta.txt"
    only_beta.write_text("beta\n", encoding="utf-8", newline="\n")
    res_inv_none = _runner.invoke(
        app, ["search", "--cpu", "--json", "-v", "-o", "beta", str(only_beta)]
    )
    assert res_inv_none.exit_code == 1, res_inv_none.output
    assert json.loads(res_inv_none.stdout)["total_matches"] == 0

    res_zw = _runner.invoke(app, ["search", "--cpu", "--json", "-o", "^", str(target)])
    assert res_zw.exit_code == 0, res_zw.output
    doc_zw = json.loads(res_zw.stdout)
    assert doc_zw["total_matches"] == 3
    assert doc_zw["total_files"] == 1
    assert [(m["line"], m["text"]) for m in doc_zw["matches"]] == [
        (1, ""),
        (2, ""),
        (3, ""),
    ]

    res_zw_rep = _runner.invoke(
        app, ["search", "--cpu", "--json", "-o", "-r", "X", "^", str(target)]
    )
    assert res_zw_rep.exit_code == 0, res_zw_rep.output
    doc_zw_rep = json.loads(res_zw_rep.stdout)
    assert doc_zw_rep["total_matches"] == 3
    assert [(m["line"], m["text"]) for m in doc_zw_rep["matches"]] == [
        (1, "X"),
        (2, "X"),
        (3, "X"),
    ]

    # In -v -o -r X -C 1 mode, context rows (the lines that matched the pattern) get -o/-r
    # applied while keeping kind="context" and not inflating total_matches.
    ctx_target = tmp_path / "tiny.txt"
    ctx_target.write_text("alpha\nbeta\nfunction foo\ngamma\n", encoding="utf-8", newline="\n")
    res_inv_ctx = _runner.invoke(
        app,
        [
            "search",
            "--cpu",
            "--json",
            "-v",
            "-o",
            "-r",
            "X",
            "-C",
            "1",
            "function",
            str(ctx_target),
        ],
    )
    assert res_inv_ctx.exit_code == 0, res_inv_ctx.output
    doc_inv_ctx = json.loads(res_inv_ctx.stdout)
    assert doc_inv_ctx["total_matches"] == 3
    assert doc_inv_ctx["match_counts_by_file"] == {str(ctx_target): 3}
    assert [(m["line"], m["text"], m.get("kind")) for m in doc_inv_ctx["matches"]] == [
        (1, "alpha", None),
        (2, "beta", None),
        (3, "X", "context"),
        (4, "gamma", None),
    ]
