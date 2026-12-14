"""Meta text searches retain default-scope guards after path confinement."""

import contextlib
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock

import pytest

from tensor_grep.cli import mcp_search_bounds, mcp_search_scope, mcp_server
from tensor_grep.core.result import MatchLine, SearchResult


@pytest.fixture
def search_root(tmp_path, monkeypatch):
    root = tmp_path / "server-root"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    backend = MagicMock()
    backend.search.side_effect = lambda path, *_args, **_kwargs: SearchResult(
        matches=[MatchLine(file=path, line_number=1, text="needle")],
        matched_file_paths=[path],
        total_matches=1,
        total_files=1,
    )
    pipeline = MagicMock()
    pipeline.get_backend.return_value = backend
    pipeline.selected_backend_name = "CpuBackend"
    pipeline.selected_backend_reason = "cpu_fallback"
    pipeline.fallback_reason = None
    pipeline.selected_gpu_device_ids = []
    pipeline.selected_gpu_chunk_plan_mb = []
    monkeypatch.setattr(mcp_server, "Pipeline", lambda **_kwargs: pipeline)
    scanner = MagicMock()
    scanner.scan_truncated = False
    files = [f"file_{i}.py" for i in range(1501)]
    scanner.walk.side_effect = lambda scan_root: iter(
        str(Path(scan_root) / filename) for filename in files
    )
    monkeypatch.setattr(mcp_server, "DirectoryScanner", lambda _config: scanner)
    return root, backend, scanner


@pytest.mark.parametrize("action", ["text", "search"])
@pytest.mark.parametrize("scope", ["default", "dot", "workspace-dot"])
@pytest.mark.parametrize("filter_args", [{"glob": "*.py"}, {"type_filter": "py"}])
def test_meta_default_scope_refuses_large_root(search_root, action, scope, filter_args):
    root, backend, scanner = search_root
    scope_args = {"path": "."} if scope == "dot" else {}
    if scope == "workspace-dot":
        scope_args = {"workspace_roots": ["."]}
    payload = json.loads(
        mcp_server.tg_query(action=action, pattern="needle", **filter_args, **scope_args)
    )
    if scope == "workspace-dot":
        payload = payload["results_by_root"][str(root)]
    assert "error" in payload, "default-root search must refuse before backend execution"
    assert payload["error"]["code"] == "broad_scan_refused"
    assert "1500" in payload["error"]["message"]
    assert payload["path"] == str(root)
    scanner.walk.assert_called_once()
    assert "tensor-grep-mcp-scan-" in scanner.walk.call_args.args[0]
    backend.search.assert_not_called()


@pytest.mark.parametrize("action", ["text", "search"])
@pytest.mark.parametrize("multi_root", [False, True])
def test_meta_explicit_scope_with_glob_still_searches(search_root, action, multi_root):
    root, backend, scanner = search_root
    scope_args = {"workspace_roots": [str(root)]} if multi_root else {"path": str(root)}
    payload = json.loads(
        mcp_server.tg_query(
            action=action, pattern="needle", glob="*.py", max_results=1, **scope_args
        )
    )
    if multi_root:
        payload = payload["results_by_root"][str(root)]
    assert "error" not in payload
    assert payload["total_matches"] == 1501
    assert payload["rendered_match_count"] == 1
    scanner.walk.assert_called_once()
    assert "tensor-grep-mcp-scan-" in scanner.walk.call_args.args[0]
    assert backend.search.call_count == 1501


@pytest.mark.parametrize("action", ["text", "search"])
def test_meta_scope_refuses_escape_before_scan(search_root, action):
    root, backend, scanner = search_root
    payload = json.loads(
        mcp_server.tg_query(action=action, pattern="needle", path=str(root.parent))
    )
    assert payload["error"]["message"] == "path must stay within the MCP root (refused)"
    scanner.walk.assert_not_called()
    backend.search.assert_not_called()


def test_search_scope_resets_after_nested_calls_and_failure():
    path = "confined-root"

    def explicit_call(*, path):
        assert not mcp_search_scope.paths_defaulted(path)
        raise ValueError("handler failure")

    def default_call(*, path):
        assert mcp_search_scope.paths_defaulted(path)
        assert not mcp_search_scope.paths_defaulted("different-root")
        with pytest.raises(ValueError, match="handler failure"):
            mcp_search_scope.call(explicit_call, path=path, paths_defaulted=False)
        assert mcp_search_scope.paths_defaulted(path)
        return "ok"

    assert mcp_search_scope.call(default_call, path=path, paths_defaulted=True) == "ok"
    assert not mcp_search_scope.paths_defaulted(path)


