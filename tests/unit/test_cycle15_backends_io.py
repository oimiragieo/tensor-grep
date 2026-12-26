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
        SearchConfig(case_sensitive=True, smart_case=True, no_ignore_vcs=True, no_config=True),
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


def test_rust_passthrough_unsupported_flag_fails_closed_when_rg_unavailable(
    tmp_path: Path,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("hello\n", encoding="utf-8")

    backend = RustCoreBackend()
    fake_inner = MagicMock()
    backend.inner = fake_inner
    cfg = SearchConfig(no_ignore_vcs=True, no_hidden=True)

    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available", return_value=False
        ),
        pytest.raises(BackendExecutionError, match="--no-hidden"),
    ):
        backend.search(str(sample), "hello", cfg)
    fake_inner.execute_ripgrep.assert_not_called()
    fake_inner.search_nofollow.assert_not_called()

    # Positive control: when RipgrepBackend is available, it delegates and discloses why.
    from tensor_grep.core.result import SearchResult

    delegated = SearchResult(
        matches=[],
        total_files=0,
        total_matches=0,
        routing_backend="RipgrepBackend",
        routing_reason="ripgrep",
        routing_distributed=False,
        routing_worker_count=1,
    )
    with (
        patch.object(backend, "_is_binary_file", return_value=False),
        patch("tensor_grep.backends.cpu_backend._verify_no_link_ancestry"),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available", return_value=True
        ),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.search", return_value=delegated
        ) as mock_rg,
    ):
        res = backend.search(str(sample), "hello", cfg)
    mock_rg.assert_called_once()
    assert res.fallback_reason is not None and "--no-hidden" in res.fallback_reason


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


def test_ast_wrapper_multiline_pattern_preserves_non_bmp_and_line_breaks(
    tmp_path: Path,
) -> None:
    import yaml

    backend = AstGrepWrapperBackend()
    cases = [
        'print("😀")\nprint("done")',
        'def foo():\n  return "😀"\n',
        "a\r\nb\x85c\u2028d\u2029e",
    ]
    with patch.object(backend, "_get_binary_name", return_value="ast-grep"):
        for pattern in cases:
            cmd, ctx = backend._build_command(
                pattern, [str(tmp_path / "a.py")], SearchConfig(ast=True, lang="python")
            )
            with ctx:
                rule_text = Path(cmd[cmd.index("--rule") + 1]).read_text(encoding="utf-8")
                assert r"\ud83d" not in rule_text.lower()
                parsed = yaml.safe_load(rule_text)
                assert parsed["rule"]["pattern"] == pattern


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
            side_effect=lambda p, **_: open(p, "rb"),
        ),
    ):
        backend._search_ltl(sample, "start -> eventually end", SearchConfig(ltl=True, follow=True))
        assert mock_match.call_count == 2
        for call in mock_match.call_args_list:
            assert call.kwargs.get("follow_symlinks") is True


def test_cpu_ltl_follow_reads_symlink_target_and_default_refuses_symlink(tmp_path: Path) -> None:
    import errno

    target = tmp_path / "target.log"
    target.write_text("start\nmiddle\nend\n", encoding="utf-8", newline="\n")
    link = tmp_path / "link.log"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314 or exc.errno == errno.EPERM:
            pytest.skip(f"symlink creation not permitted: {exc}")
        raise

    backend = CPUBackend()
    with pytest.raises(BackendExecutionError, match="symbolic link"):
        backend.search(str(link), "start -> eventually end", SearchConfig(ltl=True, follow=False))

    res = backend.search(str(link), "start -> eventually end", SearchConfig(ltl=True, follow=True))
    assert res.total_matches == 2
    assert [(m.line_number, m.text) for m in res.matches] == [(1, "start"), (3, "end")]
    assert res.routing_reason == "cpu_ltl_python"


