"""Tests for Wave 4 Track Q (IMP-05): tg_batch typed step-chaining pipeline."""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tensor_grep.cli import mcp_batch_pipeline, mcp_batch_tools, mcp_server
from tensor_grep.cli.mcp_batch_supervisor import WorkerRun


def _make_worker_run(payload: dict[str, object]) -> WorkerRun:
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


def test_batch_preserves_retryable_resource_limit_from_child_json_error() -> None:
    class SnapshotBusyServer:
        def tg_find(self, **_kwargs: object) -> str:
            return json.dumps({
                "error": {
                    "code": "resource_limit",
                    "message": "MCP scan snapshot capacity is busy; retry.",
                    "retryable": True,
                }
            })

    result = mcp_batch_tools._run_item(
        SnapshotBusyServer(),
        {"id": "busy", "kind": "find", "query": "needle"},
        ".",
    )

    assert result["error"] == {
        "code": "resource_limit",
        "message": "MCP scan snapshot capacity is busy; retry.",
        "retryable": True,
    }


def test_batch_preserves_retryable_resource_limit_from_plain_search_error() -> None:
    class SnapshotBusyServer:
        def tg_search(self, **_kwargs: object) -> str:
            return "tg_search failed: resource_limit (retryable): retry after another scan."

    result = mcp_batch_tools._run_item(
        SnapshotBusyServer(),
        {
            "id": "busy",
            "kind": "search",
            "pattern": "needle",
            "structured_json": False,
        },
        ".",
    )

    assert result["error"] == {
        "code": "resource_limit",
        "message": "retry after another scan.",
        "retryable": True,
    }


