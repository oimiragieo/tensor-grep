"""MCP search / AST search / devices / classify / scan-limit contracts."""

import json
import shutil
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.core.hardware.device_detect import DeviceInfo
from tensor_grep.core.hardware.device_inventory import DeviceInventory
from tensor_grep.core.result import MatchLine, SearchResult
from tests.unit.test_mcp_server_shared import (
    _StubScanner,
    _tg_search_rank_fixture,
    _tg_search_scan_limit_payload,
)


@pytest.fixture(autouse=True)
def _private_mcp_scan_corpus(tmp_path, monkeypatch):
    """Keep snapshot-backed tests small while retaining their mocked walker filenames."""
    monkeypatch.chdir(tmp_path)
    for name in ("a.log", "b.log", "c.log", "a.py", "b.py"):
        (tmp_path / name).write_text("ERROR here\ninvoice = 1\n", encoding="utf-8")


def test_tg_ast_search_accepts_ast_wrapper_backend():
    import tempfile
    from pathlib import Path

    from tensor_grep.cli import mcp_server
    from tensor_grep.core.result import SearchResult

    fake_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with tempfile.TemporaryDirectory() as temporary:
        with (
            patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
            patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        ):
            original_cwd = Path.cwd()
            import os

            os.chdir(temporary)
            pipeline = mock_pipeline.return_value
            pipeline.get_backend.return_value = fake_backend
            pipeline.selected_backend_name = "AstGrepWrapperBackend"
            pipeline.selected_backend_reason = "ast_grep_json"
            pipeline.selected_gpu_device_ids = []
            pipeline.selected_gpu_chunk_plan_mb = []
            mock_scanner.return_value.scan_truncated = False
            mock_scanner.return_value.walk.return_value = []

            try:
                out = mcp_server.tg_ast_search("def $A():", "python", ".", structured_json=False)
            finally:
                os.chdir(original_cwd)

    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path before
    # being echoed back, so only the message PREFIX (not the exact trailing path) is stable.
    assert out.startswith("No AST matches found for pattern in ")
    assert "Routing: backend=" in out


def test_tg_search_includes_routing_summary_in_non_empty_output():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        total_files=1,
        total_matches=1,
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "CuDFBackend"
        pipeline.selected_backend_reason = "gpu_explicit_ids_cudf"
        pipeline.selected_gpu_device_ids = [7, 3]
        pipeline.selected_gpu_chunk_plan_mb = [(7, 256), (3, 512)]
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".")

    payload = json.loads(out)
    assert payload["total_matches"] == 1, payload
    assert payload["total_files"] == 1
    routing = payload["routing"]
    assert routing["backend"] == "CuDFBackend"
    assert routing["reason"] == "gpu_explicit_ids_cudf"
    assert routing["gpu_device_ids"] == [7, 3]
    assert routing["gpu_chunk_plan_mb"] == [[7, 256], [3, 512]]
    assert routing["distributed"] is True
    assert routing["workers"] == 2


