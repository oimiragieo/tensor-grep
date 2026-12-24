"""Cycle 9 PR 2 tests: C9-08 (direct RustCoreBackend semantics) & C9-09 (directory path identity)."""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import pytest

from tensor_grep.backends import rust_backend as rb
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import InvalidRegexError
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.core.config import ConfigurationError, SearchConfig


def _rg_or_skip() -> None:
    if resolve_ripgrep_binary() is None:
        pytest.skip("rg not installed")


# ---------------------------------------------------------------------------
# C9-08: Direct RustCoreBackend semantic enforcement
# ---------------------------------------------------------------------------


def test_c9_08_count_honors_positive_max_count_with_and_without_rg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("tg\ntg\ntg\ntg\ntg\n", encoding="utf-8")

    # Works without rg using native count_matches + max_count clamping
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    res_no_rg = RustCoreBackend().search(str(sample), "tg", SearchConfig(count=True, max_count=1))
    assert res_no_rg.total_matches == 1
    assert res_no_rg.total_files == 1
    assert res_no_rg.match_counts_by_file == {str(sample): 1}

    monkeypatch.undo()
    _rg_or_skip()
    res_with_rg = RustCoreBackend().search(str(sample), "tg", SearchConfig(count=True, max_count=1))
    assert res_with_rg.total_matches == 1


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"word_regexp": True},
        {"line_regexp": True},
    ],
)
def test_c9_08_word_and_line_regexp_delegate_to_rg_or_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("MatchLine\n", encoding="utf-8")
    cfg = SearchConfig(**config_kwargs)  # type: ignore[arg-type]

    if resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(sample), "MatchLin", cfg)
        assert res.total_matches == 0
        assert res.matches == []

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(str(sample), "MatchLin", cfg)


@pytest.mark.parametrize(
    "config_kwargs",
    [
        {"count_matches": True},
        {"count": True, "only_matching": True},
    ],
)
def test_c9_08_occurrence_counting_delegates_to_rg_or_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_kwargs: dict[str, object]
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("tg tg\n", encoding="utf-8")
    cfg = SearchConfig(**config_kwargs)  # type: ignore[arg-type]

    if resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(sample), "tg", cfg)
        assert res.total_matches == 2

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(str(sample), "tg", cfg)


@pytest.mark.parametrize(
    ("config_kwargs", "pattern", "expected_texts", "expected_paths"),
    [
        ({"files_with_matches": True}, "foo", [], True),
        ({"files_without_match": True}, "bar", [], True),
        ({"only_matching": True}, "foo", ["foo", "foo", "foo"], False),
    ],
)
def test_c9_08_output_modes_delegate_with_correct_results_or_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_kwargs: dict[str, bool],
    pattern: str,
    expected_texts: list[str],
    expected_paths: bool,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_bytes(b"foo x foo\nfoo y\n")
    cfg = SearchConfig(**config_kwargs)

    if resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(sample), pattern, cfg)
        assert res.routing_backend == "RipgrepBackend"
        assert res.fallback_reason is not None
        assert [match.text for match in res.matches] == expected_texts
        if expected_paths:
            assert res.matched_file_paths == [str(sample)]
            assert res.total_matches == 1
        else:
            assert res.total_matches == 3
        if config_kwargs.get("files_without_match"):
            matched = RustCoreBackend().search(str(sample), "foo", cfg)
            assert matched.matched_file_paths == []
            assert matched.total_matches == 0

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError, match="refusing unchecked native fallback"):
        RustCoreBackend().search(str(sample), pattern, cfg)


def test_c9_08_count_with_files_without_match_lists_nonmatching_file(tmp_path: Path) -> None:
    _rg_or_skip()
    sample = tmp_path / "sample.txt"
    sample.write_text("hay\n", encoding="utf-8")
    config = SearchConfig(count=True, files_without_match=True)

    result = RustCoreBackend().search(str(sample), "needle", config)
    assert result.matched_file_paths == [str(sample)]
    assert result.match_counts_by_file == {str(sample): 1}
    assert result.total_files == result.total_matches == 1
    assert result.routing_reason == "rg_files_without_match"

    sample.write_text("needle\n", encoding="utf-8")
    matched = RustCoreBackend().search(str(sample), "needle", config)
    assert matched.matched_file_paths == []
    assert matched.total_matches == 0