def test_batch_supervisor_parent_admission_blocks_worker_and_releases(monkeypatch) -> None:
    from contextlib import ExitStack

    from tensor_grep.cli.mcp_ruleset_snapshot import (
        _MCP_SNAPSHOT_ADMISSION_SLOTS,
        snapshot_admission,
    )

    worker_started = threading.Event()
    completed = threading.Event()
    worker_calls: list[str] = []
    result_box: list[WorkerRun] = []

    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = request["item"]
        assert isinstance(item, dict)
        worker_calls.append(str(item["id"]))
        worker_started.set()
        return _make_worker_run({
            "id": str(item["id"]),
            "kind": str(item["kind"]),
            "result": {"ok": True},
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)
    blocked_item = {"id": "blocked", "kind": "find", "query": "needle"}

    def supervise_while_held() -> None:
        try:
            result_box.append(mcp_batch_tools._supervise_item(blocked_item, ".", False, 10**9))
        finally:
            completed.set()

    with ExitStack() as admission:
        for _ in range(_MCP_SNAPSHOT_ADMISSION_SLOTS):
            admission.enter_context(snapshot_admission())
        supervisor = threading.Thread(target=supervise_while_held)
        supervisor.start()
        assert completed.wait(5), "admission refusal blocked instead of returning promptly"
        supervisor.join(5)
        assert not supervisor.is_alive(), "refused supervisor thread did not terminate"
        assert worker_calls == [], (
            "contained worker spawned while the parent snapshot slot was held"
        )

    refused = mcp_batch_tools._worker_outcome_item(result_box[0], "blocked", "find", 10**9)
    assert refused["error"] == {
        "code": "resource_limit",
        "message": "MCP scan snapshot capacity is busy; retry after another scan completes.",
        "retryable": True,
    }

    later_item = {"id": "later", "kind": "find", "query": "needle"}
    later_payload = json.loads(
        mcp_batch_tools.run_tg_batch(
            mcp_server,
            [later_item],
            path=".",
            item_deadline=5.0,
            deadline=10.0,
        )
    )
    assert worker_started.wait(5), "worker did not start after admission was released"
    assert worker_calls == ["later"]
    assert later_payload["results"][0]["result"] == {"ok": True}


def test_batch_supervisor_retains_slot_when_worker_cleanup_is_unconfirmed(monkeypatch) -> None:
    from contextlib import ExitStack

    from tensor_grep.cli import mcp_ruleset_snapshot
    from tensor_grep.cli.mcp_path_errors import SnapshotAdmissionError
    from tensor_grep.cli.mcp_ruleset_snapshot import snapshot_admission

    slots = mcp_ruleset_snapshot._MCP_SNAPSHOT_ADMISSION_SLOTS
    monkeypatch.setattr(
        mcp_ruleset_snapshot,
        "_MCP_SNAPSHOT_ADMISSION",
        threading.BoundedSemaphore(slots),
    )
    monkeypatch.setattr(
        mcp_batch_tools,
        "run_contained_worker",
        lambda *_args, **_kwargs: WorkerRun(
            output=None,
            finished_at=0.0,
            exit_code=None,
            cleanup_failed=True,
            tree_reaped=False,
        ),
    )

    outcome = mcp_batch_tools._supervise_item(
        {"id": "unreaped", "kind": "find", "query": "needle"}, ".", False, 10**9
    )
    result = mcp_batch_tools._worker_outcome_item(outcome, "unreaped", "find", 10**9)
    assert result["error"]["code"] == "internal_error"  # type: ignore[index]
    assert "capacity remains reserved" in result["error"]["message"]  # type: ignore[index]

    with ExitStack() as admission:
        for _ in range(slots - 1):
            admission.enter_context(snapshot_admission())
        with pytest.raises(SnapshotAdmissionError):
            admission.enter_context(snapshot_admission())


def test_pipeline_ref_chaining_prev_and_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_items: list[dict[str, object]] = []

    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        seen_items.append(item)
        item_id = str(item["id"])
        kind = str(item["kind"])
        if item_id == "step0":
            return _make_worker_run({
                "id": item_id,
                "kind": kind,
                "result": {
                    "primary_target": {"file": "src/app.py", "symbol": "compute"},
                    "definitions": [{"file": "src/app.py", "line": 10}],
                    "coverage": {"blob": "x" * 500},
                },
            })
        return _make_worker_run({
            "id": item_id,
            "kind": kind,
            "result": {
                "file": item.get("file"),
                "symbol": item.get("symbol"),
                "pattern": item.get("pattern"),
                "coverage": {"verbose": "y" * 5000},
            },
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {"id": "step0", "kind": "find", "query": "compute"},
            {
                "id": "step1",
                "kind": "source",
                "file": "$prev.primary_target.file",
                "symbol": "$prev.primary_target.symbol",
            },
            {
                "id": "step2",
                "kind": "search",
                "pattern": "^compute$",
                "file": "$steps[0].definitions[0].file",
            },
        ],
        path=str(tmp_path),
    )
    payload = json.loads(raw)
    assert payload["result_incomplete"] is False
    assert len(payload["results"]) == 3
    assert seen_items[1]["file"] == "src/app.py"
    assert seen_items[1]["symbol"] == "compute"
    assert seen_items[2]["pattern"] == "^compute$"
    assert seen_items[2]["file"] == "src/app.py"


def test_tg_batch_return_final_only_compacts_final_capsule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        item_id = str(item["id"])
        kind = str(item["kind"])
        if item_id == "s0":
            return _make_worker_run({
                "id": item_id,
                "kind": kind,
                "result": {"primary_target": {"file": "src/app.py"}},
            })
        return _make_worker_run({
            "id": item_id,
            "kind": kind,
            "result": {
                "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
                "routing_backend": "RepoMap",
                "routing_reason": "source",
                "sidecar_used": False,
                "primary_target": {"file": item.get("file"), "line": 1},
                "coverage": {"huge": "z" * 6000},
            },
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {"id": "s0", "kind": "find", "query": "app"},
            {"id": "s1", "kind": "source", "file": "$prev.primary_target.file"},
        ],
        path=str(tmp_path),
        return_final_only=True,
    )
    payload = json.loads(raw)
    assert payload["result_incomplete"] is True
    assert len(payload["results"]) == 1
    assert payload["results"][0]["id"] == "s1"
    assert payload["results"][0]["result_incomplete"] is True
    final_res = payload["results"][0]["result"]
    assert final_res["compact_truncated"] is True
    assert final_res["primary_target"]["file"] == "src/app.py"
    assert "coverage" not in final_res


@pytest.mark.parametrize(
    "bad_ref",
    [
        "$prev",
        "$prev.__class__",
        "$prev._private",
        "$prev.primary_target.__dict__",
        "$steps[0]",
        "$steps[-1].file",
        "$steps[99].file",
        "$prev.a.b.c.d.e.f.g.h.i",
    ],
)
def test_pipeline_rejects_unsafe_or_invalid_refs(bad_ref: str) -> None:
    with pytest.raises(mcp_batch_pipeline.PipelineRefError):
        mcp_batch_pipeline.parse_pipeline_ref(bad_ref, step_index=1)


def test_pipeline_ref_at_step_zero_and_missing_field_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        return _make_worker_run({
            "id": str(item["id"]),
            "kind": str(item["kind"]),
            "result": {"definitions": []},
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    raw_step0 = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [{"id": "s0", "kind": "defs", "symbol": "$prev.primary_target.symbol"}],
        path=str(tmp_path),
    )
    p0 = json.loads(raw_step0)
    assert p0["result_incomplete"] is True
    assert p0["results"][0]["error"]["code"] == "invalid_input"

    raw_oob = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {"id": "s0", "kind": "defs", "symbol": "foo"},
            {"id": "s1", "kind": "source", "file": "$steps[0].definitions[0].file"},
        ],
        path=str(tmp_path),
    )
    p_oob = json.loads(raw_oob)
    assert p_oob["result_incomplete"] is True
    assert p_oob["results"][1]["error"]["code"] == "invalid_input"