def test_tg_search_context_rows_do_not_inflate_header_count():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(
        matches=[
            MatchLine(line_number=1, text="before", file="a.log"),
            MatchLine(line_number=2, text="ERROR here", file="a.log"),
            MatchLine(line_number=3, text="after", file="a.log"),
        ],
        matched_file_paths=["a.log"],
        match_counts_by_file={"a.log": 1},
        total_files=1,
        total_matches=1,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "rg_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".", context=1)

    payload = json.loads(out)
    # total_matches counts actual matches, not context rows
    assert payload["total_matches"] == 1
    assert payload["total_files"] == 1
    # rendered_match_count includes context rows (3 total lines)
    assert payload["rendered_match_count"] == 3
    line_numbers = [m["line_number"] for m in payload["matches"]]
    assert line_numbers == [1, 2, 3]
    texts = [m["text"] for m in payload["matches"]]
    assert texts == ["before", "ERROR here", "after"]


def test_tg_search_accepts_query_alias_and_bounds_text_output():
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    backend = RipgrepBackend()
    backend.search = MagicMock(
        return_value=SearchResult(
            matches=[
                MatchLine(line_number=1, text="ERROR one", file="a.log"),
                MatchLine(line_number=2, text="ERROR two", file="a.log"),
                MatchLine(line_number=3, text="ERROR three", file="a.log"),
                MatchLine(line_number=1, text="ERROR four", file="b.log"),
            ],
            matched_file_paths=["a.log", "b.log"],
            total_files=2,
            total_matches=4,
        )
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "RustCoreBackend"
        pipeline.selected_backend_reason = "native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search(
            pattern=None,
            query="ERROR",
            path=".",
            max_files=1,
            max_results=2,
        )

    backend.search.assert_called_once()
    assert backend.search.call_args.args[1] == "ERROR"
    payload = json.loads(out)
    assert payload["total_matches"] == 4
    assert payload["total_files"] == 2
    # bounded to 2 results across 1 file
    assert payload["rendered_match_count"] == 2
    assert payload["rendered_file_count"] == 1
    assert payload["truncated"] is True
    assert payload["omitted_matches"] == 2
    assert payload["omitted_files"] == 1
    rendered_files = {m["file"] for m in payload["matches"]}
    assert "a.log" in rendered_files
    assert "b.log" not in rendered_files
    rendered_texts = [m["text"] for m in payload["matches"]]
    assert "ERROR one" in rendered_texts
    assert "ERROR two" in rendered_texts
    assert "ERROR three" not in rendered_texts


def test_tg_search_can_return_bounded_structured_json():
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    backend = RipgrepBackend()
    backend.search = MagicMock(
        return_value=SearchResult(
            matches=[
                MatchLine(line_number=1, text="ERROR one", file="a.log"),
                MatchLine(line_number=2, text="ERROR two", file="a.log"),
                MatchLine(line_number=1, text="ERROR three", file="b.log"),
            ],
            matched_file_paths=["a.log", "b.log"],
            total_files=2,
            total_matches=3,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        )
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "rg_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search(
            "ERROR",
            ".",
            max_files=1,
            max_results=2,
            structured_json=True,
        )

    payload = json.loads(out)
    assert payload["pattern"] == "ERROR"
    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path.
    assert payload["path"] == str(Path.cwd().resolve())
    assert payload["total_matches"] == 3
    assert payload["total_files"] == 2
    assert payload["rendered_match_count"] == 2
    assert payload["rendered_file_count"] == 1
    assert payload["truncated"] is True
    assert payload["omitted_matches"] == 1
    assert payload["omitted_files"] == 1
    assert payload["matches"] == [
        {"file": "a.log", "line_number": 1, "text": "ERROR one"},
        {"file": "a.log", "line_number": 2, "text": "ERROR two"},
    ]
    assert payload["routing"]["backend"] == "RipgrepBackend"


def test_tg_search_snapshots_before_single_aggregate_ripgrep_search():
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    backend = RipgrepBackend()
    backend.search = MagicMock(
        return_value=SearchResult(
            matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
            matched_file_paths=["a.log"],
            match_counts_by_file={"a.log": 1},
            total_files=1,
            total_matches=1,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        )
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "rg_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".")

    backend.search.assert_called_once()
    # Path-based backends receive only private snapshot paths; the result is remapped afterward.
    assert "tensor-grep-mcp-scan-" in backend.search.call_args.args[0]
    assert backend.search.call_args.args[0] != str(Path.cwd().resolve())
    assert backend.search.call_args.args[1] == "ERROR"
    payload = json.loads(out)
    assert payload["total_matches"] == 1
    assert payload["total_files"] == 1
    assert payload["routing"]["backend"] == "RipgrepBackend"
    assert payload["routing"]["reason"] == "rg_json"


def test_tg_search_should_report_runtime_routing_override_when_backend_falls_back():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        total_files=1,
        total_matches=1,
        routing_backend="CPUBackend",
        routing_reason="torch_regex_cpu_fallback",
        routing_gpu_device_ids=[],
        routing_gpu_chunk_plan_mb=[],
        routing_distributed=False,
        routing_worker_count=1,
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_explicit_ids_torch"
        pipeline.selected_gpu_device_ids = [7, 3]
        pipeline.selected_gpu_chunk_plan_mb = [(7, 256), (3, 512)]
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR.*timeout", ".")

    payload = json.loads(out)
    routing = payload["routing"]
    assert routing["backend"] == "CPUBackend"
    assert routing["reason"] == "torch_regex_cpu_fallback"
    assert routing["gpu_device_ids"] == []
    assert routing["gpu_chunk_plan_mb"] == []
    assert routing["distributed"] is False
    assert routing["workers"] == 1


def test_tg_search_should_prefer_runtime_single_worker_gpu_metadata_over_selected_plan():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        total_files=1,
        total_matches=1,
        routing_backend="CuDFBackend",
        routing_reason="cudf_chunked_single_worker_plan",
        routing_gpu_device_ids=[3],
        routing_gpu_chunk_plan_mb=[(3, 1)],
        routing_distributed=False,
        routing_worker_count=1,
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "CuDFBackend"
        pipeline.selected_backend_reason = "gpu_explicit_ids_cudf"
        pipeline.selected_gpu_device_ids = [7, 3]
        pipeline.selected_gpu_chunk_plan_mb = [(7, 256), (3, 512)]
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".")

    payload = json.loads(out)
    routing = payload["routing"]
    assert routing["backend"] == "CuDFBackend"
    assert routing["reason"] == "cudf_chunked_single_worker_plan"
    assert routing["gpu_device_ids"] == [3]
    assert routing["gpu_chunk_plan_mb"] == [[3, 1]]
    assert routing["distributed"] is False
    assert routing["workers"] == 1


def test_tg_search_count_matches_should_respect_total_files_without_materialized_matches():
    # M10: `structured_json` defaults True everywhere else on this tool; the plain-text count
    # summary asserted here now requires explicitly opting OUT via `structured_json=False`.
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.side_effect = [
        SearchResult(matches=[], total_files=1, total_matches=3),
        SearchResult(matches=[], total_files=0, total_matches=0),
    ]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "RustCoreBackend"
        pipeline.selected_backend_reason = "rust_count"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log", "b.log"]

        out = mcp_server.tg_search("ERROR", ".", count_matches=True, structured_json=False)

    # round-8 (audit #95): path="." is now confined+resolved to an absolute cwd path, so only
    # the message PREFIX (not the exact trailing path) is stable.
    assert out.startswith("Found a total of 3 matches across 1 files in ")
    assert "Routing: backend=RustCoreBackend reason=rust_count" in out
    assert "gpu_device_ids=[]" in out
    assert "gpu_chunk_plan_mb=[]" in out
    assert "distributed=False" in out
    assert "workers=0" in out


def test_tg_search_count_matches_sets_truncated_when_max_repo_files_caps_the_scan():
    """Codex Sol delta-verification audit 2026-09-06 CRITICAL finding: hitting max_repo_files
    sets scan_capped=True (surfaced only as nested scan_limit.possibly_truncated) but never
    sets all_results.result_incomplete, and unlike the is_empty branch a few lines up (which
    stamps a top-level `truncated` field from the same scan_limit_payload value), the
    count_matches branch omitted that field entirely -- so a genuinely capped count-mode scan
    reported unified_incomplete_envelope's incomplete.status=False. Fix: count_payload must
    carry the same top-level `truncated` field the is_empty branch already does."""
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.side_effect = [
        SearchResult(matches=[], total_files=1, total_matches=3),
        SearchResult(matches=[], total_files=1, total_matches=2),
    ]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "RustCoreBackend"
        pipeline.selected_backend_reason = "rust_count"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        # Two files on disk, max_repo_files=1 -- the walk is capped before the second file.
        mock_scanner.return_value.walk.return_value = ["a.log", "b.log"]

        out = mcp_server.tg_search("ERROR", ".", count_matches=True, max_repo_files=1)

    payload = json.loads(out)
    assert payload["scan_limit"]["possibly_truncated"] is True
    assert payload["truncated"] is True, (
        f"count_matches payload missing top-level truncated field: {payload}"
    )


def test_tg_search_count_matches_defaults_to_parseable_structured_json():
    # M10 : `count_matches=True` used to ALWAYS return plain text
    # regardless of `structured_json` (default True) -- a default caller's `json.loads()`
    # would raise. It must now honor the flag like every other branch of this tool.
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.side_effect = [
        SearchResult(matches=[], total_files=1, total_matches=3),
        SearchResult(matches=[], total_files=0, total_matches=0),
    ]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "RustCoreBackend"
        pipeline.selected_backend_reason = "rust_count"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log", "b.log"]

        out = mcp_server.tg_search("ERROR", ".", count_matches=True)

    payload = json.loads(out)  # must not raise
    assert payload["total_matches"] == 3
    assert payload["total_files"] == 1
    assert payload["routing"]["backend"] == "RustCoreBackend"
    assert payload["routing"]["reason"] == "rust_count"


def test_tg_search_should_render_count_only_file_summary_without_materialized_matches():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.side_effect = [
        SearchResult(
            matches=[],
            matched_file_paths=["a.log"],
            match_counts_by_file={"a.log": 3},
            total_files=1,
            total_matches=3,
        ),
        SearchResult(matches=[], total_files=0, total_matches=0),
    ]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "rg_count"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log", "b.log"]

        out = mcp_server.tg_search("ERROR", ".")

    payload = json.loads(out)
    assert payload["total_matches"] == 3
    assert payload["total_files"] == 1
    # count-only result: no materialized match lines rendered
    assert payload["rendered_match_count"] == 0
    assert payload["omitted_matches"] == 3
    assert payload["omitted_files"] == 1
    assert payload["routing"]["backend"] == "RipgrepBackend"
    assert payload["routing"]["reason"] == "rg_count"


def test_tg_ast_search_should_render_count_only_file_summary_without_materialized_matches():
    from tensor_grep.cli import mcp_server

    fake_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
    fake_backend.search.side_effect = [
        SearchResult(
            matches=[],
            matched_file_paths=["a.py"],
            match_counts_by_file={"a.py": 2},
            total_files=1,
            total_matches=2,
        ),
        SearchResult(matches=[], total_files=0, total_matches=0),
    ]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "ast_grep_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.scan_truncated = False
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        out = mcp_server.tg_ast_search("def $A():", "python", ".")

    payload = json.loads(out)
    assert payload["total_matches"] == 2
    assert payload["total_files"] == 1
    # count-only result: no materialized match lines rendered
    assert payload["rendered_match_count"] == 0
    assert payload["omitted_matches"] == 2
    assert payload["omitted_files"] == 1
    assert payload["routing"]["backend"] == "AstGrepWrapperBackend"
    assert payload["routing"]["reason"] == "ast_grep_json"


# --- H3: PR #400 walk-deadline/fallback/broad-root-refusal ported to the MCP walk loops ---


def test_tg_search_backend_execution_error_falls_back_to_cpu_and_keeps_partial_results():
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.cli import mcp_server

    fault = BackendExecutionError("native panic")
    fake_backend = MagicMock()
    fake_backend.search.side_effect = [
        SearchResult(
            matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
            matched_file_paths=["a.log"],
            total_files=1,
            total_matches=1,
        ),
        fault,
    ]
    cpu_fallback_result = SearchResult(
        matches=[MatchLine(line_number=2, text="ERROR too", file="b.log")],
        matched_file_paths=["b.log"],
        total_files=1,
        total_matches=1,
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch(
            "tensor_grep.cli.mcp_server._search_with_cpu_fallback",
            return_value=cpu_fallback_result,
        ) as mock_fallback,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log", "b.log"]

        out = mcp_server.tg_search("ERROR", ".")

    mock_fallback.assert_called_once()
    assert mock_fallback.call_args.args[0] == "b.log"
    assert mock_fallback.call_args.args[3] is fault
    payload = json.loads(out)
    # Both the pre-fault match AND the CPU-fallback's match survive -- a mid-walk fault
    # must never discard results already collected (the pre-fix behavior: the outer
    # `except Exception` swallowed everything).
    assert payload["total_matches"] == 2
    assert {m["file"] for m in payload["matches"]} == {"a.log", "b.log"}


def test_tg_search_walk_deadline_exceeded_preserves_partial_results_and_flags_incomplete():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        matched_file_paths=["a.log"],
        total_files=1,
        total_matches=1,
    )

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch(
            "tensor_grep.cli.mcp_server.native_walk_deadline_exceeded",
            side_effect=[False, True],
        ),
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log", "b.log", "c.log"]

        out = mcp_server.tg_search("ERROR", ".")

    # Only the first file was searched before the (mocked) deadline tripped.
    assert fake_backend.search.call_count == 1
    payload = json.loads(out)
    assert payload["total_matches"] == 1
    assert payload["result_incomplete"] is True
    assert "deadline" in payload["incomplete_reason"]
    assert payload["truncated"] is True


def test_tg_search_refuses_vendored_root_scan_with_actionable_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor" / "dep.py").write_text("x = 1\n", encoding="utf-8")

    fake_backend = MagicMock()  # a generic non-RipgrepBackend double

    with patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline:
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []

        out = mcp_server.tg_search("ERROR", str(tmp_path))

    fake_backend.search.assert_not_called()
    payload = json.loads(out)
    assert payload["error"]["code"] == "broad_scan_refused"
    assert "vendor" in payload["error"]["message"]
    assert payload["result_incomplete"] is True
    assert payload["truncated"] is True


def test_tg_search_refuses_direct_generated_source_root(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    generated_root = tmp_path / ".venv"
    generated_root.mkdir()
    (generated_root / "pyvenv.cfg").write_text("home = python\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    fake_backend = MagicMock()
    with patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline:
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []

        out = mcp_server.tg_search("ERROR", str(generated_root))

    fake_backend.search.assert_not_called()
    payload = json.loads(out)
    assert payload["error"]["code"] == "broad_scan_refused"
    assert ".venv" in payload["error"]["message"]


def test_tg_search_refuses_large_root_scan_for_non_ripgrep_backend():
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    many_files = [f"file_{i}.log" for i in range(2000)]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = many_files

        out = mcp_server.tg_search("ERROR", ".")

    fake_backend.search.assert_not_called()
    payload = json.loads(out)
    assert payload["error"]["code"] == "broad_scan_refused"
    assert "1500" in payload["error"]["message"]


def test_tg_search_refuses_glob_with_default_path_on_large_root():
    """Bug #88 (dogfood v1.54.0): a `glob` filter narrows WHICH files match, it does not
    bound how much of the tree must be walked to find them. The MCP `path` parameter defaults
    to "." at the Python level, indistinguishable from an omitted argument, so `glob` alone
    must not exempt a `path="."` call from the large-root refusal -- otherwise a bare
    `tg_search(pattern=..., glob=...)` MCP call walks/searches an oversized root unbounded,
    the same shape as the CLI's bare `tg search --glob ... PATTERN` hang."""
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    many_files = [f"file_{i}.py" for i in range(2000)]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = many_files

        out = mcp_server.tg_search("ERROR", ".", glob="*.py")

    fake_backend.search.assert_not_called()
    payload = json.loads(out)
    assert payload["error"]["code"] == "broad_scan_refused"
    assert "1500" in payload["error"]["message"]


def test_tg_search_rank_reranks_by_bm25(monkeypatch):
    """audit #95 Part 2: `rank` mirrors main.py's `--rank`/`--bm25` post-processing --
    inserted after _finalize_aggregate_result, before the empty/count/full-result branches
    (main.py's `elif config.rank_bm25 and all_results.matches:` ordering)."""
    from tensor_grep.cli import mcp_server

    fake_backend = _tg_search_rank_fixture()
    reranked = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        matched_file_paths=["a.log"],
        total_files=1,
        total_matches=1,
    )
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch("tensor_grep.core.reranker.rerank_by_bm25", return_value=reranked) as mock_rerank,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".", rank=True)

    mock_rerank.assert_called_once()
    assert mock_rerank.call_args.args[0].total_matches == 1
    assert mock_rerank.call_args.args[1] == "ERROR"
    assert mock_rerank.call_args.args[2] == ["a.log"]
    payload = json.loads(out)
    assert payload["total_matches"] == 1


def test_tg_search_rank_corpus_cap_sets_fallback_reason(tmp_path, monkeypatch):
    """#128d (backlog cluster-1 P0-CORRECTNESS, MED-1): the MCP `rank=True` path funnels through
    the SAME reranker.py chokepoint as the CLI --rank path (cli/main.py:7222-7225 /
    cli/mcp_server.py:4258-4263 both call rerank_by_bm25 unmodified) -- a matched set exceeding
    the total chunk cap must bound chunking AND surface rank_fallback_reason in the MCP JSON
    envelope too. Unlike test_tg_search_rank_reranks_by_bm25 above, rerank_by_bm25 is NOT mocked
    here -- it runs for real (against real tmp_path files) to prove the cap actually applies on
    this call site, not just that the function gets called."""
    from tensor_grep.cli import mcp_server

    monkeypatch.setenv("TG_RANK_CORPUS_CHUNK_CAP", "1")
    monkeypatch.chdir(tmp_path)  # an in-root path so _confine_mcp_path's confinement check passes

    files = []
    for i in range(3):
        f = tmp_path / f"f{i}.py"
        f.write_text(f"def make_invoice_{i}(x):\n    return x\n", encoding="utf-8")
        files.append(str(f))

    def _search_result_for(current_file, *_args, **_kwargs):
        return SearchResult(
            matches=[MatchLine(line_number=1, text="def make_invoice", file=current_file)],
            matched_file_paths=[current_file],
            total_files=1,
            total_matches=1,
        )

    fake_backend = MagicMock()
    fake_backend.search.side_effect = _search_result_for

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = files

        out = mcp_server.tg_search("invoice", str(tmp_path), rank=True)

    payload = json.loads(out)
    assert payload["total_matches"] == 3, f"expected all 3 matches preserved, got: {payload}"
    assert "corpus cap" in payload.get("rank_fallback_reason", "")


def test_tg_search_semantic_applies_hybrid_rerank(monkeypatch):
    from tensor_grep.cli import mcp_server

    fake_backend = _tg_search_rank_fixture()
    reranked = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        matched_file_paths=["a.log"],
        total_files=1,
        total_matches=1,
        rank_fallback_reason=None,
    )
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch(
            "tensor_grep.cli.mcp_server._apply_semantic_rerank", return_value=reranked
        ) as mock_semantic,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".", semantic=True)

    mock_semantic.assert_called_once()
    assert mock_semantic.call_args.args[1] == "ERROR"
    payload = json.loads(out)
    assert payload["total_matches"] == 1


