"""Cycle 17 Slice A regression tests: backends & I/O hardening."""

from __future__ import annotations

import errno
import json
import math
import subprocess
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.backends.ast_backend import (
    _NODE_TYPE_INDEX_FORMAT,
    _RESULT_CACHE_FORMAT,
    AstBackend,
)
from tensor_grep.backends.base import BackendExecutionError, PassthroughExecutionError
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.cybert_backend import (
    _DEFAULT_TRITON_TIMEOUT_SECONDS,
    CybertBackend,
    _get_triton_timeout_seconds,
)
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.backends.rust_backend import (
    RustCoreBackend,
    _passthrough_unsupported_flag_reason,
)
from tensor_grep.backends.stringzilla_backend import StringZillaBackend
from tensor_grep.backends.torch_backend import TorchBackend
from tensor_grep.backends.unicode_fold import delegate_to_rg
from tensor_grep.core.config import SearchConfig


def _make_symlink_or_skip(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno == errno.EPERM:
            pytest.skip(f"symlink creation not permitted: {exc}")
        raise


def _make_fake_torch() -> types.ModuleType:
    fake_torch = types.ModuleType("torch")
    fake_torch.uint8 = "uint8"  # type: ignore[attr-defined]
    fake_torch.device = lambda s: s  # type: ignore[attr-defined]
    fake_torch.tensor = lambda values, dtype=None, device=None: list(values)  # type: ignore[attr-defined]
    return fake_torch


# ---------------------------------------------------------------------------
# Finding 1: with_filename fallback must not mask other unsupported flags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_kwargs", "expected_fragment"),
    [
        ({"search_zip": True}, "--search-zip"),
        ({"quiet": True}, "--quiet"),
        ({"case_sensitive": True}, "--case-sensitive"),
        ({"stats": True}, "--stats"),
        ({"heading": False}, "--no-heading"),
        ({"field_match_separator": "|"}, "--field-match-separator"),
        ({"no_column": True}, "--no-column"),
        ({"no_trim": True}, "--no-trim"),
        ({"no_json": True}, "--no-json"),
    ],
)
def test_rust_max_filesize_with_filename_does_not_mask_other_unsupported_flags(
    tmp_path: Path, extra_kwargs: dict[str, object], expected_fragment: str
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("hello\n", encoding="utf-8", newline="\n")
    backend = RustCoreBackend()
    backend.inner = MagicMock()

    cfg = SearchConfig(max_filesize="1000", with_filename=True, **extra_kwargs)  # type: ignore[arg-type]
    reason = _passthrough_unsupported_flag_reason(cfg)
    assert reason is not None
    assert expected_fragment in reason

    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
        pytest.raises(PassthroughExecutionError, match="--max-filesize"),
    ):
        backend.search(str(sample), "hello", cfg)
    backend.inner.execute_ripgrep.assert_not_called()


def test_rust_max_filesize_with_filename_alone_still_falls_back_to_cpu(tmp_path: Path) -> None:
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
        pytest.raises(BackendExecutionError, match="--with-filename") as exc_info,
    ):
        backend.search(
            str(sample),
            "hello",
            SearchConfig(max_filesize="1000", with_filename=True),
        )
    assert not isinstance(exc_info.value, PassthroughExecutionError)


# ---------------------------------------------------------------------------
# Finding 2: SearchConfig(follow=True, no_follow=True) honors no_follow
# ---------------------------------------------------------------------------