def test_concurrent_search_scopes_are_isolated():
    barrier = Barrier(2, timeout=5)

    def request(defaulted):
        def handler(*, path):
            barrier.wait()
            assert mcp_search_scope.paths_defaulted(path) is defaulted
            barrier.wait()
            return "ok"

        result = mcp_search_scope.call(handler, path="same-root", paths_defaulted=defaulted)
        assert not mcp_search_scope.paths_defaulted("same-root")
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(request, defaulted) for defaulted in (True, False)]
        assert [future.result(timeout=10) for future in futures] == ["ok", "ok"]


def test_tg_query_text_context_with_max_results_one_keeps_actual_match(tmp_path, monkeypatch):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    root = tmp_path / "rg-context-root"
    root.mkdir()
    sample = root / "sample.txt"
    sample.write_text("before\nneedle\nafter\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(root))

    ndjson = "\n".join([
        json.dumps({
            "type": "context",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "before\n"},
                "line_number": 1,
            },
        }),
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "needle\n"},
                "line_number": 2,
                "submatches": [{"match": {"text": "needle"}, "start": 0, "end": 6}],
            },
        }),
        json.dumps({
            "type": "context",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "after\n"},
                "line_number": 3,
            },
        }),
    ])
    matches, files, counts, total = RipgrepBackend._parse_ndjson_matches(ndjson, str(sample))
    backend = RipgrepBackend()
    backend.search = MagicMock(
        return_value=SearchResult(
            matches=matches,
            matched_file_paths=files,
            match_counts_by_file=counts,
            total_files=len(files),
            total_matches=total,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        )
    )
    pipeline = MagicMock()
    pipeline.get_backend.return_value = backend
    pipeline.selected_backend_name = "RipgrepBackend"
    pipeline.selected_backend_reason = "rg_json"
    pipeline.selected_gpu_device_ids = []
    pipeline.selected_gpu_chunk_plan_mb = []
    monkeypatch.setattr(mcp_server, "Pipeline", lambda **_kwargs: pipeline)

    payload = json.loads(
        mcp_server.tg_query(
            action="text",
            pattern="needle",
            path=str(root),
            context=1,
            max_results=1,
        )
    )
    assert payload["total_matches"] == 1
    assert payload["rendered_match_count"] == 1
    assert payload["omitted_matches"] == 0
    assert payload["truncated"] is False
    needle_rows = [row for row in payload["matches"] if row["text"] == "needle"]
    context_rows = [row for row in payload["matches"] if row["text"] in {"before", "after"}]
    assert len(needle_rows) == 1
    assert "kind" not in needle_rows[0]
    assert len(context_rows) == 2
    assert all(row.get("kind") == "context" for row in context_rows)