def test_tg_search_semantic_takes_priority_over_rank_when_both_set(monkeypatch):
    """Mirrors main.py's `if config.semantic_rank: ... elif config.rank_bm25:` ordering --
    semantic wins when both flags are requested; the BM25-only path must not also fire."""
    from tensor_grep.cli import mcp_server

    fake_backend = _tg_search_rank_fixture()
    reranked = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        matched_file_paths=["a.log"],
        total_files=1,
        total_matches=1,
    )
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch(
            "tensor_grep.cli.mcp_server._apply_semantic_rerank", return_value=reranked
        ) as mock_semantic,
        patch("tensor_grep.core.reranker.rerank_by_bm25") as mock_bm25,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        mcp_server.tg_search("ERROR", ".", rank=True, semantic=True)

    mock_semantic.assert_called_once()
    mock_bm25.assert_not_called()


def test_tg_search_semantic_backend_execution_error_returns_distinguishable_error(monkeypatch):
    """Must catch BackendExecutionError EXPLICITLY (mirrors main.py's search_command boundary)
    -- a genuine dense-backend fault (corrupt model dir) must surface as a distinguishable
    structured error, not fall through to the generic internal_error catch-all at the bottom
    of tg_search (which would lose the fail-closed signal an agent needs to tell "the backend
    itself broke" apart from "some other internal_error")."""
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.cli import mcp_server

    fake_backend = _tg_search_rank_fixture()
    fault = BackendExecutionError("corrupt dense model directory")

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch("tensor_grep.cli.mcp_server._apply_semantic_rerank", side_effect=fault),
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".", semantic=True)

    payload = json.loads(out)
    assert payload["error"]["code"] == "semantic_backend_error"
    assert payload["error"]["code"] != "internal_error"
    assert "BackendExecutionError" in payload["error"]["message"]
    assert "corrupt dense model directory" not in payload["error"]["message"]