def test_pipeline_enforces_path_confinement_on_chained_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("secret = 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(root))

    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        if item["id"] == "s0":
            return _make_worker_run({
                "id": "s0",
                "kind": "find",
                "result": {"primary_target": {"file": str(outside)}},
            })
        return _make_worker_run(
            mcp_batch_tools._run_item(
                mcp_server,
                item,
                str(request["path"]),
            )
        )

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {"id": "s0", "kind": "find", "query": "secret"},
            {
                "id": "s1",
                "kind": "search",
                "pattern": "secret",
                "path": "$prev.primary_target.file",
            },
        ],
        path=str(root),
        return_final_only=True,
    )
    payload = json.loads(raw)
    assert payload["result_incomplete"] is True
    assert payload["results"][0]["error"]["code"] == "invalid_input"


def test_pipeline_preflight_rejected_step_is_never_dispatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatched_ids: list[str] = []

    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        item_id = str(item["id"])
        dispatched_ids.append(item_id)
        return _make_worker_run({
            "id": item_id,
            "kind": str(item["kind"]),
            "result": {"definitions": [{"file": "src/app.py", "line": 1}]},
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {"id": "s0", "kind": "defs", "symbol": "$prev.primary_target.symbol"},
            {"id": "s1", "kind": "defs", "symbol": "valid_symbol"},
        ],
        path=str(tmp_path),
    )
    payload = json.loads(raw)
    assert payload["result_incomplete"] is True
    assert payload["results"][0]["id"] == "s0"
    assert payload["results"][0]["error"]["code"] == "invalid_input"
    assert payload["results"][1]["id"] == "s1"
    assert "result" in payload["results"][1]
    assert dispatched_ids == ["s1"]