def test_rust_backend_follow_and_no_follow_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("hello world\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)

    bin_target = tmp_path / "bin.dat"
    bin_target.write_bytes(b"pre\x00hello\n")
    bin_link = tmp_path / "bin_link.dat"
    _make_symlink_or_skip(bin_link, bin_target)

    backend = RustCoreBackend()
    if not backend.is_available():
        pytest.skip("native rust_core extension unavailable")

    both = SearchConfig(follow=True, no_follow=True)
    with pytest.raises(BackendExecutionError):
        backend.search(str(link), "hello", both)
    with pytest.raises(BackendExecutionError):
        backend.search(
            str(link), "hello", SearchConfig(follow=True, no_follow=True, max_filesize="5")
        )
    with pytest.raises(BackendExecutionError):
        backend._binary_file_matches_pattern(str(bin_link), "hello", both)

    assert backend.search(str(link), "hello", SearchConfig(follow=True)).total_matches == 1


def test_cpu_backend_follow_and_no_follow_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("hello world\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)

    backend = CPUBackend()
    both = SearchConfig(follow=True, no_follow=True)
    with pytest.raises(BackendExecutionError):
        backend.search(str(link), "hello", both)
    with pytest.raises(BackendExecutionError):
        backend.search(str(link), "hello", SearchConfig(follow=True, no_follow=True, context=1))
    with pytest.raises(BackendExecutionError):
        backend.search(
            str(link), "hello", SearchConfig(follow=True, no_follow=True, word_regexp=True)
        )

    assert backend.search(str(link), "hello", SearchConfig(follow=True)).total_matches == 1

    # Direct _search_word_line_context_via_rust / _search_ltl pass follow_symlinks=False.
    with (
        patch.object(backend, "_rust_match_set", return_value=[(1, "hello world")]) as mock_rust,
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=OSError("refused"),
        ),
        pytest.raises(BackendExecutionError),
    ):
        backend._search_word_line_context_via_rust(
            link, str(link), "hello", SearchConfig(follow=True, no_follow=True, context=1)
        )
    assert mock_rust.call_args.kwargs["follow_symlinks"] is False

    with (
        patch.object(backend, "_rust_match_set", return_value=[(1, "hello world")]) as mock_ltl,
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=OSError("refused"),
        ),
        pytest.raises(BackendExecutionError),
    ):
        backend._search_ltl(link, "hello -> eventually world", both)
    assert all(
        call.kwargs.get("follow_symlinks", False) is False for call in mock_ltl.call_args_list
    )


def test_stringzilla_backend_follow_and_no_follow_refuses_symlink(tmp_path: Path) -> None:
    pytest.importorskip("stringzilla")
    target = tmp_path / "target.txt"
    target.write_text("hello world\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)

    backend = StringZillaBackend()
    for ignore_case in (False, True):
        with pytest.raises(BackendExecutionError):
            backend.search(
                str(link),
                "hello",
                SearchConfig(
                    follow=True, no_follow=True, fixed_strings=True, ignore_case=ignore_case
                ),
            )
    with pytest.raises(BackendExecutionError):
        backend.search(
            str(link),
            "he",
            SearchConfig(follow=True, no_follow=True, fixed_strings=True),
        )

    assert (
        backend.search(
            str(link), "hello", SearchConfig(follow=True, fixed_strings=True)
        ).total_matches
        == 1
    )


def test_torch_backend_follow_and_no_follow_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("foo bar\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)

    backend = TorchBackend(device_ids=[0])
    fake_torch = _make_fake_torch()
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
    ):
        with pytest.raises(BackendExecutionError):
            backend.search(str(link), "foo", SearchConfig(follow=True, no_follow=True, max_count=0))
        with patch(
            "tensor_grep.backends.torch_backend.ascii_fold_exact", return_value=True
        ) as mock_fold:
            with pytest.raises(BackendExecutionError):
                backend.search(
                    str(link),
                    "foo",
                    SearchConfig(follow=True, no_follow=True, ignore_case=True, max_count=1),
                )
        assert mock_fold.call_args.kwargs.get("follow_symlinks", False) is False
        assert (
            backend.search(str(link), "foo", SearchConfig(follow=True, max_count=0)).total_matches
            == 0
        )


def test_unicode_fold_delegate_to_rg_honors_no_follow(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("hello\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.txt"
    _make_symlink_or_skip(link, target)

    mock_rg = MagicMock()
    mock_rg.is_available.return_value = True
    mock_rg.search.return_value = MagicMock(total_matches=1)
    with (
        patch("tensor_grep.backends.ripgrep_backend.RipgrepBackend", return_value=mock_rg),
        pytest.raises(BackendExecutionError),
    ):
        delegate_to_rg(str(link), "hello", SearchConfig(follow=True, no_follow=True))
    mock_rg.search.assert_not_called()

    with patch("tensor_grep.backends.ripgrep_backend.RipgrepBackend", return_value=mock_rg):
        res = delegate_to_rg(str(link), "hello", SearchConfig(follow=True))
    assert res.total_matches == 1
    mock_rg.search.assert_called_once()


# ---------------------------------------------------------------------------
# Finding 3: RustCoreBackend passthrough blocks no_trim and no_json
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "expected_fragment"),
    [
        (SearchConfig(no_trim=True, no_ignore_vcs=True), "--no-trim"),
        (SearchConfig(no_json=True, no_ignore_vcs=True), "--no-json"),
    ],
)
def test_passthrough_blocks_no_trim_and_no_json(
    tmp_path: Path, cfg: SearchConfig, expected_fragment: str
) -> None:
    reason = _passthrough_unsupported_flag_reason(cfg)
    assert reason is not None
    assert expected_fragment in reason

    sample = tmp_path / "sample.txt"
    sample.write_text("    hello\n", encoding="utf-8", newline="\n")
    backend = RustCoreBackend()
    backend.inner = MagicMock()
    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
        pytest.raises(BackendExecutionError, match=expected_fragment),
    ):
        backend.search(str(sample), "hello", cfg)
    backend.inner.execute_ripgrep.assert_not_called()