def test_cpu_ltl_follow_reads_through_junction_and_default_refuses(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows directory junction test")
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "app.log"
    target.write_text("start\nmiddle\nend\n", encoding="utf-8", newline="\n")
    junction = tmp_path / "junction"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"junction creation unavailable: {proc.stderr}")

    from tensor_grep.backends.cpu_backend import _open_search_file

    linked_file = junction / target.name
    backend = CPUBackend()
    # Default no-follow refuses parent junctions in both _open_search_file and _search_ltl.
    with pytest.raises(OSError):
        with _open_search_file(linked_file):
            pytest.fail("_open_search_file must refuse parent junctions by default")
    with pytest.raises(BackendExecutionError):
        backend._search_ltl(
            linked_file, "start -> eventually end", SearchConfig(ltl=True, follow=False)
        )

    # Note: rust_core's resolve_explicit_search_root only canonicalizes explicit leaf links,
    # so isolate _search_ltl's Python line-read path here without mocking _open_search_file.
    with patch.object(
        backend, "_rust_match_set", side_effect=[[(1, "start")], [(3, "end")]]
    ) as mock_match:
        res = backend._search_ltl(
            linked_file, "start -> eventually end", SearchConfig(ltl=True, follow=True)
        )
    assert mock_match.call_count == 2
    assert all(call.kwargs.get("follow_symlinks") is True for call in mock_match.call_args_list)
    assert res.total_matches == 2
    assert [(m.line_number, m.text) for m in res.matches] == [(1, "start"), (3, "end")]
    assert res.routing_reason == "cpu_ltl_python"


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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows handle-bound metadata path")
def test_checkpoint_windows_copy_uses_handle_metadata_not_path_chmod_or_utime(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    snap = tmp_path / "snap"
    snap.mkdir()
    ro_src = root / "readonly.txt"
    ro_src.write_bytes(b"readonly payload\n")
    rw_src = root / "writable.txt"
    rw_src.write_bytes(b"writable payload\n")
    atime_s = 1_700_000_000
    mtime_s = 1_700_000_100
    os.utime(ro_src, (atime_s, mtime_s))
    os.utime(rw_src, (atime_s, mtime_s))
    os.chmod(ro_src, 0o444)

    # Any program that reads the finished copy changes its access time, so compare that on
    # tg's own handle, before the copy is closed.
    access_time_kept: list[bool] = []
    apply_metadata = CheckpointDirectoryOwner._apply_windows_file_metadata

    def apply_and_compare(self, descriptor: int, opened: os.stat_result) -> None:
        apply_metadata(self, descriptor, opened)
        access_time_kept.append(int(os.fstat(descriptor).st_atime) == int(opened.st_atime))

    owner = CheckpointDirectoryOwner(root)
    dest_ro = snap / "readonly.txt"
    dest_rw = snap / "writable.txt"
    try:
        owner.open_existing(snap)
        owner.set_snapshot_byte_limits(1024, 4096)
        with (
            patch.object(
                CheckpointDirectoryOwner, "_apply_windows_file_metadata", apply_and_compare
            ),
            patch(
                "tensor_grep.io.checkpoint_directory.os.chmod",
                side_effect=AssertionError("path-based os.chmod must not be called"),
            ),
            patch(
                "tensor_grep.io.checkpoint_directory.os.utime",
                side_effect=AssertionError("path-based os.utime must not be called"),
            ),
        ):
            owner.copy_snapshot_file(root, snap, "readonly.txt")
            owner.copy_snapshot_file(root, snap, "writable.txt")
        assert access_time_kept == [True, True]
        ro_stat = dest_ro.lstat()
        rw_stat = dest_rw.lstat()
        assert getattr(ro_stat, "st_file_attributes", 0) & 0x1
        assert int(ro_stat.st_mtime) == mtime_s
        assert not (getattr(rw_stat, "st_file_attributes", 0) & 0x1)
        assert int(rw_stat.st_mtime) == mtime_s
        assert dest_ro.read_bytes() == b"readonly payload\n"
        assert dest_rw.read_bytes() == b"writable payload\n"
    finally:
        owner.close()
        for path in (ro_src, dest_ro):
            if path.exists():
                os.chmod(path, 0o666)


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
        patch("os.open", side_effect=AssertionError("os.open must not be called")),
        patch(
            "tensor_grep.backends.torch_backend._open_search_file",
            side_effect=AssertionError("_open_search_file must not be called"),
        ),
    ):
        res = backend.search(str(sample), "hello", SearchConfig(max_count=0))
        assert res.total_matches == 0
        assert res.matches == []


