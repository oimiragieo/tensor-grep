"""Cycle 15 Slice A regression tests: backends & I/O hardening."""

from __future__ import annotations

import json
import os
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
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import (
    _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
    CPUBackend,
    InvalidRegexError,
)
from tensor_grep.backends.cybert_backend import CybertBackend
from tensor_grep.backends.rust_backend import RustCoreBackend, _native_unsupported_reason
from tensor_grep.backends.stringzilla_backend import (
    _STRING_INDEX_CACHE_FORMAT_VERSION,
    StringZillaBackend,
)
from tensor_grep.backends.torch_backend import TorchBackend
from tensor_grep.core.config import SearchConfig
from tensor_grep.io.checkpoint_directory import CheckpointDirectoryOwner
from tensor_grep.io.directory_scanner import DirectoryScanner

# ---------------------------------------------------------------------------
# Finding 1: RustCoreBackend passthrough smart_case and missing flags
# ---------------------------------------------------------------------------


def test_native_unsupported_reason_for_passthrough_delegates_missing_flags() -> None:
    for cfg in (
        SearchConfig(no_hidden=True, no_ignore_vcs=True),
        SearchConfig(type_not=["py"], no_ignore_vcs=True),
        SearchConfig(iglob=["*.log"], no_ignore_vcs=True),
        SearchConfig(unrestricted=1, no_ignore_vcs=True),
        SearchConfig(sort_by="path", no_ignore_vcs=True),
        SearchConfig(no_follow=True, no_ignore_vcs=True),
        SearchConfig(no_text=True, no_ignore_vcs=True),
        SearchConfig(no_binary=True, no_ignore_vcs=True),
        SearchConfig(glob_case_insensitive=True, no_ignore_vcs=True),
    ):
        reason = _native_unsupported_reason("needle", cfg, [], for_passthrough=True)
        assert reason is not None, f"expected passthrough delegation for {cfg}"

    # Positive control: supported passthrough flags stay eligible.
    supported = SearchConfig(no_ignore_vcs=True, hidden=True, max_depth=2, null_data=True)
    assert (
        _native_unsupported_reason("needle", supported, ["--null-data"], for_passthrough=True)
        is None
    )


def test_rust_passthrough_clears_smart_case_when_case_sensitive_or_ignore_case(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("HELLO\nhello\n", encoding="utf-8")

    backend = RustCoreBackend()
    fake_inner = MagicMock()
    fake_inner.execute_ripgrep.return_value = 0
    backend.inner = fake_inner

    for cfg in (
        SearchConfig(case_sensitive=True, smart_case=True, no_ignore_vcs=True),
        SearchConfig(ignore_case=True, smart_case=True, no_ignore_vcs=True),
    ):
        with (
            patch.object(backend, "_is_binary_file", return_value=False),
            patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        ):
            backend.search(str(sample), "hello", cfg)
        _, kwargs = fake_inner.execute_ripgrep.call_args
        assert kwargs["smart_case"] is False

    # Positive control: pure smart_case keeps smart_case=True.
    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
    ):
        backend.search(str(sample), "hello", SearchConfig(smart_case=True, no_ignore_vcs=True))
    _, kwargs = fake_inner.execute_ripgrep.call_args
    assert kwargs["smart_case"] is True


# ---------------------------------------------------------------------------
# Finding 2: AstGrepWrapperBackend multiline YAML encoding
# ---------------------------------------------------------------------------


def test_ast_wrapper_multiline_pattern_emits_valid_yaml_for_leading_indent(
    tmp_path: Path,
) -> None:
    backend = AstGrepWrapperBackend()
    with patch.object(backend, "_get_binary_name", return_value="ast-grep"):
        pattern = "  return 1\nfoo"
        cmd, ctx = backend._build_command(
            pattern, [str(tmp_path / "a.py")], SearchConfig(ast=True, lang="python")
        )
        with ctx:
            rule_idx = cmd.index("--rule") + 1
            rule_text = Path(cmd[rule_idx]).read_text(encoding="utf-8")
            assert f"  pattern: {json.dumps(pattern)}" in rule_text
            assert "  pattern: |" not in rule_text


