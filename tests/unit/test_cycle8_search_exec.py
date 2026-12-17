"""Cycle 8 PR 3 regression tests: C8-03, C8-04, C8-07, C8-10, C8-13."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.error_handling import _read_patterns_from_file_list
from tensor_grep.cli.main import app
from tensor_grep.core.result import MatchLine, SearchResult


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


def _disable_rg(monkeypatch: pytest.MonkeyPatch) -> None:
    import tensor_grep.cli.runtime_paths as runtime_paths_mod
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    runtime_paths_mod.resolve_ripgrep_binary.cache_clear()
    monkeypatch.setattr(runtime_paths_mod, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: False)


def _stub_rg_search(
    monkeypatch: pytest.MonkeyPatch,
    matches_fn: object,
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: "rg")
    monkeypatch.setattr(RipgrepBackend, "search", matches_fn)


def _stub_dense_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (False, "semantic ranking unavailable: test stub"),
    )


# ---------------------------------------------------------------------------
# C8-03: Truncated scanner disclosure on --files-without-match & semantic fallback
# ---------------------------------------------------------------------------


def test_c8_03_files_without_match_rank_discloses_truncated_scan_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    for idx in range(5):
        (tmp_path / f"f{idx}.txt").write_text(f"line {idx}\n", encoding="utf-8")

    def _fake_rg_search(
        _self: object, _paths: object, _pattern: str, **_kwargs: object
    ) -> SearchResult:
        return SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _fake_rg_search)
    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "2")

    truncated = CliRunner().invoke(
        app, ["search", "--rank", "--files-without-match", "NO_HIT_CYCLE8", str(tmp_path)]
    )
    assert truncated.exit_code == 2, truncated.output
    assert "TG_DIR_SCAN_MAX_ENTRIES" in truncated.stderr

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "50")
    complete = CliRunner().invoke(
        app, ["search", "--rank", "--files-without-match", "NO_HIT_CYCLE8", str(tmp_path)]
    )
    assert complete.exit_code == 0, complete.output
    lines = [line for line in complete.stdout.splitlines() if line.strip()]
    assert len(lines) == 5


def test_c8_03_files_without_match_cpu_discloses_truncated_scan_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)
    for idx in range(5):
        (tmp_path / f"f{idx}.txt").write_text(f"line {idx}\n", encoding="utf-8")

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "2")
    truncated = CliRunner().invoke(
        app, ["search", "--cpu", "--files-without-match", "NO_HIT_CYCLE8", str(tmp_path)]
    )
    assert truncated.exit_code == 2, truncated.output
    assert "TG_DIR_SCAN_MAX_ENTRIES" in truncated.stderr


def test_c8_03_normal_rank_search_does_not_falsely_flag_rg_root_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    for idx in range(5):
        (tmp_path / f"f{idx}.txt").write_text(f"line {idx}\n", encoding="utf-8")

    def _fake_rg_search(
        _self: object, _paths: object, _pattern: str, **_kwargs: object
    ) -> SearchResult:
        return SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _fake_rg_search)
    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "2")

    normal = CliRunner().invoke(app, ["search", "--rank", "NO_HIT_CYCLE8", str(tmp_path)])
    assert normal.exit_code == 1, normal.output
    assert "TG_DIR_SCAN_MAX_ENTRIES" not in normal.stderr


def test_c8_03_semantic_zero_match_fallback_discloses_truncated_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _stub_dense_unavailable(monkeypatch)
    for idx in range(5):
        (tmp_path / f"f{idx}.py").write_text(
            f"def item_{idx}():\n    return {idx}\n", encoding="utf-8"
        )

    def _fake_rg_search(
        _self: object, _paths: object, _pattern: str, **_kwargs: object
    ) -> SearchResult:
        return SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _fake_rg_search)
    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "2")

    truncated = CliRunner().invoke(app, ["search", "--semantic", "--json", "item", str(tmp_path)])
    assert truncated.exit_code == 2, truncated.output
    payload = json.loads(truncated.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "scan_limit"
    assert "TG_DIR_SCAN_MAX_ENTRIES" in truncated.stderr

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "50")
    complete = CliRunner().invoke(app, ["search", "--semantic", "--json", "item", str(tmp_path)])
    assert complete.exit_code == 0, complete.output
    complete_payload = json.loads(complete.stdout)
    assert complete_payload.get("result_incomplete") is not True
    assert "incomplete_reason_class" not in complete_payload


# ---------------------------------------------------------------------------
# C8-04: Empty pattern files with -v / --invert-match
# ---------------------------------------------------------------------------


def test_c8_04_inverted_empty_pattern_file_matches_all_lines_without_rg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)

    pat = tmp_path / "empty.pat"
    pat.write_bytes(b"")
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha\nbeta\ngamma\n", encoding="utf-8", newline="\n")
    empty_target = tmp_path / "empty.txt"
    empty_target.write_bytes(b"")

    res_limited = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-v", "-m", "2", "-f", str(pat), str(sample)]
    )
    assert res_limited.exit_code == 0, res_limited.output
    limited_payload = json.loads(res_limited.stdout)
    assert limited_payload["total_matches"] == 2
    assert [m["text"] for m in limited_payload["matches"]] == ["alpha", "beta"]

    res_word = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-v", "-w", "-f", str(pat), str(sample)]
    )
    assert res_word.exit_code == 0, res_word.output
    word_payload = json.loads(res_word.stdout)
    assert [m["text"] for m in word_payload["matches"]] == ["alpha", "beta", "gamma"]

    res_count = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-v", "-c", "-f", str(pat), str(sample)]
    )
    assert res_count.exit_code == 0, res_count.output
    count_payload = json.loads(res_count.stdout)
    assert count_payload["total_matches"] == 3

    # Negative control: non-inverted empty pattern file matches nothing.
    res_plain = CliRunner().invoke(app, ["search", "--cpu", "--json", "-f", str(pat), str(sample)])
    assert res_plain.exit_code == 1, res_plain.output
    assert json.loads(res_plain.stdout)["total_matches"] == 0

    # Negative control: empty target file yields 0 matches even with -v -f empty.pat.
    res_empty_file = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-v", "-f", str(pat), str(empty_target)]
    )
    assert res_empty_file.exit_code == 1, res_empty_file.output
    assert json.loads(res_empty_file.stdout)["total_matches"] == 0


def test_c8_04_no_invert_match_cancels_invert_on_non_rg_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)

    pat = tmp_path / "empty.pat"
    pat.write_bytes(b"")
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha\nbeta\n", encoding="utf-8", newline="\n")

    class _FakeNonRgPipeline:
        selected_backend_name = "CuDFBackend"
        selected_backend_reason = "test_stub"
        selected_gpu_device_ids: ClassVar[list[int]] = []
        selected_gpu_chunk_plan_mb: ClassVar[list[int]] = []
        fallback_reason = None

        def get_backend(self) -> object:
            return SimpleNamespace(
                search=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    AssertionError(
                        "cancelled -v with empty -f must short-circuit without searching"
                    )
                )
            )

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", lambda **_kw: _FakeNonRgPipeline())

    res_cancelled = CliRunner().invoke(
        app, ["search", "--json", "-v", "--no-invert-match", "-f", str(pat), str(sample)]
    )
    assert res_cancelled.exit_code == 1, res_cancelled.output
    assert json.loads(res_cancelled.stdout)["total_matches"] == 0


def test_c8_04_inverted_empty_pattern_file_python_cpu_backend_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)
    monkeypatch.setattr("tensor_grep.backends.rust_backend.HAVE_RUST", False)

    pat = tmp_path / "empty.pat"
    pat.write_bytes(b"")
    sample = tmp_path / "sample.txt"
    sample.write_text("one\n\nthree\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(app, ["search", "--cpu", "--json", "-v", "-f", str(pat), str(sample)])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert [m["text"] for m in payload["matches"]] == ["one", "", "three"]


# ---------------------------------------------------------------------------
# C8-07: --debug routing output goes to stderr, never stdout
# ---------------------------------------------------------------------------


def test_c8_07_debug_routing_diagnostics_write_to_stderr_not_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    target = tmp_path / "sample.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8", newline="\n")

    def _fake_rg_search(
        _self: object, _paths: object, pattern: str, **_kwargs: object
    ) -> SearchResult:
        if pattern == "alpha":
            return SearchResult(
                matches=[MatchLine(line_number=1, text="alpha", file=str(target))],
                total_files=1,
                total_matches=1,
                routing_backend="RipgrepBackend",
                routing_reason="rg_stub",
            )
        return SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _fake_rg_search)

    json_res = CliRunner().invoke(
        app, ["search", "--rank", "--debug", "--json", "NO_HIT_CYCLE8", str(target)]
    )
    assert json_res.exit_code == 1, json_res.output
    assert "[debug] routing." not in json_res.stdout
    json_payload = json.loads(json_res.stdout)
    assert json_payload["total_matches"] == 0
    assert "[debug] routing.backend=" in json_res.stderr

    ndjson_res = CliRunner().invoke(
        app, ["search", "--rank", "--debug", "--ndjson", "alpha", str(target)]
    )
    assert ndjson_res.exit_code == 0, ndjson_res.output
    assert "[debug] routing." not in ndjson_res.stdout
    ndjson_lines = [json.loads(line) for line in ndjson_res.stdout.splitlines() if line.strip()]
    assert ndjson_lines
    assert "[debug] routing.backend=" in ndjson_res.stderr


def test_c8_07_debug_gpu_routing_line_writes_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)
    target = tmp_path / "sample.txt"
    target.write_text("alpha\n", encoding="utf-8", newline="\n")

    class _FakeGpuPipeline:
        selected_backend_name = "CuDFBackend"
        selected_backend_reason = "gpu_test_stub"
        selected_gpu_device_ids: ClassVar[list[int]] = [0]
        selected_gpu_chunk_plan_mb: ClassVar[list[int]] = [64]
        fallback_reason = None

        def get_backend(self) -> object:
            return SimpleNamespace(
                search=lambda file_path, _pat, config=None: SearchResult(
                    matches=[MatchLine(line_number=1, text="alpha", file=file_path)],
                    total_files=1,
                    total_matches=1,
                    routing_backend="CuDFBackend",
                    routing_reason="gpu_test_stub",
                )
            )

    monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", lambda **_kw: _FakeGpuPipeline())

    res = CliRunner().invoke(app, ["search", "--debug", "--json", "alpha", str(target)])
    assert res.exit_code == 0, res.output
    assert "[debug] routing." not in res.stdout
    payload = json.loads(res.stdout)
    assert payload["total_matches"] == 1
    assert "[debug] routing.backend=CuDFBackend" in res.stderr
    assert "[debug] routing.gpu_device_ids=[0]" in res.stderr


# ---------------------------------------------------------------------------
# C8-10: Pattern files split on physical LF/CRLF, preserving Unicode separators
# ---------------------------------------------------------------------------


def test_c8_10_read_patterns_from_file_list_preserves_unicode_separators_and_lone_cr(
    tmp_path: Path,
) -> None:
    cases: list[tuple[str, bytes, list[str]]] = [
        ("empty.pat", b"", []),
        ("single_lf.pat", b"\n", [""]),
        ("single_crlf.pat", b"\r\n", [""]),
        ("two_lf.pat", b"\n\n", ["", ""]),
        ("crlf_lines.pat", b"a\r\nb\r\n", ["a", "b"]),
        ("crlf_no_eof_nl.pat", b"a\r\nb", ["a", "b"]),
        ("lone_cr_mid.pat", b"a\rb\n", ["a\rb"]),
        ("lone_cr_eof.pat", b"a\r", ["a\r"]),
        ("u2028.pat", "a\u2028b\n".encode(), ["a\u2028b"]),
        ("u2029.pat", "a\u2029b\n".encode(), ["a\u2029b"]),
        ("formfeed.pat", b"a\fb\n", ["a\fb"]),
    ]
    for name, raw_bytes, expected in cases:
        pat_file = tmp_path / name
        pat_file.write_bytes(raw_bytes)
        assert _read_patterns_from_file_list([str(pat_file)], json_mode=False) == expected, name


def test_c8_10_cpu_fixed_string_pattern_file_does_not_split_u2028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)

    pat = tmp_path / "u2028.pat"
    pat.write_bytes("tensor\u2028neverpresent\n".encode())
    miss_target = tmp_path / "miss.txt"
    miss_target.write_text("tensor\nneverpresent\n", encoding="utf-8", newline="\n")
    hit_target = tmp_path / "hit.txt"
    hit_target.write_bytes("tensor\u2028neverpresent\n".encode())

    miss_res = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-F", "-f", str(pat), str(miss_target)]
    )
    assert miss_res.exit_code == 1, miss_res.output
    assert json.loads(miss_res.stdout)["total_matches"] == 0

    hit_res = CliRunner().invoke(
        app, ["search", "--cpu", "--json", "-F", "-f", str(pat), str(hit_target)]
    )
    assert hit_res.exit_code == 0, hit_res.output
    assert json.loads(hit_res.stdout)["total_matches"] == 1


# ---------------------------------------------------------------------------
# C8-13: unreadable_path outranks timeout/budget incompleteness
# ---------------------------------------------------------------------------


def test_c8_13_unreadable_path_overrides_timeout_while_preserving_timeout_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)

    good = tmp_path / "good.txt"
    good.write_text("needle\n", encoding="utf-8", newline="\n")
    denied_dir = tmp_path / "denied_sub"
    denied_dir.mkdir()

    def _fake_walk(self: object, root: Path) -> object:
        self._on_walk_error(PermissionError(13, "Permission denied", str(denied_dir)))  # type: ignore[attr-defined]
        yield good

    monkeypatch.setattr("tensor_grep.io.directory_scanner.DirectoryScanner.walk", _fake_walk)
    monkeypatch.setattr(
        "tensor_grep.backends.cpu_backend.native_walk_deadline_exceeded", lambda _d: True
    )

    res = CliRunner().invoke(app, ["search", "--cpu", "--json", "needle", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "unreadable_path"
    reason = payload["incomplete_reason"]
    assert "unreadable" in reason.lower()
    assert "timeout" in reason.lower()


def test_c8_13_timeout_without_unreadable_path_remains_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)

    (tmp_path / "f0.txt").write_text("needle\n", encoding="utf-8", newline="\n")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a.txt").write_text("needle\n", encoding="utf-8", newline="\n")
    (sub / "b.txt").write_text("needle\n", encoding="utf-8", newline="\n")

    monkeypatch.setattr(
        "tensor_grep.backends.cpu_backend.native_walk_deadline_exceeded", lambda _d: True
    )
    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "3")

    res = CliRunner().invoke(app, ["search", "--cpu", "--json", "needle", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "timeout"