def test_tg_batch_expanded_kinds_schema_and_return_final_only_4kb_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_kinds = {
        "search",
        "find",
        "defs",
        "refs",
        "callers",
        "source",
        "orient",
        "blast_radius",
        "edit_plan",
        "capsule",
        "importers",
        "scan",
        "sql",
    }
    assert expected_kinds <= set(mcp_batch_tools._KIND_TO_TOOL)
    schema = mcp_batch_tools.tg_batch.__annotations__["queries"].__metadata__[0].json_schema_extra
    items_schema = schema["items"]
    assert items_schema["required"] == ["id", "kind"]
    assert set(items_schema["properties"]["kind"]["enum"]) == set(mcp_batch_tools._KIND_TO_TOOL)

    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        return _make_worker_run({
            "id": str(item["id"]),
            "kind": str(item["kind"]),
            "result": {
                "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
                "routing_backend": "RepoMap",
                "routing_reason": "capsule",
                "sidecar_used": False,
                "rendered_context": "x" * 9000,
                "primary_target": {"file": "src/app.py", "symbol": "run", "line": 1},
            },
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)
    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [{"id": "c0", "kind": "capsule", "query": "run"}],
        path=str(tmp_path),
        return_final_only=True,
    )
    assert len(raw.encode("utf-8")) <= 4000
    payload = json.loads(raw)
    assert len(payload["results"]) == 1
    assert payload["results"][0]["id"] == "c0"


def test_tg_sql_helper_executes_read_only_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "mod.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    raw = mcp_server.tg_sql(
        "SELECT symbol, kind FROM symbols WHERE symbol = 'greet'", path=str(tmp_path)
    )
    payload = json.loads(raw)
    assert payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert any(row.get("symbol") == "greet" for row in payload.get("rows", []))


def test_tg_batch_return_final_only_non_ascii_and_long_id_under_4000_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        return _make_worker_run({
            "id": str(item["id"]),
            "kind": "capsule",
            "result": {
                "version": 1,
                "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
                "routing_backend": "RepoMap",
                "routing_reason": "capsule",
                "sidecar_used": False,
                "rendered_context": "é" * 5000,
            },
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)
    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [{"id": "long-id-" + ("x" * 5000), "kind": "capsule", "query": "run"}],
        path=str(tmp_path),
        return_final_only=True,
    )
    assert len(raw.encode("utf-8")) <= 4000
    assert "error" not in json.loads(raw)["results"][0]


def test_tg_batch_search_context_with_max_results_one_keeps_actual_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    if not RipgrepBackend().is_available():
        pytest.skip("rg binary not installed")

    sample = tmp_path / "sample.txt"
    sample.write_text("before\nneedle\nafter\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {
                "id": "json_ctx",
                "kind": "search",
                "pattern": "needle",
                "path": str(sample),
                "context": 1,
                "max_results": 1,
                "structured_json": True,
            },
            {
                "id": "plain_ctx",
                "kind": "search",
                "pattern": "needle",
                "path": str(sample),
                "context": 1,
                "max_results": 1,
                "structured_json": False,
            },
        ],
        path=str(tmp_path),
    )
    payload = json.loads(raw)
    assert payload["result_incomplete"] is False
    json_item = payload["results"][0]["result"]
    assert json_item["total_matches"] == 1
    assert json_item["rendered_match_count"] == 1
    assert json_item["omitted_matches"] == 0
    assert json_item["truncated"] is False
    needle_rows = [row for row in json_item["matches"] if row["text"] == "needle"]
    context_rows = [row for row in json_item["matches"] if row["text"] in {"before", "after"}]
    assert len(needle_rows) == 1
    assert "kind" not in needle_rows[0]
    assert len(context_rows) == 2
    assert all(row.get("kind") == "context" for row in context_rows)

    plain_item = payload["results"][1]["result"]
    assert "  2: needle" in plain_item
    assert "  1- before" in plain_item
    assert "  3- after" in plain_item
    assert "output truncated" not in plain_item