# ---------------------------------------------------------------------------
# Finding 3 & 7: CybertBackend max_count and single infer() call
# ---------------------------------------------------------------------------


def test_cybert_search_enforces_max_count(tmp_path: Path) -> None:
    sample = tmp_path / "app.log"
    sample.write_text("err 1\nerr 2\nerr 3\n", encoding="utf-8")

    backend = CybertBackend()
    fake_cls = [
        {"label": "error", "confidence": 0.9},
        {"label": "error", "confidence": 0.8},
        {"label": "error", "confidence": 0.7},
    ]

    with patch.object(
        backend,
        "classify_with_metadata",
        return_value=(fake_cls, {"provider_status": "provider"}),
    ) as mock_classify:
        res_zero = backend.search(str(sample), "err", SearchConfig(max_count=0))
        assert res_zero.total_matches == 0
        assert res_zero.matches == []
        mock_classify.assert_not_called()

        res_one = backend.search(str(sample), "err", SearchConfig(max_count=1))
        assert res_one.total_matches == 1
        assert len(res_one.matches) == 1

        res_all = backend.search(str(sample), "err", SearchConfig(max_count=None))
        assert res_all.total_matches == 3


def test_cybert_classify_impl_does_not_retry_infer_on_error() -> None:
    backend = CybertBackend()

    class _FakeInferInput:
        def __init__(self, name: str, shape: tuple[int, ...], datatype: str) -> None:
            self.name = name

        def set_data_from_numpy(self, arr: object) -> None:
            return None

    fake_client = MagicMock()
    fake_client.infer.side_effect = RuntimeError("HTTP 500")

    fake_triton = types.ModuleType("tritonclient")
    fake_triton_http = types.ModuleType("tritonclient.http")
    fake_triton_http.InferInput = _FakeInferInput  # type: ignore[attr-defined]
    fake_triton.http = fake_triton_http  # type: ignore[attr-defined]

    fake_otel = types.ModuleType("opentelemetry")
    fake_trace = types.ModuleType("opentelemetry.trace")
    fake_tracer = MagicMock()
    fake_span = MagicMock()
    fake_span.__enter__.return_value = fake_span
    fake_span.__exit__.return_value = False
    fake_tracer.start_as_current_span.return_value = fake_span
    fake_trace.get_tracer = lambda _name: fake_tracer  # type: ignore[attr-defined]
    fake_otel.trace = fake_trace  # type: ignore[attr-defined]

    class _FakeArray:
        shape = (1, 2)

    with (
        patch.dict(
            sys.modules,
            {
                "tritonclient": fake_triton,
                "tritonclient.http": fake_triton_http,
                "opentelemetry": fake_otel,
                "opentelemetry.trace": fake_trace,
            },
        ),
        patch(
            "tensor_grep.backends.cybert_backend._create_triton_http_client",
            return_value=fake_client,
        ),
        patch("tensor_grep.backends.cybert_backend._triton_model_ready", return_value=True),
        patch(
            "tensor_grep.backends.cybert_backend.tokenize",
            return_value={"input_ids": _FakeArray()},
        ),
    ):
        with pytest.raises(RuntimeError, match="CyBERT inference failed: HTTP 500"):
            backend.classify(["hello"])
        assert fake_client.infer.call_count == 1


# ---------------------------------------------------------------------------
# Finding 4, 8, 12: AstGrepWrapperBackend empty paths, cleanup, non-dict item
# ---------------------------------------------------------------------------


def test_ast_wrapper_search_many_empty_paths_returns_empty_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").write_text("def foo(): pass\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    backend = AstGrepWrapperBackend()
    with (
        patch.object(backend, "is_available", return_value=True),
        patch.object(backend, "_run_ast_grep_command") as mock_run,
    ):
        res = backend.search_many([], "def foo(): pass", SearchConfig(ast=True, lang="python"))
        assert res.total_matches == 0
        assert res.total_files == 0
        assert res.routing_reason == "ast_grep_empty_paths"
        mock_run.assert_not_called()


