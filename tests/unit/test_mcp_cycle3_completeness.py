"""Cycle 3 completeness regression tests for MCP AST routing and fallback disclosure (C3-F13 / C3-F15)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tensor_grep.backends.ast_backend import AstBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.cli import mcp_search_bounds, mcp_server
from tensor_grep.cli.mcp.query import _merge_runtime_routing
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
            raise BackendExecutionError("native panic")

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
        assert "BackendExecutionError" in reason
        assert "CPU backend" in reason
        assert str(file_a) in reason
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
        assert "fallback_reason=" in routing_line
        assert "CPU backend" in routing_line
        assert str(file_a) in routing_line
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