def test_tg_batch_plain_empty_and_count_timeouts_mark_item_and_batch_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends import ripgrep_backend as rg_mod
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    sample = tmp_path / "sample.txt"
    sample.write_text("needle\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    backend = RipgrepBackend()
    monkeypatch.setattr(backend, "_get_binary_name", lambda: "rg")

    def fake_run_subprocess(cmd, **_kwargs):
        if "timeout_empty" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0, output=b"")
        if "timeout_count_zero" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0, output=b"")
        if "timeout_count_one" in cmd:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0, output=b"1\n")
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout=b"", stderr=b"")

    monkeypatch.setattr(rg_mod, "run_subprocess", fake_run_subprocess)

    pipeline = MagicMock()
    pipeline.get_backend.return_value = backend
    pipeline.selected_backend_name = "RipgrepBackend"
    pipeline.selected_backend_reason = "rg_json"
    pipeline.fallback_reason = None
    pipeline.selected_gpu_device_ids = []
    pipeline.selected_gpu_chunk_plan_mb = []
    monkeypatch.setattr(mcp_server, "Pipeline", lambda **_kwargs: pipeline)

    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        return _make_worker_run(mcp_batch_tools._run_item(mcp_server, item, str(request["path"])))

    @contextlib.contextmanager
    def fake_parent_admission():
        yield lambda: None

    monkeypatch.setattr(mcp_batch_tools, "snapshot_admission", fake_parent_admission)
    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    timeout_payload = json.loads(
        mcp_batch_tools.run_tg_batch(
            mcp_server,
            [
                {
                    "id": "empty_timeout",
                    "kind": "search",
                    "pattern": "timeout_empty",
                    "path": str(sample),
                    "structured_json": False,
                    "count_matches": False,
                },
                {
                    "id": "count_zero_timeout",
                    "kind": "search",
                    "pattern": "timeout_count_zero",
                    "path": str(sample),
                    "structured_json": False,
                    "count_matches": True,
                },
                {
                    "id": "count_one_timeout",
                    "kind": "search",
                    "pattern": "timeout_count_one",
                    "path": str(sample),
                    "structured_json": False,
                    "count_matches": True,
                },
            ],
            path=str(tmp_path),
        )
    )
    assert timeout_payload["result_incomplete"] is True
    for item_result in timeout_payload["results"]:
        assert item_result.get("result_incomplete") is True
    assert "timeout and was stopped" in timeout_payload["results"][0]["result"]
    assert (
        "rg count search timed out; returning the partial tally"
        in timeout_payload["results"][1]["result"]
    )
    assert (
        "rg count search timed out; returning the partial tally"
        in timeout_payload["results"][2]["result"]
    )

    clean_payload = json.loads(
        mcp_batch_tools.run_tg_batch(
            mcp_server,
            [
                {
                    "id": "clean_miss",
                    "kind": "search",
                    "pattern": "clean_miss",
                    "path": str(sample),
                    "structured_json": False,
                    "count_matches": False,
                }
            ],
            path=str(tmp_path),
        )
    )
    assert clean_payload["result_incomplete"] is False
    assert clean_payload["results"][0].get("result_incomplete") is not True
    assert clean_payload["results"][0]["result"].startswith(
        f"No matches found for 'clean_miss' in {sample}."
    )


