"""Unit tests for FastContext bounded multi-turn parallel read-only explorer."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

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
        release.wait(2.5)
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
    assert elapsed < 1.5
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
            t3_release.wait(3.0)
        return orig_score(args)

    monkeypatch.setattr(fast_context, "_score_file_worker", _slow_t3_score)
    t0_t3 = time.monotonic()
    try:
        t3_timeout = run_fast_context_explore(
            query="verify_jwt_signature",
            path=str(tmp_path),
            max_turns=3,
            deadline_monotonic=time.monotonic() + 0.5,
        )
    finally:
        t3_release.set()
    assert t3_entered.is_set()
    assert (time.monotonic() - t0_t3) < 1.5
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