def test_ast_wrapper_search_many_cleans_up_tempdir_when_batch_raises(tmp_path: Path) -> None:
    backend = AstGrepWrapperBackend()
    created_dirs: list[Path] = []
    real_build = backend._build_command

    def _spy_build(pattern: str, paths: list[str], config: SearchConfig | None = None):
        cmd, ctx = real_build(pattern, paths, config=config)
        if hasattr(ctx, "name"):
            created_dirs.append(Path(ctx.name))
        return cmd, ctx

    with (
        patch.object(backend, "is_available", return_value=True),
        patch.object(backend, "_get_binary_name", return_value="ast-grep"),
        patch.object(backend, "_build_command", side_effect=_spy_build),
        patch(
            "tensor_grep.backends.ast_wrapper_backend._batch_file_paths",
            side_effect=BackendExecutionError("cmd too long"),
        ),
    ):
        with pytest.raises(BackendExecutionError, match="cmd too long"):
            backend.search_many(
                [str(tmp_path / "a.py")],
                "def foo():\n    return 1",
                SearchConfig(ast=True, lang="python"),
            )

    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()


def test_ast_wrapper_parse_result_rejects_non_dict_entries() -> None:
    backend = AstGrepWrapperBackend()
    with pytest.raises(BackendExecutionError, match="expected an object"):
        backend._parse_result("[null]")


# ---------------------------------------------------------------------------
# Finding 5: RustCoreBackend._binary_file_matches_pattern()
# ---------------------------------------------------------------------------


def test_binary_file_matches_pattern_without_rg_honors_last_flag_and_fails_closed(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "bin.dat"
    sample.write_bytes(b"\x00hello world\n")

    with (
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend._get_binary_name",
            return_value=None,
        ),
        patch(
            "tensor_grep.backends.rust_backend._read_bounded_binary_bytes",
            return_value=b"\x00hello world\n",
        ),
    ):
        # Last-flag-wins: -F followed by --no-fixed-strings treats '.' as regex wildcard.
        assert (
            RustCoreBackend._binary_file_matches_pattern(
                str(sample),
                "h.llo",
                SearchConfig(fixed_strings=True, no_fixed_strings=True),
            )
            is True
        )

        # Invert match (-v) without rg fails closed.
        with pytest.raises(BackendExecutionError, match="-v"):
            RustCoreBackend._binary_file_matches_pattern(
                str(sample), "hello", SearchConfig(invert_match=True)
            )


def test_binary_file_matches_pattern_distinguishes_flag_error_from_invalid_regex(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "bin.dat"
    sample.write_bytes(b"\x00hello world\n")

    with (
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend._get_binary_name",
            return_value="rg",
        ),
        patch(
            "tensor_grep.backends.rust_backend._read_bounded_binary_bytes",
            return_value=b"\x00hello world\n",
        ),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout=b"", stderr=b"rg: error parsing flag --encoding\n"
            ),
        ),
    ):
        with pytest.raises(BackendExecutionError, match="error parsing flag"):
            RustCoreBackend._binary_file_matches_pattern(
                str(sample), "hello", SearchConfig(encoding="not-a-real-encoding")
            )

    with (
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend._get_binary_name",
            return_value="rg",
        ),
        patch(
            "tensor_grep.backends.rust_backend._read_bounded_binary_bytes",
            return_value=b"\x00hello world\n",
        ),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess",
            return_value=subprocess.CompletedProcess(
                args=["rg"], returncode=2, stdout=b"", stderr=b"regex parse error: unclosed group\n"
            ),
        ),
    ):
        with pytest.raises(InvalidRegexError, match="regex parse error"):
            RustCoreBackend._binary_file_matches_pattern(str(sample), "(abc", SearchConfig())


# ---------------------------------------------------------------------------
# Finding 6: Persistent JSON cache loaders handle malformed JSON gracefully
# ---------------------------------------------------------------------------


