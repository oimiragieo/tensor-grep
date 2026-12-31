"""Unit tests for FastContext bounded multi-turn parallel read-only explorer."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import fast_context, mcp_batch_tools, mcp_server
from tensor_grep.cli.fast_context import run_fast_context_explore
from tensor_grep.cli.main import app


def _seed_sample_repo(root: Path) -> None:
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    padding = "\n".join(f"def helper_filler_{i}(x):\n    return x + {i}\n" for i in range(45))
    (root / "src" / "auth_gate.py").write_text(
        padding
        + "\ndef verify_jwt_signature(token: str, secret: str) -> bool:\n"
        + "    # Validate HMAC signature and expiration claim.\n"
        + "    return bool(token and secret)\n"
        + padding,
        encoding="utf-8",
    )
    (root / "src" / "billing.py").write_text(
        padding
        + "\ndef compute_invoice_total(subtotal: float, tax_rate: float) -> float:\n"
        + "    return round(subtotal * (1.0 + tax_rate), 2)\n"
        + padding,
        encoding="utf-8",
    )
    (root / "tests" / "test_auth_gate.py").write_text(
        "from src.auth_gate import verify_jwt_signature\n\n"
        "def test_verify_jwt_signature():\n"
        "    assert verify_jwt_signature('tok', 'sec') is True\n",
        encoding="utf-8",
    )


def test_fast_context_explore_achieves_40_pct_token_reduction_and_localizes_target(
    tmp_path: Path,
) -> None:
    _seed_sample_repo(tmp_path)
    result = run_fast_context_explore(
        query="verify_jwt_signature token secret",
        path=str(tmp_path),
        max_turns=3,
        max_workers=4,
        max_tokens=2000,
    )
    assert result["mode"] == "fast_context"
    assert result["read_only"] is True
    assert result["turns_used"] >= 2
    assert result["parallel_workers"] <= 4
    assert result["parallel_ops"] >= 3
    assert Path(result["primary_target"]["file"]).name == "auth_gate.py"
    assert result["spans"]
    assert any("verify_jwt_signature" in span["text"] for span in result["spans"])
    budget = result["token_budget"]
    assert budget["naive_full_file_tokens"] > budget["compacted_tokens"]
    assert budget["token_reduction_pct"] >= 40.0


def test_mcp_tg_explore_fast_context_and_tg_batch_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_sample_repo(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    explore_raw = mcp_server.tg_explore(
        action="fast_context",
        path=str(tmp_path),
        query="compute_invoice_total tax_rate",
        max_turns=2,
        max_tokens=2000,
    )
    explore_payload = json.loads(explore_raw)
    assert explore_payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert explore_payload["mode"] == "fast_context"
    assert Path(explore_payload["primary_target"]["file"]).name == "billing.py"
    assert explore_payload["token_budget"]["token_reduction_pct"] >= 40.0

    missing_query_raw = mcp_server.tg_explore(action="fast_context", path=str(tmp_path))
    missing_payload = json.loads(missing_query_raw)
    assert missing_payload["error"]["code"] == "invalid_input"
    assert missing_payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION

    # Also verify tg_batch dispatch item helper handles kind='fast_context' cleanly
    batch_item = mcp_batch_tools._run_item(
        mcp_server,
        {"id": "fc0", "kind": "fast_context", "query": "verify_jwt_signature"},
        str(tmp_path),
    )
    assert "error" not in batch_item
    assert batch_item["kind"] == "fast_context"
    assert Path(batch_item["result"]["primary_target"]["file"]).name == "auth_gate.py"


def test_tg_prepare_fast_context_cli_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_sample_repo(tmp_path)
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")
    completed = CliRunner().invoke(
        app,
        [
            "prepare",
            str(tmp_path),
            "verify_jwt_signature",
            "--fast-context",
            "--json",
        ],
    )
    assert completed.exit_code == 0, completed.output
    payload = json.loads(completed.stdout)
    assert Path(payload["primary_target"]["file"]).name == "auth_gate.py"
    fc = payload["fast_context"]
    assert fc["mode"] == "fast_context"
    assert fc["read_only"] is True
    assert fc["token_budget"]["token_reduction_pct"] >= 40.0


def test_fast_context_refuses_outside_root_symlink_and_windows_junction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    _seed_sample_repo(project)
    outside.mkdir()
    (outside / "secret_vault.py").write_text(
        "def secret_vault_token():\n    return 'SUPER_SECRET_OUTSIDE_VALUE'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TG_MCP_ROOT", str(project))

    outside_payload = json.loads(
        mcp_server.tg_explore(
            action="fast_context",
            path=str(outside),
            query="secret_vault_token",
        )
    )
    assert outside_payload["error"]["code"] == "invalid_input"
    assert "must stay within" in outside_payload["error"]["message"]

    created_link = False
    link_file = project / "src" / "escape_secret.py"
    try:
        link_file.symlink_to(outside / "secret_vault.py")
        created_link = True
    except (OSError, NotImplementedError):
        pass

    junction_dir = project / "src" / "escape_junction"
    created_junction = False
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_dir), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        created_junction = proc.returncode == 0 and junction_dir.exists()

    try:
        assert created_link or created_junction, "expected symlink or Windows junction fixture"
        explored = run_fast_context_explore(
            query="secret_vault_token SUPER_SECRET_OUTSIDE_VALUE",
            path=str(project),
            max_turns=3,
        )
        all_text = "\n".join(s["text"] for s in explored["spans"])
        assert "SUPER_SECRET_OUTSIDE_VALUE" not in all_text
        assert all("secret_vault" not in entry["file"] for entry in explored["localized_files"])

        if created_link:
            with pytest.raises(ValueError, match=r"symlink|reparse"):
                run_fast_context_explore(query="secret_vault_token", path=str(link_file))
        if created_junction:
            with pytest.raises(ValueError, match=r"symlink|reparse"):
                run_fast_context_explore(query="secret_vault_token", path=str(junction_dir))
    finally:
        if created_junction:
            subprocess.run(["cmd", "/c", "rmdir", str(junction_dir)], check=False)
        if created_link and link_file.exists():
            link_file.unlink()


def test_fast_context_strict_token_cap_oversized_first_span_and_bounds(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    huge_line = "token_target " + ("x" * 1200)
    (tmp_path / "src" / "huge.py").write_text(
        f"def verify_oversized_span():\n    return {huge_line!r}\n",
        encoding="utf-8",
    )

    capped = run_fast_context_explore(
        query="verify_oversized_span",
        path=str(tmp_path),
        max_turns=3,
        max_tokens=64,
        max_repo_files=50_000,
    )
    assert capped["token_budget"]["max_tokens"] == 64
    assert capped["token_budget"]["compacted_tokens"] <= 64
    assert capped["spans"]
    assert all(span["token_estimate"] <= 64 for span in capped["spans"])
    assert (
        sum(span["token_estimate"] for span in capped["spans"])
        == (capped["token_budget"]["compacted_tokens"])
    )

    sub64 = run_fast_context_explore(
        query="verify_oversized_span",
        path=str(tmp_path),
        max_turns=3,
        max_tokens=32,
        max_repo_files=50_000,
    )
    assert sub64["token_budget"]["max_tokens"] == 32
    assert sub64["token_budget"]["compacted_tokens"] <= 32

    upper = run_fast_context_explore(
        query="verify_oversized_span",
        path=str(tmp_path),
        max_tokens=1_000_000,
    )
    assert upper["token_budget"]["max_tokens"] == 32_768


def test_fast_context_honors_expired_and_mid_turn_deadlines_and_batch_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_sample_repo(tmp_path)
    expired = run_fast_context_explore(
        query="verify_jwt_signature",
        path=str(tmp_path),
        max_turns=3,
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert expired["incomplete"] == {
        "status": True,
        "cause": "deadline",
        "budget_remediable": True,
    }
    assert expired["spans"] == []

    orig_slice = fast_context._slice_file_spans_worker
    entered = threading.Event()
    release = threading.Event()

    def _slow_slice(args):
        entered.set()
        release.wait(20)
        return orig_slice(args)

    monkeypatch.setattr(fast_context, "_slice_file_spans_worker", _slow_slice)
    t0 = time.monotonic()
    try:
        mid_timeout = run_fast_context_explore(
            query="verify_jwt_signature compute_invoice_total",
            path=str(tmp_path),
            max_turns=3,
            deadline_monotonic=time.monotonic() + 0.4,
        )
    finally:
        release.set()
    elapsed = time.monotonic() - t0
    assert entered.is_set()
    assert elapsed < 8  # 20 when the deadline is ignored
    assert mid_timeout["incomplete"]["status"] is True
    assert mid_timeout["incomplete"]["cause"] == "deadline"

    (tmp_path / "src" / "auth_gate_extra.py").write_text(
        "def extra_auth_helper():\n    return True\n", encoding="utf-8"
    )
    orig_score = fast_context._score_file_worker
    t3_entered = threading.Event()
    t3_release = threading.Event()

    def _slow_t3_score(args):
        if bool(args[3]):  # Turn 3 neighbor scoring passes is_neighbor=True
            t3_entered.set()
            t3_release.wait(4.0)
        return orig_score(args)

    monkeypatch.setattr(fast_context, "_score_file_worker", _slow_t3_score)
    t0_t3 = time.monotonic()
    try:
        # Leave headroom for turns 1-2 on busy CI runners while still cancelling well before wait(4.0).
        t3_timeout = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=3,
            deadline_monotonic=time.monotonic() + 1.5,
        )
    finally:
        t3_release.set()
    assert t3_entered.is_set()
    assert (time.monotonic() - t0_t3) < 3.0
    assert t3_timeout["turns_used"] == 3
    assert t3_timeout["incomplete"] == {
        "status": True,
        "cause": "deadline",
        "budget_remediable": True,
    }

    assert "fast_context" in mcp_batch_tools._DEADLINE_KINDS

    # Semaphore permits for cancelled queued futures are released immediately on timeout
    queued_entered = threading.Event()
    queued_release = threading.Event()
    sem_target = fast_context._MAX_GLOBAL_FAST_CONTEXT_WORKERS
    orig_wait = fast_context.wait
    pending_at_wait: list[int] = []

    def _spy_wait(fs, *args, **kwargs):
        pending_at_wait.append(len(fs))
        return orig_wait(fs, *args, **kwargs)

    def _blocking_worker(item: int) -> int:
        queued_entered.set()
        queued_release.wait(2.0)
        return item

    with monkeypatch.context() as mp:
        mp.setattr(fast_context, "wait", _spy_wait)
        try:
            sem_results, sem_timed_out = fast_context._run_bounded_pool(
                _blocking_worker,
                list(range(12)),
                max_workers=2,
                thread_name_prefix="tg-sem-test",
                deadline_monotonic=time.monotonic() + 0.3,
            )
        finally:
            queued_release.set()
    # Wait briefly for the 2 active threads to run finally: release()
    deadline_spin = time.monotonic() + 1.0
    while (
        fast_context._FAST_CONTEXT_WORKER_SEMAPHORE._value < sem_target
        and time.monotonic() < deadline_spin
    ):
        time.sleep(0.01)
    assert pending_at_wait and pending_at_wait[0] == 12
    assert queued_entered.is_set()
    assert sem_timed_out is True
    assert len(sem_results) == 0
    assert fast_context._FAST_CONTEXT_WORKER_SEMAPHORE._value == sem_target

    # max_repo_files exact-cap boundary is NOT flagged as incomplete; over-cap IS flagged
    exact_cap = run_fast_context_explore(
        query="verify_jwt_signature",
        path=str(tmp_path),
        max_turns=2,
        max_repo_files=4,
    )
    assert exact_cap["incomplete"] == {
        "status": False,
        "cause": None,
        "budget_remediable": False,
    }

    # max_repo_files truncation sets incomplete cause="max_repo_files", budget_remediable=True
    repo_capped = run_fast_context_explore(
        query="verify_jwt_signature",
        path=str(tmp_path),
        max_turns=2,
        max_repo_files=1,
    )
    assert repo_capped["incomplete"] == {
        "status": True,
        "cause": "max_repo_files",
        "budget_remediable": True,
    }

    # unreadable walk sets incomplete cause="unreadable", budget_remediable=False
    def _unreadable_walk(root, *, max_files, deadline_monotonic, deadline_hit, unreadable_hit):
        unreadable_hit.hit = True
        return []

    with monkeypatch.context() as mp:
        mp.setattr(fast_context._repo_map, "_iter_repo_files", _unreadable_walk)
        unreadable_res = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=2,
        )
    assert unreadable_res["incomplete"] == {
        "status": True,
        "cause": "unreadable",
        "budget_remediable": False,
    }
    monkeypatch.setattr(fast_context, "_slice_file_spans_worker", orig_slice)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    batch_item = mcp_batch_tools._run_item(
        mcp_server,
        {"id": "fc_dl", "kind": "fast_context", "query": "verify_jwt_signature"},
        str(tmp_path),
        remaining=5.0,
    )
    assert "error" not in batch_item
    assert Path(batch_item["result"]["primary_target"]["file"]).name == "auth_gate.py"


def test_fast_context_discloses_oversized_files_and_ignores_binary_nuls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_sample_repo(tmp_path)
    (tmp_path / "src" / "blob.bin").write_bytes(b"\x00\x01\x02verify_jwt_signature\x00")

    complete_with_binary = run_fast_context_explore(
        query="verify_jwt_signature",
        path=str(tmp_path),
        max_turns=2,
    )
    assert complete_with_binary["incomplete"] == {
        "status": False,
        "cause": None,
        "budget_remediable": False,
    }

    monkeypatch.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
    oversized = run_fast_context_explore(
        query="verify_jwt_signature",
        path=str(tmp_path),
        max_turns=2,
    )
    assert oversized["spans"] == []
    assert oversized["incomplete"]["status"] is True
    assert oversized["incomplete"]["cause"] == "max_parse_bytes"
    assert oversized["incomplete"]["budget_remediable"] is True
    assert oversized["incomplete"]["omitted_oversized_files"] >= 1


def test_fast_context_discloses_unreadable_files_and_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_sample_repo(tmp_path)
    orig_read = fast_context.read_confined

    def _permission_denied(root: Path, file_path: Path, limit: int, **kwargs):
        if file_path.name == "auth_gate.py":
            raise PermissionError(f"denied: {file_path}")
        return orig_read(root, file_path, limit, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(fast_context, "read_confined", _permission_denied)
        unreadable = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=2,
        )
    assert unreadable["incomplete"]["status"] is True
    assert unreadable["incomplete"]["cause"] == "unreadable"
    assert unreadable["incomplete"]["budget_remediable"] is False
    assert unreadable["incomplete"]["omitted_unreadable_files"] == 1

    # Unreadable must outrank deadline and max_parse_bytes.
    def _walk_both(root, *, max_files, deadline_monotonic, deadline_hit, unreadable_hit):
        deadline_hit.hit = True
        unreadable_hit.hit = True
        return []

    with monkeypatch.context() as mp:
        mp.setattr(fast_context._repo_map, "_iter_repo_files", _walk_both)
        both_res = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=2,
            deadline_monotonic=time.monotonic() - 1.0,
        )
    assert both_res["incomplete"]["status"] is True
    assert both_res["incomplete"]["cause"] == "unreadable"
    assert both_res["incomplete"]["budget_remediable"] is False

    # Unreadable in Turn 2 slice worker also discloses and outranks max_parse_bytes.
    orig_slice = fast_context._slice_file_spans_worker

    def _t2_unreadable(args):
        _, cand, *_ = args
        if Path(str(cand["file"])).name == "auth_gate.py":
            return {
                "file": str(cand["file"]),
                "spans": [],
                "full_file_tokens": 0,
                "_read_omission": "unreadable",
            }
        return orig_slice(args)

    with monkeypatch.context() as mp:
        mp.setattr(fast_context, "_slice_file_spans_worker", _t2_unreadable)
        t2_res = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=2,
        )
    assert t2_res["incomplete"]["status"] is True
    assert t2_res["incomplete"]["cause"] == "unreadable"
    assert t2_res["incomplete"]["budget_remediable"] is False
    assert t2_res["incomplete"]["omitted_unreadable_files"] == 1

    # Deadline and max_repo_files both outrank max_parse_bytes.
    with monkeypatch.context() as mp:
        mp.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
        cap_and_size = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=2,
            max_repo_files=1,
        )
        dl_and_size = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=2,
            deadline_monotonic=time.monotonic() - 1.0,
        )
    assert cap_and_size["incomplete"]["cause"] == "max_repo_files"
    assert cap_and_size["incomplete"]["budget_remediable"] is True
    assert dl_and_size["incomplete"]["cause"] == "deadline"
    assert dl_and_size["incomplete"]["budget_remediable"] is True


def test_prepare_fast_context_preserves_incompleteness_compact_and_cli_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli.fast_context import enrich_prepare_payload_with_fast_context
    from tensor_grep.cli.output_envelope import _scan_incomplete, _scan_truncation_warning
    from tensor_grep.cli.prepare_format import format_prepare_compact_json

    _seed_sample_repo(tmp_path)
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")

    # 1. Expired deadline in enrich_prepare_payload_with_fast_context
    dl_payload: dict[str, Any] = {"version": 1, "path": str(tmp_path), "query": "verify"}
    enrich_prepare_payload_with_fast_context(
        dl_payload,
        query="verify_jwt_signature",
        path=str(tmp_path),
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert dl_payload["fast_context"]["incomplete"]["cause"] == "deadline"
    assert dl_payload["fast_context_limit"]["cause"] == "deadline"
    assert dl_payload["result_incomplete"] is True
    assert dl_payload["incomplete_reason_class"] == "deadline"
    assert dl_payload["partial"] is True
    assert dl_payload["partial_reason"] == "deadline"
    assert dl_payload["deadline_limit"]["fast_context"] is True
    assert _scan_incomplete(dl_payload) is True
    dl_warn = _scan_truncation_warning(dl_payload)
    assert dl_warn is not None and "--deadline" in dl_warn

    # 1b. Unreadable FastContext overrides preexisting scan_limit class to unreadable_path
    orig_read = fast_context.read_confined

    def _deny_auth(root: Path, file_path: Path, limit: int, **kwargs):
        if file_path.name == "auth_gate.py":
            raise PermissionError(f"denied: {file_path}")
        return orig_read(root, file_path, limit, **kwargs)

    unreadable_payload: dict[str, Any] = {
        "version": 1,
        "path": str(tmp_path),
        "query": "verify",
        "incomplete_reason_class": "scan_limit",
    }
    with monkeypatch.context() as mp:
        mp.setattr(fast_context, "read_confined", _deny_auth)
        enrich_prepare_payload_with_fast_context(
            unreadable_payload,
            query="verify_jwt_signature",
            path=str(tmp_path),
        )
    assert unreadable_payload["fast_context_limit"]["cause"] == "unreadable"
    assert unreadable_payload["incomplete_reason_class"] == "unreadable_path"
    assert _scan_incomplete(unreadable_payload) is True
    unreadable_warn = _scan_truncation_warning(unreadable_payload)
    assert unreadable_warn is not None
    assert "unreadable paths" in unreadable_warn
    assert "does NOT help" in unreadable_warn

    # 2. Compact mode preserves fast_context_limit + incomplete_reason_class even when trimmed
    oversized_compact: dict[str, Any] = {
        "version": 1,
        "schema_version": 1,
        "routing_backend": "RepoMap",
        "routing_reason": "prepare",
        "prepare_version": 1,
        "path": str(tmp_path),
        "query": "verify_jwt_signature",
        "primary_target": {"file": "src/auth_gate.py", "line": 1, "symbol": "verify"},
        "next_action": {"action": {"type": "inspect"}},
        "blast_radius_floor": {"callers_count": 0, "source": "repo_map"},
        "context_consistency": {"status": "consistent"},
        "ask_user_before_editing": {"required": False},
        "confidence": {"overall": 0.9},
        "rollback": {"supported": False},
        "validation_commands": ["pytest"],
        "large_extra_padding": "x" * 5000,
    }
    monkeypatch.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
    enrich_prepare_payload_with_fast_context(
        oversized_compact,
        query="verify_jwt_signature",
        path=str(tmp_path),
    )
    assert oversized_compact["incomplete_reason_class"] == "scan_limit"
    compact_doc = json.loads(format_prepare_compact_json(oversized_compact))
    assert compact_doc["result_incomplete"] is True
    assert compact_doc["incomplete_reason_class"] == "scan_limit"
    assert compact_doc["fast_context_limit"]["cause"] == "max_parse_bytes"

    # 3. CLI `tg prepare --fast-context` exits 2 in --json, --compact, and text modes.
    #    Stub _build_prepare_payload to return a complete base payload so prepare_service's
    #    pre-existing source_coverage -> partial_reason="deadline" stamp under tiny
    #    TENSOR_GREP_MAX_PARSE_BYTES does not mask FastContext's scan_limit assertion.
    from tensor_grep.cli import main as cli_main

    def _clean_prepare_payload(**kwargs: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "schema_version": 1,
            "routing_backend": "RepoMap",
            "routing_reason": "prepare",
            "prepare_version": 1,
            "path": str(tmp_path),
            "query": "verify_jwt_signature",
            "primary_target": {"file": "src/auth_gate.py", "line": 1, "symbol": "verify"},
            "next_action": {"action": {"type": "inspect"}},
            "blast_radius_floor": {"callers_count": 0, "source": "repo_map"},
            "context_consistency": {"status": "consistent"},
            "ask_user_before_editing": {"required": False},
            "confidence": {"overall": 0.9},
            "rollback": {"supported": False},
            "validation_commands": ["pytest"],
        }

    with monkeypatch.context() as mp:
        mp.setattr(cli_main, "_build_prepare_payload", _clean_prepare_payload)
        json_res = CliRunner().invoke(
            app,
            ["prepare", str(tmp_path), "verify_jwt_signature", "--fast-context", "--json"],
        )
        compact_res = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
                "--json",
                "--compact",
            ],
        )
        text_res = CliRunner().invoke(
            app,
            ["prepare", str(tmp_path), "verify_jwt_signature", "--fast-context"],
        )

    assert json_res.exit_code == 2, json_res.output
    json_doc = json.loads(json_res.stdout)
    assert json_doc["result_incomplete"] is True
    assert json_doc["incomplete_reason_class"] == "scan_limit"
    assert json_doc["fast_context_limit"]["cause"] == "max_parse_bytes"
    assert json_doc["fast_context"]["incomplete"]["cause"] == "max_parse_bytes"

    assert compact_res.exit_code == 2, compact_res.output
    compact_cli_doc = json.loads(compact_res.stdout)
    assert compact_cli_doc["result_incomplete"] is True
    assert compact_cli_doc["incomplete_reason_class"] == "scan_limit"
    assert compact_cli_doc["fast_context_limit"]["cause"] == "max_parse_bytes"

    assert text_res.exit_code == 2, text_res.output
    assert "warning: INCOMPLETE RESULT:" in text_res.stdout
    assert "TENSOR_GREP_MAX_PARSE_BYTES" in text_res.stdout

    # 4. Positive control: complete prepare --fast-context exits 0 with incomplete.status False
    monkeypatch.delenv("TENSOR_GREP_MAX_PARSE_BYTES", raising=False)
    ok_res = CliRunner().invoke(
        app,
        ["prepare", str(tmp_path), "verify_jwt_signature", "--fast-context", "--json"],
    )
    assert ok_res.exit_code == 0, ok_res.output
    ok_doc = json.loads(ok_res.stdout)
    assert ok_doc["fast_context"]["incomplete"] == {
        "status": False,
        "cause": None,
        "budget_remediable": False,
    }
    assert "fast_context_limit" not in ok_doc
    assert ok_doc.get("result_incomplete") is not True


def test_run_bounded_pool_harvests_completed_unreadable_omission_at_deadline_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_sample_repo(tmp_path)
    release_slow = threading.Event()
    unreadable_done = threading.Event()
    orig_wait = fast_context.wait
    now = [100.0]

    def _fake_monotonic() -> float:
        return now[0]

    def _pool_worker(item: str) -> dict[str, Any]:
        if item == "unreadable":
            unreadable_done.set()
            return {"file": "denied.py", "_read_omission": "unreadable"}
        release_slow.wait(2.0)
        return {"file": "slow.py", "score": 1}

    def _boundary_wait(fs, *args, **kwargs):
        # Wait deterministically for the unreadable future to finish, then expire the clock
        # BEFORE returning (done, pending) -- mimicking completion right at the deadline boundary.
        assert unreadable_done.wait(2.0)
        done, pending = orig_wait(fs, timeout=0.5, return_when=fast_context.FIRST_COMPLETED)
        now[0] = 200.0
        return done, pending

    with monkeypatch.context() as mp:
        mp.setattr(fast_context.time, "monotonic", _fake_monotonic)
        mp.setattr(fast_context, "wait", _boundary_wait)
        try:
            results, timed_out = fast_context._run_bounded_pool(
                _pool_worker,
                ["unreadable", "slow"],
                max_workers=2,
                thread_name_prefix="tg-boundary-test",
                deadline_monotonic=105.0,
            )
        finally:
            release_slow.set()

    assert timed_out is True
    assert results == [{"file": "denied.py", "_read_omission": "unreadable"}]

    # End-to-end in run_fast_context_explore: completed unreadable omission beats deadline.
    now[0] = 100.0
    unreadable_done.clear()
    release_slow.clear()
    orig_score = fast_context._score_file_worker

    def _boundary_score(args):
        _, fp, *_ = args
        if fp.name == "auth_gate.py":
            unreadable_done.set()
            return {"file": str(fp), "_read_omission": "unreadable"}
        release_slow.wait(2.0)
        return orig_score(args)

    with monkeypatch.context() as mp:
        mp.setattr(fast_context.time, "monotonic", _fake_monotonic)
        mp.setattr(fast_context, "wait", _boundary_wait)
        mp.setattr(fast_context, "_score_file_worker", _boundary_score)
        try:
            explored = run_fast_context_explore(
                query="verify_jwt_signature",
                path=str(tmp_path),
                max_turns=2,
                max_workers=2,
                deadline_monotonic=105.0,
            )
        finally:
            release_slow.set()

    assert explored["incomplete"] == {
        "status": True,
        "cause": "unreadable",
        "budget_remediable": False,
        "omitted_unreadable_files": 1,
    }


def test_prepare_fast_context_mixed_cause_precedence_unreadable_gt_deadline_gt_scan_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import main as cli_main
    from tensor_grep.cli.fast_context import enrich_prepare_payload_with_fast_context
    from tensor_grep.cli.output_envelope import _scan_incomplete, _scan_truncation_warning
    from tensor_grep.cli.prepare_format import format_prepare_compact_json

    _seed_sample_repo(tmp_path)
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")

    def _base_payload() -> dict[str, Any]:
        return {
            "version": 1,
            "schema_version": 1,
            "routing_backend": "RepoMap",
            "routing_reason": "prepare",
            "prepare_version": 1,
            "path": str(tmp_path),
            "query": "verify_jwt_signature",
            "primary_target": {"file": "src/auth_gate.py", "line": 1, "symbol": "verify"},
            "next_action": {"action": {"type": "inspect"}},
            "blast_radius_floor": {"callers_count": 0, "source": "repo_map"},
            "context_consistency": {"status": "consistent"},
            "ask_user_before_editing": {"required": False},
            "confidence": {"overall": 0.9},
            "rollback": {"supported": False},
            "validation_commands": ["pytest"],
        }

    # 1. Mixed existing scan_limit + FastContext deadline -> deadline wins across all views.
    mixed_scan_dl = _base_payload()
    mixed_scan_dl["scan_limit"] = {
        "max_repo_files": 5,
        "scanned_files": 5,
        "possibly_truncated": True,
    }
    mixed_scan_dl["incomplete_reason_class"] = "scan_limit"
    enrich_prepare_payload_with_fast_context(
        mixed_scan_dl,
        query="verify_jwt_signature",
        path=str(tmp_path),
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert mixed_scan_dl["incomplete_reason_class"] == "deadline"
    assert mixed_scan_dl["fast_context_limit"]["cause"] == "deadline"
    assert mixed_scan_dl["result_incomplete"] is True
    assert _scan_incomplete(mixed_scan_dl) is True
    json_doc = json.loads(json.dumps(mixed_scan_dl))
    assert json_doc["incomplete_reason_class"] == "deadline"
    compact_doc = json.loads(format_prepare_compact_json(mixed_scan_dl))
    assert compact_doc["incomplete_reason_class"] == "deadline"
    assert compact_doc["fast_context_limit"]["cause"] == "deadline"
    mixed_warn = _scan_truncation_warning(mixed_scan_dl)
    assert mixed_warn is not None
    assert "--deadline" in mixed_warn
    assert "does NOT help" in mixed_warn
    assert "5-file cap" not in mixed_warn

    # 2. Mixed existing deadline + FastContext max_parse_bytes -> deadline stays on top.
    mixed_dl_size = _base_payload()
    mixed_dl_size["partial"] = True
    mixed_dl_size["partial_reason"] = "deadline"
    mixed_dl_size["deadline_limit"] = {
        "deadline_exceeded": True,
        "files_scanned": 2,
        "files_total": 10,
    }
    mixed_dl_size["incomplete_reason_class"] = "deadline"
    with monkeypatch.context() as mp:
        mp.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
        enrich_prepare_payload_with_fast_context(
            mixed_dl_size,
            query="verify_jwt_signature",
            path=str(tmp_path),
        )
    assert mixed_dl_size["incomplete_reason_class"] == "deadline"
    assert json.loads(format_prepare_compact_json(mixed_dl_size))["incomplete_reason_class"] == (
        "deadline"
    )
    dl_size_warn = _scan_truncation_warning(mixed_dl_size)
    assert dl_size_warn is not None
    assert "--deadline" in dl_size_warn
    assert "TENSOR_GREP_MAX_PARSE_BYTES" not in dl_size_warn

    # 3. Mixed existing unreadable_path + FastContext deadline -> unreadable_path stays on top.
    mixed_unreadable_dl = _base_payload()
    mixed_unreadable_dl["incomplete_reason_class"] = "unreadable_path"
    mixed_unreadable_dl["unreadable_paths"] = {"count": 1, "sample": ["src/secret.py"]}
    enrich_prepare_payload_with_fast_context(
        mixed_unreadable_dl,
        query="verify_jwt_signature",
        path=str(tmp_path),
        deadline_monotonic=time.monotonic() - 1.0,
    )
    assert mixed_unreadable_dl["incomplete_reason_class"] == "unreadable_path"
    assert (
        json.loads(format_prepare_compact_json(mixed_unreadable_dl))["incomplete_reason_class"]
        == "unreadable_path"
    )
    unreadable_warn = _scan_truncation_warning(mixed_unreadable_dl)
    assert unreadable_warn is not None
    assert "unreadable paths" in unreadable_warn
    assert "does NOT help" in unreadable_warn

    # 4. CLI `tg prepare --fast-context` with scan_limit payload + FastContext deadline
    #    discloses deadline in --json, --json --compact, and text modes.
    from tensor_grep.cli.routers import agent_planning

    def _scan_limited_prepare(**kwargs):
        stub = _base_payload()
        stub["scan_limit"] = {
            "max_repo_files": 5,
            "scanned_files": 5,
            "possibly_truncated": True,
        }
        return stub

    with monkeypatch.context() as mp:
        mp.setattr(cli_main, "_build_prepare_payload", _scan_limited_prepare)
        mp.setattr(
            agent_planning,
            "_cli_deadline_monotonic",
            lambda _seconds: time.monotonic() - 1.0,
        )
        cli_json = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
                "--deadline",
                "0.1",
                "--json",
            ],
        )
        cli_compact = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
                "--deadline",
                "0.1",
                "--json",
                "--compact",
            ],
        )
        cli_text = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
                "--deadline",
                "0.1",
            ],
        )

    assert cli_json.exit_code == 2, cli_json.output
    assert json.loads(cli_json.stdout)["incomplete_reason_class"] == "deadline"
    assert cli_compact.exit_code == 2, cli_compact.output
    assert json.loads(cli_compact.stdout)["incomplete_reason_class"] == "deadline"
    assert cli_text.exit_code == 2, cli_text.output
    assert "--deadline" in cli_text.stdout
    assert "5-file cap" not in cli_text.stdout


def test_prepare_service_classless_deadline_payload_outranks_fast_context_max_parse_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import main as cli_main
    from tensor_grep.cli.fast_context import enrich_prepare_payload_with_fast_context
    from tensor_grep.cli.output_envelope import _scan_truncation_warning
    from tensor_grep.cli.prepare_format import format_prepare_compact_json

    _seed_sample_repo(tmp_path)
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")

    def _classless_deadline_prepare() -> dict[str, Any]:
        return {
            "version": 1,
            "schema_version": 1,
            "routing_backend": "RepoMap",
            "routing_reason": "prepare",
            "prepare_version": 1,
            "path": str(tmp_path),
            "query": "verify_jwt_signature",
            "primary_target": {"file": "src/auth_gate.py", "line": 1, "symbol": "verify"},
            "next_action": {"action": {"type": "inspect"}},
            "blast_radius_floor": {"callers_count": 0, "source": "repo_map"},
            "context_consistency": {"status": "consistent"},
            "ask_user_before_editing": {"required": False},
            "confidence": {"overall": 0.9},
            "rollback": {"supported": False},
            "validation_commands": ["pytest"],
            "partial": True,
            "partial_reason": "deadline",
            "deadline_limit": {
                "deadline_exceeded": True,
                "capsule": True,
                "blast_radius_floor": False,
            },
        }

    # Direct _scan_truncation_warning check on class-less prepare_service deadline + max_parse_bytes
    direct_payload = _classless_deadline_prepare()
    direct_payload["fast_context_limit"] = {
        "status": True,
        "cause": "max_parse_bytes",
        "budget_remediable": True,
    }
    direct_warn = _scan_truncation_warning(direct_payload)
    assert direct_warn is not None
    assert "--deadline" in direct_warn
    assert "TENSOR_GREP_MAX_PARSE_BYTES" not in direct_warn

    # Enriched payload + CLI JSON / compact JSON / text modes
    enriched = _classless_deadline_prepare()
    with monkeypatch.context() as mp:
        mp.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
        enrich_prepare_payload_with_fast_context(
            enriched,
            query="verify_jwt_signature",
            path=str(tmp_path),
        )
    assert enriched["fast_context_limit"]["cause"] == "max_parse_bytes"
    assert enriched["incomplete_reason_class"] == "deadline"
    assert json.loads(json.dumps(enriched))["incomplete_reason_class"] == "deadline"
    assert (
        json.loads(format_prepare_compact_json(enriched))["incomplete_reason_class"] == "deadline"
    )
    enriched_warn = _scan_truncation_warning(enriched)
    assert enriched_warn is not None
    assert "--deadline" in enriched_warn
    assert "TENSOR_GREP_MAX_PARSE_BYTES" not in enriched_warn

    with monkeypatch.context() as mp:
        mp.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
        mp.setattr(
            cli_main, "_build_prepare_payload", lambda **kwargs: _classless_deadline_prepare()
        )
        cli_json = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
                "--json",
            ],
        )
        cli_compact = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
                "--json",
                "--compact",
            ],
        )
        cli_text = CliRunner().invoke(
            app,
            [
                "prepare",
                str(tmp_path),
                "verify_jwt_signature",
                "--fast-context",
            ],
        )

    assert cli_json.exit_code == 2, cli_json.output
    json_doc = json.loads(cli_json.stdout)
    assert json_doc["incomplete_reason_class"] == "deadline"
    assert json_doc["fast_context_limit"]["cause"] == "max_parse_bytes"
    assert cli_compact.exit_code == 2, cli_compact.output
    compact_doc = json.loads(cli_compact.stdout)
    assert compact_doc["incomplete_reason_class"] == "deadline"
    assert compact_doc["fast_context_limit"]["cause"] == "max_parse_bytes"
    assert cli_text.exit_code == 2, cli_text.output
    assert "--deadline" in cli_text.stdout
    assert "TENSOR_GREP_MAX_PARSE_BYTES" not in cli_text.stdout


def test_fast_context_deduplicates_omitted_files_across_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "auth.py").write_text(
        "def authenticate(user: str) -> bool:\n    return bool(user)\n",
        encoding="utf-8",
    )
    (tmp_path / "auth_extra.py").write_bytes(b"x" * 101)

    with monkeypatch.context() as mp:
        mp.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "100")
        result = run_fast_context_explore(
            query="authenticate",
            path=str(tmp_path),
            max_turns=3,
        )

    assert result["turns_used"] == 3
    assert result["incomplete"]["status"] is True
    assert result["incomplete"]["cause"] == "max_parse_bytes"
    assert result["incomplete"]["omitted_oversized_files"] == 1

    orig_read = fast_context.read_confined

    def _deny_extra(root: Path, file_path: Path, limit: int, **kwargs):
        if file_path.name == "auth_extra.py":
            raise PermissionError(f"denied: {file_path}")
        return orig_read(root, file_path, limit, **kwargs)

    (tmp_path / "auth_extra.py").write_text("def extra() -> int:\n    return 1\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(fast_context, "read_confined", _deny_extra)
        unreadable_result = run_fast_context_explore(
            query="authenticate",
            path=str(tmp_path),
            max_turns=3,
        )

    assert unreadable_result["turns_used"] == 3
    assert unreadable_result["incomplete"]["status"] is True
    assert unreadable_result["incomplete"]["cause"] == "unreadable"
    assert unreadable_result["incomplete"]["omitted_unreadable_files"] == 1