@pytest.mark.parametrize(
    ("config_kwargs", "expected_texts", "expected_count"),
    [
        ({"invert_match": True}, ["bar"], 1),
        ({"count": True}, [], 2),
    ],
)
def test_c9_08_native_output_modes_alone_keep_their_results(
    tmp_path: Path,
    config_kwargs: dict[str, bool],
    expected_texts: list[str],
    expected_count: int,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_bytes(b"foo\nbar\nfoo\n")

    res = RustCoreBackend().search(str(sample), "foo", SearchConfig(**config_kwargs))
    assert res.routing_backend == "RustCoreBackend"
    assert [match.text for match in res.matches] == expected_texts
    assert res.total_matches == expected_count


@pytest.mark.parametrize(
    ("pattern", "config_kwargs"),
    [
        (r"foo\S", {"smart_case": True}),
        ("tg", {"null_data": True}),
        ("tg", {"stop_on_nonmatch": True}),
        ("tg", {"multiline": True}),
        ("tg", {"context": 1}),
        ("a.b", {"fixed_strings": True, "no_fixed_strings": True}),
        ("tg", {"engine": "bogus"}),
        ("tg", {"regexp": ["tg", "other"]}),
        ("café", {"ignore_case": True}),
    ],
)
def test_c9_08_unsupported_semantics_delegate_to_rg_or_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pattern: str,
    config_kwargs: dict[str, object],
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("FOOX\ntg\naxb\ncafé\nCAFÉ\n", encoding="utf-8")
    cfg = SearchConfig(**config_kwargs)  # type: ignore[arg-type]

    if config_kwargs.get("engine") != "bogus" and resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(sample), pattern, cfg)
        assert res.routing_backend == "RipgrepBackend"

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(str(sample), pattern, cfg)


def test_c9_08_file_patterns_delegates_to_rg_or_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha\ntg\n", encoding="utf-8")
    patterns_file = tmp_path / "patterns.txt"
    patterns_file.write_text("tg\n", encoding="utf-8")
    cfg = SearchConfig(file_patterns=[str(patterns_file)])

    if resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(sample), "alpha", cfg)
        assert res.routing_backend == "RipgrepBackend"
        assert res.total_matches == 1

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(str(sample), "alpha", cfg)


def test_c9_08_delegation_sets_fallback_reason_and_preserves_routing_reason(
    tmp_path: Path,
) -> None:
    _rg_or_skip()
    sample = tmp_path / "sample.txt"
    sample.write_text("MatchLine\n", encoding="utf-8")

    res = RustCoreBackend().search(str(sample), "MatchLin", SearchConfig(word_regexp=True))
    assert res.routing_backend == "RipgrepBackend"
    assert res.routing_reason == "rg_json"
    assert res.fallback_reason is not None
    assert "-w" in res.fallback_reason


@pytest.mark.parametrize(
    ("pattern", "config_kwargs"),
    [
        ("foo", {"word_regexp": True}),
        ("foo", {"line_regexp": True}),
        ("foo", {"multiline": True}),
        ("foo", {"regexp": ["foo", "bar"]}),
        ("café", {"ignore_case": True}),
    ],
)
def test_c9_08_binary_file_with_unsupported_semantics_does_not_bypass_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pattern: str,
    config_kwargs: dict[str, object],
) -> None:
    binary_file = tmp_path / "payload.bin"
    binary_file.write_bytes(b"\x00foo\ncaf\xc3\xa9\n")
    cfg = SearchConfig(**config_kwargs)  # type: ignore[arg-type]

    if resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(binary_file), pattern, cfg)
        assert res.routing_backend == "RipgrepBackend"
        assert res.routing_reason == "rg_json"
        assert res.fallback_reason is not None

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(str(binary_file), pattern, cfg)