def _setup_ripgrep_backend(tmp_path, monkeypatch, *, run_subprocess_fn=None, search_fn=None):
    from tensor_grep.backends import ripgrep_backend as rg_mod
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    sample = tmp_path / "sample.txt"
    sample.write_text("needle\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    backend = RipgrepBackend()
    monkeypatch.setattr(backend, "_get_binary_name", lambda: "rg")
    if run_subprocess_fn is not None:
        monkeypatch.setattr(rg_mod, "run_subprocess", run_subprocess_fn)
    if search_fn is not None:
        monkeypatch.setattr(backend, "search", search_fn)

    pipeline = MagicMock()
    pipeline.get_backend.return_value = backend
    pipeline.selected_backend_name = "RipgrepBackend"
    pipeline.selected_backend_reason = "rg_json"
    pipeline.fallback_reason = None
    pipeline.selected_gpu_device_ids = []
    pipeline.selected_gpu_chunk_plan_mb = []
    monkeypatch.setattr(mcp_server, "Pipeline", lambda **_kwargs: pipeline)
    return sample


def test_plain_empty_timeout_discloses_incompleteness(tmp_path, monkeypatch):
    def timeout_subprocess(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["rg"], timeout=1.0, output=b"")

    sample = _setup_ripgrep_backend(tmp_path, monkeypatch, run_subprocess_fn=timeout_subprocess)
    out = mcp_server.tg_search(
        pattern="needle",
        path=str(sample),
        structured_json=False,
        count_matches=False,
    )
    assert out.startswith(f"No matches found for 'needle' in {sample}.")
    assert "timeout and was stopped" in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


def test_plain_match_timeout_with_flushed_line_discloses_incompleteness(tmp_path, monkeypatch):
    def timeout_subprocess(*_args, **_kwargs):
        line = (
            json.dumps({
                "type": "match",
                "data": {
                    "path": {"text": "sample.txt"},
                    "lines": {"text": "needle\n"},
                    "line_number": 1,
                    "submatches": [{"match": {"text": "needle"}, "start": 0, "end": 6}],
                },
            })
            + "\n"
        )
        raise subprocess.TimeoutExpired(cmd=["rg"], timeout=1.0, output=line.encode("utf-8"))

    sample = _setup_ripgrep_backend(tmp_path, monkeypatch, run_subprocess_fn=timeout_subprocess)
    out = mcp_server.tg_search(
        pattern="needle",
        path=str(sample),
        structured_json=False,
        count_matches=False,
    )
    assert "  1: needle" in out
    assert "timeout and was stopped" in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


@pytest.mark.parametrize("flushed_stdout", [b"", b"1\n"])
def test_plain_count_timeout_discloses_incompleteness(tmp_path, monkeypatch, flushed_stdout):
    def timeout_subprocess(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["rg"], timeout=1.0, output=flushed_stdout)

    sample = _setup_ripgrep_backend(tmp_path, monkeypatch, run_subprocess_fn=timeout_subprocess)
    out = mcp_server.tg_search(
        pattern="needle",
        path=str(sample),
        structured_json=False,
        count_matches=True,
    )
    assert "rg count search timed out; returning the partial tally" in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


@pytest.mark.parametrize(
    ("count_matches", "total_matches"),
    [(False, 0), (True, 0), (True, 1)],
)
def test_plain_reasonless_incomplete_emits_fallback(
    tmp_path, monkeypatch, count_matches, total_matches
):
    sample = _setup_ripgrep_backend(
        tmp_path,
        monkeypatch,
        search_fn=lambda *_args, **_kwargs: SearchResult(
            matches=[],
            matched_file_paths=[],
            match_counts_by_file={},
            total_files=total_matches,
            total_matches=total_matches,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
            result_incomplete=True,
            incomplete_reason=None,
        ),
    )
    out = mcp_server.tg_search(
        pattern="needle",
        path=str(sample),
        structured_json=False,
        count_matches=count_matches,
    )
    assert "Search result is incomplete; results may be partial." in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True


def test_plain_clean_status_one_search_is_byte_identical_and_complete(tmp_path, monkeypatch):
    def clean_miss_subprocess(cmd, **_kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=b"", stderr=b"")

    sample = _setup_ripgrep_backend(tmp_path, monkeypatch, run_subprocess_fn=clean_miss_subprocess)
    out = mcp_server.tg_search(
        pattern="needle",
        path=str(sample),
        structured_json=False,
        count_matches=False,
    )
    assert out == (
        f"No matches found for 'needle' in {sample}.\n"
        "Routing: backend=RipgrepBackend reason=rg_json gpu_device_ids=[] "
        "gpu_chunk_plan_mb=[] distributed=False workers=1"
    )
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is False


def test_plain_search_max_results_zero_reports_truncation_not_counts_and_marks_batch_incomplete(
    tmp_path, monkeypatch
):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_batch_tools

    sample = tmp_path / "two_hits.txt"
    sample.write_text("needle one\nneedle two\n", encoding="utf-8")
    ndjson = "\n".join([
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "needle one\n"},
                "line_number": 1,
                "submatches": [{"match": {"text": "needle"}, "start": 0, "end": 6}],
            },
        }),
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "needle two\n"},
                "line_number": 2,
                "submatches": [{"match": {"text": "needle"}, "start": 0, "end": 6}],
            },
        }),
    ])
    matches, files, counts, total = RipgrepBackend._parse_ndjson_matches(ndjson, str(sample))
    _setup_ripgrep_backend(
        tmp_path,
        monkeypatch,
        search_fn=lambda *_args, **_kwargs: SearchResult(
            matches=matches,
            matched_file_paths=files,
            match_counts_by_file=counts,
            total_files=len(files),
            total_matches=total,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        ),
    )

    out = mcp_server.tg_search(
        pattern="needle",
        path=str(sample),
        max_results=0,
        structured_json=False,
    )
    assert "count=" not in out
    assert "... output truncated to 0 results" in out
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out) is True

    @contextlib.contextmanager
    def fake_parent_admission():
        yield lambda: None

    monkeypatch.setattr(mcp_batch_tools, "snapshot_admission", fake_parent_admission)
    monkeypatch.setattr(
        mcp_batch_tools,
        "run_contained_worker",
        lambda request, _end, cancel_event=None: _batch_worker_run(
            mcp_batch_tools._run_item(mcp_server, dict(request["item"]), str(request["path"]))
        ),
    )
    batch_payload = json.loads(
        mcp_batch_tools.run_tg_batch(
            mcp_server,
            [
                {
                    "id": "zero_max",
                    "kind": "search",
                    "pattern": "needle",
                    "path": str(sample),
                    "max_results": 0,
                    "structured_json": False,
                }
            ],
            path=str(tmp_path),
        )
    )
    assert batch_payload["result_incomplete"] is True
    assert batch_payload["results"][0]["result_incomplete"] is True


