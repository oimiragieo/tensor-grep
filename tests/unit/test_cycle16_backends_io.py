"""Cycle 16 Slice A regression tests: backends & I/O hardening."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.backends.ast_backend import _RESULT_CACHE_FORMAT, AstBackend
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import (
    _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
    CPUBackend,
    InvalidRegexError,
)
from tensor_grep.backends.cybert_backend import CybertBackend
from tensor_grep.backends.rust_backend import (
    RustCoreBackend,
    _file_contains_literal,
    _is_invalid_regex_error,
    _passthrough_unsupported_flag_reason,
)
from tensor_grep.backends.stringzilla_backend import (
    _STRING_INDEX_CACHE_FORMAT_VERSION,
    StringZillaBackend,
)
from tensor_grep.backends.torch_backend import TorchBackend
from tensor_grep.backends.unicode_fold import ascii_fold_exact, file_is_ascii
from tensor_grep.core.config import SearchConfig


def _make_symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno == errno.EPERM:
            pytest.skip(f"symlink creation not permitted: {exc}")
        raise


def _make_fake_torch() -> types.ModuleType:
    class _FakeScalar:
        def __init__(self, value: bool) -> None:
            self._value = value

        def item(self) -> bool:
            return self._value

    class _FakeAny:
        def __init__(self, values: list[bool]) -> None:
            self._values = values

        def any(self) -> _FakeScalar:
            return _FakeScalar(any(self._values))

    class _FakeCompare:
        def __init__(self, windows: list[list[int]], pattern: list[int]) -> None:
            self._windows = windows
            self._pattern = pattern

        def all(self, dim: int = 1) -> _FakeAny:
            return _FakeAny([w == self._pattern for w in self._windows])

    class _FakeWindows:
        def __init__(self, windows: list[list[int]]) -> None:
            self._windows = windows

        def __eq__(self, other: object) -> _FakeCompare:
            return _FakeCompare(self._windows, other.data)  # type: ignore[attr-defined]

    class _FakeTensor:
        def __init__(self, data: list[int]) -> None:
            self.data = data

        def unfold(self, dim: int, size: int, step: int) -> _FakeWindows:
            return _FakeWindows([
                self.data[i : i + size] for i in range(0, max(len(self.data) - size + 1, 0), step)
            ])

    fake_torch = types.ModuleType("torch")
    fake_torch.uint8 = "uint8"  # type: ignore[attr-defined]
    fake_torch.device = lambda s: s  # type: ignore[attr-defined]
    fake_torch.tensor = lambda values, dtype=None, device=None: _FakeTensor(list(values))  # type: ignore[attr-defined]
    return fake_torch


# ---------------------------------------------------------------------------
# Finding 1: RustCoreBackend passthrough blocks unforwarded flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "expected_fragment"),
    [
        (SearchConfig(quiet=True, no_ignore_vcs=True), "--quiet"),
        (SearchConfig(field_match_separator="|", no_ignore_vcs=True), "--field-match-separator"),
        (SearchConfig(search_zip=True, no_ignore_vcs=True), "--search-zip"),
        (SearchConfig(no_mmap=True, no_ignore_vcs=True), "--no-mmap"),
        (SearchConfig(mmap=False, no_ignore_vcs=True), "--no-mmap"),
        (SearchConfig(colors=["match:fg:red"], no_ignore_vcs=True), "--colors"),
        (SearchConfig(context_separator="==", no_ignore_vcs=True), "--context-separator"),
        (SearchConfig(no_context_separator=True, no_ignore_vcs=True), "--no-context-separator"),
        (
            SearchConfig(field_context_separator=":", no_ignore_vcs=True),
            "--field-context-separator",
        ),
        (SearchConfig(heading=False, no_ignore_vcs=True), "--no-heading"),
        (SearchConfig(pretty=True, no_ignore_vcs=True), "--pretty"),
        (SearchConfig(debug=True, no_ignore_vcs=True), "--debug"),
        (SearchConfig(trace=True, no_ignore_vcs=True), "--trace"),
        (SearchConfig(no_ignore_messages=True, no_ignore_vcs=True), "--no-ignore-messages"),
        (SearchConfig(no_byte_offset=True, no_ignore_vcs=True), "--no-byte-offset"),
        (SearchConfig(max_columns_preview=True, no_ignore_vcs=True), "--max-columns-preview"),
        (SearchConfig(no_max_columns_preview=True, no_ignore_vcs=True), "--no-max-columns-preview"),
        (SearchConfig(line_buffered=True, no_ignore_vcs=True), "--line-buffered"),
        (SearchConfig(no_line_buffered=True, no_ignore_vcs=True), "--no-line-buffered"),
        (SearchConfig(block_buffered=True, no_ignore_vcs=True), "--block-buffered"),
        (SearchConfig(no_block_buffered=True, no_ignore_vcs=True), "--no-block-buffered"),
        (
            SearchConfig(hyperlink_format="file://{path}", no_ignore_vcs=True),
            "--hyperlink-format",
        ),
        (SearchConfig(hyperlink_format="", no_ignore_vcs=True), "--hyperlink-format"),
        (SearchConfig(hostname_bin="hostname", no_ignore_vcs=True), "--hostname-bin"),
        (SearchConfig(hostname_bin="", no_ignore_vcs=True), "--hostname-bin"),
        (SearchConfig(case_sensitive=True, no_ignore_vcs=True), "--case-sensitive"),
        (SearchConfig(with_filename=True, no_ignore_vcs=True), "--with-filename"),
    ],
)
def test_passthrough_blocks_unforwarded_flags(cfg: SearchConfig, expected_fragment: str) -> None:
    reason = _passthrough_unsupported_flag_reason(cfg)
    assert reason is not None
    assert expected_fragment in reason


def test_passthrough_allows_defaults_and_case_sensitive_no_config() -> None:
    assert _passthrough_unsupported_flag_reason(SearchConfig()) is None
    assert (
        _passthrough_unsupported_flag_reason(
            SearchConfig(
                no_ignore_vcs=True,
                mmap=True,
                context_separator="--",
                field_context_separator="-",
                field_match_separator=":",
                color="auto",
                heading=True,
            )
        )
        is None
    )
    assert (
        _passthrough_unsupported_flag_reason(
            SearchConfig(no_ignore_vcs=True, case_sensitive=True, no_config=True)
        )
        is None
    )


def test_rust_passthrough_with_filename_honors_single_file_and_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli.formatters.ripgrep_fmt import RipgrepFormatter

    sample = tmp_path / "sample.txt"
    sample.write_text("hello\n", encoding="utf-8", newline="\n")

    backend = RustCoreBackend()
    fake_inner = MagicMock()
    cfg = SearchConfig(no_ignore_vcs=True, with_filename=True)

    # Without RipgrepBackend, refuse rather than emit filename-less passthrough output.
    backend.inner = fake_inner
    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
        pytest.raises(BackendExecutionError, match="--with-filename"),
    ):
        backend.search(str(sample), "hello", cfg)
    fake_inner.execute_ripgrep.assert_not_called()

    # Positive control: single-file -H delegates to RipgrepBackend and preserves filename.
    if RipgrepBackend().is_available():
        real_backend = RustCoreBackend()
        real_backend.inner = fake_inner
        fake_inner.execute_ripgrep.reset_mock()
        with (
            patch.object(real_backend, "_is_binary_file", return_value=False),
            patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        ):
            res = real_backend.search(str(sample), "hello", cfg)
        fake_inner.execute_ripgrep.assert_not_called()
        assert capsys.readouterr().out == ""
        assert res.total_matches == 1
        assert res.matches[0].file == str(sample)
        assert "--with-filename" in (res.fallback_reason or "")
        formatted = RipgrepFormatter(cfg).format(res)
        assert "sample.txt" in formatted


def test_rust_max_filesize_with_filename_fallback_vs_captured_refusal(tmp_path: Path) -> None:
    from tensor_grep.backends.base import PassthroughExecutionError

    sample = tmp_path / "sample.txt"
    sample.write_text("hello\n", encoding="utf-8", newline="\n")
    backend = RustCoreBackend()
    backend.inner = MagicMock()

    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
    ):
        with pytest.raises(BackendExecutionError, match="--with-filename") as exc_info:
            backend.search(
                str(sample),
                "hello",
                SearchConfig(max_filesize="100K", with_filename=True),
            )
        assert not isinstance(exc_info.value, PassthroughExecutionError)

        with pytest.raises(PassthroughExecutionError, match="--max-filesize"):
            backend.search(
                str(sample),
                "hello",
                SearchConfig(max_filesize="100K", with_filename=True, json_mode=True),
            )


def test_rust_passthrough_refuses_case_sensitive_without_rg(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("hello\nHELLO\n", encoding="utf-8")

    backend = RustCoreBackend()
    fake_inner = MagicMock()
    backend.inner = fake_inner

    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
        pytest.raises(BackendExecutionError, match="--case-sensitive"),
    ):
        backend.search(
            str(sample),
            "hello",
            SearchConfig(case_sensitive=True, no_ignore_vcs=True, no_config=False),
        )
    fake_inner.execute_ripgrep.assert_not_called()


# ---------------------------------------------------------------------------
# Finding 2: follow=True across unicode_fold and all backends
# ---------------------------------------------------------------------------


def test_unicode_fold_honors_follow_symlinks(tmp_path: Path) -> None:
    ascii_target = tmp_path / "ascii.txt"
    ascii_target.write_text("hello world\n", encoding="utf-8")
    utf8_target = tmp_path / "utf8.txt"
    utf8_target.write_text("caf\u00e9\n", encoding="utf-8")
    ascii_link = tmp_path / "ascii_link.txt"
    utf8_link = tmp_path / "utf8_link.txt"
    _make_symlink_or_skip(ascii_link, ascii_target)
    _make_symlink_or_skip(utf8_link, utf8_target)

    with pytest.raises(BackendExecutionError):
        file_is_ascii(str(ascii_link))
    with pytest.raises(BackendExecutionError):
        ascii_fold_exact("hello", str(ascii_link))

    assert file_is_ascii(str(ascii_link), follow_symlinks=True) is True
    assert file_is_ascii(str(utf8_link), follow_symlinks=True) is False
    assert ascii_fold_exact("hello", str(ascii_link), follow_symlinks=True) is True
    assert ascii_fold_exact("hello", str(utf8_link), follow_symlinks=True) is False


def test_rust_backend_follow_handles_text_binary_and_dir_symlinks(tmp_path: Path) -> None:
    text_target = tmp_path / "target.txt"
    text_target.write_text("hello world\n", encoding="utf-8", newline="\n")
    text_link = tmp_path / "link.txt"
    _make_symlink_or_skip(text_link, text_target)

    bin_target = tmp_path / "bin.dat"
    bin_target.write_bytes(b"prefix\x00hello\n")
    bin_link = tmp_path / "bin_link.dat"
    _make_symlink_or_skip(bin_link, bin_target)

    backend = RustCoreBackend()
    if not backend.is_available():
        pytest.skip("native rust_core extension unavailable")

    with pytest.raises(BackendExecutionError):
        backend.search(str(text_link), "hello", SearchConfig(follow=False))
    hit = backend.search(str(text_link), "hello", SearchConfig(follow=True))
    assert hit.total_matches == 1

    with pytest.raises(BackendExecutionError):
        backend._is_binary_file(str(bin_link))
    assert backend._is_binary_file(str(text_link), follow_symlinks=True) is False
    assert backend._is_binary_file(str(bin_link), follow_symlinks=True) is True

    with pytest.raises(OSError):
        _file_contains_literal(str(bin_link), b"hello")
    assert _file_contains_literal(str(bin_link), b"hello", follow_symlinks=True) is True

    with pytest.raises(BackendExecutionError):
        backend.search(str(bin_link), "hello", SearchConfig(follow=False))
    bin_hit = backend.search(str(bin_link), "hello", SearchConfig(follow=True))
    assert bin_hit.total_matches == 1
    assert bin_hit.routing_reason == "rust_binary_notice"

    with patch(
        "tensor_grep.backends.ripgrep_backend.RipgrepBackend._get_binary_name",
        return_value=None,
    ):
        with pytest.raises(BackendExecutionError):
            backend._binary_file_matches_pattern(str(bin_link), "h.llo", SearchConfig(follow=False))
        assert (
            backend._binary_file_matches_pattern(str(bin_link), "h.llo", SearchConfig(follow=True))
            is True
        )

    # Directory symlink check (covers os.stat branch even where dir symlinks need elevation).
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    fake_link_dir = tmp_path / "dir_link"
    real_dir_stat = os.stat(real_dir)
    reparse_dir_stat = types.SimpleNamespace(
        st_mode=real_dir_stat.st_mode,
        st_file_attributes=0x400,
    )
    with (
        patch("tensor_grep.backends.rust_backend.os.lstat", return_value=reparse_dir_stat),
        patch("tensor_grep.backends.rust_backend.os.stat", return_value=real_dir_stat),
    ):
        assert backend._is_binary_file(str(fake_link_dir), follow_symlinks=True) is False
        with pytest.raises(BackendExecutionError):
            backend._is_binary_file(str(fake_link_dir), follow_symlinks=False)


def test_cpu_backend_follow_and_oserror_wrapping(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "target.txt"
    target.write_text("alpha\nhello world\nomega\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)
    monkeypatch.setenv("TENSOR_GREP_CPU_REGEX_INDEX_DIR", str(tmp_path / "cpu-cache"))

    cpu = CPUBackend()
    with pytest.raises(BackendExecutionError):
        cpu.search(str(link), "NOPE", SearchConfig(follow=False))
    miss = cpu.search(str(link), "NOPE", SearchConfig(follow=True))
    assert miss.total_matches == 0

    ctx_res = cpu.search(str(link), "hello", SearchConfig(follow=True, context=1))
    assert ctx_res.total_matches == 1
    assert [m.line_number for m in ctx_res.matches] == [1, 2, 3]

    # Direct helper defaults stay fail-closed and wrap OSError in BackendExecutionError.
    with pytest.raises(BackendExecutionError):
        cpu._build_file_signature(str(link))
    assert len(cpu._build_file_signature(str(link), follow_symlinks=True)) == 6
    with pytest.raises(BackendExecutionError):
        cpu._assemble_context_matches(link, str(link), SearchConfig(context=1), {2})

    # No-Rust path with ignore_case=True + trigram prefilter must honor follow=True.
    with patch.object(cpu, "_rust_match_set", side_effect=ImportError("no rust")):
        ic_res = cpu.search(
            str(link),
            "hello",
            SearchConfig(follow=True, ignore_case=True),
        )
        assert ic_res.total_matches == 1
        assert ic_res.routing_reason == "cpu_python_regex_prefilter"
        ic_cached = cpu.search(
            str(link),
            "hello",
            SearchConfig(follow=True, ignore_case=True),
        )
        assert ic_cached.total_matches == 1
        assert ic_cached.routing_reason == "cpu_python_regex_prefilter_cache"


@pytest.mark.parametrize("follow", [False, True])
def test_cpu_ltl_open_oserror_wrapped_in_backend_execution_error(
    tmp_path: Path, follow: bool
) -> None:
    sample = tmp_path / "ltl.txt"
    sample.write_text("open\nclose\n", encoding="utf-8", newline="\n")

    cpu = CPUBackend()

    def _match_set(
        file_path: str,
        pattern: str,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
        *,
        follow_symlinks: bool = False,
    ) -> list[tuple[int, str]]:
        return [(1, "open")] if pattern == "open" else [(2, "close")]

    with (
        patch.object(cpu, "_rust_match_set", side_effect=_match_set),
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=OSError("disk error"),
        ),
        pytest.raises(BackendExecutionError, match="cannot read") as exc_info,
    ):
        cpu.search(str(sample), "open -> eventually close", SearchConfig(ltl=True, follow=follow))
    assert isinstance(exc_info.value.__cause__, OSError)

    # Positive control: follow=True succeeds when the symlink target is readable.
    if follow:
        link = tmp_path / "ltl_link.txt"
        _make_symlink_or_skip(link, sample)
        with patch.object(cpu, "_rust_match_set", side_effect=_match_set):
            res = cpu.search(
                str(link), "open -> eventually close", SearchConfig(ltl=True, follow=True)
            )
        assert res.total_matches == 2
        assert [(m.line_number, m.text) for m in res.matches] == [(1, "open"), (2, "close")]


def test_stringzilla_backend_follow_paths(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "target.txt"
    target.write_text("hello world\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)
    monkeypatch.setenv("TENSOR_GREP_STRING_INDEX_DIR", str(tmp_path / "sz-cache"))
    monkeypatch.setitem(sys.modules, "stringzilla", types.ModuleType("stringzilla"))

    sz = StringZillaBackend()
    sz._clear_shared_caches()
    with pytest.raises(BackendExecutionError):
        sz.search(str(link), "hello", SearchConfig(follow=False, fixed_strings=True))
    res_fixed = sz.search(str(link), "hello", SearchConfig(follow=True, fixed_strings=True))
    assert res_fixed.total_matches == 1

    res_ic = sz.search(str(link), "HELLO", SearchConfig(follow=True, ignore_case=True))
    assert res_ic.total_matches == 1

    # Short literal bypasses trigram index and exercises _load_searchable_text.
    res_short = sz.search(str(link), "he", SearchConfig(follow=True, fixed_strings=True))
    assert res_short.total_matches == 1


def test_torch_backend_skips_ascii_fold_on_max_count_zero_and_forwards_follow(
    tmp_path: Path,
) -> None:
    target = tmp_path / "target.txt"
    target.write_text("hello world\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)

    backend = TorchBackend(device_ids=[0])
    fake_torch = _make_fake_torch()
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
        patch(
            "tensor_grep.backends.torch_backend.ascii_fold_exact",
            side_effect=AssertionError("ascii_fold_exact must not run for max_count=0 / empty"),
        ),
    ):
        res_zero = backend.search(
            str(link),
            "foo",
            SearchConfig(follow=True, ignore_case=True, max_count=0),
        )
        assert res_zero.total_matches == 0
        with pytest.raises(BackendExecutionError, match="refusing symbolic link"):
            backend.search(
                str(link),
                "foo",
                SearchConfig(follow=False, ignore_case=True, max_count=0),
            )
        with pytest.raises(BackendExecutionError, match="refusing symbolic link"):
            backend.search(str(link), "", SearchConfig(follow=False, ignore_case=True))

    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
    ):
        res_hit = backend.search(
            str(link),
            "HELLO",
            SearchConfig(follow=True, ignore_case=True, max_count=None),
        )
        assert res_hit.total_matches == 1


# ---------------------------------------------------------------------------
# Finding 3: Malformed inner entries in persistent JSON caches
# ---------------------------------------------------------------------------


def test_ast_backend_rejects_malformed_result_cache_entries(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("x = 1\n", encoding="utf-8")

    backend = AstBackend()
    sig = backend._build_file_signature(str(sample))
    cache_path = backend._get_result_cache_path(
        str(sample), "python", "x", invert_match=False, word_regexp=False
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    valid_match = {"line_number": 1, "text": "x = 1", "file": str(sample), "start_byte": 0}
    bad_payloads = [
        {"matches": [None]},
        {"matches": [{"text": "x = 1", "file": str(sample)}]},
        {"matches": [{"line_number": 1, "file": str(sample)}]},
        {"matches": [{"line_number": 1, "text": "x = 1"}]},
        {"matches": [{**valid_match, "line_number": True}]},
        {"matches": [{**valid_match, "line_number": 0}]},
        {"matches": [{**valid_match, "line_number": -1}]},
        {"matches": [{**valid_match, "start_byte": True}]},
        {"matches": [{**valid_match, "start_byte": -1}]},
        {"matches": [{**valid_match, "end_byte": False}]},
        {"matches": [{**valid_match, "end_byte": -1}]},
        {"matches": [{**valid_match, "start_byte": 5, "end_byte": 4}]},
        {"matches": [valid_match], "total_files": "bad"},
        {"matches": [valid_match], "total_files": True},
        {"matches": [valid_match], "total_matches": "bad"},
        {"matches": [valid_match], "total_matches": -1},
    ]

    with patch.object(backend, "_is_persistent_cache_enabled", return_value=True):
        for extra in bad_payloads:
            payload = {
                "format": _RESULT_CACHE_FORMAT,
                "file_signature": list(sig),
                **extra,
            }
            cache_path.write_text(json.dumps(payload), encoding="utf-8")
            assert (
                backend._load_persistent_cached_result(
                    str(sample), "python", "x", invert_match=False, word_regexp=False
                )
                is None
            ), f"expected malformed payload to miss: {extra}"

        good_payload = {
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": list(sig),
            "matches": [{**valid_match, "end_byte": 5}],
            "total_files": 1,
            "total_matches": 1,
        }
        cache_path.write_text(json.dumps(good_payload), encoding="utf-8")
        cached = backend._load_persistent_cached_result(
            str(sample), "python", "x", invert_match=False, word_regexp=False
        )
        assert cached is not None
        assert cached.total_matches == 1
        assert cached.matches[0].start_byte == 0
        assert cached.matches[0].end_byte == 5


@pytest.mark.parametrize("bad_posting", [[-1], [99], [0.9], [True], ["0"]])
def test_trigram_caches_reject_invalid_posting_indexes(
    tmp_path: Path, bad_posting: list[object]
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("needle\n", encoding="utf-8", newline="\n")

    cpu = CPUBackend()
    cpu._clear_shared_caches()
    cpu_sig = cpu._build_file_signature(str(sample))
    cpu_payload = json.dumps({
        "format_version": _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(cpu_sig),
        "lines": ["needle"],
        "trigram_index": {"nee": bad_posting},
    }).encode("utf-8")
    with (
        patch.object(cpu, "_is_persistent_prefilter_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend.read_persisted_search_cache",
            return_value=cpu_payload,
        ),
    ):
        assert cpu._load_literal_index(str(sample), False) is None

    sz = StringZillaBackend()
    sz._clear_shared_caches()
    sz_sig = sz._build_file_signature(str(sample))
    sz_payload = json.dumps({
        "format_version": _STRING_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(sz_sig),
        "lines": ["needle"],
        "trigram_index": {"nee": bad_posting},
    }).encode("utf-8")
    with (
        patch.object(sz, "_is_index_enabled", return_value=True),
        patch(
            "tensor_grep.backends.stringzilla_backend.read_persisted_search_cache",
            return_value=sz_payload,
        ),
    ):
        assert sz._load_cached_index(str(sample), False, False) is None


def test_trigram_caches_accept_valid_posting_index(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("needle\n", encoding="utf-8", newline="\n")

    cpu = CPUBackend()
    cpu._clear_shared_caches()
    cpu_sig = cpu._build_file_signature(str(sample))
    cpu_payload = json.dumps({
        "format_version": _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(cpu_sig),
        "lines": ["needle"],
        "trigram_index": {"nee": [0]},
    }).encode("utf-8")
    with (
        patch.object(cpu, "_is_persistent_prefilter_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend.read_persisted_search_cache",
            return_value=cpu_payload,
        ),
    ):
        assert cpu._load_literal_index(str(sample), False) == (["needle"], {"nee": [0]})

    sz = StringZillaBackend()
    sz._clear_shared_caches()
    sz_sig = sz._build_file_signature(str(sample))
    sz_payload = json.dumps({
        "format_version": _STRING_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(sz_sig),
        "lines": ["needle"],
        "trigram_index": {"nee": [0]},
    }).encode("utf-8")
    with (
        patch.object(sz, "_is_index_enabled", return_value=True),
        patch(
            "tensor_grep.backends.stringzilla_backend.read_persisted_search_cache",
            return_value=sz_payload,
        ),
    ):
        assert sz._load_cached_index(str(sample), False, False) == (["needle"], {"nee": [0]})


# ---------------------------------------------------------------------------
# Finding 4: RustCoreBackend._file_exceeds_max_filesize() no-follow guard
# ---------------------------------------------------------------------------


def test_file_exceeds_max_filesize_does_not_leak_symlink_or_junction_size(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    big = outside / "big.txt"
    big.write_text("needle " * 10, encoding="utf-8")

    backend = RustCoreBackend()
    assert backend._file_exceeds_max_filesize(str(big), "10", follow_symlinks=False) is True

    # Mocked reparse attribute (works without symlink elevation).
    real_stat = os.stat(big)
    reparse_stat = types.SimpleNamespace(
        st_mode=real_stat.st_mode,
        st_size=real_stat.st_size,
        st_file_attributes=0x400,
    )
    with patch("tensor_grep.backends.rust_backend.os.lstat", return_value=reparse_stat):
        assert backend._file_exceeds_max_filesize(str(big), "10", follow_symlinks=False) is False

    link = tmp_path / "big_link.txt"
    _make_symlink_or_skip(link, big)
    assert backend._file_exceeds_max_filesize(str(link), "10", follow_symlinks=False) is False
    assert backend._file_exceeds_max_filesize(str(link), "10", follow_symlinks=True) is True
    if backend.is_available():
        with pytest.raises(BackendExecutionError):
            backend.search(str(link), "needle", SearchConfig(max_filesize="10", follow=False))

    if sys.platform == "win32" and backend.is_available():
        junction = tmp_path / "junction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            j_target = junction / big.name
            assert (
                backend._file_exceeds_max_filesize(str(j_target), "10", follow_symlinks=False)
                is False
            )
            with pytest.raises(BackendExecutionError):
                backend.search(
                    str(j_target), "needle", SearchConfig(max_filesize="10", follow=False)
                )


# ---------------------------------------------------------------------------
# Finding 5: _is_invalid_regex_error() classifies PCRE2 compile errors
# ---------------------------------------------------------------------------


def test_is_invalid_regex_error_recognizes_pcre2_compile_errors(tmp_path: Path) -> None:
    sample = tmp_path / "bin.dat"
    sample.write_bytes(b"\x00hello\n")

    msg = "rg: PCRE2: error compiling pattern at offset 10: missing closing parenthesis"
    assert _is_invalid_regex_error(ValueError(msg)) is True
    assert _is_invalid_regex_error(ValueError("rg: error parsing flag --encoding")) is False

    with (
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend._get_binary_name",
            return_value="rg",
        ),
        patch(
            "tensor_grep.backends.rust_backend._read_bounded_binary_bytes",
            return_value=b"\x00hello\n",
        ),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout=b"", stderr=msg.encode("utf-8")
            ),
        ),
        pytest.raises(InvalidRegexError, match="error compiling pattern"),
    ):
        RustCoreBackend._binary_file_matches_pattern(
            str(sample), "(?P<bad", SearchConfig(pcre2=True)
        )


# ---------------------------------------------------------------------------
# Finding 6: AstGrepWrapperBackend._parse_result() validates line & byteOffset
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "item",
    [
        {"file": "a.py", "text": "x", "range": {"start": {"line": "bad"}}},
        {"file": "a.py", "text": "x", "range": {"start": {"line": True}}},
        {"file": "a.py", "text": "x", "range": {"start": {"line": -1}}},
        {
            "file": "a.py",
            "text": "x",
            "range": {"start": {"line": 0}, "byteOffset": {"start": True, "end": False}},
        },
        {
            "file": "a.py",
            "text": "x",
            "range": {"start": {"line": 0}, "byteOffset": {"start": 0, "end": "bad"}},
        },
        {
            "file": "a.py",
            "text": "x",
            "range": {"start": {"line": 0}, "byteOffset": {"start": 0}},
        },
        {
            "file": "a.py",
            "text": "x",
            "range": {"start": {"line": 0}, "byteOffset": {"start": -1, "end": 0}},
        },
        {
            "file": "a.py",
            "text": "x",
            "range": {"start": {"line": 0}, "byteOffset": {"start": 0, "end": -1}},
        },
        {
            "file": "a.py",
            "text": "x",
            "range": {"start": {"line": 0}, "byteOffset": {"start": 5, "end": 4}},
        },
    ],
)
def test_ast_wrapper_parse_result_rejects_bad_line_and_byte_offsets(
    item: dict[str, object],
) -> None:
    backend = AstGrepWrapperBackend()
    with pytest.raises(BackendExecutionError):
        backend._parse_result(json.dumps([item]))


def test_ast_wrapper_parse_result_accepts_valid_and_omitted_ranges() -> None:
    backend = AstGrepWrapperBackend()
    res = backend._parse_result(
        json.dumps([
            {
                "file": "a.py",
                "text": "x",
                "range": {"start": {"line": 2}, "byteOffset": {"start": 4, "end": 5}},
            },
            {
                "file": "c.py",
                "text": "z",
                "range": {"start": {"line": 0}, "byteOffset": {"start": 4, "end": 4}},
            },
            {"file": "b.py", "text": "y"},
        ])
    )
    assert res.total_matches == 3
    assert (res.matches[0].line_number, res.matches[0].start_byte, res.matches[0].end_byte) == (
        3,
        4,
        5,
    )
    assert (res.matches[1].line_number, res.matches[1].start_byte, res.matches[1].end_byte) == (
        1,
        4,
        4,
    )
    assert (res.matches[2].line_number, res.matches[2].start_byte, res.matches[2].end_byte) == (
        1,
        None,
        None,
    )


# ---------------------------------------------------------------------------
# Finding 7: TorchBackend.search() root lstat initializes info
# ---------------------------------------------------------------------------


def test_torch_backend_root_early_return_avoids_unbound_local(tmp_path: Path) -> None:
    root = "C:\\" if os.name == "nt" else "/"
    regular = tmp_path / "ok.txt"
    regular.write_text("hello\n", encoding="utf-8")

    backend = TorchBackend(device_ids=[0])
    fake_torch = _make_fake_torch()
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
    ):
        with pytest.raises(
            BackendExecutionError, match="search target is not a regular file"
        ) as ei:
            backend.search(root, "hello", SearchConfig(max_count=0))
        assert not isinstance(ei.value.__cause__, UnboundLocalError)
        assert backend.search(str(regular), "hello", SearchConfig(max_count=0)).total_matches == 0


# ---------------------------------------------------------------------------
# Finding 8: CybertBackend.search() rejects non-finite confidence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_conf", [float("nan"), float("inf"), float("-inf")])
def test_cybert_search_rejects_non_finite_confidence(tmp_path: Path, bad_conf: float) -> None:
    sample = tmp_path / "app.log"
    sample.write_text("err 1\n", encoding="utf-8")

    backend = CybertBackend()
    with (
        patch.object(
            backend,
            "classify_with_metadata",
            return_value=(
                [{"label": "error", "confidence": bad_conf}],
                {"provider_status": "provider"},
            ),
        ),
        pytest.raises(BackendExecutionError, match="finite"),
    ):
        backend.search(str(sample), "err", SearchConfig(nlp_threshold=0.9))


def test_cybert_search_threshold_positive_control(tmp_path: Path) -> None:
    sample = tmp_path / "app.log"
    sample.write_text("high\nlow\n", encoding="utf-8")

    backend = CybertBackend()
    with patch.object(
        backend,
        "classify_with_metadata",
        return_value=(
            [
                {"label": "error", "confidence": 0.95},
                {"label": "info", "confidence": 0.5},
            ],
            {"provider_status": "provider"},
        ),
    ):
        res = backend.search(str(sample), "err", SearchConfig(nlp_threshold=0.9))
    assert res.total_matches == 1
    assert "high" in res.matches[0].text