def test_tg_search_semantic_probes_fallback_reason_on_empty_matches(monkeypatch):
    """F16 parity (main.py _set_semantic_rank_fallback_reason): even a 0-match search must
    still probe dense-leg availability so rank_fallback_reason is set whenever the leg is
    unavailable, regardless of match count."""
    from tensor_grep.cli import mcp_server

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch("tensor_grep.cli.mcp_server._set_semantic_rank_fallback_reason") as mock_probe,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        mcp_server.tg_search("NOPE", ".", semantic=True)

    mock_probe.assert_called_once()


def test_tg_search_rank_fallback_reason_surfaces_in_json_payload(monkeypatch):
    from tensor_grep.cli import mcp_server

    fake_backend = _tg_search_rank_fixture()
    reranked = SearchResult(
        matches=[MatchLine(line_number=1, text="ERROR here", file="a.log")],
        matched_file_paths=["a.log"],
        total_files=1,
        total_matches=1,
        rank_fallback_reason="semantic ranking unavailable: the `semantic` extra is not installed",
    )
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch("tensor_grep.cli.mcp_server._apply_semantic_rerank", return_value=reranked),
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "TorchBackend"
        pipeline.selected_backend_reason = "gpu_native"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.log"]

        out = mcp_server.tg_search("ERROR", ".", semantic=True)

    payload = json.loads(out)
    assert payload["rank_fallback_reason"] == (
        "semantic ranking unavailable: the `semantic` extra is not installed"
    )


def test_tg_search_docstring_does_not_oversell_gpu():
    """The docstring previously read 'high-speed GPU or CPU engine', overselling a paused,
    non-default, usually-dormant GPU path (architecture-contract known-weak-point #2: GPU is
    slower than CPU with no promotion-ready path; auto-GPU stays dormant when rg is
    installed). Mirror the CLI's own qualified phrasing ('with GPU acceleration when
    applicable') instead of an unqualified speed claim."""
    from tensor_grep.cli import mcp_server

    doc = mcp_server.tg_search.__doc__ or ""
    assert "high-speed GPU" not in doc
    assert "when applicable" in doc.lower()


def test_tg_ast_search_backend_execution_error_skips_file_and_keeps_partial_results():
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.cli import mcp_server

    fake_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
    fake_backend.search.side_effect = [
        SearchResult(
            matches=[MatchLine(line_number=1, text="def foo(): pass", file="a.py")],
            matched_file_paths=["a.py"],
            total_files=1,
            total_matches=1,
        ),
        BackendExecutionError("ast-grep panic"),
    ]

    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "ast_grep_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.scan_truncated = False
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        out = mcp_server.tg_ast_search("def $A():", "python", ".")

    payload = json.loads(out)
    # The first file's match survives; the faulted file is skipped (never silently
    # swapped to a regex-only CPU backend, which would misinterpret the AST pattern).
    assert payload["total_matches"] == 1
    assert payload["result_incomplete"] is True
    assert "b.py" in payload["incomplete_reason"]


def test_tg_ast_search_returns_structured_unavailable_when_pipeline_construction_raises(
    tmp_path, monkeypatch
):
    """Regression (CI 2026-07-10, PR #484): ``Pipeline(ast=True)`` construction itself raises
    ``ConfigurationError`` when the ast-grep/tree-sitter deps are absent for the pattern (e.g. a
    Linux runner without ast-grep) -- EARLIER than the backend-type check. tg_ast_search must
    fail closed with a STRUCTURED ``unavailable`` error, never let it escape as a raw FastMCP
    ToolError (Backend Fail-Closed Contract). Without the catch, a valid in-root call raised,
    which broke the confinement ratchet's positive (in-root-accepted) probe on Linux CI."""
    from tensor_grep.cli import mcp_server
    from tensor_grep.core.pipeline import ConfigurationError

    monkeypatch.chdir(tmp_path)  # an in-root path so the confinement check passes first
    with patch(
        "tensor_grep.cli.mcp_server.Pipeline",
        side_effect=ConfigurationError(
            "Explicit AST search requires AST dependencies: ast-grep wrapper backend is required"
        ),
    ):
        out = mcp_server.tg_ast_search("def $A():", "python", ".")

    payload = json.loads(out)
    assert payload["error"]["code"] == "unavailable"
    assert "not available" in payload["error"]["message"]