# ---------------------------------------------------------------------------
# Findings 4 & 5: AstBackend corrupt UTF-8 caches and invalid span rejection
# ---------------------------------------------------------------------------


def test_ast_backend_treats_non_utf8_caches_as_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "mod.py"
    source.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))

    backend = AstBackend()
    result_cache = backend._get_result_cache_path(str(source), "python", "identifier")
    node_cache = backend._get_node_index_cache_path(str(source), "python")
    result_cache.parent.mkdir(parents=True, exist_ok=True)
    node_cache.parent.mkdir(parents=True, exist_ok=True)
    result_cache.write_bytes(b"\xff\xfe\x80")
    node_cache.write_bytes(b"\xff\xfe\x80")

    assert backend._load_persistent_cached_result(str(source), "python", "identifier") is None
    assert backend._load_persistent_node_type_index(str(source), "python") is None

    # Positive control: valid result cache loads.
    sig = list(backend._build_file_signature(str(source)))
    result_cache.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "total_files": 1,
            "total_matches": 1,
            "matches": [
                {
                    "line_number": 1,
                    "text": "x = 1",
                    "file": str(source),
                    "start_byte": 0,
                    "end_byte": 1,
                }
            ],
        }),
        encoding="utf-8",
    )
    loaded = backend._load_persistent_cached_result(str(source), "python", "identifier")
    assert loaded is not None
    assert loaded.total_matches == 1


@pytest.mark.parametrize(
    "bad_span",
    [
        [0, 0, 1],
        [-1, 0, 1],
        [1, -3, -1],
        [1, -1, 2],
        [1, 10, 5],
        [True, 0, 1],
        [1, False, 1],
    ],
)
def test_ast_backend_node_type_index_rejects_invalid_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_span: list[object]
) -> None:
    source = tmp_path / "mod.py"
    source.write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))

    backend = AstBackend()
    node_cache = backend._get_node_index_cache_path(str(source), "python")
    node_cache.parent.mkdir(parents=True, exist_ok=True)
    sig = list(backend._build_file_signature(str(source)))
    node_cache.write_text(
        json.dumps({
            "format": _NODE_TYPE_INDEX_FORMAT,
            "file_signature": sig,
            "node_type_index": {"identifier": [bad_span]},
        }),
        encoding="utf-8",
    )
    assert backend._load_persistent_node_type_index(str(source), "python") is None


def test_ast_backend_node_type_index_accepts_valid_spans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "mod.py"
    source.write_text("x = 1\ny = 2\n", encoding="utf-8")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))

    backend = AstBackend()
    node_cache = backend._get_node_index_cache_path(str(source), "python")
    node_cache.parent.mkdir(parents=True, exist_ok=True)
    sig = list(backend._build_file_signature(str(source)))
    node_cache.write_text(
        json.dumps({
            "format": _NODE_TYPE_INDEX_FORMAT,
            "file_signature": sig,
            "node_type_index": {"identifier": [[2, 6, 7], [1, 0, 0]]},
        }),
        encoding="utf-8",
    )
    loaded = backend._load_persistent_node_type_index(str(source), "python")
    assert loaded == {"identifier": [(1, 0, 0), (2, 6, 7)]}


# ---------------------------------------------------------------------------
# Finding 6: CybertBackend confidence validation and NaN timeout guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_conf", ["bad", None, True, False])
def test_cybert_search_rejects_non_numeric_and_bool_confidence(
    tmp_path: Path, bad_conf: object
) -> None:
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
        pytest.raises(BackendExecutionError, match="numeric"),
    ):
        backend.search(str(sample), "err", SearchConfig(nlp_threshold=0.5))