def test_c9_08_binary_file_with_file_patterns_does_not_bypass_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    binary_file = tmp_path / "payload.bin"
    binary_file.write_bytes(b"\x00foo\n")
    patterns_file = tmp_path / "patterns.txt"
    patterns_file.write_text("foo\n", encoding="utf-8")
    cfg = SearchConfig(file_patterns=[str(patterns_file)])

    if resolve_ripgrep_binary() is not None:
        res = RustCoreBackend().search(str(binary_file), "bar", cfg)
        assert res.routing_backend == "RipgrepBackend"
        assert res.fallback_reason is not None

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda _self: None)
    with pytest.raises(BackendExecutionError):
        RustCoreBackend().search(str(binary_file), "bar", cfg)


def test_c9_08_regression_controls_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1. count=True, invert_match=True still skips count_matches and calls search(..., invert_match=True)
    class FakeNativeRustBackend:
        def count_matches(self, pattern, path, ignore_case, fixed_strings):
            raise AssertionError("count fast-path should be bypassed for invert_match")

        count_matches_nofollow = count_matches

        def search(self, pattern, path, ignore_case, fixed_strings, invert_match):
            assert invert_match is True
            return [(1, "beta")]

        search_nofollow = search

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", FakeNativeRustBackend)
    sample = tmp_path / "invert.txt"
    sample.write_text("alpha\nbeta\n", encoding="utf-8")
    inv_res = rb.RustCoreBackend().search(
        str(sample), "alpha", SearchConfig(count=True, invert_match=True)
    )
    assert inv_res.total_matches == 1
    assert inv_res.matches[0].text == "beta"

    monkeypatch.undo()
    # 2. max_count=0 validates InvalidRegexError and missing root BackendExecutionError;
    # a negative max_count is rejected up front as a ConfigurationError (cycle 9 PR 1 contract).
    for mc in (0,):
        with pytest.raises(InvalidRegexError):
            RustCoreBackend().search(str(sample), "(", SearchConfig(max_count=mc))
        with pytest.raises(BackendExecutionError):
            RustCoreBackend().search(
                str(tmp_path / "missing.txt"), "alpha", SearchConfig(max_count=mc)
            )
    with pytest.raises(ConfigurationError):
        RustCoreBackend().search(str(sample), "alpha", SearchConfig(max_count=-1))


# ---------------------------------------------------------------------------
# C9-09: Directory searches preserve child file identity and per-file limits
# ---------------------------------------------------------------------------