def test_torch_backend_max_count_zero_checks_drive_relative_parent(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows drive-relative path semantics")
    drive = tmp_path.drive
    assert drive
    # Fake a drive-relative path whose drive-cwd contains a reparse component.
    drive_cwd = Path(f"{drive}\\fake_cwd_junction\\sub")
    rel_target = f"{drive}file.txt"
    checked: list[Path] = []
    real_abspath = os.path.abspath
    real_lstat = os.lstat

    def _fake_abspath(value: os.PathLike[str] | str) -> str:
        if str(value) == drive:
            return str(drive_cwd)
        return real_abspath(value)

    def _fake_lstat(value: os.PathLike[str] | str, *args: object, **kwargs: object):
        p = Path(value)
        checked.append(p)
        if p == Path(f"{drive}\\fake_cwd_junction"):
            return types.SimpleNamespace(st_mode=0o040755, st_file_attributes=0x400)
        return real_lstat(value, *args, **kwargs)

    fake_torch = types.ModuleType("torch")
    fake_torch.device = lambda s: s  # type: ignore[attr-defined]
    fake_detector = MagicMock()
    fake_detector.enumerate_device_ids.return_value = [0]

    backend = TorchBackend()
    backend.device_detector = fake_detector
    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
        patch("tensor_grep.backends.torch_backend.os.path.abspath", side_effect=_fake_abspath),
        patch("tensor_grep.backends.torch_backend.os.lstat", side_effect=_fake_lstat),
        patch("builtins.open", side_effect=AssertionError("open must not be called")),
        patch("os.open", side_effect=AssertionError("os.open must not be called")),
        pytest.raises(BackendExecutionError, match="refusing symbolic link"),
    ):
        backend.search(rel_target, "hello", SearchConfig(max_count=0))
    assert Path(f"{drive}\\fake_cwd_junction") in checked


def test_torch_backend_enforces_follow_policy_for_reparse_and_symlink(tmp_path: Path) -> None:
    import errno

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

    backend = TorchBackend(device_ids=[0])

    linked_targets: list[Path] = []
    outside = tmp_path / "outside"
    outside.mkdir()
    real_file = outside / "target.txt"
    real_file.write_text("hello world\n", encoding="utf-8", newline="\n")

    file_link = tmp_path / "link.txt"
    try:
        file_link.symlink_to(real_file)
        linked_targets.append(file_link)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314 and exc.errno != errno.EPERM:
            raise

    if sys.platform == "win32":
        junction = tmp_path / "junction"
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            linked_targets.append(junction / real_file.name)

    if not linked_targets:
        pytest.skip("neither file symlink nor directory junction available")

    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(backend, "is_available", return_value=True),
    ):
        for candidate in linked_targets:
            for cfg in (
                SearchConfig(fixed_strings=True, max_count=0, follow=False),
                SearchConfig(fixed_strings=True, max_count=None, follow=False),
            ):
                with pytest.raises(BackendExecutionError, match="TorchBackend compute failed"):
                    backend.search(str(candidate), "hello", cfg)
            with pytest.raises(BackendExecutionError, match="TorchBackend compute failed"):
                backend.search(str(candidate), "", SearchConfig(fixed_strings=True, follow=False))

            res_zero = backend.search(
                str(candidate), "hello", SearchConfig(fixed_strings=True, max_count=0, follow=True)
            )
            assert res_zero.total_matches == 0

            res_hit = backend.search(
                str(candidate),
                "hello",
                SearchConfig(fixed_strings=True, max_count=None, follow=True),
            )
            assert res_hit.total_matches == 1
            assert res_hit.matches[0].text == "hello world"
