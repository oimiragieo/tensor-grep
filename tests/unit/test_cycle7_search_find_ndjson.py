"""Cycle 7 PR 3 regression tests: C7-03, C7-04, C7-05, C7-11, C7-12."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

import tensor_grep.core.retrieval_chunker as retrieval_chunker_mod
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.cli.formatters.json_fmt import NdjsonFormatter
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import Pipeline
from tensor_grep.core.result import MatchLine, SearchResult


def _stub_dense_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (False, "semantic ranking unavailable: test stub"),
    )


def _disable_native_tg(monkeypatch: pytest.MonkeyPatch) -> None:
    import tensor_grep.cli.main as cli_main_mod
    import tensor_grep.cli.routers.search_exec as search_exec_mod
    import tensor_grep.cli.runtime_paths as runtime_paths_mod

    runtime_paths_mod.resolve_native_tg_binary.cache_clear()
    monkeypatch.setattr(runtime_paths_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(search_exec_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr(cli_main_mod, "resolve_native_tg_binary", lambda: None)
    monkeypatch.setenv("TG_REEXEC_GUARD", "1")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")


def _stub_rg_count_backend(
    monkeypatch: pytest.MonkeyPatch,
    responder: Callable[[list[str]], tuple[int, bytes]],
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: "rg")

    def _fake_run_subprocess(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        returncode, stdout = responder(cmd)
        return subprocess.CompletedProcess(
            args=cmd, returncode=returncode, stdout=stdout, stderr=b""
        )

    monkeypatch.setattr("tensor_grep.backends.ripgrep_backend.run_subprocess", _fake_run_subprocess)


def _deny_file_open(monkeypatch: pytest.MonkeyPatch, denied_files: set[Path]) -> None:
    real_open = Path.open
    resolved_targets = {p.resolve() for p in denied_files}

    def _fake_open(self: Path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if self.resolve() in resolved_targets:
            raise PermissionError(13, "Permission denied", str(self))
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _fake_open)


# ---------------------------------------------------------------------------
# C7-03: tg find reports unreadable or oversized input as incomplete (exit 2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("chunker_mode", [None, "structural"])
def test_c7_03_find_unreadable_file_reports_incomplete_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunker_mode: str | None
) -> None:
    _stub_dense_unavailable(monkeypatch)
    if chunker_mode is None:
        monkeypatch.delenv("TG_CHUNKER", raising=False)
    else:
        monkeypatch.setenv("TG_CHUNKER", chunker_mode)

    target = tmp_path / "secret.py"
    target.write_text("def fn():\n    return 1\n", encoding="utf-8")
    _deny_file_open(monkeypatch, {target})

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert payload.get("incomplete_reason_class") == "unreadable_path"
    reason = payload.get("incomplete_reason") or ""
    assert "unreadable" in reason.lower()
    assert "More budget will not fix this" in reason


@pytest.mark.parametrize("chunker_mode", [None, "structural"])
def test_c7_03_find_oversized_file_reports_scan_limit_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunker_mode: str | None
) -> None:
    _stub_dense_unavailable(monkeypatch)
    if chunker_mode is None:
        monkeypatch.delenv("TG_CHUNKER", raising=False)
    else:
        monkeypatch.setenv("TG_CHUNKER", chunker_mode)

    monkeypatch.setattr(retrieval_chunker_mod, "MAX_CHUNK_FILE_BYTES", 10)
    big = tmp_path / "big.py"
    big.write_text("def fn():\n    return 1\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert payload.get("incomplete_reason_class") == "scan_limit"
    assert "oversized" in (payload.get("incomplete_reason") or "").lower()


def test_c7_03_find_unreadable_outranks_oversized_and_scan_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_dense_unavailable(monkeypatch)
    monkeypatch.delenv("TG_CHUNKER", raising=False)
    monkeypatch.setattr(retrieval_chunker_mod, "MAX_CHUNK_FILE_BYTES", 10)

    big = tmp_path / "a_big.py"
    big.write_text("def fn():\n    return 1\n", encoding="utf-8")
    denied = tmp_path / "b_denied.py"
    denied.write_text("def fn():\n    return 2\n", encoding="utf-8")
    _deny_file_open(monkeypatch, {denied})

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert payload.get("incomplete_reason_class") == "unreadable_path"
    reason = (payload.get("incomplete_reason") or "").lower()
    assert "oversized" in reason
    assert "unreadable" in reason


def test_c7_03_find_unreadable_outranks_walk_scan_limit_and_reverse_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_dense_unavailable(monkeypatch)
    monkeypatch.delenv("TG_CHUNKER", raising=False)
    monkeypatch.setattr(retrieval_chunker_mod, "MAX_CHUNK_FILE_BYTES", 10)

    denied = tmp_path / "a_denied.py"
    denied.write_text("def fn():\n    return 1\n", encoding="utf-8")
    big = tmp_path / "b_big.py"
    big.write_text("def fn():\n    return 2\n", encoding="utf-8")
    _deny_file_open(monkeypatch, {denied})

    result = CliRunner().invoke(
        app, ["find", "fn", str(tmp_path), "--max-repo-files", "2", "--json"]
    )
    assert result.exit_code == 2, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is True
    assert payload.get("incomplete_reason_class") == "unreadable_path"

    # Also test walk-level scan_limit (--max-repo-files 1 with 2 files) + unreadable file.
    result_walk_limit = CliRunner().invoke(
        app, ["find", "fn", str(tmp_path), "--max-repo-files", "1", "--json"]
    )
    assert result_walk_limit.exit_code == 2, result_walk_limit.output
    walk_payload = json.loads(result_walk_limit.stdout)
    assert walk_payload.get("result_incomplete") is True
    assert walk_payload.get("incomplete_reason_class") == "unreadable_path"


def test_c7_03_find_clean_binary_nul_file_control_stays_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_dense_unavailable(monkeypatch)
    monkeypatch.delenv("TG_CHUNKER", raising=False)

    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02binary_payload")

    result = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload.get("result_incomplete") is not True
    assert "incomplete_reason_class" not in payload


def test_c7_03_chunk_file_public_list_contract_preserved() -> None:
    assert retrieval_chunker_mod.chunk_file("definitely_missing_cycle7_file.py") == []
    assert retrieval_chunker_mod.chunk_file_structural("definitely_missing_cycle7_file.py") == []


@pytest.mark.parametrize("chunker_mode", [None, "structural"])
def test_c7_03_find_oversized_binary_file_is_benign_skip_unlike_oversized_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chunker_mode: str | None
) -> None:
    _stub_dense_unavailable(monkeypatch)
    if chunker_mode is None:
        monkeypatch.delenv("TG_CHUNKER", raising=False)
    else:
        monkeypatch.setenv("TG_CHUNKER", chunker_mode)

    monkeypatch.setattr(retrieval_chunker_mod, "MAX_CHUNK_FILE_BYTES", 10)
    large_binary = tmp_path / "asset.bin"
    large_binary.write_bytes(b"\x00\x01\x02binary_asset_payload_over_limit")

    bin_outcome = retrieval_chunker_mod.chunk_file_with_status(str(large_binary))
    assert bin_outcome.chunks == []
    assert bin_outcome.skip_reason is None

    bin_res = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])
    assert bin_res.exit_code == 1, bin_res.output
    bin_payload = json.loads(bin_res.stdout)
    assert bin_payload.get("result_incomplete") is not True
    assert "incomplete_reason_class" not in bin_payload

    large_text = tmp_path / "big.py"
    large_text.write_text("def fn():\n    return 1\n", encoding="utf-8")

    text_outcome = retrieval_chunker_mod.chunk_file_with_status(str(large_text))
    assert text_outcome.chunks == []
    assert text_outcome.skip_reason == "oversized"

    text_res = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--json"])
    assert text_res.exit_code == 2, text_res.output
    text_payload = json.loads(text_res.stdout)
    assert text_payload.get("result_incomplete") is True
    assert text_payload.get("incomplete_reason_class") == "scan_limit"


# ---------------------------------------------------------------------------
# C7-04: Multiple fixed-string patterns preserve literal semantics
# ---------------------------------------------------------------------------


def test_c7_04_multi_fixed_strings_preserve_literal_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    corpus = tmp_path / "corpus.txt"
    corpus.write_text(
        "alpha.beta\nalphaXbeta\narray[0]\nplain\n",
        encoding="utf-8",
        newline="\n",
    )

    dot_res = CliRunner().invoke(
        app, ["search", "--json", "-F", "-e", ".", "-e", "qQQQQQ", str(corpus)]
    )
    assert dot_res.exit_code == 0, dot_res.output
    dot_payload = json.loads(dot_res.stdout)
    assert dot_payload["total_matches"] == 1
    assert [m["text"] for m in dot_payload["matches"]] == ["alpha.beta"]

    bracket_res = CliRunner().invoke(
        app, ["search", "--json", "-F", "-e", "[", "-e", "qQQQQQ", str(corpus)]
    )
    assert bracket_res.exit_code == 0, bracket_res.output
    bracket_payload = json.loads(bracket_res.stdout)
    assert bracket_payload["total_matches"] == 1
    assert [m["text"] for m in bracket_payload["matches"]] == ["array[0]"]

    count_res = CliRunner().invoke(
        app, ["search", "--json", "-c", "-F", "-e", ".", "-e", "qQQQQQ", str(corpus)]
    )
    assert count_res.exit_code == 0, count_res.output
    count_payload = json.loads(count_res.stdout)
    assert count_payload["total_matches"] == 1

    pats = tmp_path / "pats.txt"
    pats.write_text(".\n[\n", encoding="utf-8", newline="\n")
    file_res = CliRunner().invoke(app, ["search", "--json", "-F", "-f", str(pats), str(corpus)])
    assert file_res.exit_code == 0, file_res.output
    file_payload = json.loads(file_res.stdout)
    assert file_payload["total_matches"] == 2
    assert sorted(m["text"] for m in file_payload["matches"]) == ["alpha.beta", "array[0]"]


def test_c7_04_multi_fixed_strings_cpu_and_smart_case_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    smart = tmp_path / "smart.txt"
    smart.write_text("FOO.BAR\nfoo.bar\nfooXbar\nBAZ\n", encoding="utf-8", newline="\n")

    lower_res = CliRunner().invoke(
        app,
        ["search", "--cpu", "--json", "-F", "-S", "-e", "foo.bar", "-e", "baz", str(smart)],
    )
    assert lower_res.exit_code == 0, lower_res.output
    lower_payload = json.loads(lower_res.stdout)
    assert lower_payload["total_matches"] == 3
    assert sorted(m["text"] for m in lower_payload["matches"]) == ["BAZ", "FOO.BAR", "foo.bar"]

    upper_res = CliRunner().invoke(
        app,
        ["search", "--cpu", "--json", "-F", "-S", "-e", "Foo.bar", "-e", "baz", str(smart)],
    )
    assert upper_res.exit_code == 1, upper_res.output
    upper_payload = json.loads(upper_res.stdout)
    assert upper_payload["total_matches"] == 0


def test_c7_04_pipeline_guards_rust_count_and_stringzilla_on_multi_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    count_cfg = SearchConfig(
        query_pattern=".",
        regexp=[".", "qQQQQQ"],
        fixed_strings=True,
        count=True,
    )
    fixed_cfg = SearchConfig(
        query_pattern=".",
        regexp=[".", "qQQQQQ"],
        fixed_strings=True,
    )

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    count_pipeline_rg = Pipeline(config=count_cfg)
    assert count_pipeline_rg.selected_backend_reason != "count_rust_fast_path"
    assert type(count_pipeline_rg.get_backend()).__name__ != "RustCoreBackend"

    fixed_pipeline_rg = Pipeline(config=fixed_cfg)
    assert fixed_pipeline_rg.selected_backend_reason != "fixed_strings_stringzilla_fast_path"
    assert type(fixed_pipeline_rg.get_backend()).__name__ != "StringZillaBackend"

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)
    count_pipeline_no_rg = Pipeline(config=count_cfg)
    assert count_pipeline_no_rg.selected_backend_reason != "count_rust_fast_path"

    fixed_pipeline_no_rg = Pipeline(config=fixed_cfg)
    assert fixed_pipeline_no_rg.selected_backend_reason != "fixed_strings_stringzilla_fast_path"
    assert type(fixed_pipeline_no_rg.get_backend()).__name__ != "StringZillaBackend"

    _disable_native_tg(monkeypatch)
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("alpha.beta\nalphaXbeta\n", encoding="utf-8", newline="\n")
    no_rg_count = CliRunner().invoke(
        app, ["search", "--json", "-c", "-F", "-e", ".", "-e", "qQQQQQ", str(corpus)]
    )
    assert no_rg_count.exit_code == 0, no_rg_count.output
    assert json.loads(no_rg_count.stdout)["total_matches"] == 1


def test_c7_04_negative_control_without_fixed_strings_invalid_regex_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("array[0]\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(app, ["search", "--json", "-e", "[", "-e", "qQQQQQ", str(corpus)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    assert payload["error"] == "invalid_regex"


def test_c7_04_empty_pattern_file_non_rg_returns_zero_matches_not_match_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("alpha\nbeta\n", encoding="utf-8", newline="\n")
    empty_pats = tmp_path / "empty_pats.txt"
    empty_pats.write_text("", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(app, ["search", "--cpu", "--json", "-f", str(empty_pats), str(corpus)])
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)
    assert payload["total_matches"] == 0
    assert payload["matches"] == []

    count_res = CliRunner().invoke(
        app, ["search", "--cpu", "--ndjson", "-c", "-f", str(empty_pats), str(corpus)]
    )
    assert count_res.exit_code == 1, count_res.output
    count_row = json.loads(count_res.stdout.strip())
    assert count_row["type"] == "summary"
    assert count_row["total_matches"] == 0

    non_empty_pats = tmp_path / "non_empty_pats.txt"
    non_empty_pats.write_text("alpha\n", encoding="utf-8", newline="\n")
    ctrl_res = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-f", str(non_empty_pats), str(corpus)]
    )
    assert ctrl_res.exit_code == 0, ctrl_res.output
    ctrl_payload = json.loads(ctrl_res.stdout)
    assert ctrl_payload["total_matches"] == 1
    assert [m["text"] for m in ctrl_payload["matches"]] == ["alpha"]

    blank_pats = tmp_path / "blank_pats.txt"
    blank_pats.write_text("\n", encoding="utf-8", newline="\n")
    blank_res = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-f", str(blank_pats), str(corpus)]
    )
    assert blank_res.exit_code == 0, blank_res.output
    assert json.loads(blank_res.stdout)["total_matches"] == 2


def test_c7_04_ripgrep_vs_non_rg_receives_raw_fixed_strings_or_deferred_combined_regex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    _disable_native_tg(monkeypatch)
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("a.b\n", encoding="utf-8", newline="\n")

    rg_calls: list[tuple[object, str, SearchConfig | None, list[str]]] = []

    def _fake_rg_search(
        self: RipgrepBackend,
        file_path: str | list[str],
        pattern: str,
        config: SearchConfig | None = None,
    ) -> SearchResult:
        cmd = self._build_cmd(file_path=file_path, pattern=pattern, config=config, json_mode=True)
        rg_calls.append((file_path, pattern, config, cmd))
        return SearchResult(matches=[], total_matches=0, total_files=0)

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: "rg")
    monkeypatch.setattr(RipgrepBackend, "search", _fake_rg_search)
    CliRunner().invoke(app, ["search", "--json", "-F", "-e", ".", "-e", "qQQQQQ", str(corpus)])
    assert len(rg_calls) == 1
    _fp, _rg_pat, rg_cfg, rg_cmd = rg_calls[0]
    assert rg_cfg is not None
    assert rg_cfg.fixed_strings is True
    assert rg_cfg.regexp == [".", "qQQQQQ"]
    assert "-F" in rg_cmd
    assert rg_cmd.count("-e") == 2
    assert "." in rg_cmd and "qQQQQQ" in rg_cmd

    non_rg_calls: list[tuple[str, SearchConfig | None]] = []

    def _fake_rust_search(
        self: RustCoreBackend,
        file_path: str | list[str],
        pattern: str,
        config: SearchConfig | None = None,
    ) -> SearchResult:
        non_rg_calls.append((pattern, config))
        return SearchResult(matches=[], total_matches=0, total_files=0)

    monkeypatch.setattr(RustCoreBackend, "search", _fake_rust_search)
    CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-F", "-e", ".", "-e", "qQQQQQ", str(corpus)]
    )
    assert len(non_rg_calls) == 1
    combined_pat, non_rg_cfg = non_rg_calls[0]
    assert non_rg_cfg is not None
    assert non_rg_cfg.fixed_strings is False
    assert combined_pat == r"(?:(?:\.)|(?:qQQQQQ))"
    assert non_rg_cfg.query_pattern == combined_pat


# ---------------------------------------------------------------------------
# C7-05: --count-matches -o preserves positive results
# ---------------------------------------------------------------------------


def test_c7_05_count_matches_and_count_with_only_matching_preserve_totals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    _disable_native_tg(monkeypatch)
    target = tmp_path / "counts.txt"
    target.write_text("the cat and the dog\nthe end\n", encoding="utf-8", newline="\n")
    if not RipgrepBackend().is_available():
        _stub_rg_count_backend(
            monkeypatch,
            lambda cmd: (
                (0, f"{target}\x003\n".encode())
                if "-o" in cmd and ("--count-matches" in cmd or "-c" in cmd)
                else (1, b"")
            ),
        )

    cm_res = CliRunner().invoke(
        app, ["search", "--json", "-H", "--count-matches", "-o", "the", str(target)]
    )
    assert cm_res.exit_code == 0, cm_res.output
    cm_payload = json.loads(cm_res.stdout)
    assert cm_payload["total_matches"] == 3
    assert cm_payload["total_files"] == 1
    assert cm_payload["matched_file_paths"] == [str(target)]
    assert cm_payload["match_counts_by_file"] == {str(target): 3}

    c_res = CliRunner().invoke(app, ["search", "--json", "-H", "-c", "-o", "the", str(target)])
    assert c_res.exit_code == 0, c_res.output
    c_payload = json.loads(c_res.stdout)
    # rg -c -o counts individual occurrences (3), matching --count-matches.
    assert c_payload["total_matches"] == 3
    assert c_payload["total_files"] == 1
    assert c_payload["matched_file_paths"] == [str(target)]
    assert c_payload["match_counts_by_file"] == {str(target): 3}


def test_c7_05_negative_control_count_matches_only_matching_no_match_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    _disable_native_tg(monkeypatch)
    target = tmp_path / "counts.txt"
    target.write_text("the cat\n", encoding="utf-8", newline="\n")
    if not RipgrepBackend().is_available():
        _stub_rg_count_backend(monkeypatch, lambda _cmd: (1, b""))

    res = CliRunner().invoke(
        app, ["search", "--json", "-H", "--count-matches", "-o", "ZZZ_ABSENT", str(target)]
    )
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)
    assert payload["total_matches"] == 0
    assert payload["total_files"] == 0
    assert payload["matched_file_paths"] == []


# ---------------------------------------------------------------------------
# C7-11: Empty NDJSON responses disclose scope and incompleteness
# ---------------------------------------------------------------------------


def test_c7_11_search_ndjson_defaulted_path_zero_match_discloses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    (tmp_path / "a.py").write_text("hello = 1\n", encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)

    res = CliRunner().invoke(app, ["search", "--ndjson", "--cpu", "NO_MATCH_XYZ_C711"])

    assert res.exit_code == 1, res.output
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, res.stdout
    row = json.loads(lines[0])
    assert row.get("path_was_defaulted") is True
    assert row.get("scope_note")


def test_c7_11_find_ndjson_incomplete_empty_discloses_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_dense_unavailable(monkeypatch)
    target = tmp_path / "secret.py"
    target.write_text("def fn():\n    return 1\n", encoding="utf-8")
    _deny_file_open(monkeypatch, {target})

    res = CliRunner().invoke(app, ["find", "fn", str(tmp_path), "--ndjson"])

    assert res.exit_code == 2, res.output
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, res.stdout
    row = json.loads(lines[0])
    assert row.get("result_incomplete") is True
    assert row.get("incomplete_reason_class") == "unreadable_path"


def test_c7_11_negative_control_explicit_path_clean_zero_match_ndjson_stays_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    (tmp_path / "a.py").write_text("hello = 1\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(
        app, ["search", "--ndjson", "--cpu", "NO_MATCH_XYZ_C711", str(tmp_path)]
    )

    assert res.exit_code == 1, res.output
    assert res.stdout == ""

    _stub_dense_unavailable(monkeypatch)
    empty_file = tmp_path / "empty.py"
    empty_file.write_text("", encoding="utf-8", newline="\n")
    find_zero = CliRunner().invoke(app, ["find", "fn", str(empty_file), "--ndjson"])
    assert find_zero.exit_code == 1, find_zero.output
    assert find_zero.stdout == ""


# ---------------------------------------------------------------------------
# C7-12: Successful and zero-match NDJSON count requests emit structured summary
# ---------------------------------------------------------------------------


def test_c7_12_ndjson_count_emits_summary_across_backends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    _disable_native_tg(monkeypatch)
    target = tmp_path / "c.txt"
    target.write_text("the alpha the\nthe beta\n", encoding="utf-8", newline="\n")
    if not RipgrepBackend().is_available():
        _stub_rg_count_backend(
            monkeypatch,
            lambda cmd: (
                (0, f"{target}\x003\n".encode())
                if "--count-matches" in cmd
                else (0, f"{target}\x002\n".encode())
            ),
        )

    rg_c = CliRunner().invoke(app, ["search", "--ndjson", "-H", "-c", "the", str(target)])
    assert rg_c.exit_code == 0, rg_c.output
    rg_c_lines = [line for line in rg_c.stdout.splitlines() if line.strip()]
    assert len(rg_c_lines) == 1, rg_c.stdout
    rg_c_row = json.loads(rg_c_lines[0])
    assert rg_c_row["type"] == "summary"
    assert rg_c_row["total_matches"] == 2
    assert rg_c_row["total_files"] == 1
    assert rg_c_row["matched_file_paths"] == [str(target)]
    assert rg_c_row["match_counts_by_file"] == {str(target): 2}

    rg_cm = CliRunner().invoke(
        app, ["search", "--ndjson", "-H", "--count-matches", "the", str(target)]
    )
    assert rg_cm.exit_code == 0, rg_cm.output
    rg_cm_row = json.loads(rg_cm.stdout.strip())
    assert rg_cm_row["type"] == "summary"
    assert rg_cm_row["total_matches"] == 3
    assert rg_cm_row["total_files"] == 1
    assert rg_cm_row["matched_file_paths"] == [str(target)]
    assert rg_cm_row["match_counts_by_file"] == {str(target): 3}

    rust_direct = RustCoreBackend().search(
        str(target), "the", config=SearchConfig(query_pattern="the", count=True)
    )
    assert rust_direct.total_matches == 2
    assert rust_direct.matched_file_paths == [str(target)]

    rust_cli = CliRunner().invoke(app, ["search", "--ndjson", "--cpu", "-c", "the", str(target)])
    assert rust_cli.exit_code == 0, rust_cli.output
    rust_row = json.loads(rust_cli.stdout.strip())
    assert rust_row["type"] == "summary"
    assert rust_row["total_matches"] == 2
    assert rust_row["total_files"] == 1
    assert rust_row["matched_file_paths"] == [str(target)]
    assert rust_row["match_counts_by_file"] == {str(target): 2}

    cpu_direct = CPUBackend().search(
        str(target), "the", config=SearchConfig(query_pattern="the", count=True, word_regexp=True)
    )
    cpu_formatted = NdjsonFormatter(
        config=SearchConfig(query_pattern="the", count=True, word_regexp=True)
    ).format(cpu_direct)
    cpu_row = json.loads(cpu_formatted.strip())
    assert cpu_row["type"] == "summary"
    assert cpu_row["total_matches"] == 2
    assert cpu_row["total_files"] == 1
    assert cpu_row["matched_file_paths"] == [str(target)]
    assert cpu_row["match_counts_by_file"] == {str(target): 2}

    monkeypatch.setattr(
        "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
        lambda _self: False,
    )
    cpu_cli = CliRunner().invoke(
        app, ["search", "--ndjson", "--cpu", "-w", "-c", "the", str(target)]
    )
    assert cpu_cli.exit_code == 0, cpu_cli.output
    cpu_cli_row = json.loads(cpu_cli.stdout.strip())
    assert cpu_cli_row["type"] == "summary"
    assert cpu_cli_row["total_matches"] == 2
    assert cpu_cli_row["total_files"] == 1
    assert cpu_cli_row["matched_file_paths"] == [str(target)]
    assert cpu_cli_row["match_counts_by_file"] == {str(target): 2}


def test_c7_12_ndjson_zero_match_count_emits_zero_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    target = tmp_path / "c.txt"
    target.write_text("the alpha\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(app, ["search", "--ndjson", "-c", "ZZZ_ABSENT_C712", str(target)])
    assert res.exit_code == 1, res.output
    lines = [line for line in res.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, res.stdout
    row = json.loads(lines[0])
    assert row["type"] == "summary"
    assert row["total_matches"] == 0
    assert row["total_files"] == 0
    assert row["matched_file_paths"] == []
    assert row["match_counts_by_file"] == {}


def test_c7_12_negative_control_ndjson_formatter_does_not_inject_column() -> None:
    result = SearchResult(
        matches=[MatchLine(line_number=1, text="hello x", file="f.py")],
        total_matches=1,
        total_files=1,
    )
    rendered = NdjsonFormatter(config=SearchConfig(query_pattern="x", fixed_strings=True)).format(
        result
    )
    row = json.loads(rendered.strip())
    assert "column" not in row