def test_c9_09_directory_search_preserves_child_paths_and_per_file_max_count(
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    file_a = dir_a / "hit.txt"
    file_b = dir_b / "hit.txt"
    file_c = dir_b / "miss.txt"
    file_a.write_text("needle 1\nneedle 2\n", encoding="utf-8")
    file_b.write_text("needle 3\nneedle 4\n", encoding="utf-8")
    file_c.write_text("other\n", encoding="utf-8")

    backend = RustCoreBackend()
    res = backend.search(str(tmp_path), "needle", SearchConfig())
    assert res.total_files == 2
    assert res.total_matches == 4
    assert set(res.matched_file_paths) == {str(file_a), str(file_b)}
    assert {m.file for m in res.matches} == {str(file_a), str(file_b)}
    assert res.match_counts_by_file == {str(file_a): 2, str(file_b): 2}

    limited = backend.search(str(tmp_path), "needle", SearchConfig(max_count=1))
    assert limited.total_files == 2
    assert limited.total_matches == 2
    assert set(limited.matched_file_paths) == {str(file_a), str(file_b)}
    assert limited.match_counts_by_file == {str(file_a): 1, str(file_b): 1}

    zero = backend.search(str(tmp_path), "needle", SearchConfig(max_count=0))
    assert zero.total_files == 0
    assert zero.total_matches == 0
    assert zero.matches == []
    assert zero.matched_file_paths == []
    assert zero.match_counts_by_file == {}


def test_c9_09_directory_count_preserves_child_paths_and_per_file_max_count(
    tmp_path: Path,
) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    file_a = dir_a / "hit.txt"
    file_b = dir_b / "hit.txt"
    file_a.write_text("needle 1\nneedle 2\n", encoding="utf-8")
    file_b.write_text("needle 3\nneedle 4\n", encoding="utf-8")

    backend = RustCoreBackend()
    res = backend.search(str(tmp_path), "needle", SearchConfig(count=True))
    assert res.total_files == 2
    assert res.total_matches == 4
    assert set(res.matched_file_paths) == {str(file_a), str(file_b)}
    assert res.match_counts_by_file == {str(file_a): 2, str(file_b): 2}

    limited = backend.search(str(tmp_path), "needle", SearchConfig(count=True, max_count=1))
    assert limited.total_files == 2
    assert limited.total_matches == 2
    assert set(limited.matched_file_paths) == {str(file_a), str(file_b)}
    assert limited.match_counts_by_file == {str(file_a): 1, str(file_b): 1}

    zero = backend.search(str(tmp_path), "needle", SearchConfig(count=True, max_count=0))
    assert zero.total_files == 0
    assert zero.total_matches == 0
    assert zero.matched_file_paths == []
    assert zero.match_counts_by_file == {}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permits non-UTF-8 filenames")
def test_c9_09_non_utf8_directory_paths_remain_distinct(tmp_path: Path) -> None:
    if not rb.HAVE_RUST:
        pytest.skip("native Rust extension unavailable")

    file_paths = {
        os.fsencode(tmp_path) + b"/name-\xff.txt",
        os.fsencode(tmp_path) + b"/name-\xfe.txt",
    }
    for path in file_paths:
        try:
            with open(path, "wb") as handle:
                handle.write(b"needle\nneedle\n")
        except OSError as exc:
            if exc.errno != errno.EILSEQ:
                raise
            pytest.skip("this filesystem (APFS) refuses non-UTF-8 names")
    expected = {os.fsdecode(path) for path in file_paths}

    native = rb.NativeRustBackend()
    for method in (native.search_with_paths, native.search_with_paths_nofollow):
        matches = method("needle", str(tmp_path), False, True, False)
        assert {path for path, _, _ in matches} == expected
        assert all(
            isinstance(path, str) and os.fsencode(path) in file_paths for path, _, _ in matches
        )
    for method in (native.count_matches_with_paths, native.count_matches_with_paths_nofollow):
        assert dict(method("needle", str(tmp_path), False, True)) == dict.fromkeys(expected, 2)

    backend = RustCoreBackend()
    for count_mode in (False, True):
        result = backend.search(
            str(tmp_path), "needle", SearchConfig(count=count_mode, max_count=1)
        )
        assert result.total_files == 2
        assert result.total_matches == 2
        assert result.match_counts_by_file == dict.fromkeys(expected, 1)


@pytest.mark.parametrize("count_mode", [False, True])
def test_c9_09_directory_mode_fails_closed_when_native_lacks_with_paths_methods(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, count_mode: bool
) -> None:
    sample = tmp_path / "hit.txt"
    sample.write_text("needle\n", encoding="utf-8")

    class OldNativeRustBackend:
        def search(self, pattern, path, ignore_case, fixed_strings, invert_match):
            return [(1, "needle")]

        search_nofollow = search

        def count_matches(self, pattern, path, ignore_case, fixed_strings):
            return 1

        count_matches_nofollow = count_matches

    monkeypatch.setattr(rb, "HAVE_RUST", True)
    monkeypatch.setattr(rb, "NativeRustBackend", OldNativeRustBackend)

    backend = rb.RustCoreBackend()
    # Single-file mock still works
    assert backend.search(str(sample), "needle", SearchConfig(count=count_mode)).total_matches == 1

    # Directory fails closed instead of attributing matches to the directory path
    with pytest.raises(BackendExecutionError, match="with_paths"):
        backend.search(str(tmp_path), "needle", SearchConfig(count=count_mode))