def _stub_pipeline_search(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    search_fn,
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    backend = RipgrepBackend()
    monkeypatch.setattr(backend, "_get_binary_name", lambda: "rg")
    monkeypatch.setattr(backend, "search", search_fn)

    pipeline = MagicMock()
    pipeline.get_backend.return_value = backend
    pipeline.selected_backend_name = "RipgrepBackend"
    pipeline.selected_backend_reason = "rg_json"
    pipeline.fallback_reason = None
    pipeline.selected_gpu_device_ids = []
    pipeline.selected_gpu_chunk_plan_mb = []
    monkeypatch.setattr(mcp_server, "Pipeline", lambda **_kwargs: pipeline)

    @contextlib.contextmanager
    def fake_parent_admission():
        yield lambda: None

    monkeypatch.setattr(mcp_batch_tools, "snapshot_admission", fake_parent_admission)
    monkeypatch.setattr(
        mcp_batch_tools,
        "run_contained_worker",
        lambda request, _end, cancel_event=None: _make_worker_run(
            mcp_batch_tools._run_item(
                mcp_server,
                dict(request["item"]),
                str(request["path"]),  # type: ignore[arg-type]
            )
        ),
    )


def test_plain_search_max_results_zero_reports_truncation_not_counts_and_marks_batch_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_search_bounds
    from tensor_grep.core.result import SearchResult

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
    _stub_pipeline_search(
        tmp_path,
        monkeypatch,
        lambda *_args, **_kwargs: SearchResult(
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

    payload = json.loads(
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
    assert payload["result_incomplete"] is True
    assert payload["results"][0]["result_incomplete"] is True


def test_plain_search_clean_file_containing_incompleteness_phrases_is_not_marked_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_search_bounds
    from tensor_grep.core.result import SearchResult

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

    _stub_pipeline_search(tmp_path, monkeypatch, fake_search)

    out_phrases = mcp_server.tg_search(
        pattern="incomplete",
        path=str(clean_phrases),
        structured_json=False,
    )
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_phrases) is False

    out_named = mcp_server.tg_search(
        pattern="needle",
        path=str(named_file),
        structured_json=False,
    )
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_named) is False

    out_zero = mcp_server.tg_search(
        pattern="Search result is incomplete",
        path=str(named_file),
        structured_json=False,
    )
    assert mcp_search_bounds.mcp_plain_search_output_is_incomplete(out_zero) is False

    payload = json.loads(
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
    assert payload["result_incomplete"] is False
    for item_result in payload["results"]:
        assert item_result.get("result_incomplete") is not True


def test_compact_final_batch_response_marks_compacted_json_incomplete_and_keeps_small_complete() -> (
    None
):
    small_slots: list[dict[str, object]] = [
        {
            "id": "small",
            "kind": "search",
            "result": {"matches": [{"text": "ok"}], "total_matches": 1},
        }
    ]
    small_compacted = mcp_batch_pipeline.compact_final_batch_response(small_slots, max_bytes=4000)
    assert len(small_compacted) == 1
    assert "result_incomplete" not in small_compacted[0]
    assert small_compacted[0]["result"] == small_slots[0]["result"]

    large_slots: list[dict[str, object]] = [
        {
            "id": "large",
            "kind": "search",
            "result": {
                "matches": [{"text": f"match-{i}-" + ("x" * 200)} for i in range(20)],
                "total_matches": 20,
            },
        }
    ]
    large_compacted = mcp_batch_pipeline.compact_final_batch_response(large_slots, max_bytes=1000)
    assert len(large_compacted) == 1
    assert large_compacted[0].get("result_incomplete") is True
    assert large_compacted[0]["result"]["compact_truncated"] is True  # type: ignore[index]


def test_tg_batch_return_final_only_preserves_earlier_step_incompleteness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_worker(request: dict[str, object], item_end: float, cancel_event=None) -> WorkerRun:
        del item_end, cancel_event
        item = dict(request["item"])  # type: ignore[arg-type]
        item_id = str(item["id"])
        kind = str(item["kind"])
        if item_id == "s0":
            return _make_worker_run({
                "id": item_id,
                "kind": kind,
                "result": {
                    "citations": [{"path": "a.py", "start_line": 1, "end_line": 1}],
                    "omitted": 2,
                },
                "result_incomplete": True,
            })
        return _make_worker_run({
            "id": item_id,
            "kind": kind,
            "result": {"ok": True},
        })

    monkeypatch.setattr(mcp_batch_tools, "run_contained_worker", fake_worker)

    raw = mcp_batch_tools.run_tg_batch(
        mcp_server,
        [
            {"id": "s0", "kind": "search", "pattern": "a"},
            {"id": "s1", "kind": "search", "pattern": "b"},
        ],
        path=str(tmp_path),
        return_final_only=True,
    )
    payload = json.loads(raw)
    assert payload["result_incomplete"] is True
    assert len(payload["results"]) == 1
    assert payload["results"][0]["id"] == "s1"
    assert "result_incomplete" not in payload["results"][0]


def test_compact_final_batch_response_unmodified_non_finite_json_not_marked_incomplete() -> None:
    slots: list[dict[str, object]] = [
        {
            "id": "s1",
            "kind": "search",
            "result": {"score": float("nan"), "matches": []},
        }
    ]
    compacted = mcp_batch_pipeline.compact_final_batch_response(slots, max_bytes=4000)
    assert len(compacted) == 1
    assert "result_incomplete" not in compacted[0]