def _batch_worker_run(payload: dict[str, object]):
    from tensor_grep.cli.mcp_batch_supervisor import WorkerRun

    return WorkerRun(
        exit_code=0,
        output=json.dumps(payload).encode("utf-8"),
        diagnostics=b"",
        diagnostics_truncated=False,
        timed_out=False,
        output_overflow=False,
        input_too_large=False,
        tree_reaped=True,
        cleanup_failed=False,
        finished_at=0.0,
    )


def test_plain_search_clean_file_containing_incompleteness_phrases_is_not_marked_incomplete(
    tmp_path, monkeypatch
):
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_batch_tools

    clean_phrases = tmp_path / "phrases.txt"
    clean_phrases.write_text(
        "Search result is incomplete\ntimeout and was stopped\nresult_incomplete = True\n",
        encoding="utf-8",
    )
    named_file = tmp_path / "result_incomplete.py"
    named_file.write_text("needle\n", encoding="utf-8")

    phrases_ndjson = "\n".join([
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(clean_phrases)},
                "lines": {"text": f"{line}\n"},
                "line_number": idx,
                "submatches": [{"match": {"text": line}, "start": 0, "end": len(line)}],
            },
        })
        for idx, line in enumerate(
            [
                "Search result is incomplete",
                "timeout and was stopped",
                "result_incomplete = True",
            ],
            start=1,
        )
    ])
    named_ndjson = json.dumps({
        "type": "match",
        "data": {
            "path": {"text": str(named_file)},
            "lines": {"text": "needle\n"},
            "line_number": 1,
            "submatches": [{"match": {"text": "needle"}, "start": 0, "end": 6}],
        },
    })

    def fake_search(path, pattern, **_kwargs):
        if pattern == "Search result is incomplete" and Path(path).name == "result_incomplete.py":
            return SearchResult(
                matches=[],
                matched_file_paths=[],
                match_counts_by_file={},
                total_files=0,
                total_matches=0,
                routing_backend="RipgrepBackend",
                routing_reason="rg_json",
            )
        if Path(path).name == "phrases.txt":
            matches, files, counts, total = RipgrepBackend._parse_ndjson_matches(
                phrases_ndjson, path
            )
        else:
            matches, files, counts, total = RipgrepBackend._parse_ndjson_matches(named_ndjson, path)
        return SearchResult(
            matches=matches,
            matched_file_paths=files,
            match_counts_by_file=counts,
            total_files=len(files),
            total_matches=total,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        )

    _setup_ripgrep_backend(tmp_path, monkeypatch, search_fn=fake_search)

    out_phrases = mcp_server.tg_search(
        pattern="incomplete",
        path=str(clean_phrases),
        structured_json=False,
    )
    assert "  1: Search result is incomplete" in out_phrases
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_phrases) is False

    out_named = mcp_server.tg_search(
        pattern="needle",
        path=str(named_file),
        structured_json=False,
    )
    assert f"{named_file}:" in out_named
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_named) is False

    out_zero = mcp_server.tg_search(
        pattern="Search result is incomplete",
        path=str(named_file),
        structured_json=False,
    )
    assert out_zero.startswith("No matches found for 'Search result is incomplete'")
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_zero) is False

    @contextlib.contextmanager
    def fake_parent_admission():
        yield lambda: None

    monkeypatch.setattr(mcp_batch_tools, "snapshot_admission", fake_parent_admission)
    monkeypatch.setattr(
        mcp_batch_tools,
        "run_contained_worker",
        lambda request, _end, cancel_event=None: _batch_worker_run(
            mcp_batch_tools._run_item(mcp_server, dict(request["item"]), str(request["path"]))
        ),
    )
    batch_payload = json.loads(
        mcp_batch_tools.run_tg_batch(
            mcp_server,
            [
                {
                    "id": "phrases",
                    "kind": "search",
                    "pattern": "incomplete",
                    "path": str(clean_phrases),
                    "structured_json": False,
                },
                {
                    "id": "named",
                    "kind": "search",
                    "pattern": "needle",
                    "path": str(named_file),
                    "structured_json": False,
                },
                {
                    "id": "zero_match",
                    "kind": "search",
                    "pattern": "Search result is incomplete",
                    "path": str(named_file),
                    "structured_json": False,
                },
            ],
            path=str(tmp_path),
        )
    )
    assert batch_payload["result_incomplete"] is False
    for item_result in batch_payload["results"]:
        assert item_result.get("result_incomplete") is not True