def test_tg_ast_search_fails_closed_for_metavariable_pattern_when_wrapper_unavailable(
    tmp_path, monkeypatch
):
    """Regression (#141 council-correction): unlike the sibling test above (which mocks
    ``Pipeline`` itself), this drives the REAL ``Pipeline`` with a genuine ast-grep metavariable
    pattern (``$NAME``) so the fail-closed refusal is proven end-to-end at the MCP entry path --
    ``Pipeline.__init__``, ``_supports_native_ast_pattern``, and
    ``_raise_explicit_ast_configuration_error`` (core/pipeline.py ~52-60, ~230-233) all run for
    real. Only the backend AVAILABILITY probes are stubbed (same technique as
    tests/unit/test_pipeline.py), with the native AstBackend left AVAILABLE to prove its presence
    never lets a metavariable pattern silently mis-route to it. Note: ``tg_ast_search``'s own
    ``Pipeline(config=config)`` construction (cli/mcp_server.py ~4629) never threads
    ``query_pattern`` into the ``SearchConfig`` it builds, so ``_supports_native_ast_pattern`` is
    unconditionally ``False`` there -- every AST pattern via this MCP tool requires the wrapper at
    this construction step, native ``AstBackend`` is structurally unreachable through it regardless
    of the caller's pattern. ``tg_ast_search`` (cli/mcp_server.py ~4630-4653) must catch the
    resulting ``ConfigurationError`` and return the structured "unavailable" JSON error, never a
    raw exception (Backend Fail-Closed Contract)."""
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)  # an in-root path so the confinement check passes first

    class _StubProbeBackend:
        def is_available(self):
            return True

    class _AvailableAstBackend:
        def is_available(self):
            return True

    class _UnavailableAstGrepWrapperBackend:
        def is_available(self):
            return False

    monkeypatch.setattr("tensor_grep.core.pipeline.RipgrepBackend", _StubProbeBackend)
    monkeypatch.setattr("tensor_grep.core.pipeline.RustCoreBackend", _StubProbeBackend)
    monkeypatch.setattr("tensor_grep.backends.ast_backend.AstBackend", _AvailableAstBackend)
    monkeypatch.setattr(
        "tensor_grep.backends.ast_wrapper_backend.AstGrepWrapperBackend",
        _UnavailableAstGrepWrapperBackend,
    )

    out = mcp_server.tg_ast_search("$NAME", "python", ".")

    payload = json.loads(out)
    assert payload["error"]["code"] == "unavailable"
    assert "not available" in payload["error"]["message"]


def test_tg_ast_search_refuses_vendored_root_scan_with_actionable_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    (tmp_path / "third_party").mkdir()

    fake_backend = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()

    with patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline:
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = fake_backend
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "ast_grep_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []

        out = mcp_server.tg_ast_search("def $A():", "python", str(tmp_path))

    fake_backend.search.assert_not_called()
    payload = json.loads(out)
    assert payload["error"]["code"] == "broad_scan_refused"
    assert payload["lang"] == "python"
    assert "third_party" in payload["error"]["message"]


def test_tg_devices_returns_no_gpu_message_when_empty():
    from tensor_grep.cli import mcp_server

    with patch(
        "tensor_grep.cli.mcp_server.collect_device_inventory",
        return_value=DeviceInventory(
            platform="windows",
            has_gpu=False,
            device_count=0,
            routable_device_ids=[],
            devices=[],
        ),
    ):
        out = mcp_server.tg_devices()

    # default is json_output=True; parse the JSON and assert no-GPU fields
    payload = json.loads(out)
    assert payload["has_gpu"] is False
    assert payload["device_count"] == 0
    assert payload["devices"] == []


def test_tg_devices_can_emit_json_payload():
    import json

    from tensor_grep.cli import mcp_server

    with patch(
        "tensor_grep.cli.mcp_server.collect_device_inventory",
        return_value=DeviceInventory(
            platform="windows",
            has_gpu=True,
            device_count=1,
            routable_device_ids=[7],
            devices=[DeviceInfo(device_id=7, vram_capacity_mb=12288)],
        ),
    ):
        out = mcp_server.tg_devices(json_output=True)

    payload = json.loads(out)
    assert payload["platform"] == "windows"
    assert payload["has_gpu"] is True
    assert payload["device_count"] == 1
    assert payload["devices"] == [{"device_id": 7, "vram_capacity_mb": 12288}]


def test_tg_devices_text_mode_returns_human_inventory_lines():
    from tensor_grep.cli import mcp_server

    with patch(
        "tensor_grep.cli.mcp_server.collect_device_inventory",
        return_value=DeviceInventory(
            platform="windows",
            has_gpu=True,
            device_count=2,
            routable_device_ids=[7, 3],
            devices=[
                DeviceInfo(device_id=7, vram_capacity_mb=12288),
                DeviceInfo(device_id=3, vram_capacity_mb=24576),
            ],
        ),
    ):
        out = mcp_server.tg_devices(json_output=False)

    assert "Detected 2 routable GPU(s):" in out
    assert "- gpu:7 vram_mb=12288" in out
    assert "- gpu:3 vram_mb=24576" in out