@pytest.mark.parametrize(
    ("raw_timeout", "expected"),
    [
        ("nan", _DEFAULT_TRITON_TIMEOUT_SECONDS),
        ("NaN", _DEFAULT_TRITON_TIMEOUT_SECONDS),
        ("-nan", _DEFAULT_TRITON_TIMEOUT_SECONDS),
        ("-1", 0.0),
        ("inf", float("inf")),
        ("12.5", 12.5),
    ],
)
def test_cybert_timeout_rejects_nan_and_preserves_valid_values(
    monkeypatch: pytest.MonkeyPatch, raw_timeout: str, expected: float
) -> None:
    monkeypatch.setenv("TENSOR_GREP_TRITON_TIMEOUT_SECONDS", raw_timeout)
    actual = _get_triton_timeout_seconds()
    assert not math.isnan(actual)
    assert actual == expected


# ---------------------------------------------------------------------------
# Findings 7 & 8: RipgrepBackend non-JSON flags and timeout path dedup
# ---------------------------------------------------------------------------


def test_ripgrep_build_cmd_forwards_pretty_hyperlink_and_hostname_in_text_mode_only() -> None:
    backend = RipgrepBackend()
    cfg = SearchConfig(
        pretty=True,
        line_number=False,
        heading=False,
        color="never",
        color_explicit=True,
        hyperlink_format="default",
        hostname_bin="myhost",
    )
    with patch.object(backend, "_get_binary_name", return_value="rg"):
        text_cmd = backend._build_cmd("a.txt", "hello", cfg, json_mode=False)
        json_cmd = backend._build_cmd("a.txt", "hello", cfg, json_mode=True)

    assert "--pretty" in text_cmd
    pretty_idx = text_cmd.index("--pretty")
    assert pretty_idx < text_cmd.index("--no-line-number")
    assert pretty_idx < text_cmd.index("--color")
    assert pretty_idx < text_cmd.index("--no-heading")
    assert text_cmd[text_cmd.index("--hyperlink-format") + 1] == "default"
    assert text_cmd[text_cmd.index("--hostname-bin") + 1] == "myhost"

    assert "--pretty" not in json_cmd
    assert "--hyperlink-format" not in json_cmd
    assert "--hostname-bin" not in json_cmd


def test_ripgrep_files_with_matches_timeout_deduplicates_paths(tmp_path: Path) -> None:
    file_a = tmp_path / "a.txt"
    file_b = tmp_path / "b.txt"
    alias_a = tmp_path / "." / "a.txt"
    backend = RipgrepBackend()
    cfg = SearchConfig(files_with_matches=True)

    bytes_timeout = subprocess.TimeoutExpired(
        cmd=["rg"],
        timeout=1.0,
        output=f"{file_a}\0{alias_a}\0{file_b}\0partial".encode(),
    )
    str_timeout = subprocess.TimeoutExpired(
        cmd=["rg"],
        timeout=1.0,
        output=f"{file_a}\0{file_a}\0{file_b}\0partial",
    )

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", side_effect=bytes_timeout),
    ):
        res_bytes = backend._search_files_with_matches(str(tmp_path), "hello", cfg)
    assert res_bytes.matched_file_paths == [str(file_a), str(file_b)]
    assert res_bytes.total_files == 2
    assert res_bytes.result_incomplete is True

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch("tensor_grep.backends.ripgrep_backend.run_subprocess", side_effect=str_timeout),
    ):
        res_str = backend._search_files_with_matches(str(tmp_path), "hello", cfg)
    assert res_str.matched_file_paths == [str(file_a), str(file_b)]
    assert res_str.total_files == 2
    assert res_str.result_incomplete is True


# ---------------------------------------------------------------------------
# Finding 9: CPUBackend prefilter and non-prefilter agree on invalid UTF-8
# ---------------------------------------------------------------------------


def test_cpu_backend_prefilter_matches_non_prefilter_latin1_decoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "mixed.txt"
    target.write_bytes(b"caf\xc3\xa9 ok\ncaf\xe9 hello world\r\n")
    monkeypatch.setenv("TENSOR_GREP_CPU_REGEX_INDEX", "0")
    CPUBackend._clear_shared_caches()

    backend = CPUBackend()
    with patch.object(backend, "_rust_match_set", side_effect=ImportError("no rust")):
        prefilter_res = backend.search(str(target), "hello", SearchConfig(fixed_strings=False))
        direct_res = backend.search(str(target), "hello", SearchConfig(fixed_strings=True))

    assert prefilter_res.routing_reason == "cpu_python_regex_prefilter"
    assert direct_res.routing_reason == "cpu_python_regex"
    assert [m.text for m in prefilter_res.matches] == [m.text for m in direct_res.matches]
    assert prefilter_res.matches[0].text == "café hello world\r"
    assert "\ufffd" not in prefilter_res.matches[0].text
