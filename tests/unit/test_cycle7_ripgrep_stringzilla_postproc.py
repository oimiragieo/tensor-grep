"""Cycle 7 PR 4 regression tests: StringZilla citations, fallback postproc, and Ripgrep flags/counts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.stringzilla_backend import StringZillaBackend
from tensor_grep.cli.citations import result_citations
from tensor_grep.cli.rg_post_process import post_process_matches
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine

_WT_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _run_python_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": _WT_SRC,
        "TG_DISABLE_NATIVE_TG": "1",
    }
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep", "search", *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


# ---------------------------------------------------------------------------
# C7-07: Case-insensitive StringZilla searches preserve citations
# ---------------------------------------------------------------------------


def test_c7_07_stringzilla_index_and_linear_case_insensitive_preserve_citations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_STRING_INDEX", "0")
    StringZillaBackend._clear_shared_caches()

    sample = tmp_path / "sample.txt"
    sample.write_text("The quick fox\nplain line\nAnother THE line\n", encoding="utf-8")
    backend = StringZillaBackend()

    # Indexed path (>= 3 chars)
    idx_cfg = SearchConfig(fixed_strings=True, ignore_case=True)
    idx_result = backend.search(str(sample), "THE", config=idx_cfg)
    assert idx_result.routing_backend == "StringZillaBackend"
    assert idx_result.routing_reason == "stringzilla_fixed_strings_index"
    assert [m.line_number for m in idx_result.matches] == [1, 3]
    assert all(m.citation_matched is True for m in idx_result.matches)

    idx_citations = result_citations(idx_result, tmp_path, query_pattern="THE", fixed_strings=True)
    assert idx_citations["omitted"] == 0
    assert [c["start_line"] for c in idx_citations["citations"]] == [1, 3]

    # Linear path (< 3 chars)
    lin_result = backend.search(str(sample), "th", config=idx_cfg)
    assert lin_result.routing_backend == "StringZillaBackend"
    assert lin_result.routing_reason == "stringzilla_fixed_strings"
    assert [m.line_number for m in lin_result.matches] == [1, 3]
    assert all(m.citation_matched is True for m in lin_result.matches)

    lin_citations = result_citations(lin_result, tmp_path, query_pattern="th", fixed_strings=True)
    assert lin_citations["omitted"] == 0
    assert [c["start_line"] for c in lin_citations["citations"]] == [1, 3]

    # Negative/invert-match linear path (-Fiv): non-matching lines are the cited matches
    inv_cfg = SearchConfig(fixed_strings=True, ignore_case=True, invert_match=True)
    inv_result = backend.search(str(sample), "THE", config=inv_cfg)
    assert [m.line_number for m in inv_result.matches] == [2]
    assert inv_result.matches[0].citation_matched is True

    inv_citations = result_citations(inv_result, tmp_path, query_pattern="THE", fixed_strings=True)
    assert inv_citations["omitted"] == 0
    assert [c["start_line"] for c in inv_citations["citations"]] == [2]


def test_c7_07_cli_fi_citations_matches_unfiltered_count(tmp_path: Path) -> None:
    sample = tmp_path / "doc.txt"
    sample.write_text("The first\nunrelated row\nthe second\n", encoding="utf-8")

    plain = _run_python_cli("--json", "-Fi", "THE", str(sample))
    assert plain.returncode == 0, (plain.stdout, plain.stderr)
    plain_payload = json.loads(plain.stdout)

    cited = _run_python_cli("--json", "-Fi", "THE", str(sample), "--citations")
    assert cited.returncode == 0, (cited.stdout, cited.stderr)
    cited_payload = json.loads(cited.stdout)

    assert len(cited_payload["citations"]) == plain_payload["total_matches"] == 2
    assert cited_payload["omitted"] == 0
    assert [c["start_line"] for c in cited_payload["citations"]] == [1, 3]


# ---------------------------------------------------------------------------
# C7-09: Python fallback post_process_matches word/line boundaries & submatches
# ---------------------------------------------------------------------------


def test_c7_09_post_process_fixed_word_and_line_regexp_boundaries() -> None:
    # -F -w -o must not extract substrings inside other words
    cfg_fw_o = SearchConfig(
        query_pattern="a", fixed_strings=True, word_regexp=True, only_matching=True
    )
    matches = [MatchLine(line_number=1, text="bar a cat a--json", file="f.txt")]
    out_fw_o = post_process_matches(matches, "a", cfg_fw_o, only_matching=True)
    assert [m.text for m in out_fw_o] == ["a", "a"]

    # -w -o -e --json must match non-word-leading token on whitespace boundaries only
    cfg_w_dash = SearchConfig(query_pattern="--json", word_regexp=True, only_matching=True)
    dash_matches = [
        MatchLine(line_number=1, text="use --json flag", file="f.txt"),
        MatchLine(line_number=2, text="x--json", file="f.txt"),
        MatchLine(line_number=3, text="--jsonx", file="f.txt"),
        MatchLine(line_number=4, text="a--json", file="f.txt"),
    ]
    out_w_dash = post_process_matches(dash_matches, "--json", cfg_w_dash, only_matching=True)
    assert [(m.line_number, m.text) for m in out_w_dash] == [(1, "--json")]

    # -F -x -o must escape regex metacharacters and enforce full-line boundaries
    cfg_fx_o = SearchConfig(
        query_pattern="a.b", fixed_strings=True, line_regexp=True, only_matching=True
    )
    line_matches = [
        MatchLine(line_number=1, text="a.b", file="f.txt"),
        MatchLine(line_number=2, text="axb", file="f.txt"),
        MatchLine(line_number=3, text="a.b c", file="f.txt"),
    ]
    out_fx_o = post_process_matches(line_matches, "a.b", cfg_fx_o, only_matching=True)
    assert [(m.line_number, m.text) for m in out_fx_o] == [(1, "a.b")]

    # -F -w -r X must not bypass word boundaries with str.replace()
    cfg_fw_r = SearchConfig(
        query_pattern="a", fixed_strings=True, word_regexp=True, replace_str="X"
    )
    out_fw_r = post_process_matches(
        [MatchLine(line_number=1, text="a bar a", file="f.txt")], "a", cfg_fw_r, only_matching=False
    )
    assert [m.text for m in out_fw_r] == ["X bar X"]

    # -w -o with alternation must wrap inner branches
    cfg_alt = SearchConfig(query_pattern="foo|bar", word_regexp=True, only_matching=True)
    out_alt = post_process_matches(
        [MatchLine(line_number=1, text="foobar foo_bar foo bar", file="f.txt")],
        "foo|bar",
        cfg_alt,
        only_matching=True,
    )
    assert [m.text for m in out_alt] == ["foo", "bar"]


def test_c7_09_post_process_unicode_word_boundaries_match_rust_semantics() -> None:
    combining_line = [MatchLine(line_number=1, text="a a\u0301", file="f.txt")]

    # Regex -w -o must treat combining acute accent (\u0301, Mn) as a word character
    cfg_w_o = SearchConfig(query_pattern="a", word_regexp=True, only_matching=True)
    assert [m.text for m in post_process_matches(combining_line, "a", cfg_w_o, True)] == ["a"]

    # Fixed-string -F -w -o must enforce the same Unicode word boundaries
    cfg_fw_o = SearchConfig(
        query_pattern="a", fixed_strings=True, word_regexp=True, only_matching=True
    )
    assert [m.text for m in post_process_matches(combining_line, "a", cfg_fw_o, True)] == ["a"]

    # Replacement -w -r and -F -w -r must skip spans adjacent to combining marks
    cfg_w_r = SearchConfig(query_pattern="a", word_regexp=True, replace_str="X")
    assert [m.text for m in post_process_matches(combining_line, "a", cfg_w_r, False)] == [
        "X a\u0301"
    ]
    cfg_fw_r = SearchConfig(
        query_pattern="a", fixed_strings=True, word_regexp=True, replace_str="X"
    )
    assert [m.text for m in post_process_matches(combining_line, "a", cfg_fw_r, False)] == [
        "X a\u0301"
    ]

    # ZWNJ (\u200c), ZWJ (\u200d), connector punctuation (\u203f, Pc), and accented letters
    unicode_line = [
        MatchLine(line_number=1, text="a\u200ca a\u200da a\u203fa \u00e9a a", file="f.txt")
    ]
    assert [m.text for m in post_process_matches(unicode_line, "a", cfg_w_o, True)] == ["a"]
    assert [m.text for m in post_process_matches(unicode_line, "a", cfg_fw_o, True)] == ["a"]

    # Unicode Other_Number (No) like ² and ¼ are NOT Rust word characters
    no_line = [MatchLine(line_number=1, text="a\u00b2 a\u00bc a_1 a\u0301", file="f.txt")]
    assert [m.text for m in post_process_matches(no_line, "a", cfg_w_o, True)] == ["a", "a"]
    assert [m.text for m in post_process_matches(no_line, "a", cfg_fw_o, True)] == ["a", "a"]
    assert [m.text for m in post_process_matches(no_line, "a", cfg_w_r, False)] == [
        "X\u00b2 X\u00bc a_1 a\u0301"
    ]
    assert [m.text for m in post_process_matches(no_line, "a", cfg_fw_r, False)] == [
        "X\u00b2 X\u00bc a_1 a\u0301"
    ]


def test_c7_09_sidecar_post_process_gpu_matches_enforces_unicode_word_boundaries() -> None:
    from tensor_grep.sidecar import _post_process_gpu_matches

    line = MatchLine(
        line_number=1,
        text="a a\u0301 a\u200ca a\u200da a\u203fa \u00e9a a",
        file="f.txt",
    )
    for fixed_strings in (False, True):
        cfg = SearchConfig(
            query_pattern="a",
            fixed_strings=fixed_strings,
            word_regexp=True,
            only_matching=True,
        )
        single_out = _post_process_gpu_matches([line], ["a"], cfg)
        assert [m.text for m, _, _ in single_out] == ["a", "a"]

        multi_out = _post_process_gpu_matches([line], ["a", "zz"], cfg, [(0, "a")])
        assert [m.text for m, _, _ in multi_out] == ["a", "a"]


def test_c7_09_post_process_forwards_authoritative_submatches_without_rg_kind() -> None:
    match = MatchLine(
        line_number=1,
        text="FOOX bar",
        file="f.txt",
        submatches=({"match": {"text": "FOOX"}, "start": 0, "end": 4},),
    )
    # strict=False in _regex treats `foo\S` under smart_case as case-sensitive and matches nothing,
    # so only forwarding authoritative `match.submatches` yields ["FOOX"].
    cfg = SearchConfig(query_pattern=r"foo\S", smart_case=True, only_matching=True)
    out = post_process_matches([match], r"foo\S", cfg, only_matching=True)
    assert [m.text for m in out] == ["FOOX"]

    # Also honor only_matching=True argument even if caller omitted it on SearchConfig
    cfg_arg_only = SearchConfig(query_pattern=r"foo\S", smart_case=True)
    out_arg_only = post_process_matches([match], r"foo\S", cfg_arg_only, only_matching=True)
    assert [m.text for m in out_arg_only] == ["FOOX"]


def test_c7_09_cli_python_fallback_word_regexp_only_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tensor_grep.cli import main as cli_main

    sample = tmp_path / "words.txt"
    sample.write_text("bar a cat\nuse --json flag\nx--json\n--jsonx\n", encoding="utf-8")

    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: False)

    runner = CliRunner()
    res_fw = runner.invoke(
        cli_main.app, ["search", "--cpu", "--json", "-F", "-w", "-o", "a", str(sample)]
    )
    assert res_fw.exit_code == 0, res_fw.output
    fw_payload = json.loads(res_fw.output)
    assert fw_payload["total_matches"] == 1
    assert [m["text"] for m in fw_payload["matches"]] == ["a"]

    res_dash = runner.invoke(
        cli_main.app, ["search", "--cpu", "--json", "-w", "-o", "-e", "--json", str(sample)]
    )
    assert res_dash.exit_code == 0, res_dash.output
    dash_payload = json.loads(res_dash.output)
    assert dash_payload["total_matches"] == 1
    assert [m["text"] for m in dash_payload["matches"]] == ["--json"]


# ---------------------------------------------------------------------------
# C7-10: Combined -e and -f emits -e before inline pattern
# ---------------------------------------------------------------------------


def test_c7_10_build_cmd_combined_regexp_and_pattern_file_emits_e() -> None:
    backend = RipgrepBackend()
    cfg = SearchConfig(
        regexp=["tensor-grep"],
        file_patterns=["pats.txt"],
        fixed_strings=True,
    )
    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd = backend._build_cmd(file_path="README.md", pattern="", config=cfg, json_mode=False)

    assert "--file" in cmd
    assert cmd[cmd.index("--file") + 1] == "pats.txt"
    dash_dash = cmd.index("--")
    assert cmd[dash_dash - 2 : dash_dash + 2] == ["-e", "tensor-grep", "--", "README.md"]

    # Control: -f alone must not emit spurious -e ""
    cfg_file_only = SearchConfig(file_patterns=["pats.txt"], fixed_strings=True)
    with patch.object(backend, "_get_binary_name", return_value="rg"):
        cmd_file_only = backend._build_cmd(
            file_path="README.md", pattern="", config=cfg_file_only, json_mode=False
        )
    assert "-e" not in cmd_file_only
    assert cmd_file_only[-4:] == ["--file", "pats.txt", "--", "README.md"]


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_c7_10_cli_combined_e_and_f_executes_union_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tensor_grep.cli import main as cli_main

    pats = tmp_path / "pats.txt"
    pats.write_text("alpha\n", encoding="utf-8", newline="\n")
    target = tmp_path / "target.txt"
    target.write_text("alpha\ntensor-grep\nbeta\n", encoding="utf-8", newline="\n")

    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    res = CliRunner().invoke(
        cli_main.app,
        ["search", "-F", "-e", "tensor-grep", "-f", str(pats), str(target)],
    )
    assert res.exit_code == 0, res.output

    backend_res = RipgrepBackend().search(
        str(target),
        "",
        SearchConfig(regexp=["tensor-grep"], file_patterns=[str(pats)], fixed_strings=True),
    )
    assert backend_res.total_matches == 2
    assert [m.text for m in backend_res.matches] == ["alpha", "tensor-grep"]


# ---------------------------------------------------------------------------
# C7-16: Single-file count JSON preserves per-file metadata for singleton list
# ---------------------------------------------------------------------------


def test_c7_16_parse_count_stdout_singleton_file_list_and_controls(tmp_path: Path) -> None:
    backend = RipgrepBackend()
    target_file = tmp_path / "README.md"
    target_file.write_text("the\n", encoding="utf-8")

    total, files, paths, counts = backend._parse_count_stdout(
        b"10\n", SearchConfig(count_matches=True), [str(target_file)]
    )
    assert (total, files) == (10, 1)
    assert paths == [str(target_file)]
    assert counts == {str(target_file): 10}

    # Control: zero count leaves matched_file_paths empty
    z_total, z_files, z_paths, z_counts = backend._parse_count_stdout(
        b"0\n", SearchConfig(count_matches=True), [str(target_file)]
    )
    assert (z_total, z_files, z_paths, z_counts) == (0, 0, [], {})

    # Control: singleton directory must not fabricate directory key on unprefixed line
    d_total, d_files, d_paths, d_counts = backend._parse_count_stdout(
        b"10\n", SearchConfig(count_matches=True, no_filename=True), [str(tmp_path)]
    )
    assert (d_total, d_files) == (10, 1)
    assert d_paths == []
    assert d_counts == {}


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_c7_16_cli_single_file_count_matches_json_populates_file_metadata(tmp_path: Path) -> None:
    target = tmp_path / "README.md"
    target.write_text("the quick\nthe lazy\n", encoding="utf-8")

    proc = _run_python_cli("--json", "--count-matches", "the", str(target))
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["total_matches"] == 2
    assert payload["total_files"] == 1
    assert payload["matched_file_paths"] == [str(target)]
    assert payload["match_counts_by_file"] == {str(target): 2}
