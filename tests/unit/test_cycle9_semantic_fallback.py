"""Cycle 9 PR 3 regression tests: C9-02, C9-03, C9-04."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.investigation_options import apply_semantic_zero_match_bm25_fallback
from tensor_grep.cli.main import app
from tensor_grep.core import retrieval_chunker
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.core.retrieval_chunker import ChunkFileOutcome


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
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)


def _stub_rg_search(
    monkeypatch: pytest.MonkeyPatch,
    matches_fn: object,
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda _self: True)
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: "rg")
    monkeypatch.setattr(RipgrepBackend, "search", matches_fn)


def _bm25_only_semantic(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.core.retrieval_dense import DenseUnavailableError

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.dense_available",
        lambda: (False, "semantic ranking unavailable: test stub"),
    )

    def _raise_unavailable(*_args: object, **_kwargs: object) -> tuple[object, dict[str, object]]:
        raise DenseUnavailableError("semantic ranking unavailable: test stub")

    monkeypatch.setattr(
        "tensor_grep.core.retrieval_dense.load_preferred_dense_model",
        _raise_unavailable,
    )


def _empty_rg_search(
    _self: object, _paths: object, _pattern: str, **_kwargs: object
) -> SearchResult:
    return SearchResult(
        matches=[],
        total_files=0,
        total_matches=0,
        routing_backend="RipgrepBackend",
        routing_reason="rg_stub",
    )


# ---------------------------------------------------------------------------
# C9-02: Semantic fallback vs count modes & -m 0
# ---------------------------------------------------------------------------


def test_c9_02_semantic_with_count_preserves_line_count_without_rg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    sample = tmp_path / "sample.txt"
    sample.write_text("search search\nsearch\nsearch\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "-c", "search", str(sample)])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["total_matches"] == 3
    assert payload["matches"] == []
    assert payload["routing_reason"] != "semantic_bm25_fallback"
    assert payload["match_counts_by_file"] == {str(sample): 3}


def test_c9_02_semantic_with_count_preserves_line_count_with_stubbed_rg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    sample = tmp_path / "sample.txt"
    sample.write_text("search search\nsearch\nsearch\n", encoding="utf-8", newline="\n")

    def _count_rg(_self: object, _paths: object, _pattern: str, **_kwargs: object) -> SearchResult:
        return SearchResult(
            matches=[],
            matched_file_paths=[str(sample)],
            match_counts_by_file={str(sample): 3},
            total_files=1,
            total_matches=3,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _count_rg)

    res = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "-c", "-w", "search", str(sample)]
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["total_matches"] == 3
    assert payload["matches"] == []
    assert payload["routing_reason"] == "rg_stub"


def test_c9_02_semantic_with_count_matches_preserves_occurrence_count_and_fails_closed_without_rg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    sample = tmp_path / "sample.txt"
    sample.write_text("search search\nsearch\nsearch\n", encoding="utf-8", newline="\n")

    def _occ_rg(_self: object, _paths: object, _pattern: str, **_kwargs: object) -> SearchResult:
        return SearchResult(
            matches=[],
            matched_file_paths=[str(sample)],
            match_counts_by_file={str(sample): 4},
            total_files=1,
            total_matches=4,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _occ_rg)
    ok_res = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "--count-matches", "search", str(sample)]
    )
    assert ok_res.exit_code == 0, ok_res.output
    ok_payload = json.loads(ok_res.stdout)
    assert ok_payload["total_matches"] == 4
    assert ok_payload["matches"] == []
    assert ok_payload["routing_reason"] != "semantic_bm25_fallback"

    _disable_rg(monkeypatch)
    err_res = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "--count-matches", "search", str(sample)]
    )
    assert err_res.exit_code == 2, err_res.output
    err_payload = json.loads(err_res.stdout)
    assert err_payload["error"] == "count_matches_requires_ripgrep"


def test_c9_02_semantic_with_max_count_zero_returns_no_matches_or_citations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    sample = tmp_path / "sample.txt"
    sample.write_text("search\nsearch\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "-m", "0", "search", str(sample)]
    )
    assert res.exit_code == 1, res.output
    payload = json.loads(res.stdout)
    assert payload["total_matches"] == 0
    assert payload["total_files"] == 0
    assert payload["matches"] == []

    cit_res = CliRunner().invoke(
        app,
        ["search", "--json", "--semantic", "--citations", "-m", "0", "search", str(sample)],
    )
    assert cit_res.exit_code == 1, cit_res.output
    cit_payload = json.loads(cit_res.stdout)
    assert cit_payload["citations"] == []
    assert cit_payload["result_incomplete"] is False


@pytest.mark.parametrize("bad_max_count", [0, -1])
def test_c9_02_direct_apply_semantic_zero_match_bm25_fallback_honors_nonpositive_max_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_max_count: int
) -> None:
    _bm25_only_semantic(monkeypatch)
    sample = tmp_path / "sample.txt"
    sample.write_text("search\n", encoding="utf-8", newline="\n")

    res = SearchResult()
    apply_semantic_zero_match_bm25_fallback(
        res,
        "search",
        [str(sample)],
        max_count=bad_max_count,
        corpus_chunk_cap=100,
        set_fallback_reason_fn=None,
    )
    assert res.matches == []
    assert res.total_matches == 0
    assert res.routing_reason is None


# ---------------------------------------------------------------------------
# C9-03: --max-filesize enforcement before semantic fallback
# ---------------------------------------------------------------------------


def test_c9_03_semantic_fallback_enforces_max_filesize_and_zero_unlimited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    (tmp_path / "small.py").write_text("alpha = 1\n", encoding="utf-8", newline="\n")
    (tmp_path / "big.py").write_text(
        "omega_target = 1\n" + "# pad\n" * 35, encoding="utf-8", newline="\n"
    )

    excluded = CliRunner().invoke(
        app,
        ["search", "--json", "--semantic", "--max-filesize", "20", "omega target", str(tmp_path)],
    )
    assert excluded.exit_code == 1, excluded.output
    excluded_payload = json.loads(excluded.stdout)
    assert excluded_payload["total_matches"] == 0
    assert excluded_payload["matches"] == []

    excluded_cit = CliRunner().invoke(
        app,
        [
            "search",
            "--json",
            "--semantic",
            "--citations",
            "--max-filesize",
            "20",
            "omega target",
            str(tmp_path),
        ],
    )
    assert excluded_cit.exit_code == 1, excluded_cit.output
    cit_payload = json.loads(excluded_cit.stdout)
    assert cit_payload["citations"] == []
    assert cit_payload["result_incomplete"] is False

    included = CliRunner().invoke(
        app,
        ["search", "--json", "--semantic", "--max-filesize", "500", "omega target", str(tmp_path)],
    )
    assert included.exit_code == 0, included.output
    included_payload = json.loads(included.stdout)
    assert included_payload["total_matches"] == 1
    assert included_payload["matches"][0]["file"].endswith("big.py")

    unlimited = CliRunner().invoke(
        app,
        ["search", "--json", "--semantic", "--max-filesize", "0", "omega target", str(tmp_path)],
    )
    assert unlimited.exit_code == 0, unlimited.output
    unlimited_payload = json.loads(unlimited.stdout)
    assert unlimited_payload["total_matches"] == 1
    assert unlimited_payload["matches"][0]["file"].endswith("big.py")


def test_c9_03_semantic_fallback_rejects_invalid_max_filesize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    (tmp_path / "big.py").write_text(
        "omega_target = 1\n" + "# pad\n" * 35, encoding="utf-8", newline="\n"
    )

    res = CliRunner().invoke(
        app,
        [
            "search",
            "--json",
            "--semantic",
            "--max-filesize",
            "bogus",
            "omega target",
            str(tmp_path),
        ],
    )
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["error"] == "configuration_error"
    assert "--max-filesize" in payload["detail"]


def test_c9_03_semantic_fallback_stat_oserror_marks_unreadable_incomplete_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    small = tmp_path / "small.py"
    small.write_text("alpha = 1\n", encoding="utf-8", newline="\n")
    locked = tmp_path / "locked.py"
    locked.write_text("omega_target = 1\n", encoding="utf-8", newline="\n")

    fail_stat = False

    def _rg_then_lock(*_args: object, **_kwargs: object) -> SearchResult:
        nonlocal fail_stat
        fail_stat = True
        return _empty_rg_search(*_args, **_kwargs)

    _stub_rg_search(monkeypatch, _rg_then_lock)

    orig_stat = Path.stat

    def _guarded_stat(self: Path, *args: object, **kwargs: object) -> object:
        if fail_stat and self == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _guarded_stat)

    res = CliRunner().invoke(
        app,
        ["search", "--json", "--semantic", "--max-filesize", "500", "omega target", str(tmp_path)],
    )
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert "locked.py" in (payload.get("incomplete_reason") or "")

    fail_stat = False
    cit_res = CliRunner().invoke(
        app,
        [
            "search",
            "--json",
            "--semantic",
            "--citations",
            "--max-filesize",
            "500",
            "omega target",
            str(tmp_path),
        ],
    )
    assert cit_res.exit_code == 2, cit_res.output
    cit_payload = json.loads(cit_res.stdout)
    assert cit_payload["result_incomplete"] is True
    assert "locked.py" in (cit_payload.get("incomplete_reason") or "")


# ---------------------------------------------------------------------------
# C9-04: Semantic fallback skip/completeness propagation
# ---------------------------------------------------------------------------


def test_c9_04_semantic_fallback_oversized_file_marks_scan_limit_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    (tmp_path / "oversized.py").write_text(
        "omega_target = 1\n" + "# pad\n" * 35, encoding="utf-8", newline="\n"
    )
    monkeypatch.setattr(retrieval_chunker, "MAX_CHUNK_FILE_BYTES", 50)

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "omega target", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "scan_limit"
    assert "oversized" in (payload.get("incomplete_reason") or "").lower()

    cit_res = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "--citations", "omega target", str(tmp_path)]
    )
    assert cit_res.exit_code == 2, cit_res.output
    cit_payload = json.loads(cit_res.stdout)
    assert cit_payload["result_incomplete"] is True
    assert "oversized" in (cit_payload.get("incomplete_reason") or "").lower()


@pytest.mark.parametrize("raise_oserror", [False, True])
def test_c9_04_semantic_fallback_unreadable_file_marks_unreadable_path_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raise_oserror: bool
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    locked = tmp_path / "locked.py"
    locked.write_text("omega_target = 1\n", encoding="utf-8", newline="\n")

    def _fake_chunk_status(file_path: str, **_kwargs: object) -> ChunkFileOutcome:
        if raise_oserror:
            raise PermissionError(13, "Permission denied", file_path)
        return ChunkFileOutcome(chunks=[], skip_reason="unreadable", error="Permission denied")

    monkeypatch.setattr(retrieval_chunker, "chunk_file_with_status", _fake_chunk_status)

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "omega target", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert "unreadable" in (payload.get("incomplete_reason") or "").lower()


@pytest.mark.parametrize("unreadable_first", [False, True])
def test_c9_04_semantic_fallback_mixed_oversized_and_unreadable_prefers_unreadable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable_first: bool
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    first = tmp_path / "a_first.py"
    second = tmp_path / "b_second.py"
    first.write_text("alpha = 1\n", encoding="utf-8", newline="\n")
    second.write_text("beta = 1\n", encoding="utf-8", newline="\n")

    def _mixed_chunk_status(file_path: str, **_kwargs: object) -> ChunkFileOutcome:
        is_first = Path(file_path) == first
        want_unreadable = is_first if unreadable_first else not is_first
        if want_unreadable:
            return ChunkFileOutcome(chunks=[], skip_reason="unreadable", error="Permission denied")
        return ChunkFileOutcome(chunks=[], skip_reason="oversized", error="exceeds 50 byte limit")

    monkeypatch.setattr(retrieval_chunker, "chunk_file_with_status", _mixed_chunk_status)

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "omega target", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "unreadable_path"
    reason = (payload.get("incomplete_reason") or "").lower()
    assert "unreadable" in reason
    assert "oversized" in reason


def test_c9_04_semantic_fallback_chunker_runtime_error_marks_incomplete_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    sample = tmp_path / "huge.py"
    sample.write_text("omega_target = 1\n", encoding="utf-8", newline="\n")

    def _raise_runtime(_file_path: str, **_kwargs: object) -> ChunkFileOutcome:
        raise RuntimeError("MAX_CHUNKS exceeded")

    monkeypatch.setattr(retrieval_chunker, "chunk_file_with_status", _raise_runtime)

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "omega target", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert "MAX_CHUNKS exceeded" in (payload.get("incomplete_reason") or "")


def test_c9_04_semantic_fallback_partial_corpus_chunk_cap_marks_scan_limit_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)
    monkeypatch.setattr("tensor_grep.cli.main._SEMANTIC_CORPUS_CHUNK_CAP", 1)

    for idx in range(3):
        (tmp_path / f"f{idx}.py").write_text(
            f"omega_target_{idx} = {idx}\n", encoding="utf-8", newline="\n"
        )

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "omega target", str(tmp_path)])
    assert res.exit_code == 2, res.output
    payload = json.loads(res.stdout)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "scan_limit"
    assert "corpus chunk cap" in (payload.get("incomplete_reason") or "").lower()
    assert "corpus chunk cap" in (payload.get("rank_fallback_reason") or "").lower()


def test_c9_04_semantic_fallback_clean_corpus_remains_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)
    _stub_rg_search(monkeypatch, _empty_rg_search)

    (tmp_path / "clean.py").write_text("omega_target = 1\n", encoding="utf-8", newline="\n")

    res = CliRunner().invoke(app, ["search", "--json", "--semantic", "omega target", str(tmp_path)])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload.get("result_incomplete", False) is False
    assert "incomplete_reason_class" not in payload
    assert payload["total_matches"] == 1


def test_c9_04_timeout_class_is_not_overwritten_by_scan_limit_and_is_promoted_by_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bm25_only_semantic(monkeypatch)

    oversized = tmp_path / "oversized.py"
    oversized.write_text("omega_target = 1\n" + "# pad\n" * 35, encoding="utf-8", newline="\n")
    monkeypatch.setattr(retrieval_chunker, "MAX_CHUNK_FILE_BYTES", 50)

    res_timeout_oversized = SearchResult(
        result_incomplete=True,
        incomplete_reason="native search exceeded timeout",
        incomplete_reason_class="timeout",
    )
    apply_semantic_zero_match_bm25_fallback(
        res_timeout_oversized,
        "omega target",
        [str(oversized)],
        max_count=10,
        corpus_chunk_cap=100,
        set_fallback_reason_fn=None,
    )
    assert res_timeout_oversized.result_incomplete is True
    assert res_timeout_oversized.incomplete_reason_class == "timeout"
    assert "timeout" in (res_timeout_oversized.incomplete_reason or "")
    assert "oversized" in (res_timeout_oversized.incomplete_reason or "").lower()

    locked = tmp_path / "locked.py"
    locked.write_text("omega_target = 1\n", encoding="utf-8", newline="\n")
    monkeypatch.setattr(
        retrieval_chunker,
        "chunk_file_with_status",
        lambda *_a, **_kw: ChunkFileOutcome(
            chunks=[], skip_reason="unreadable", error="Permission denied"
        ),
    )

    res_timeout_unreadable = SearchResult(
        result_incomplete=True,
        incomplete_reason="native search exceeded timeout",
        incomplete_reason_class="timeout",
    )
    apply_semantic_zero_match_bm25_fallback(
        res_timeout_unreadable,
        "omega target",
        [str(locked)],
        max_count=10,
        corpus_chunk_cap=100,
        set_fallback_reason_fn=None,
    )
    assert res_timeout_unreadable.result_incomplete is True
    assert res_timeout_unreadable.incomplete_reason_class == "unreadable_path"
    assert "timeout" in (res_timeout_unreadable.incomplete_reason or "")
    assert "unreadable" in (res_timeout_unreadable.incomplete_reason or "").lower()


def test_c9_02_semantic_skips_files_with_matches_and_files_without_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _disable_rg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    hit = tmp_path / "hit.py"
    hit.write_text("alpha = 1\n", encoding="utf-8", newline="\n")
    miss = tmp_path / "miss.py"
    miss.write_text("omega_target = 1\n", encoding="utf-8", newline="\n")

    res_l_miss = CliRunner().invoke(
        app, ["search", "--semantic", "-l", "omega target", str(tmp_path)]
    )
    assert res_l_miss.exit_code == 1, res_l_miss.output
    assert res_l_miss.stdout == ""

    res_l_hit = CliRunner().invoke(app, ["search", "--semantic", "-l", "alpha", str(tmp_path)])
    assert res_l_hit.exit_code == 0, res_l_hit.output
    assert [Path(p).name for p in res_l_hit.stdout.splitlines() if p.strip()] == ["hit.py"]

    res_without = CliRunner().invoke(
        app,
        ["search", "--semantic", "--files-without-match", "omega target", str(tmp_path)],
    )
    assert res_without.exit_code == 0, res_without.output
    listed = sorted(Path(p).name for p in res_without.stdout.splitlines() if p.strip())
    assert listed == ["hit.py", "miss.py"]


def test_c9_02_semantic_skips_zero_match_fallback_when_rg_exit_zero_or_matches_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_native_tg(monkeypatch)
    _bm25_only_semantic(monkeypatch)

    sample = tmp_path / "sample.py"
    sample.write_text("omega_target = 1\n", encoding="utf-8", newline="\n")

    def _rg_zero_no_rows(
        _self: object, _paths: object, _pattern: str, **_kwargs: object
    ) -> SearchResult:
        return SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            rg_exit_zero=True,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _rg_zero_no_rows)
    res_rg_zero = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "omega target", str(sample)]
    )
    assert res_rg_zero.exit_code == 0, res_rg_zero.output
    zero_payload = json.loads(res_rg_zero.stdout)
    assert zero_payload["total_matches"] == 0
    assert zero_payload["matches"] == []
    assert zero_payload["routing_reason"] == "rg_stub"

    def _rg_rendered_match(
        _self: object, _paths: object, _pattern: str, **_kwargs: object
    ) -> SearchResult:
        return SearchResult(
            matches=[MatchLine(line_number=1, text="rendered", file=str(sample))],
            matched_file_paths=[str(sample)],
            match_counts_by_file={str(sample): 1},
            total_files=1,
            total_matches=1,
            routing_backend="RipgrepBackend",
            routing_reason="rg_stub",
        )

    _stub_rg_search(monkeypatch, _rg_rendered_match)
    res_rendered = CliRunner().invoke(
        app, ["search", "--json", "--semantic", "omega target", str(sample)]
    )
    assert res_rendered.exit_code == 0, res_rendered.output
    rendered_payload = json.loads(res_rendered.stdout)
    assert rendered_payload["total_matches"] == 1
    assert rendered_payload["matches"][0]["text"] == "rendered"
    assert rendered_payload["routing_reason"] == "rg_stub"