def test_tg_classify_logs_defaults_to_local_heuristics(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server

    class _ExplodingBackend:
        def __init__(self) -> None:
            raise AssertionError("MCP classify should not probe CyBERT by default")

    monkeypatch.chdir(tmp_path)  # cwd = the read-path confinement anchor (audit #81 #1)
    log_path = tmp_path / "app.log"
    log_path.write_text("INFO startup ok\nERROR database failed\n", encoding="utf-8")
    monkeypatch.delenv("TENSOR_GREP_CLASSIFY_PROVIDER", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "tensor_grep.backends.cybert_backend",
        types.SimpleNamespace(CybertBackend=_ExplodingBackend),
    )

    out = mcp_server.tg_classify_logs(str(log_path))

    # default is structured_json=True; parse JSON and assert equivalent fields
    payload = json.loads(out)
    assert payload["provider"] == "heuristic"
    assert payload["provider_status"] == "local"
    anomaly_texts = [a["text"] for a in payload["anomalies"]]
    assert any("database failed" in t for t in anomaly_texts)
    anomaly_labels = [a["label"] for a in payload["anomalies"]]
    assert any("error" in lbl.lower() for lbl in anomaly_labels)


def test_tg_repo_map_defaults_to_shared_mcp_repo_scan_limit(tmp_path, monkeypatch):
    """audit #114: tg_repo_map's signature hardcoded `max_repo_files: int | None = 512`
    while every sibling MCP scan tool (tg_symbol_defs, tg_edit_plan, tg_context_pack, etc.)
    defaults to the shared `_DEFAULT_MCP_REPO_SCAN_LIMIT` (2000). The effective-limit calc
    `max_repo_files or DEFAULT_AGENT_REPO_MAP_LIMIT` only reaches 2000 when a caller
    EXPLICITLY passes `None` -- the 512 signature default was truthy, so omitting the param
    (the normal agent-call case) silently capped the scan at 512 instead of 2000. Pin the
    argument actually forwarded to build_repo_map so this cannot regress to a hardcoded
    literal that drifts from the shared constant."""
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    project.mkdir()
    (project / "sample.py").write_text("def add(x, y):\n    return x + y\n", encoding="utf-8")

    seen: dict[str, object] = {}
    real_build_repo_map = mcp_server.build_repo_map

    def _spy_build_repo_map(path, max_repo_files=None, **kwargs):
        seen["max_repo_files"] = max_repo_files
        return real_build_repo_map(path, max_repo_files=max_repo_files, **kwargs)

    monkeypatch.setattr(mcp_server, "build_repo_map", _spy_build_repo_map)

    payload = json.loads(mcp_server.tg_repo_map(str(project)))

    assert seen["max_repo_files"] == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT
    assert payload["scan_limit"]["max_repo_files"] == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT


def test_tg_search_scan_limit_marks_unreadable_cause_as_not_budget_remediable():
    """Task #283: #276 slice 1 widened `scan_truncated` to ALSO mean "hit an unreadable path",
    but this payload is `max_repo_files`-shaped, so a single permission-denied directory used to
    surface as `possibly_truncated` beside a budget number -- the WRONG-KNOB advice #276 exists
    to eliminate on the CLI, recreated on the MCP surface. The cause must be stated, and it must
    say that more budget cannot fix it."""
    scan_limit = _tg_search_scan_limit_payload(
        _StubScanner(truncated=True, cause="unreadable_path", unreadable_count=3)
    )

    assert scan_limit["possibly_truncated"] is True
    assert scan_limit["truncation_cause"] == "unreadable_path"
    assert scan_limit["budget_remediable"] is False
    assert scan_limit["unreadable_path_count"] == 3


def test_tg_search_scan_limit_marks_budget_cap_as_budget_remediable():
    """Control arm. A REAL budget cap must still report itself as budget-remediable -- otherwise
    the test above would pass even if the code blanket-labelled every truncation
    non-remediable, and a check that cannot distinguish the arms is not verification."""
    scan_limit = _tg_search_scan_limit_payload(
        _StubScanner(truncated=True, cause="max-scan-entries")
    )

    assert scan_limit["possibly_truncated"] is True
    assert scan_limit["truncation_cause"] == "scan_limit"
    assert scan_limit["budget_remediable"] is True
    assert "unreadable_path_count" not in scan_limit


def test_tg_search_scan_limit_fails_closed_on_an_unrecognised_truncation_cause():
    """An unknown cause must NOT default to budget-remediable. Guidance about whether a signal
    can be trusted is an allow-list, never a deny-list: a cause this code has never heard of
    must never be answered with "raise the limit"."""
    scan_limit = _tg_search_scan_limit_payload(_StubScanner(truncated=True, cause="something-new"))

    assert scan_limit["truncation_cause"] == "unknown"
    assert scan_limit["budget_remediable"] is False


def test_tg_search_scan_limit_omits_cause_fields_on_a_complete_scan():
    """Complete scans stay byte-identical: no cause, no remediability claim."""
    scan_limit = _tg_search_scan_limit_payload(_StubScanner(truncated=False, cause=None))

    assert "truncation_cause" not in scan_limit
    assert "budget_remediable" not in scan_limit


def _ast_search_with(tmp_path, monkeypatch, *, matches, warning):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").write_text("def f():\n    pass\n", encoding="utf-8")
    result = SearchResult(
        matches=matches,
        matched_file_paths=["a.py"] if matches else [],
        total_files=1 if matches else 0,
        total_matches=len(matches),
        routing_backend="AstGrepWrapperBackend",
        routing_reason="ast",
    )
    fake = type(
        "AstGrepWrapperBackend",
        (),
        {
            "search": MagicMock(return_value=result),
            "pattern_warning": MagicMock(return_value=warning),
        },
    )()
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as ms,
    ):
        mock_pipeline.return_value.get_backend.return_value = fake
        ms.return_value.scan_truncated = False
        ms.return_value.walk.return_value = ["a.py"]
        return json.loads(mcp_server.tg_ast_search("def (", "python", ".", structured_json=True))


def test_tg_ast_search_malformed_pattern_with_zero_matches_is_invalid_input(tmp_path, monkeypatch):
    out = _ast_search_with(
        tmp_path, monkeypatch, matches=[], warning="Warning: Pattern contains an ERROR node"
    )
    assert out["error"]["code"] == "invalid_input"
    assert "ERROR node" in out["error"]["message"]


def test_tg_ast_search_warned_pattern_that_matches_is_returned_normally(tmp_path, monkeypatch):
    hit = MatchLine(line_number=1, text="def f():", file="a.py")
    out = _ast_search_with(
        tmp_path, monkeypatch, matches=[hit], warning="Warning: Pattern contains an ERROR node"
    )
    assert "error" not in out
    assert out["total_matches"] == 1


def test_tg_ast_search_zero_matches_without_warning_is_a_normal_empty_result(tmp_path, monkeypatch):
    out = _ast_search_with(tmp_path, monkeypatch, matches=[], warning=None)
    assert "error" not in out
    assert out["total_matches"] == 0


@pytest.mark.parametrize(
    ("kwargs", "needle"),
    [
        ({"context": -1}, "context"),
        ({"max_count": -1}, "max_count"),
        ({"type_filter": "--pre=calc"}, "type_filter"),
    ],
)
def test_tg_search_rejects_bad_args_as_invalid_input(tmp_path, monkeypatch, kwargs, needle):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search("hello", str(tmp_path), **kwargs))
    assert payload["error"]["code"] == "invalid_input"
    assert needle in payload["error"]["message"]
    assert payload["total_matches"] == 0
    text = mcp_server.tg_search("hello", str(tmp_path), structured_json=False, **kwargs)
    assert text.startswith("Search failed:") and needle in text


def test_tg_search_valid_zero_context_and_cap_are_not_rejected(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_arg_validation, mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    # council wave-2b r21: Unicode type name accepted
    assert mcp_arg_validation.RG_TYPE_NAME_RE.fullmatch("écriture") is not None
    assert mcp_arg_validation.RG_TYPE_NAME_RE.fullmatch("--pre") is None
    assert mcp_arg_validation.RG_TYPE_NAME_RE.fullmatch("a,b") is None
    for kwargs in (
        {"context": 0, "max_count": 0},
        {"max_count": 1},
        {"type_filter": "py"},
        {"type_filter": "cpp"},
    ):
        # council wave-2b r1: real boundary controls
        payload = json.loads(mcp_server.tg_search("hello", str(tmp_path), **kwargs))
        assert "error" not in payload, kwargs


def test_tg_search_unknown_type_filter_is_invalid_input(tmp_path, monkeypatch):
    # council wave-2b r3: well-formed but unknown type name -> rg exit 2 "unrecognized file type"
    from tensor_grep.cli import mcp_server

    if shutil.which("rg") is None:
        pytest.skip("needs rg")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search("hello", str(tmp_path), type_filter="c++"))
    assert payload["error"]["code"] == "invalid_input"
    assert "type_filter" in payload["error"]["message"]


def test_tg_search_maps_python_re_error_to_invalid_input(tmp_path, monkeypatch):
    # council wave-2b r1: non-rg backends raise re.error for "(" -- must also be invalid_input
    import re as _re

    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")  # r16: a searchable file
    backend = MagicMock()
    backend.search.side_effect = _re.error("missing ), unterminated subpattern")
    with patch("tensor_grep.cli.mcp_server.Pipeline") as pipeline_cls:
        pipeline = pipeline_cls.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "CPUBackend"
        pipeline.selected_backend_reason = "t"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        payload = json.loads(mcp_server.tg_search("(", str(tmp_path)))
    assert backend.search.called, "the re.error path was never exercised"  # council wave-2b r16
    assert payload["error"]["code"] == "invalid_input"


