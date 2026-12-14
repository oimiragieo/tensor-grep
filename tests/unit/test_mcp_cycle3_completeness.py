"""Cycle 3 completeness regression tests for MCP AST routing and fallback disclosure (C3-F13 / C3-F15)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tensor_grep.backends.ast_backend import AstBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.cli import mcp_search_bounds, mcp_server
from tensor_grep.cli.incompleteness import unified_incomplete_envelope
from tensor_grep.cli.mcp.query import _build_scan_limit_payload, _merge_runtime_routing
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import Pipeline
from tensor_grep.core.result import MatchLine, SearchResult


def _setup_ast_corpus(tmp_path: Path, monkeypatch) -> Path:
    (tmp_path / "sample.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_c3_f13_tg_ast_search_routes_native_tree_sitter_pattern_when_wrapper_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    root = _setup_ast_corpus(tmp_path, monkeypatch)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    for pattern, expected_reason in (
        ("function_definition", "ast_structural_index"),
        ("(function_definition)", "ast_structural_match"),
    ):
        pipeline = Pipeline(
            config=SearchConfig(ast=True, lang="python", query_pattern=pattern, no_messages=True)
        )
        assert pipeline.selected_backend_name == "AstBackend"
        assert pipeline.selected_backend_reason == "ast_backend_available_fallback"

        out = mcp_server.tg_ast_search(pattern, "python", str(root), structured_json=True)
        payload = json.loads(out)
        assert "error" not in payload
        assert payload["routing"]["backend"] == "AstBackend"
        assert payload["routing"]["reason"] == expected_reason
        assert payload["total_matches"] == 1
        assert payload["matches"][0]["line_number"] == 1


def test_c3_f13_tg_ast_search_still_fails_closed_for_metavariable_pattern_without_wrapper(
    tmp_path: Path, monkeypatch
) -> None:
    root = _setup_ast_corpus(tmp_path, monkeypatch)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    out_json = mcp_server.tg_ast_search("foo($A)", "python", str(root), structured_json=True)
    payload = json.loads(out_json)
    assert payload["error"]["code"] == "unavailable"

    out_plain = mcp_server.tg_ast_search("foo($A)", "python", str(root), structured_json=False)
    assert out_plain.startswith("Error:")


def test_c3_f13_tg_ast_search_fails_closed_when_both_ast_backends_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    root = _setup_ast_corpus(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )
    monkeypatch.setattr(
        "tensor_grep.backends.ast_backend.AstBackend.is_available",
        lambda self: False,
    )

    out = mcp_server.tg_ast_search("function_definition", "python", str(root), structured_json=True)
    payload = json.loads(out)
    assert payload["error"]["code"] == "unavailable"


def test_c3_f11_tg_ast_search_real_scanner_entry_limit_empty_and_partial_results(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "a.py").write_text("def alpha():\n    pass\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "b.py").write_text("def beta():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "1")
    empty_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert empty_payload["total_matches"] == 0
    assert empty_payload["truncated"] is True
    assert empty_payload["result_incomplete"] is True
    assert empty_payload["incomplete_reason_class"] == "scan_limit"
    assert empty_payload["scan_limit"]["possibly_truncated"] is True
    assert empty_payload["scan_limit"]["truncation_cause"] == "scan_limit"
    assert empty_payload["scan_limit"]["budget_remediable"] is True
    assert empty_payload["incomplete"]["status"] is True
    assert empty_payload["incomplete"]["budget_remediable"] is True

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "3")
    partial_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert partial_payload["total_matches"] == 1
    assert partial_payload["truncated"] is True
    assert partial_payload["result_incomplete"] is True
    assert partial_payload["incomplete_reason_class"] == "scan_limit"
    assert partial_payload["scan_limit"]["possibly_truncated"] is True
    assert partial_payload["scan_limit"]["truncation_cause"] == "scan_limit"
    assert partial_payload["scan_limit"]["budget_remediable"] is True

    monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "100")
    complete_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert complete_payload["total_matches"] == 2
    assert complete_payload["truncated"] is False
    assert complete_payload["result_incomplete"] is False
    assert "incomplete_reason_class" not in complete_payload
    assert complete_payload["scan_limit"]["possibly_truncated"] is False
    assert "truncation_cause" not in complete_payload["scan_limit"]
    assert complete_payload["incomplete"]["status"] is False


def test_c3_f11_tg_ast_search_scanner_unreadable_path_and_unknown_cause(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "a.py").write_text("def alpha():\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    class _StubScanner:
        def __init__(self, cause: str, unreadable_count: int) -> None:
            self.scan_truncated = True
            self.scan_truncation_cause = cause
            self.unreadable_path_count = unreadable_count

        def walk(self, path_str: str):
            yield str(Path(path_str) / "a.py")

    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner("unreadable_path", 2),
    )
    unreadable_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert unreadable_payload["truncated"] is True
    assert unreadable_payload["result_incomplete"] is True
    assert unreadable_payload["incomplete_reason_class"] == "unreadable_path"
    assert unreadable_payload["scan_limit"]["truncation_cause"] == "unreadable_path"
    assert unreadable_payload["scan_limit"]["budget_remediable"] is False
    assert unreadable_payload["scan_limit"]["unreadable_path_count"] == 2
    assert unreadable_payload["incomplete"]["budget_remediable"] is False

    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner("future-cause", 0),
    )
    unknown_payload = json.loads(
        mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=True,
        )
    )
    assert unknown_payload["truncated"] is True
    assert unknown_payload["result_incomplete"] is True
    assert "incomplete_reason_class" not in unknown_payload
    assert unknown_payload["scan_limit"]["truncation_cause"] == "unknown"
    assert unknown_payload["scan_limit"]["budget_remediable"] is False
    assert unknown_payload["incomplete"]["budget_remediable"] is False


def test_c3_f14_tg_ast_search_plain_text_discloses_backend_failure_empty_and_partial(
    tmp_path: Path, monkeypatch
) -> None:
    fail_file = tmp_path / "a_fail.py"
    ok_file = tmp_path / "b_ok.py"
    fail_file.write_text("def fail():\n    pass\n", encoding="utf-8")
    ok_file.write_text("def ok(): pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    for return_ok_match in (False, True):

        def _fake_search(
            self, file_path: str, pattern: str, config=None, *, _ok_match: bool = return_ok_match
        ) -> SearchResult:
            if Path(file_path).name == "a_fail.py":
                raise BackendExecutionError("boom")
            if _ok_match:
                return SearchResult(
                    matches=[MatchLine(line_number=1, text="def ok(): pass", file=file_path)],
                    matched_file_paths=[file_path],
                    total_files=1,
                    total_matches=1,
                )
            return SearchResult(matches=[], total_files=0, total_matches=0)

        with monkeypatch.context() as m:
            m.setattr(AstBackend, "search", _fake_search)
            out = mcp_server.tg_ast_search(
                "function_definition",
                "python",
                str(tmp_path),
                structured_json=False,
            )
            assert "Search result is incomplete:" in out
            assert "AST backend failed" in out
            assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True
            assert str(fail_file) in out
            assert "tensor-grep-mcp-scan-" not in out
            if return_ok_match:
                assert "def ok(): pass" in out

            structured = json.loads(
                mcp_server.tg_ast_search(
                    "function_definition",
                    "python",
                    str(tmp_path),
                    structured_json=True,
                )
            )
            assert structured["result_incomplete"] is True
            assert str(fail_file) in structured["incomplete_reason"]
            assert "tensor-grep-mcp-scan-" not in structured["incomplete_reason"]
            if return_ok_match:
                assert structured["total_matches"] == 1

    with monkeypatch.context() as m:
        m.setenv("TG_DIR_SCAN_MAX_ENTRIES", "1")
        early_stop_out = mcp_server.tg_ast_search(
            "function_definition",
            "python",
            str(tmp_path),
            max_repo_files=100,
            structured_json=False,
        )
        assert "Search result is incomplete:" in early_stop_out
        assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(early_stop_out) is True
        assert "Scan capped at" not in early_stop_out


def test_c3_f14_tg_ast_search_plain_text_complete_control(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "a_fail.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b_ok.py").write_text("def ok(): pass\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    out_empty = mcp_server.tg_ast_search(
        "class_definition",
        "python",
        str(tmp_path),
        structured_json=False,
    )
    assert "No AST matches found for pattern in" in out_empty
    assert "Search result is incomplete" not in out_empty
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_empty) is False

    out_match = mcp_server.tg_ast_search(
        "function_definition",
        "python",
        str(tmp_path),
        structured_json=False,
    )
    assert "Found 1 structural AST matches across 1 files:" in out_match
    assert "def ok(): pass" in out_match
    assert "Search result is incomplete" not in out_match
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_match) is False


def test_c3_f15_tg_search_discloses_cpu_fallback_reason_across_matches_count_and_empty(
    tmp_path: Path, monkeypatch
) -> None:
    file_a = tmp_path / "a.log"
    file_b = tmp_path / "b.log"
    file_a.write_text("needle one\n", encoding="utf-8")
    file_b.write_text("needle two\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class _FailingNativeBackend:
        def search(self, file_path: str, pattern: str, config=None) -> SearchResult:
            if Path(file_path).name == "a.log":
                raise BackendExecutionError("native panic")
            cpu_res = CPUBackend().search(file_path, pattern, config=config)
            cpu_res.fallback_reason = (
                f"native backend failed on {file_path} (ValueError); retried on the CPU backend"
            )
            return cpu_res

    class _StubPipeline:
        def __init__(self, config=None) -> None:
            self.selected_backend_name = "RustCoreBackend"
            self.selected_backend_reason = "native_cpu_selected"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None

        def get_backend(self) -> _FailingNativeBackend:
            return _FailingNativeBackend()

    orig_walk = mcp_server.DirectoryScanner.walk
    monkeypatch.setattr(
        mcp_server.DirectoryScanner,
        "walk",
        lambda self, path_str: iter(sorted(orig_walk(self, path_str))),
    )
    monkeypatch.setattr(mcp_server, "Pipeline", _StubPipeline)

    cases = (
        ("needle", False),
        ("needle", True),
        ("absent_pattern", False),
    )
    for pattern, count_matches in cases:
        raw_json = mcp_server.tg_search(
            pattern,
            str(tmp_path),
            count_matches=count_matches,
            structured_json=True,
        )
        payload = json.loads(raw_json)
        routing = payload["routing"]
        assert "fallback_reason" in routing, payload
        reason = routing["fallback_reason"]
        assert reason == "native backend failed (BackendExecutionError); retried on the CPU backend"
        assert "ValueError" not in reason
        assert str(file_a) not in reason
        assert str(file_b) not in reason
        assert "tensor-grep-mcp-scan-" not in reason
        assert "native panic" not in reason

        plain_out = mcp_server.tg_search(
            pattern,
            str(tmp_path),
            count_matches=count_matches,
            structured_json=False,
        )
        routing_lines = [line for line in plain_out.splitlines() if line.startswith("Routing: ")]
        assert len(routing_lines) == 1, plain_out
        routing_line = routing_lines[0]
        assert (
            "fallback_reason=native backend failed (BackendExecutionError); "
            "retried on the CPU backend" in routing_line
        )
        assert "ValueError" not in routing_line
        assert str(file_a) not in routing_line
        assert str(file_b) not in routing_line
        assert "\n" not in routing_line
        assert "tensor-grep-mcp-scan-" not in routing_line
        assert "tensor-grep-mcp-scan-" not in plain_out


def test_c3_f15_tg_search_non_fallback_omits_fallback_reason_key_and_text(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "a.log").write_text("needle one\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class _CpuOnlyPipeline:
        def __init__(self, config=None) -> None:
            self.selected_backend_name = "CPUBackend"
            self.selected_backend_reason = "cpu_selected"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None

        def get_backend(self) -> CPUBackend:
            return CPUBackend()

    for use_stub in (True, False):
        with monkeypatch.context() as m:
            if use_stub:
                m.setattr(mcp_server, "Pipeline", _CpuOnlyPipeline)
            for count_matches in (False, True):
                for pattern in ("needle", "absent_pattern"):
                    payload = json.loads(
                        mcp_server.tg_search(
                            pattern,
                            str(tmp_path),
                            count_matches=count_matches,
                            structured_json=True,
                        )
                    )
                    assert "fallback_reason" not in payload["routing"], payload

                    plain_out = mcp_server.tg_search(
                        pattern,
                        str(tmp_path),
                        count_matches=count_matches,
                        structured_json=False,
                    )
                    assert "fallback_reason=" not in plain_out, plain_out


def test_c3_f15_merge_runtime_routing_preserves_first_fallback_and_ignores_non_str() -> None:
    all_results = SearchResult(matches=[], total_files=0, total_matches=0)
    mock_result = SearchResult(matches=[], total_files=0, total_matches=0)
    mock_result.fallback_reason = MagicMock()  # type: ignore[assignment]
    _merge_runtime_routing(all_results, mock_result)
    assert all_results.fallback_reason is None

    first_result = SearchResult(
        matches=[],
        total_files=0,
        total_matches=0,
        fallback_reason="first fallback reason",
    )
    second_result = SearchResult(
        matches=[],
        total_files=0,
        total_matches=0,
        fallback_reason="second fallback reason",
    )
    _merge_runtime_routing(all_results, first_result)
    _merge_runtime_routing(all_results, second_result)
    assert all_results.fallback_reason == "first fallback reason"


@pytest.mark.parametrize("line_count", [499, 500, 501, 800])
@pytest.mark.parametrize("trailing_newline", [True, False])
@pytest.mark.parametrize("mode", ["text", "file", "gzip"])
def test_c3_f16_tg_classify_logs_reports_exact_total_lines_inline_file_and_gzip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    line_count: int,
    trailing_newline: bool,
    mode: str,
) -> None:
    from tensor_grep import sidecar

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    captured_lengths: list[int] = []
    orig_classify = sidecar._classify_lines_with_metadata

    def _recording_classify(lines: list[str], *args, **kwargs):
        captured_lengths.append(len(lines))
        return orig_classify(lines, *args, **kwargs)

    monkeypatch.setattr(sidecar, "_classify_lines_with_metadata", _recording_classify)

    raw_text = "\n".join(f"INFO nominal line {i}" for i in range(line_count))
    if trailing_newline:
        raw_text += "\n"

    if mode == "text":
        out = mcp_server.tg_classify_logs(text=raw_text, structured_json=True)
    elif mode == "file":
        log_path = tmp_path / "sample.log"
        log_path.write_bytes(raw_text.encode("utf-8"))
        out = mcp_server.tg_classify_logs(file_path=str(log_path), structured_json=True)
    else:
        gz_path = tmp_path / "sample.log.gz"
        gz_path.write_bytes(gzip.compress(raw_text.encode("utf-8")))
        out = mcp_server.tg_classify_logs(file_path=str(gz_path), structured_json=True)

    payload = json.loads(out)
    assert "error" not in payload, payload
    assert captured_lengths == [min(line_count, 500)]
    assert all(length <= 500 for length in captured_lengths)
    assert payload["sample_lines"] == min(line_count, 500)
    assert payload["total_lines"] == line_count
    assert payload["truncated"] is (line_count > 500)
    assert payload["incomplete"]["status"] is (line_count > 500)


def test_c3_f16_tg_classify_logs_plain_text_reports_exact_total_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)

    nominal_text = "\n".join(f"INFO nominal line {i}" for i in range(800)) + "\n"
    nominal_out = mcp_server.tg_classify_logs(text=nominal_text, structured_json=False)
    assert "800" in nominal_out
    assert "truncated" in nominal_out.lower()
    assert "501" not in nominal_out

    anomaly_text = (
        "ERROR database failure\n" + "\n".join(f"INFO nominal line {i}" for i in range(799)) + "\n"
    )
    anomaly_out = mcp_server.tg_classify_logs(text=anomaly_text, structured_json=False)
    assert "800" in anomaly_out
    assert "truncated" in anomaly_out.lower()
    assert "501" not in anomaly_out


def test_c3_b4_r1_tg_ast_search_fails_closed_for_parenthesized_metavars_and_invalid_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    nonempty_dir = tmp_path / "nonempty"
    nonempty_dir.mkdir()
    (nonempty_dir / "sample.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    for target_dir in (empty_dir, nonempty_dir):
        for metavar_pattern in ("($A)", "(foo($A, $$$ARGS))", "($$$)"):
            payload = json.loads(
                mcp_server.tg_ast_search(
                    metavar_pattern, "python", str(target_dir), structured_json=True
                )
            )
            assert payload["error"]["code"] == "unavailable", (target_dir, metavar_pattern, payload)
            plain = mcp_server.tg_ast_search(
                metavar_pattern, "python", str(target_dir), structured_json=False
            )
            assert plain.startswith("Error:"), (target_dir, metavar_pattern, plain)

        for malformed_sexpr in ("(not_a_real_node)", "(function_definition", "()"):
            payload = json.loads(
                mcp_server.tg_ast_search(
                    malformed_sexpr, "python", str(target_dir), structured_json=True
                )
            )
            assert payload["error"]["code"] == "invalid_input", (
                target_dir,
                malformed_sexpr,
                payload,
            )
            assert "result_incomplete" not in payload
            plain = mcp_server.tg_ast_search(
                malformed_sexpr, "python", str(target_dir), structured_json=False
            )
            assert plain.startswith("AST search failed:"), (target_dir, malformed_sexpr, plain)

        for wrapper_only_pattern, lang in (
            ("calculateTotal", "python"),
            ("function_declaration", "go"),
        ):
            payload = json.loads(
                mcp_server.tg_ast_search(
                    wrapper_only_pattern, lang, str(target_dir), structured_json=True
                )
            )
            assert payload["error"]["code"] == "unavailable", (
                target_dir,
                wrapper_only_pattern,
                lang,
                payload,
            )
            plain = mcp_server.tg_ast_search(
                wrapper_only_pattern, lang, str(target_dir), structured_json=False
            )
            assert plain.startswith("Error:"), (target_dir, wrapper_only_pattern, lang, plain)

    valid_quoted = '(function_definition name: (identifier) @name (#match? @name "^alpha$"))'
    nonempty_valid = json.loads(
        mcp_server.tg_ast_search(valid_quoted, "python", str(nonempty_dir), structured_json=True)
    )
    assert "error" not in nonempty_valid, nonempty_valid
    assert nonempty_valid["total_matches"] >= 1
    assert all(m["line_number"] == 1 for m in nonempty_valid["matches"])
    assert "def alpha():" in nonempty_valid["matches"][0]["text"]

    empty_valid = json.loads(
        mcp_server.tg_ast_search(valid_quoted, "python", str(empty_dir), structured_json=True)
    )
    assert "error" not in empty_valid, empty_valid
    assert empty_valid["total_matches"] == 0
    assert empty_valid["result_incomplete"] is False


def test_c3_b4_r1_tg_ast_search_defense_in_depth_without_validate_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sample.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    def _make_stub_backend(exc_msg: str):
        def _search(self, file_path: str, pattern: str, config=None) -> SearchResult:
            raise BackendExecutionError(exc_msg)

        return type("AstBackend", (), {"search": _search})()

    class _StubPipeline:
        def __init__(self, exc_msg: str) -> None:
            self.selected_backend_name = "AstBackend"
            self.selected_backend_reason = "ast_backend_available_fallback"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None
            self._backend = _make_stub_backend(exc_msg)

        def get_backend(self):
            return self._backend

    with monkeypatch.context() as m:
        m.setattr(
            mcp_server,
            "Pipeline",
            lambda config=None: _StubPipeline("AST query compilation failed (bad syntax)"),
        )
        compile_payload = json.loads(
            mcp_server.tg_ast_search("(bad_node)", "python", str(tmp_path), structured_json=True)
        )
        assert compile_payload["error"]["code"] == "invalid_input", compile_payload
        assert "result_incomplete" not in compile_payload

    with monkeypatch.context() as m:
        m.setattr(
            mcp_server,
            "Pipeline",
            lambda config=None: _StubPipeline(
                "Explicit AST search requires AST dependencies: wrapper needed"
            ),
        )
        deps_payload = json.loads(
            mcp_server.tg_ast_search(
                "calculateTotal", "python", str(tmp_path), structured_json=True
            )
        )
        assert deps_payload["error"]["code"] == "unavailable", deps_payload


def test_c3_b4_r1_build_scan_limit_payload_unreadable_precedence() -> None:
    scanner = SimpleNamespace(
        scan_truncated=True,
        scan_truncation_cause="max-scan-entries",
        unreadable_path_count=1,
    )
    payload, scan_capped, scanner_truncated = _build_scan_limit_payload(
        scanner,
        normalized_max_repo_files=100,
        files_scanned=3,
        scan_capped=False,
    )
    assert scan_capped is True
    assert scanner_truncated is True
    assert payload["truncation_cause"] == "unreadable_path"
    assert payload["budget_remediable"] is False
    assert payload["unreadable_path_count"] == 1
    assert unified_incomplete_envelope({"scan_limit": payload}) == {
        "status": True,
        "cause": "unreadable_path",
        "budget_remediable": False,
    }


def test_c3_b4_r1_tg_search_scanner_truncation_and_file_cap_disclosure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_a = tmp_path / "a.log"
    file_b = tmp_path / "b.log"
    file_a.write_text("needle one\n", encoding="utf-8")
    file_b.write_text("needle two\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class _CpuOnlyPipeline:
        def __init__(self, config=None) -> None:
            self.selected_backend_name = "CPUBackend"
            self.selected_backend_reason = "cpu_selected"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None

        def get_backend(self) -> CPUBackend:
            return CPUBackend()

    class _StubScanner:
        def __init__(self, truncated: bool, cause: str | None, unreadable_count: int) -> None:
            self.scan_truncated = truncated
            self.scan_truncation_cause = cause
            self.unreadable_path_count = unreadable_count

        def walk(self, _path_str: str):
            yield str(file_a)
            yield str(file_b)

    monkeypatch.setattr(mcp_server, "Pipeline", _CpuOnlyPipeline)

    search_modes = (
        ("absent_pattern", False),  # empty
        ("needle", False),  # matches
        ("needle", True),  # count_matches=True
    )

    # 1. Unreadable-only scanner
    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner(True, "unreadable_path", 2),
    )
    for pattern, count_matches in search_modes:
        payload = json.loads(
            mcp_server.tg_search(
                pattern, str(tmp_path), count_matches=count_matches, structured_json=True
            )
        )
        assert payload["result_incomplete"] is True, payload
        assert payload["incomplete_reason_class"] == "unreadable_path", payload
        assert payload["scan_limit"]["truncation_cause"] == "unreadable_path", payload
        assert payload["scan_limit"]["budget_remediable"] is False, payload
        assert payload["scan_limit"]["unreadable_path_count"] == 2, payload
        assert payload["incomplete"]["status"] is True, payload
        assert payload["incomplete"]["budget_remediable"] is False, payload

        plain = mcp_server.tg_search(
            pattern, str(tmp_path), count_matches=count_matches, structured_json=False
        )
        assert "Search result is incomplete:" in plain, plain
        assert "unreadable path" in plain, plain
        assert "Scan capped at" not in plain, plain
        assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(plain) is True

    # 2. Combined max-scan-entries + unreadable_path_count=1 -> unreadable_path wins
    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner(True, "max-scan-entries", 1),
    )
    for pattern, count_matches in search_modes:
        payload = json.loads(
            mcp_server.tg_search(
                pattern, str(tmp_path), count_matches=count_matches, structured_json=True
            )
        )
        assert payload["result_incomplete"] is True, payload
        assert payload["incomplete_reason_class"] == "unreadable_path", payload
        assert payload["scan_limit"]["truncation_cause"] == "unreadable_path", payload
        assert payload["scan_limit"]["budget_remediable"] is False, payload
        assert payload["scan_limit"]["unreadable_path_count"] == 1, payload
        assert payload["incomplete"]["budget_remediable"] is False, payload

        plain = mcp_server.tg_search(
            pattern, str(tmp_path), count_matches=count_matches, structured_json=False
        )
        assert "unreadable path" in plain, plain
        assert "Scan capped at" not in plain, plain

    # 3. max-scan-entries only (unreadable_path_count=0)
    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner(True, "max-scan-entries", 0),
    )
    for pattern, count_matches in search_modes:
        payload = json.loads(
            mcp_server.tg_search(
                pattern, str(tmp_path), count_matches=count_matches, structured_json=True
            )
        )
        assert payload["result_incomplete"] is True, payload
        assert payload["incomplete_reason_class"] == "scan_limit", payload
        assert payload["scan_limit"]["truncation_cause"] == "scan_limit", payload
        assert payload["scan_limit"]["budget_remediable"] is True, payload
        assert payload["incomplete"]["budget_remediable"] is True, payload

        plain = mcp_server.tg_search(
            pattern, str(tmp_path), count_matches=count_matches, structured_json=False
        )
        assert "TG_DIR_SCAN_MAX_ENTRIES" in plain, plain
        assert "Scan capped at" not in plain, plain

    # 4. Unknown scanner stop cause
    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner(True, "future-cause", 0),
    )
    for pattern, count_matches in search_modes:
        payload = json.loads(
            mcp_server.tg_search(
                pattern, str(tmp_path), count_matches=count_matches, structured_json=True
            )
        )
        assert payload["result_incomplete"] is True, payload
        assert "incomplete_reason_class" not in payload, payload
        assert payload["scan_limit"]["truncation_cause"] == "unknown", payload
        assert payload["scan_limit"]["budget_remediable"] is False, payload
        assert payload["incomplete"]["budget_remediable"] is False, payload

        plain = mcp_server.tg_search(
            pattern, str(tmp_path), count_matches=count_matches, structured_json=False
        )
        assert "stopped early" in plain, plain
        assert "Scan capped at" not in plain, plain

    # 5. File cap (max_repo_files=1, scan_truncated=False)
    monkeypatch.setattr(
        mcp_server,
        "DirectoryScanner",
        lambda _config=None: _StubScanner(False, None, 0),
    )
    for pattern, count_matches in search_modes:
        plain = mcp_server.tg_search(
            pattern,
            str(tmp_path),
            max_repo_files=1,
            count_matches=count_matches,
            structured_json=False,
        )
        assert "Scan capped at 1 files; results may be incomplete." in plain, plain


def test_c3_b4_r2_tg_ast_search_allows_tree_sitter_comments_with_dollar_without_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    nonempty_dir = tmp_path / "nonempty"
    nonempty_dir.mkdir()
    (nonempty_dir / "sample.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    comment_query = "(identifier) ; $A is only a comment\n"
    empty_payload = json.loads(
        mcp_server.tg_ast_search(comment_query, "python", str(empty_dir), structured_json=True)
    )
    assert "error" not in empty_payload, empty_payload
    assert empty_payload["total_matches"] == 0
    assert empty_payload["result_incomplete"] is False

    nonempty_payload = json.loads(
        mcp_server.tg_ast_search(comment_query, "python", str(nonempty_dir), structured_json=True)
    )
    assert "error" not in nonempty_payload, nonempty_payload
    assert nonempty_payload["total_matches"] >= 1
    assert nonempty_payload["routing"]["backend"] == "AstBackend"


def test_c3_b4_r2_cybert_backend_sanitizes_fallback_reason_and_logs_raw_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import sys
    from types import ModuleType

    from tensor_grep.backends import cybert_backend
    from tensor_grep.backends.cybert_backend import CybertBackend

    poison = r"C:\internal\service-account.json?token=poison"
    log_file = tmp_path / "app.log"
    log_file.write_text("ERROR failure\n", encoding="utf-8")

    fake_numpy = ModuleType("numpy")
    fake_triton_pkg = ModuleType("tritonclient")
    fake_triton_http = ModuleType("tritonclient.http")

    class _FakeInferInput:
        def __init__(self, name, shape, dtype) -> None:
            self.name = name
            self.shape = shape
            self.dtype = dtype

        def set_data_from_numpy(self, arr) -> None:
            self.arr = arr

    fake_triton_http.InferInput = _FakeInferInput  # type: ignore[attr-defined]
    fake_triton_pkg.http = fake_triton_http  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "numpy", fake_numpy)
    monkeypatch.setitem(sys.modules, "tritonclient", fake_triton_pkg)
    monkeypatch.setitem(sys.modules, "tritonclient.http", fake_triton_http)

    # Ensure opentelemetry trace wrapper does not bypass tokenization except arm if absent
    if "opentelemetry" not in sys.modules:
        fake_otel = ModuleType("opentelemetry")
        fake_trace = ModuleType("opentelemetry.trace")

        class _NoopSpan:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class _NoopTracer:
            def start_as_current_span(self, _name: str):
                return _NoopSpan()

        fake_trace.get_tracer = lambda _name: _NoopTracer()  # type: ignore[attr-defined]
        fake_otel.trace = fake_trace  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "opentelemetry", fake_otel)
        monkeypatch.setitem(sys.modules, "opentelemetry.trace", fake_trace)

    backend = CybertBackend()

    # 1. Triton client creation failure
    with monkeypatch.context() as m:
        caplog.clear()
        caplog.set_level(logging.WARNING, logger=cybert_backend.__name__)
        m.setattr(
            cybert_backend,
            "_create_triton_http_client",
            lambda _url: (_ for _ in ()).throw(RuntimeError(poison)),
        )
        _results, metadata = backend.classify_with_metadata(["ERROR failure"])
        assert metadata["fallback_reason"] == "Triton client unavailable (RuntimeError)"
        assert "service-account.json" not in metadata["fallback_reason"]
        assert "poison" not in metadata["fallback_reason"]
        search_res = backend.search(str(log_file), "ERROR")
        assert search_res.fallback_reason == "Triton client unavailable (RuntimeError)"
        assert "service-account.json" in caplog.text
        assert "poison" in caplog.text

    # 2. Tokenization failure
    class _ReadyClient:
        def infer(self, **_kwargs):
            raise RuntimeError(poison)

    with monkeypatch.context() as m:
        caplog.clear()
        caplog.set_level(logging.WARNING, logger=cybert_backend.__name__)
        m.setattr(cybert_backend, "_create_triton_http_client", lambda _url: _ReadyClient())
        m.setattr(cybert_backend, "_triton_model_ready", lambda _c, _m: True)
        m.setattr(
            cybert_backend,
            "tokenize",
            lambda _lines: (_ for _ in ()).throw(RuntimeError(poison)),
        )
        _results, metadata = backend.classify_with_metadata(["ERROR failure"])
        assert metadata["fallback_reason"] == "CyBERT tokenization failed (RuntimeError)"
        assert "service-account.json" not in metadata["fallback_reason"]
        assert "poison" not in metadata["fallback_reason"]
        search_res = backend.search(str(log_file), "ERROR")
        assert search_res.fallback_reason == "CyBERT tokenization failed (RuntimeError)"
        assert "service-account.json" in caplog.text
        assert "poison" in caplog.text

    # 3. Inference failure
    class _FakeArray:
        shape = (1, 4)

    with monkeypatch.context() as m:
        caplog.clear()
        caplog.set_level(logging.WARNING, logger=cybert_backend.__name__)
        m.setattr(cybert_backend, "_create_triton_http_client", lambda _url: _ReadyClient())
        m.setattr(cybert_backend, "_triton_model_ready", lambda _c, _m: True)
        m.setattr(cybert_backend, "tokenize", lambda _lines: {"input_ids": _FakeArray()})
        _results, metadata = backend.classify_with_metadata(["ERROR failure"])
        assert metadata["fallback_reason"] == "CyBERT inference failed (RuntimeError)"
        assert "service-account.json" not in metadata["fallback_reason"]
        assert "poison" not in metadata["fallback_reason"]
        search_res = backend.search(str(log_file), "ERROR")
        assert search_res.fallback_reason == "CyBERT inference failed (RuntimeError)"
        assert "service-account.json" in caplog.text
        assert "poison" in caplog.text


def test_c3_b4_r2_rust_backend_sanitizes_passthrough_fallback_reason_and_logs_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from tensor_grep.backends import rust_backend
    from tensor_grep.backends.rust_backend import RustCoreBackend

    poison = r"C:\internal\service-account.json?token=poison"
    sample = tmp_path / "sample.txt"
    sample.write_text("needle line\n", encoding="utf-8")

    class _FakeInner:
        def execute_ripgrep(self, **_kwargs):
            raise RuntimeError(poison)

        def search_nofollow(self, **_kwargs):
            return [(1, "needle line")]

        def search(self, **_kwargs):
            return [(1, "needle line")]

    backend = RustCoreBackend()
    monkeypatch.setattr(backend, "inner", _FakeInner())

    caplog.set_level(logging.WARNING, logger=rust_backend.__name__)
    result = backend.search(str(sample), "needle", config=SearchConfig(no_ignore_vcs=True))
    assert result.fallback_reason is not None
    assert "RuntimeError" in result.fallback_reason
    assert "service-account.json" not in result.fallback_reason
    assert "poison" not in result.fallback_reason
    assert "service-account.json" in caplog.text
    assert "poison" in caplog.text


def test_c3_b4_r2_mcp_wire_sanitizes_fallback_reason_across_search_and_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from types import ModuleType

    from tensor_grep.backends import cybert_backend
    from tensor_grep.backends.cybert_backend import CybertBackend

    poison = r"C:\internal\service-account.json?token=poison"
    sample = tmp_path / "app.log"
    sample.write_text("ERROR needle\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class _StubPipeline:
        def __init__(self, backend) -> None:
            self._backend = backend
            self.selected_backend_name = type(backend).__name__
            self.selected_backend_reason = "stub_selected"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None

        def get_backend(self):
            return self._backend

    # 1. Via CybertBackend failure
    fake_numpy = ModuleType("numpy")
    fake_triton_pkg = ModuleType("tritonclient")
    fake_triton_http = ModuleType("tritonclient.http")
    fake_triton_pkg.http = fake_triton_http  # type: ignore[attr-defined]
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "numpy", fake_numpy)
        m.setitem(sys.modules, "tritonclient", fake_triton_pkg)
        m.setitem(sys.modules, "tritonclient.http", fake_triton_http)
        m.setattr(
            cybert_backend,
            "_create_triton_http_client",
            lambda _url: (_ for _ in ()).throw(RuntimeError(poison)),
        )
        m.setattr(mcp_server, "Pipeline", lambda config=None: _StubPipeline(CybertBackend()))
        for raw_json in (
            mcp_server.tg_search("ERROR", str(tmp_path), structured_json=True),
            mcp_server.tg_query(
                action="text", pattern="ERROR", path=str(tmp_path), structured_json=True
            ),
        ):
            assert "service-account.json" not in raw_json
            assert "poison" not in raw_json
            payload = json.loads(raw_json)
            assert "fallback_reason" in payload["routing"]
            assert "Triton client unavailable" in payload["routing"]["fallback_reason"]

        for plain in (
            mcp_server.tg_search("ERROR", str(tmp_path), structured_json=False),
            mcp_server.tg_query(
                action="text", pattern="ERROR", path=str(tmp_path), structured_json=False
            ),
        ):
            assert "service-account.json" not in plain
            assert "poison" not in plain
            assert "fallback_reason=" in plain

    # 2. Via direct stub backend returning poisoned fallback_reason (defense-in-depth wire sanitizer)
    class _DirectPoisonBackend:
        def search(self, file_path: str, _pattern: str, config=None) -> SearchResult:
            return SearchResult(
                matches=[MatchLine(line_number=1, text="ERROR needle", file=file_path)],
                matched_file_paths=[file_path],
                total_files=1,
                total_matches=1,
                routing_backend="StubBackend",
                routing_reason="stub",
                fallback_reason=f"Triton client unavailable: {poison}",
            )

    with monkeypatch.context() as m:
        m.setattr(mcp_server, "Pipeline", lambda config=None: _StubPipeline(_DirectPoisonBackend()))
        for raw_json in (
            mcp_server.tg_search("ERROR", str(tmp_path), structured_json=True),
            mcp_server.tg_query(
                action="text", pattern="ERROR", path=str(tmp_path), structured_json=True
            ),
        ):
            assert "service-account.json" not in raw_json
            assert "poison" not in raw_json
            payload = json.loads(raw_json)
            assert payload["routing"]["fallback_reason"] == "Triton client unavailable"

        for plain in (
            mcp_server.tg_search("ERROR", str(tmp_path), structured_json=False),
            mcp_server.tg_query(
                action="text", pattern="ERROR", path=str(tmp_path), structured_json=False
            ),
        ):
            assert "service-account.json" not in plain
            assert "poison" not in plain
            assert "fallback_reason=Triton client unavailable" in plain


def test_c3_b4_r2_tg_search_citations_remaps_undecodable_incomplete_reason_and_snapshot_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.stringzilla_backend import StringZillaBackend
    from tensor_grep.cli.mcp_ruleset_snapshot import _ConfinedMcpSnapshot
    from tensor_grep.cli.mcp_snapshot_support import remap_mcp_snapshot_citations

    (tmp_path / "good.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "bad.bin").write_bytes(b"\x80\xff\xfe\n")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    class _StringZillaPipeline:
        def __init__(self, config=None) -> None:
            self.selected_backend_name = "StringZillaBackend"
            self.selected_backend_reason = "stringzilla_fixed_strings"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None

        def get_backend(self):
            return StringZillaBackend()

    monkeypatch.setattr(mcp_server, "Pipeline", _StringZillaPipeline)
    raw = mcp_server.tg_search("needle", str(tmp_path), fixed_strings=True, citations=True)
    assert "tensor-grep-mcp-scan-" not in raw, raw

    payload = json.loads(raw)
    assert set(payload) == {
        "version",
        "citations",
        "result_incomplete",
        "incomplete_reason",
        "omitted",
    }
    assert payload["result_incomplete"] is True
    assert payload["citations"] == [{"path": "good.txt", "start_line": 1, "end_line": 1}]
    assert "bad.bin" in payload["incomplete_reason"]
    assert str(tmp_path / "bad.bin") in payload["incomplete_reason"]

    # Direct snapshot path remapping in remap_mcp_snapshot_citations (mixed-case on Windows,
    # exact-case on POSIX case-sensitive filesystems matching _remap_embedded_snapshot_paths).
    snap_dir = tmp_path / "tensor-grep-mcp-scan-abc123"
    pub_dir = tmp_path / "public_repo"
    snapshot = _ConfinedMcpSnapshot(
        scan_path=snap_dir,
        path_map={
            str(snap_dir / "good.txt"): str(pub_dir / "good.txt"),
            str(snap_dir / "bad.bin"): str(pub_dir / "bad.bin"),
        },
        is_directory=True,
    )
    import os

    if os.name == "nt":
        embedded_reason = (
            f"{str(snap_dir / 'bad.bin').upper()} is not valid UTF-8 text; "
            f"root={str(snap_dir).swapcase()}"
        )
    else:
        embedded_reason = f"{snap_dir / 'bad.bin'} is not valid UTF-8 text; root={snap_dir}"
    remapped = remap_mcp_snapshot_citations(
        {
            "version": 1,
            "citations": [{"path": "good.txt", "start_line": 1, "end_line": 1}],
            "result_incomplete": True,
            "incomplete_reason": embedded_reason,
            "omitted": 0,
        },
        snapshot,
    )
    assert "tensor-grep-mcp-scan-" not in json.dumps(remapped).lower()
    assert str(pub_dir / "bad.bin") in str(remapped["incomplete_reason"])
    assert str(pub_dir) in str(remapped["incomplete_reason"])


def test_c3_b4_r3_tg_ast_search_allows_eof_comments_and_controls_without_trailing_newline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    nonempty_dir = tmp_path / "nonempty"
    nonempty_dir.mkdir()
    (nonempty_dir / "sample.py").write_text(
        'def alpha():\n    return "escaped \\" ; not comment"\n', encoding="utf-8"
    )

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert AstBackend().is_available() is True
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend.is_available",
        lambda self: False,
    )

    patterns = [
        ("(identifier) ; $A is only a comment", True),
        ('(string) @s (#eq? @s "escaped \\" ; not comment")', False),
        (
            "(function_definition\n  ; $A comment\n  name: (identifier) @n) ; trailing $B",
            True,
        ),
    ]
    for pattern, expect_match in patterns:
        assert (
            AstBackend().validate_query(pattern, SearchConfig(ast=True, lang="python")) is None
        ), pattern

        empty_payload = json.loads(
            mcp_server.tg_ast_search(pattern, "python", str(empty_dir), structured_json=True)
        )
        assert "error" not in empty_payload, (pattern, empty_payload)
        assert empty_payload["total_matches"] == 0
        assert empty_payload["result_incomplete"] is False

        nonempty_payload = json.loads(
            mcp_server.tg_ast_search(pattern, "python", str(nonempty_dir), structured_json=True)
        )
        assert "error" not in nonempty_payload, (pattern, nonempty_payload)
        assert nonempty_payload["routing"]["backend"] == "AstBackend"
        if expect_match:
            assert nonempty_payload["total_matches"] >= 1, (pattern, nonempty_payload)


def test_c3_b4_r3_cybert_validate_logits_exception_branches_do_not_leak_raw_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import sys
    from types import ModuleType

    import numpy as np

    from tensor_grep.backends import cybert_backend
    from tensor_grep.backends.cybert_backend import CybertBackend, _validate_cybert_logits

    secret = "tenant alpha credential sk_live_123456789"
    log_file = tmp_path / "app.log"
    log_file.write_text("ERROR failure\n", encoding="utf-8")

    class _ArrayBoom:
        def __array__(self, *_args, **_kwargs):
            raise ValueError(secret)

    # 1. Direct _validate_cybert_logits array-conversion failure
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=cybert_backend.__name__):
        arr, reason = _validate_cybert_logits(_ArrayBoom(), expected_rows=1, expected_labels=3)
    assert arr is None
    assert reason == "CyBERT model returned invalid logits (ValueError)"
    assert "tenant alpha" not in reason
    assert "sk_live_123456789" not in reason
    assert "tenant alpha" in caplog.text
    assert "sk_live_123456789" in caplog.text

    # 2. Direct _validate_cybert_logits structured dtype guard
    structured = np.array(
        [[(0.1,), (0.2,), (0.7,)]],
        dtype=[("sk_live_123456789", "f8")],
    )
    arr_struct, reason_struct = _validate_cybert_logits(
        structured, expected_rows=1, expected_labels=3
    )
    assert arr_struct is None
    assert reason_struct == "CyBERT model returned non-real numeric logits dtype"
    assert "sk_live_123456789" not in reason_struct

    # 3. Direct _validate_cybert_logits numeric-validation failure
    with monkeypatch.context() as m:
        caplog.clear()
        m.setattr(
            np,
            "isfinite",
            lambda _arr: (_ for _ in ()).throw(TypeError(secret)),
        )
        with caplog.at_level(logging.WARNING, logger=cybert_backend.__name__):
            arr_num, reason_num = _validate_cybert_logits(
                np.array([[0.1, 0.8, 0.1]]), expected_rows=1, expected_labels=3
            )
    assert arr_num is None
    assert reason_num == "CyBERT model returned non-numeric logits (TypeError)"
    assert "tenant alpha" not in reason_num
    assert "sk_live_123456789" not in reason_num
    assert "tenant alpha" in caplog.text
    assert "sk_live_123456789" in caplog.text

    # 4. End-to-end via CybertBackend.classify_with_metadata() and CybertBackend.search()
    fake_triton_pkg = ModuleType("tritonclient")
    fake_triton_http = ModuleType("tritonclient.http")

    class _FakeInferInput:
        def __init__(self, name, shape, dtype) -> None:
            self.name = name
            self.shape = shape
            self.dtype = dtype

        def set_data_from_numpy(self, arr_in) -> None:
            self.arr = arr_in

    class _FakeInferResult:
        def __init__(self, logits) -> None:
            self._logits = logits

        def as_numpy(self, _name: str):
            return self._logits

    class _FakeClient:
        def __init__(self, logits) -> None:
            self._logits = logits

        def infer(self, **_kwargs):
            return _FakeInferResult(self._logits)

    fake_triton_http.InferInput = _FakeInferInput  # type: ignore[attr-defined]
    fake_triton_pkg.http = fake_triton_http  # type: ignore[attr-defined]

    backend = CybertBackend()

    # 4a. __array__ raises ValueError(secret)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "tritonclient", fake_triton_pkg)
        m.setitem(sys.modules, "tritonclient.http", fake_triton_http)
        m.setattr(
            cybert_backend,
            "_create_triton_http_client",
            lambda _url: _FakeClient(_ArrayBoom()),
        )
        m.setattr(cybert_backend, "_triton_model_ready", lambda _c, _m: True)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=cybert_backend.__name__):
            _res, meta = backend.classify_with_metadata(["ERROR failure"])
            search_res = backend.search(str(log_file), "ERROR")
        assert meta["fallback_reason"] == "CyBERT model returned invalid logits (ValueError)"
        assert search_res.fallback_reason == "CyBERT model returned invalid logits (ValueError)"
        assert "tenant alpha" not in meta["fallback_reason"]
        assert "sk_live_123456789" not in meta["fallback_reason"]
        assert "tenant alpha" not in (search_res.fallback_reason or "")
        assert "sk_live_123456789" not in (search_res.fallback_reason or "")
        assert "tenant alpha" in caplog.text
        assert "sk_live_123456789" in caplog.text

    # 4b. np.isfinite raises TypeError(secret)
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "tritonclient", fake_triton_pkg)
        m.setitem(sys.modules, "tritonclient.http", fake_triton_http)
        m.setattr(
            cybert_backend,
            "_create_triton_http_client",
            lambda _url: _FakeClient(np.array([[0.1, 0.8, 0.1]])),
        )
        m.setattr(cybert_backend, "_triton_model_ready", lambda _c, _m: True)
        m.setattr(
            np,
            "isfinite",
            lambda _arr: (_ for _ in ()).throw(TypeError(secret)),
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=cybert_backend.__name__):
            _res, meta = backend.classify_with_metadata(["ERROR failure"])
            search_res = backend.search(str(log_file), "ERROR")
        assert meta["fallback_reason"] == "CyBERT model returned non-numeric logits (TypeError)"
        assert search_res.fallback_reason == "CyBERT model returned non-numeric logits (TypeError)"
        assert "tenant alpha" not in meta["fallback_reason"]
        assert "sk_live_123456789" not in meta["fallback_reason"]
        assert "tenant alpha" not in (search_res.fallback_reason or "")
        assert "sk_live_123456789" not in (search_res.fallback_reason or "")
        assert "tenant alpha" in caplog.text
        assert "sk_live_123456789" in caplog.text


def test_c3_b4_r3_sanitize_mcp_fallback_reason_fail_closed_allowlist_and_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli.mcp_arg_validation import sanitize_mcp_fallback_reason

    sample = tmp_path / "app.log"
    sample.write_text("ERROR needle\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    generic = "backend fallback occurred (see server logs for detail)"

    # 1. Fail-closed on marker-free credential; strip untrusted path/credential from CPU-fallback shapes
    assert sanitize_mcp_fallback_reason("tenant alpha credential sk_live_123456789") == generic
    for poisoned_cpu_reason in (
        "native backend failed on tenant alpha credential sk_live_123456789 "
        "(RuntimeError); retried on the CPU backend",
        r"native backend failed on C:\outside\secret.txt "
        "(RuntimeError); retried on the CPU backend",
    ):
        sanitized_cpu = sanitize_mcp_fallback_reason(poisoned_cpu_reason)
        assert sanitized_cpu == "native backend failed (RuntimeError); retried on the CPU backend"
        assert "sk_live_123456789" not in sanitized_cpu
        assert "tenant alpha" not in sanitized_cpu
        assert "outside" not in sanitized_cpu
        assert "secret.txt" not in sanitized_cpu

    # 2. Documented safe producer strings are preserved verbatim
    safe_reasons = [
        "NLP classification backend (cybert) is unavailable; served this query with the standard search backend instead",
        "GPU backend unavailable (experimental); running on CPU. Reason: no routable GPU chunk plan returned (CUDA device enumeration failed or CUDA is unavailable).",
        "GPU backend unavailable (experimental); running on CPU. Reason: neither cuDF nor Torch GPU backend was available.",
        "GPU backend unavailable (experimental); running on CPU. Reason: Torch backend import failed.",
        "CyBERT runtime dependencies are not installed",
        "Triton model is not ready",
        "CyBERT provider unavailable",
        "CyBERT model returned None logits",
        "CyBERT model returned invalid logits",
        "CyBERT model returned non-finite logits",
        "CyBERT model returned non-numeric logits",
        "CyBERT model returned non-real numeric logits dtype",
        "backend fallback occurred (see server logs for detail)",
        "Triton client unavailable (RuntimeError)",
        "CyBERT tokenization failed (ValueError)",
        "CyBERT inference failed (OSError)",
        "CyBERT model returned invalid logits (ValueError)",
        "CyBERT model returned non-numeric logits (TypeError)",
        "native ripgrep passthrough failed (RuntimeError); limit/sort flags may not be honored by the Python fallback",
    ]
    for reason in safe_reasons:
        assert sanitize_mcp_fallback_reason(reason) == reason
    assert (
        sanitize_mcp_fallback_reason(
            f"native backend failed on {sample} (BackendExecutionError); retried on the CPU backend"
        )
        == "native backend failed (BackendExecutionError); retried on the CPU backend"
    )

    for raw_reason, expected_reason in (
        (
            "CyBERT model returned 1D logits; expected 2D array",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned 2 rows for 3 input lines",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned 4 classes but 3 labels are configured",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned non-real numeric logits dtype object",
            "CyBERT model returned non-real numeric logits dtype",
        ),
    ):
        assert sanitize_mcp_fallback_reason(raw_reason) == expected_reason

    # 3. End-to-end MCP wire regression for tg_search and tg_query(action="text")
    class _MarkerFreePoisonBackend:
        def search(self, file_path: str, _pattern: str, config=None) -> SearchResult:
            return SearchResult(
                matches=[MatchLine(line_number=1, text="ERROR needle", file=file_path)],
                matched_file_paths=[file_path],
                total_files=1,
                total_matches=1,
                routing_backend="StubBackend",
                routing_reason="stub",
                fallback_reason="tenant alpha credential sk_live_123456789",
            )

    class _StubPipeline:
        def __init__(self, config=None) -> None:
            self.selected_backend_name = "StubBackend"
            self.selected_backend_reason = "stub"
            self.selected_gpu_device_ids: list[int] = []
            self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
            self.fallback_reason = None

        def get_backend(self):
            return _MarkerFreePoisonBackend()

    monkeypatch.setattr(mcp_server, "Pipeline", _StubPipeline)

    for raw_json in (
        mcp_server.tg_search("ERROR", str(tmp_path), structured_json=True),
        mcp_server.tg_query(
            action="text", pattern="ERROR", path=str(tmp_path), structured_json=True
        ),
    ):
        assert "tenant alpha" not in raw_json
        assert "sk_live_123456789" not in raw_json
        payload = json.loads(raw_json)
        assert payload["routing"]["fallback_reason"] == generic

    for plain in (
        mcp_server.tg_search("ERROR", str(tmp_path), structured_json=False),
        mcp_server.tg_query(
            action="text", pattern="ERROR", path=str(tmp_path), structured_json=False
        ),
    ):
        assert "tenant alpha" not in plain
        assert "sk_live_123456789" not in plain
        assert f"fallback_reason={generic}" in plain


def test_c3_b4_r4_sanitize_mcp_fallback_reason_strips_untrusted_captures_and_canonicalizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli.mcp_arg_validation import sanitize_mcp_fallback_reason

    confined_file = tmp_path / "app.log"
    confined_file.write_text("ERROR needle\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    bypass_cases = [
        ("CyBERT inference failed (sk_live_123456789)", "CyBERT inference failed"),
        ("Triton client unavailable (sk_live_123456789)", "Triton client unavailable"),
        ("CyBERT tokenization failed (sk_live_123456789)", "CyBERT tokenization failed"),
        (
            "CyBERT model returned invalid logits (sk_live_123456789)",
            "CyBERT model returned invalid logits",
        ),
        (
            "CyBERT model returned non-numeric logits (sk_live_123456789)",
            "CyBERT model returned non-numeric logits",
        ),
        (
            "CyBERT model returned 123456789 rows for 1 input lines",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned 999999999D logits; expected 2D array",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned 123456789 classes but 3 labels are configured",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned non-real numeric logits dtype sk_live_123456789",
            "CyBERT model returned non-real numeric logits dtype",
        ),
        (
            "native ripgrep passthrough failed (sk_live_123456789); "
            "limit/sort flags may not be honored by the Python fallback",
            "native ripgrep passthrough failed; "
            "limit/sort flags may not be honored by the Python fallback",
        ),
        (
            "native ripgrep passthrough failed (sk_live_123456789: raw detail); "
            "limit/sort flags may not be honored by the Python fallback",
            "native ripgrep passthrough failed; "
            "limit/sort flags may not be honored by the Python fallback",
        ),
        (
            f"native backend failed on {confined_file} (sk_live_123456789); "
            "retried on the CPU backend",
            "native backend failed; retried on the CPU backend",
        ),
        (
            f"native backend failed on {tmp_path / 'sk_live_123456789'} (RuntimeError); "
            "retried on the CPU backend",
            "native backend failed (RuntimeError); retried on the CPU backend",
        ),
        (
            "native backend failed on tenant alpha credential sk_live_123456789 "
            "(RuntimeError); retried on the CPU backend",
            "native backend failed (RuntimeError); retried on the CPU backend",
        ),
        (
            r"native backend failed on C:\outside\secret.txt "
            "(RuntimeError); retried on the CPU backend",
            "native backend failed (RuntimeError); retried on the CPU backend",
        ),
    ]
    for raw_reason, expected in bypass_cases:
        sanitized = sanitize_mcp_fallback_reason(raw_reason)
        assert sanitized == expected
        assert sanitized is not None
        assert "sk_live_123456789" not in sanitized
        assert "123456789" not in sanitized
        assert "999999999" not in sanitized
        assert "raw detail" not in sanitized
        assert str(tmp_path) not in sanitized
        assert "tenant alpha" not in sanitized
        assert "outside" not in sanitized
        assert "secret.txt" not in sanitized

    # Positive controls: trusted exception classes reconstruct cleanly
    trusted_cases = [
        ("CyBERT inference failed (RuntimeError)", "CyBERT inference failed (RuntimeError)"),
        ("Triton client unavailable (RuntimeError)", "Triton client unavailable (RuntimeError)"),
        ("CyBERT tokenization failed (ValueError)", "CyBERT tokenization failed (ValueError)"),
        (
            "CyBERT model returned invalid logits (ValueError)",
            "CyBERT model returned invalid logits (ValueError)",
        ),
        (
            "CyBERT model returned non-numeric logits (TypeError)",
            "CyBERT model returned non-numeric logits (TypeError)",
        ),
        (
            "native ripgrep passthrough failed (RuntimeError); "
            "limit/sort flags may not be honored by the Python fallback",
            "native ripgrep passthrough failed (RuntimeError); "
            "limit/sort flags may not be honored by the Python fallback",
        ),
        (
            "native ripgrep passthrough failed (RuntimeError: raw detail); "
            "limit/sort flags may not be honored by the Python fallback",
            "native ripgrep passthrough failed (RuntimeError); "
            "limit/sort flags may not be honored by the Python fallback",
        ),
        (
            f"native backend failed on {confined_file} (BackendExecutionError); "
            "retried on the CPU backend",
            "native backend failed (BackendExecutionError); retried on the CPU backend",
        ),
    ]
    for raw_reason, expected in trusted_cases:
        assert sanitize_mcp_fallback_reason(raw_reason) == expected

    # Traversal-bearing path in CPU-fallback reason must also strip the path completely
    traversal_path = f"{tmp_path}/../{tmp_path.name}/app.log"
    sanitized_traversal = sanitize_mcp_fallback_reason(
        f"native backend failed on {traversal_path} (RuntimeError); retried on the CPU backend"
    )
    assert sanitized_traversal == "native backend failed (RuntimeError); retried on the CPU backend"
    assert ".." not in sanitized_traversal
    assert str(tmp_path) not in sanitized_traversal


def test_c3_b4_r4_mcp_wire_strips_allowlist_shaped_fallback_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    confined_file = tmp_path / "app.log"
    confined_file.write_text("ERROR needle\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    wire_cases = [
        (
            "CyBERT inference failed (sk_live_123456789)",
            "CyBERT inference failed",
        ),
        (
            "CyBERT model returned 123456789 rows for 1 input lines",
            "CyBERT model returned invalid logits shape",
        ),
        (
            "CyBERT model returned non-real numeric logits dtype sk_live_123456789",
            "CyBERT model returned non-real numeric logits dtype",
        ),
        (
            f"native backend failed on {confined_file} (sk_live_123456789); "
            "retried on the CPU backend",
            "native backend failed; retried on the CPU backend",
        ),
        (
            f"native backend failed on {tmp_path / 'sk_live_123456789'} (RuntimeError); "
            "retried on the CPU backend",
            "native backend failed (RuntimeError); retried on the CPU backend",
        ),
    ]

    for raw_reason, expected_reason in wire_cases:

        class _BypassBackend:
            def __init__(self, reason: str = raw_reason) -> None:
                self._reason = reason

            def search(self, file_path: str, _pattern: str, config=None) -> SearchResult:
                return SearchResult(
                    matches=[MatchLine(line_number=1, text="ERROR needle", file=file_path)],
                    matched_file_paths=[file_path],
                    total_files=1,
                    total_matches=1,
                    routing_backend="StubBackend",
                    routing_reason="stub",
                    fallback_reason=self._reason,
                )

        class _StubPipeline:
            def __init__(self, config=None) -> None:
                self.selected_backend_name = "StubBackend"
                self.selected_backend_reason = "stub"
                self.selected_gpu_device_ids: list[int] = []
                self.selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
                self.fallback_reason = None

            def get_backend(self):
                return _BypassBackend()

        with monkeypatch.context() as m:
            m.setattr(mcp_server, "Pipeline", _StubPipeline)

            for raw_json in (
                mcp_server.tg_search("ERROR", str(tmp_path), structured_json=True),
                mcp_server.tg_query(
                    action="text", pattern="ERROR", path=str(tmp_path), structured_json=True
                ),
            ):
                assert "sk_live_123456789" not in raw_json
                assert "123456789" not in raw_json
                payload = json.loads(raw_json)
                assert payload["routing"]["fallback_reason"] == expected_reason

            for plain in (
                mcp_server.tg_search("ERROR", str(tmp_path), structured_json=False),
                mcp_server.tg_query(
                    action="text", pattern="ERROR", path=str(tmp_path), structured_json=False
                ),
            ):
                assert "sk_live_123456789" not in plain
                assert "123456789" not in plain
                assert f"fallback_reason={expected_reason}" in plain