def test_plain_search_line_separator_injection_does_not_mark_clean_result_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_batch_tools

    target = tmp_path / "unicode_sep.txt"
    injected_lines = [
        "prefix\u2028Search result is incomplete\n",
        "prefix\u2029rg aggregate search exceeded the 10s timeout and was stopped\n",
        "prefix\r... output truncated at 262144 bytes; narrow the search or lower max_results\n",
    ]
    target.write_text("".join(injected_lines), encoding="utf-8")
    ndjson = "\n".join(
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(target)},
                "lines": {"text": text},
                "line_number": idx,
                "submatches": [{"match": {"text": "prefix"}, "start": 0, "end": 6}],
            },
        })
        for idx, text in enumerate(injected_lines, start=1)
    )

    def fake_search(path: str, pattern: str, config=None) -> SearchResult:
        if "\n" in pattern or "\u2028" in pattern:
            return SearchResult(
                matches=[],
                matched_file_paths=[],
                match_counts_by_file={},
                total_files=0,
                total_matches=0,
                routing_backend="RipgrepBackend",
                routing_reason="rg_json",
            )
        matches, files, counts, total = RipgrepBackend._parse_ndjson_matches(ndjson, path)
        return SearchResult(
            matches=matches,
            matched_file_paths=files,
            match_counts_by_file=counts,
            total_files=len(files),
            total_matches=total,
            routing_backend="RipgrepBackend",
            routing_reason="rg_json",
        )

    _setup_ripgrep_backend(tmp_path, monkeypatch, search_fn=fake_search)

    out_sep = mcp_server.tg_search(
        pattern="prefix",
        path=str(target),
        structured_json=False,
    )
    assert "\u2028Search result is incomplete" in out_sep
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_sep) is False
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(str(out_sep)) is False

    out_nl_pat = mcp_server.tg_search(
        pattern="miss\nSearch result is incomplete",
        path=str(target),
        structured_json=False,
    )
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_nl_pat) is False

    @contextlib.contextmanager
    def fake_parent_admission():
        yield lambda: None

    monkeypatch.setattr(mcp_batch_tools, "snapshot_admission", fake_parent_admission)
    monkeypatch.setattr(
        mcp_batch_tools,
        "run_contained_worker",
        lambda request, _end, cancel_event=None: _batch_worker_run(
            mcp_batch_tools._run_item(mcp_server, dict(request["item"]), str(request["path"]))
        ),
    )
    batch_payload = json.loads(
        mcp_batch_tools.run_tg_batch(
            mcp_server,
            [
                {
                    "id": "u2028_match",
                    "kind": "search",
                    "pattern": "prefix",
                    "path": str(target),
                    "structured_json": False,
                },
                {
                    "id": "newline_pattern",
                    "kind": "search",
                    "pattern": "miss\nSearch result is incomplete",
                    "path": str(target),
                    "structured_json": False,
                },
            ],
            path=str(tmp_path),
        )
    )
    assert batch_payload["result_incomplete"] is False
    for item_result in batch_payload["results"]:
        assert item_result.get("result_incomplete") is not True