def test_tg_search_maps_rg_regex_parse_error_to_invalid_input(tmp_path, monkeypatch):
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    backend = MagicMock(spec=RipgrepBackend)
    backend.search.side_effect = BackendExecutionError(
        "Ripgrep backend failed: rg failed with exit code 2: rg: regex parse error:\n"
        "    (?:()\n    ^\nerror: unclosed group"
    )
    with patch("tensor_grep.cli.mcp_server.Pipeline") as pipeline_cls:
        pipeline = pipeline_cls.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "t"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        payload = json.loads(mcp_server.tg_search("(", str(tmp_path)))
    assert payload["error"]["code"] == "invalid_input"
    assert "regex parse error" not in json.dumps(payload)  # no raw rg text on the wire


def test_tg_ast_search_unsupported_language_is_invalid_input(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_ast_search("x", "klingon", str(tmp_path)))
    assert payload["error"]["code"] == "invalid_input"
    assert "python" in payload["error"]["message"]
    assert not payload.get("result_incomplete")


def test_tg_ast_search_language_alias_is_not_rejected(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    fake = type("AstGrepWrapperBackend", (), {"search": MagicMock()})()
    fake.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as pipeline_cls,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as scanner_cls,
    ):
        pipeline = pipeline_cls.return_value
        pipeline.get_backend.return_value = fake
        pipeline.selected_backend_name = "AstGrepWrapperBackend"
        pipeline.selected_backend_reason = "ast_grep_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        scanner_cls.return_value.scan_truncated = False
        scanner_cls.return_value.walk.return_value = []
        payload = json.loads(mcp_server.tg_ast_search("x", "TS", str(tmp_path)))
    assert "error" not in payload


def test_rewrite_plan_unsupported_language_is_invalid_input(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_audit_tools

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    target = tmp_path / "target.py"
    target.write_text("value = 1\n", encoding="utf-8")
    payload = json.loads(mcp_audit_tools.tg_rewrite_plan("x", "y", "klingon", str(target)))
    assert payload["error"]["code"] == "invalid_input"
    assert "Supported languages" in payload["error"]["message"]


@pytest.mark.parametrize("rg_present", [True, False])
def test_tg_search_invalid_regex_with_zero_selected_files_is_invalid_input(
    tmp_path, monkeypatch, rg_present
):
    # Codex audit: the backend parser is never reached when the glob selects no file, so a bad
    # regex used to come back as a COMPLETE empty success (reproduced with rg absent).
    from tensor_grep.cli import mcp_server, runtime_paths

    if rg_present:
        if shutil.which("rg") is None:
            pytest.skip("needs rg (the pre-walk check asks rg itself)")
    else:
        monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search("(", str(tmp_path), glob="**/*.no-such-ext"))
    assert payload["error"]["code"] == "invalid_input"
    assert "regex parse error" not in json.dumps(payload)


def test_tg_search_rg_valid_python_invalid_pattern_is_not_rejected(tmp_path, monkeypatch):
    # Control: \p{Greek} is valid rg (Rust regex) syntax but invalid for Python's re.
    import re as _re

    from tensor_grep.cli import mcp_server

    if shutil.which("rg") is None:
        pytest.skip("needs rg")
    with pytest.raises(_re.error):
        _re.compile(r"\p{Greek}")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search(r"\p{Greek}", str(tmp_path), glob="**/*.no-such-ext"))
    assert "error" not in payload, payload


def test_tg_search_fixed_strings_paren_is_not_pre_rejected(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("f(x)\n", encoding="utf-8")
    payload = json.loads(
        mcp_server.tg_search("(", str(tmp_path), fixed_strings=True, glob="**/*.no-such-ext")
    )
    assert "error" not in payload, payload


def test_tg_search_missing_pattern_is_structured_invalid_input(tmp_path, monkeypatch):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    payload = json.loads(mcp_server.tg_search(None, str(tmp_path)))
    assert payload["error"]["code"] == "invalid_input"
    text = mcp_server.tg_search(None, str(tmp_path), structured_json=False)
    assert text == "Search failed: either pattern or query is required."


@pytest.mark.parametrize("rg_present", [True, False])
def test_tg_search_zero_file_backend_probe_only_runs_when_no_file_is_selected(
    tmp_path, monkeypatch, rg_present
):
    # Latency guard: the zero-file probe must NOT run when a file reaches the backend.
    from tensor_grep.cli import mcp_arg_validation, mcp_server, runtime_paths

    if rg_present:
        if shutil.which("rg") is None:
            pytest.skip("needs rg")
    else:
        monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    probe_calls = []
    real_probe = mcp_arg_validation.probe_backend

    def counting_probe(*args, **kwargs):
        probe_calls.append(args)
        return real_probe(*args, **kwargs)

    monkeypatch.setattr(mcp_arg_validation, "probe_backend", counting_probe)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello world\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search("hel+o", str(tmp_path)))
    assert "error" not in payload, payload
    assert payload["total_matches"] == 1
    assert probe_calls == []
    # positive control: the seam fires when the (non-rg) walk selects nothing
    if not rg_present:
        json.loads(mcp_server.tg_search("hel+o", str(tmp_path), glob="*.no-such-ext"))
        assert len(probe_calls) == 1


_EQUIVALENCE_PATTERNS = [
    "(",
    ")",
    "*",
    "+x",
    "a{2,1}",
    "\\",
    "[a",
    "\\[(",
    "[a](",
    ")(",
    ")\\",
    "[[:alpha:](]",
    "\\p{Greek}",
    "(?<n>x)",
    "(?i)x",
    "^*",
    "a{,3}",
    "hel+o",
    "h.llo",
]


def _verdict(raw):
    try:
        payload = json.loads(raw)
    except ValueError:
        return ("text", raw.split(":")[0])
    return ("error", payload["error"]["code"]) if payload.get("error") else ("ok", None)


_HOSTILE_PATTERNS = [
    pytest.param("(" * 100000, id="open-parens-x100000"),
    pytest.param("a{99999999999999999999}", id="huge-repeat-count"),
]


@pytest.mark.parametrize(
    "pattern", [pytest.param(p, id=repr(p)) for p in _EQUIVALENCE_PATTERNS] + _HOSTILE_PATTERNS
)
def test_tg_search_zero_file_verdict_equals_one_file_verdict_with_rg_absent(
    tmp_path, monkeypatch, pattern
):
    # The property: a search that selects NO file must answer exactly what the same search would
    # have answered had a file been selected (the probe runs the backend's own call).
    from tensor_grep.cli import mcp_server, runtime_paths

    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    zero = _verdict(mcp_server.tg_search(pattern, str(tmp_path), glob="*.no-such-ext"))
    one = _verdict(mcp_server.tg_search(pattern, str(tmp_path)))
    assert zero == one, (pattern, zero, one)


@pytest.mark.parametrize("pattern", ["(", ")", "*", "+x", "a{2,1}", "\\", "[a", "\\[(", "[a]("])
def test_tg_search_rg_absent_zero_file_invalid_patterns_are_invalid_input(
    tmp_path, monkeypatch, pattern
):
    from tensor_grep.cli import mcp_server, runtime_paths

    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search(pattern, str(tmp_path), glob="*.no-such-ext"))
    assert payload["error"]["code"] == "invalid_input", (pattern, payload)