def test_cpu_and_stringzilla_cache_loaders_reject_non_dict_and_bad_ints(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("hello world\n", encoding="utf-8")

    cpu = CPUBackend()
    with patch(
        "tensor_grep.backends.cpu_backend._open_search_file",
        side_effect=lambda p: open(p, "rb"),
    ):
        cpu_sig = cpu._build_file_signature(str(sample))
    with (
        patch.object(cpu, "_is_persistent_prefilter_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
        patch(
            "tensor_grep.backends.cpu_backend.read_persisted_search_cache",
            return_value=b"[]",
        ),
    ):
        assert cpu._load_literal_index(str(sample), False) is None

    bad_int_payload = json.dumps({
        "format_version": _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(cpu_sig),
        "lines": ["hello world\n"],
        "trigram_index": {"hel": ["bad"]},
    }).encode("utf-8")
    with (
        patch.object(cpu, "_is_persistent_prefilter_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
        patch(
            "tensor_grep.backends.cpu_backend.read_persisted_search_cache",
            return_value=bad_int_payload,
        ),
    ):
        assert cpu._load_literal_index(str(sample), False) is None

    sz = StringZillaBackend()
    with patch(
        "tensor_grep.backends.stringzilla_backend._open_search_file",
        side_effect=lambda p: open(p, "rb"),
    ):
        sz_sig = sz._build_file_signature(str(sample))
    with (
        patch.object(sz, "_is_index_enabled", return_value=True),
        patch(
            "tensor_grep.backends.stringzilla_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
        patch(
            "tensor_grep.backends.stringzilla_backend.read_persisted_search_cache",
            return_value=b"[]",
        ),
    ):
        assert sz._load_cached_index(str(sample), False, False) is None

    sz_bad_bool = json.dumps({
        "format_version": _STRING_INDEX_CACHE_FORMAT_VERSION,
        "file_signature": list(sz_sig),
        "lines": ["hello world\n"],
        "trigram_index": {"hel": [True]},
    }).encode("utf-8")
    with (
        patch.object(sz, "_is_index_enabled", return_value=True),
        patch(
            "tensor_grep.backends.stringzilla_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
        patch(
            "tensor_grep.backends.stringzilla_backend.read_persisted_search_cache",
            return_value=sz_bad_bool,
        ),
    ):
        assert sz._load_cached_index(str(sample), False, False) is None


def test_ast_backend_cache_loaders_reject_non_dict_and_bool_spans(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text("x = 1\n", encoding="utf-8")

    backend = AstBackend()
    with patch(
        "tensor_grep.backends.cpu_backend._open_search_file",
        side_effect=lambda p: open(p, "rb"),
    ):
        sig = backend._build_file_signature(str(sample))
    result_cache = backend._get_result_cache_path(
        str(sample), "python", "x", invert_match=False, word_regexp=False
    )
    result_cache.parent.mkdir(parents=True, exist_ok=True)
    result_cache.write_text("[]", encoding="utf-8")
    with (
        patch.object(backend, "_is_persistent_cache_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
    ):
        assert (
            backend._load_persistent_cached_result(
                str(sample), "python", "x", invert_match=False, word_regexp=False
            )
            is None
        )

    # Confirm valid format key name stays unused when root is non-dict.
    node_cache = backend._get_node_index_cache_path(str(sample), "python")
    node_cache.parent.mkdir(parents=True, exist_ok=True)
    node_cache.write_text("[]", encoding="utf-8")
    with (
        patch.object(backend, "_is_persistent_cache_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
    ):
        assert backend._load_persistent_node_type_index(str(sample), "python") is None

    node_cache.write_text(
        json.dumps({
            "format": _NODE_TYPE_INDEX_FORMAT,
            "file_signature": list(sig),
            "node_type_index": {"identifier": [[True, 0, 1]]},
        }),
        encoding="utf-8",
    )
    with (
        patch.object(backend, "_is_persistent_cache_enabled", return_value=True),
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
    ):
        assert backend._load_persistent_node_type_index(str(sample), "python") is None
    _ = _RESULT_CACHE_FORMAT


# ---------------------------------------------------------------------------
# Finding 9: CPUBackend._search_ltl() wraps re.error and forwards follow_symlinks
# ---------------------------------------------------------------------------


def test_cpu_search_ltl_wraps_re_error_and_passes_follow_symlinks(tmp_path: Path) -> None:
    sample = tmp_path / "app.log"
    sample.write_text("start\nend\n", encoding="utf-8")
    backend = CPUBackend()

    with pytest.raises(InvalidRegexError):
        backend._search_ltl(sample, "[unclosed -> eventually end", SearchConfig(ltl=True))

    with (
        patch.object(
            backend,
            "_rust_match_set",
            side_effect=[[(1, "start")], [(2, "end")]],
        ) as mock_match,
        patch(
            "tensor_grep.backends.cpu_backend._open_search_file",
            side_effect=lambda p: open(p, "rb"),
        ),
    ):
        backend._search_ltl(sample, "start -> eventually end", SearchConfig(ltl=True, follow=True))
        assert mock_match.call_count == 2
        for call in mock_match.call_args_list:
            assert call.kwargs.get("follow_symlinks") is True


# ---------------------------------------------------------------------------
# Finding 10: CheckpointDirectoryOwner PurePosixPath & POSIX colon handling
# ---------------------------------------------------------------------------


def test_checkpoint_directory_rejects_backslash_on_windows_and_allows_colon_on_posix(
    tmp_path: Path,
) -> None:
    owner = CheckpointDirectoryOwner(tmp_path)
    try:
        if os.name == "nt":
            with pytest.raises(ValueError, match="Refusing checkpoint entry"):
                owner.pin_source_parent(tmp_path, "sub\\file.txt")
            with pytest.raises(ValueError, match="invalid checkpoint snapshot path"):
                owner.copy_snapshot_file(tmp_path, tmp_path / "snap", "sub\\file.txt")
        with (
            patch("tensor_grep.io.checkpoint_directory.os.name", "posix"),
            patch.object(owner, "create_directory") as mock_create,
        ):
            owner.create_snapshot_parents(tmp_path / "snap", "a:b/file.txt")
            mock_create.assert_called_once_with(tmp_path / "snap" / "a:b")
    finally:
        owner.close()


# ---------------------------------------------------------------------------
# Finding 11: DirectoryScanner.walk() reparse-point check
# ---------------------------------------------------------------------------


def test_directory_scanner_skips_windows_reparse_point_file_when_not_following(
    tmp_path: Path,
) -> None:
    regular = tmp_path / "ok.txt"
    regular.write_text("hi\n", encoding="utf-8")
    reparse = tmp_path / "reparse.txt"
    reparse.write_text("secret\n", encoding="utf-8")

    real_lstat = os.lstat

    def _fake_lstat(path: os.PathLike[str] | str, *args: object, **kwargs: object):
        st = real_lstat(path, *args, **kwargs)
        if Path(path) == reparse:
            return types.SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=st.st_dev,
                st_ino=st.st_ino,
                st_file_attributes=0x400,
            )
        return st

    scanner = DirectoryScanner(SearchConfig(follow=False))
    with patch("tensor_grep.io.directory_scanner.os.lstat", side_effect=_fake_lstat):
        found = {Path(p).name for p in scanner.walk(str(tmp_path))}
    assert "ok.txt" in found
    assert "reparse.txt" not in found


# ---------------------------------------------------------------------------
# Finding 12: TorchBackend.search() checks max_count == 0 before opening file
# ---------------------------------------------------------------------------


def test_torch_backend_max_count_zero_returns_before_opening_file(tmp_path: Path) -> None:
    sample = tmp_path / "big.txt"
    sample.write_text("hello\n", encoding="utf-8")

    fake_torch = types.ModuleType("torch")
    fake_torch.device = lambda s: s  # type: ignore[attr-defined]
    fake_detector = MagicMock()
    fake_detector.enumerate_device_ids.return_value = [0]

    backend = TorchBackend()
    backend.device_detector = fake_detector
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
        patch("builtins.open", side_effect=AssertionError("open must not be called")),
    ):
        res = backend.search(str(sample), "hello", SearchConfig(max_count=0))
        assert res.total_matches == 0
        assert res.matches == []