@pytest.mark.parametrize("pattern", ["(?i)x", "hel+o"])
def test_tg_search_rg_absent_zero_file_valid_patterns_are_not_rejected(
    tmp_path, monkeypatch, pattern
):
    from tensor_grep.cli import mcp_server, runtime_paths

    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    payload = json.loads(mcp_server.tg_search(pattern, str(tmp_path), glob="*.no-such-ext"))
    assert "error" not in payload, (pattern, payload)


@pytest.mark.parametrize("pattern", _HOSTILE_PATTERNS)
def test_tg_search_hostile_pattern_is_a_structured_invalid_input_on_both_paths(
    tmp_path, monkeypatch, pattern
):
    # No suppression anywhere: a parser blow-up (RecursionError / OverflowError / ...) is the same
    # structured invalid_input for a zero-file search and a one-file search.
    from tensor_grep.cli import mcp_server, runtime_paths

    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    for kwargs in ({"glob": "*.no-such-ext"}, {}):
        payload = json.loads(mcp_server.tg_search(pattern, str(tmp_path), **kwargs))
        assert payload["error"]["code"] == "invalid_input", (kwargs, payload)


@pytest.mark.parametrize("exc_type", [None, ValueError, KeyboardInterrupt])
def test_probe_backend_uses_an_os_temp_file_and_always_removes_it(exc_type):
    import os
    import tempfile

    from tensor_grep.cli import mcp_arg_validation

    seen = []

    class _Backend:
        def search(self, path, pattern, config=None):
            seen.append(path)
            assert os.path.getsize(path) == 0
            if exc_type is not None:
                raise exc_type("boom")

    if exc_type is None:
        mcp_arg_validation.probe_backend(_Backend(), "x", None)
    else:
        with pytest.raises(exc_type):
            mcp_arg_validation.probe_backend(_Backend(), "x", None)
    assert len(seen) == 1
    assert (
        os.path.dirname(seen[0]) == os.path.realpath(tempfile.gettempdir())
        or os.path.dirname(seen[0]) == tempfile.gettempdir()
    )
    assert not os.path.exists(seen[0])


def _setup_ranked_cross_file_corpus(tmp_path):
    a_lines = ["needle " * 8] + ["spacer"] * 24 + ["pad " * 10] * 5
    a_lines.append("needle " + ("pad " * 40))
    a_lines.extend(["pad " * 10] * 4)
    b_lines = ["pad " * 5, "pad " * 5, "needle needle"] + ["pad " * 5] * 7
    (tmp_path / "a.py").write_text("\n".join(a_lines) + "\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("\n".join(b_lines) + "\n", encoding="utf-8")
    return [
        MatchLine(line_number=1, text=a_lines[0], file="a.py"),
        MatchLine(line_number=31, text=a_lines[30], file="a.py"),
        MatchLine(line_number=3, text="needle needle", file="b.py"),
    ]


def test_tg_search_rank_preserves_global_order_across_files_before_max_results(
    tmp_path, monkeypatch
):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server
    from tensor_grep.core.reranker import rerank_by_bm25

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    raw_matches = _setup_ranked_cross_file_corpus(tmp_path)
    base_result = SearchResult(
        matches=raw_matches,
        matched_file_paths=["a.py", "b.py"],
        total_files=2,
        total_matches=3,
        routing_backend="RipgrepBackend",
        routing_reason="rg_json",
    )
    # Prove BM25 actually ranks a.py:1 > b.py:3 > a.py:31 on this fixture.
    bm25_order = rerank_by_bm25(base_result, "needle", ["a.py", "b.py"])
    assert [(m.file, m.line_number) for m in bm25_order.matches] == [
        ("a.py", 1),
        ("b.py", 3),
        ("a.py", 31),
    ]

    backend = RipgrepBackend()
    backend.search = MagicMock(return_value=base_result)
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "rg_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        top2 = json.loads(mcp_server.tg_search("needle", str(tmp_path), rank=True, max_results=2))
        top3 = json.loads(mcp_server.tg_search("needle", str(tmp_path), rank=True, max_results=3))
        max_files_1 = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), rank=True, max_files=1, max_results=2)
        )
        unranked = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), rank=False, max_results=2)
        )
        plain_top2 = mcp_server.tg_search(
            "needle", str(tmp_path), rank=True, max_results=2, structured_json=False
        )

    assert [(m["file"], m["line_number"]) for m in top2["matches"]] == [("a.py", 1), ("b.py", 3)]
    assert "a.py:" in plain_top2
    assert "b.py:" in plain_top2
    assert "  1:" in plain_top2
    assert "  3:" in plain_top2
    assert "  31:" not in plain_top2
    assert top2["rendered_match_count"] == 2
    assert top2["rendered_file_count"] == 2
    assert top2["omitted_matches"] == 1
    assert top2["omitted_files"] == 0
    assert top2["truncated"] is True

    assert [(m["file"], m["line_number"]) for m in top3["matches"]] == [
        ("a.py", 1),
        ("b.py", 3),
        ("a.py", 31),
    ]
    assert [(m["file"], m["line_number"]) for m in max_files_1["matches"]] == [
        ("a.py", 1),
        ("a.py", 31),
    ]
    assert max_files_1["rendered_file_count"] == 1
    assert max_files_1["omitted_files"] == 1
    assert [(m["file"], m["line_number"]) for m in unranked["matches"]] == [
        ("a.py", 1),
        ("a.py", 31),
    ]


def test_tg_search_semantic_preserves_global_order_before_max_results(tmp_path, monkeypatch):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("needle\n", encoding="utf-8")

    raw_result = SearchResult(
        matches=[
            MatchLine(line_number=1, text="needle", file="a.py"),
            MatchLine(line_number=31, text="needle", file="a.py"),
            MatchLine(line_number=3, text="needle", file="b.py"),
        ],
        matched_file_paths=["a.py", "b.py"],
        total_files=2,
        total_matches=3,
    )
    reranked_result = SearchResult(
        matches=[
            MatchLine(line_number=1, text="needle", file="a.py"),
            MatchLine(line_number=3, text="needle", file="b.py"),
            MatchLine(line_number=31, text="needle", file="a.py"),
        ],
        matched_file_paths=["a.py", "b.py"],
        total_files=2,
        total_matches=3,
    )
    backend = RipgrepBackend()
    backend.search = MagicMock(return_value=raw_result)
    with (
        patch("tensor_grep.cli.mcp_server.Pipeline") as mock_pipeline,
        patch("tensor_grep.cli.mcp_server.DirectoryScanner") as mock_scanner,
        patch("tensor_grep.cli.mcp_server._apply_semantic_rerank", return_value=reranked_result),
    ):
        pipeline = mock_pipeline.return_value
        pipeline.get_backend.return_value = backend
        pipeline.selected_backend_name = "RipgrepBackend"
        pipeline.selected_backend_reason = "rg_json"
        pipeline.selected_gpu_device_ids = []
        pipeline.selected_gpu_chunk_plan_mb = []
        mock_scanner.return_value.walk.return_value = ["a.py", "b.py"]

        out = json.loads(
            mcp_server.tg_search("needle", str(tmp_path), semantic=True, max_results=2)
        )

    assert [(m["file"], m["line_number"]) for m in out["matches"]] == [("a.py", 1), ("b.py", 3)]
