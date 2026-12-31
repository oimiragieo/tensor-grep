"""10-language warm LSP pool proof tests using deterministic local JSON-RPC LSP server fixtures."""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import doctor_proof_gates, doctor_report, lsp_external_provider

_REQUIRED_10_LANGUAGES: tuple[str, ...] = (
    "python",
    "javascript",
    "typescript",
    "go",
    "rust",
    "java",
    "c",
    "cpp",
    "csharp",
    "php",
)

_DETERMINISTIC_LSP_SERVER = """\
import json
import os
import sys
import time

EXPECTED_SYMBOLS = {
    "python": "tg_lsp_health_probe",
    "javascript": "tgLspHealthProbe",
    "typescript": "tgLspHealthProbe",
    "go": "tgLspHealthProbe",
    "rust": "tg_lsp_health_probe",
    "java": "TgLspHealthProbe",
    "c": "tg_lsp_health_probe",
    "cpp": "tg_lsp_health_probe",
    "csharp": "TgLspHealthProbe",
    "php": "tg_lsp_health_probe",
}

def read_msg():
    stream = sys.stdin.buffer
    length = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1].strip())
        if line in (b"\\r\\n", b"\\n"):
            break
    if length <= 0:
        return None
    body = stream.read(length)
    if not body:
        return None
    return json.loads(body.decode("utf-8"))

def write_msg(payload):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: %d\\r\\n\\r\\n" % len(body) + body)
    sys.stdout.buffer.flush()

lang = sys.argv[1] if len(sys.argv) > 1 else "python"
delay_s = float(os.environ.get("TG_TEST_LSP_DELAY_S", "0") or "0")
omit_symbol = os.environ.get("TG_TEST_LSP_OMIT_SYMBOL", "") == "1"
stderr_warning = os.environ.get("TG_TEST_LSP_STDERR", "")
if stderr_warning:
    sys.stderr.write(stderr_warning + "\\n")
    sys.stderr.flush()

opened_lang = lang
while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "initialize":
        if delay_s > 0:
            time.sleep(delay_s)
        write_msg({
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "capabilities": {
                    "documentSymbolProvider": True,
                    "definitionProvider": True,
                    "referencesProvider": True,
                }
            },
        })
    elif method == "textDocument/didOpen":
        td = (msg.get("params") or {}).get("textDocument") or {}
        if td.get("languageId"):
            opened_lang = str(td["languageId"])
    elif method == "textDocument/documentSymbol":
        if delay_s > 0:
            time.sleep(delay_s)
        sym = EXPECTED_SYMBOLS.get(opened_lang, "tg_lsp_health_probe")
        symbols = (
            []
            if omit_symbol
            else [
                {
                    "name": sym,
                    "kind": 12,
                    "range": {
                        "start": {"line": 0, "character": 0},
                        "end": {"line": 0, "character": 10},
                    },
                    "selectionRange": {
                        "start": {"line": 0, "character": 0},
                        "end": {"line": 0, "character": 10},
                    },
                }
            ]
        )
        write_msg({"jsonrpc": "2.0", "id": msg_id, "result": symbols})
    elif method == "shutdown":
        for number in range(int(os.environ.get("TG_TEST_LSP_SHUTDOWN_LINES", "0"))):
            sys.stderr.write(f"closing {number}\\n")
        sys.stderr.flush()
        write_msg({"jsonrpc": "2.0", "id": msg_id, "result": None})
    elif method == "exit":
        break
"""


def _write_lsp_fixture(tmp_path: Path) -> Path:
    script = tmp_path / "mock_jsonrpc_lsp.py"
    script.write_text(_DETERMINISTIC_LSP_SERVER, encoding="utf-8", newline="\n")
    return script


def test_10_language_warm_lsp_pool_proof_passes_with_latency_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _write_lsp_fixture(tmp_path)
    monkeypatch.setattr(
        lsp_external_provider,
        "_provider_command",
        lambda language: [sys.executable, str(script), language],
    )
    assert tuple(doctor_proof_gates._DOCTOR_LSP_PROOF_REQUIRED_LANGUAGES) == _REQUIRED_10_LANGUAGES

    manager = lsp_external_provider.ExternalLSPProviderManager()
    assert manager._max_clients >= 10
    statuses: list[dict[str, Any]] = []
    try:
        started = time.monotonic()
        for lang in _REQUIRED_10_LANGUAGES:
            status = manager.provider_status(
                language=lang,
                workspace_root=tmp_path,
                verify_health=True,
                probe_timeout_seconds=5.0,
            )
            assert status["language"] == lang
            assert status["available"] is True
            assert status["health_status"] == "ready"
            assert status["lsp_provider_response"] is True
            assert status["lsp_proof"] is True
            assert isinstance(status["probe_latency_ms"], float)
            assert status["probe_latency_ms"] >= 0.0
            statuses.append(status)

        elapsed_s = time.monotonic() - started
        assert elapsed_s < 20.0, f"10-language proof sweep took {elapsed_s:.2f}s"

        pool_proof = doctor_proof_gates.evaluate_lsp_warm_pool_proof(
            statuses, max_latency_seconds=5.0
        )
        assert pool_proof["lsp_proof"] is True
        assert pool_proof["required_languages"] == list(_REQUIRED_10_LANGUAGES)
        assert pool_proof["verified_languages"] == list(_REQUIRED_10_LANGUAGES)
        assert pool_proof["missing_or_unverified_languages"] == []
        assert pool_proof["latency_violations"] == []
        assert pool_proof["not_lsp_proof_reason"] is None
    finally:
        manager.stop_all()


def test_warm_cached_lsp_client_reuses_session_and_stays_under_latency_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _write_lsp_fixture(tmp_path)
    monkeypatch.setattr(
        lsp_external_provider,
        "_provider_command",
        lambda language: [sys.executable, str(script), language],
    )
    manager = lsp_external_provider.ExternalLSPProviderManager()
    assert manager._max_clients >= 10
    try:
        first_pass_clients: dict[str, Any] = {}
        for lang in _REQUIRED_10_LANGUAGES:
            client = manager.get_client(language=lang, workspace_root=tmp_path)
            first = manager.provider_status(
                language=lang,
                workspace_root=tmp_path,
                verify_health=True,
                probe_timeout_seconds=5.0,
            )
            assert first["lsp_proof"] is True
            assert first["running"] is True
            assert client.status()["running"] is True
            assert client.current_session().generation == 1
            first_pass_clients[lang] = client

        # Simultaneous warm residency: all 10 language clients remain resident without eviction.
        assert len(manager._clients) == len(_REQUIRED_10_LANGUAGES)

        warm_statuses: list[dict[str, Any]] = []
        for lang in _REQUIRED_10_LANGUAGES:
            client = manager.get_client(language=lang, workspace_root=tmp_path)
            assert client is first_pass_clients[lang]
            second = manager.provider_status(
                language=lang,
                workspace_root=tmp_path,
                verify_health=True,
                probe_timeout_seconds=5.0,
            )
            assert second["lsp_proof"] is True
            assert second["lsp_provider_response"] is True
            assert second["running"] is True
            assert client.status()["running"] is True
            assert client.current_session().generation == 1
            warm_statuses.append(second)

        pool_proof = doctor_proof_gates.evaluate_lsp_warm_pool_proof(
            warm_statuses, max_latency_seconds=5.0
        )
        assert pool_proof["lsp_proof"] is True
        assert len(pool_proof["verified_languages"]) == 10
    finally:
        manager.stop_all()


def test_warm_lsp_pool_proof_hardcases_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _write_lsp_fixture(tmp_path)
    monkeypatch.setattr(
        lsp_external_provider,
        "_provider_command",
        lambda language: [sys.executable, str(script), language],
    )
    manager = lsp_external_provider.ExternalLSPProviderManager()
    assert manager._max_clients >= 10
    try:
        # Hardcase 1: missing probe symbol -> lsp_proof=False, lsp_provider_response=False
        monkeypatch.setenv("TG_TEST_LSP_OMIT_SYMBOL", "1")
        no_sym = manager.provider_status(
            language="python",
            workspace_root=tmp_path,
            verify_health=True,
            probe_timeout_seconds=3.0,
        )
        assert no_sym["lsp_proof"] is False
        assert no_sym["lsp_provider_response"] is False
        assert no_sym["health_status"] == "unhealthy"
        monkeypatch.delenv("TG_TEST_LSP_OMIT_SYMBOL", raising=False)

        # Hardcase 2: workspace load error in stderr downgrades lsp_proof even when documentSymbol passes
        monkeypatch.setenv("TG_TEST_LSP_STDERR", "FetchWorkspaceError: Cargo.toml not loaded")
        rust_ws_err = manager.provider_status(
            language="rust",
            workspace_root=tmp_path,
            verify_health=True,
            probe_timeout_seconds=3.0,
        )
        assert rust_ws_err["lsp_proof"] is True  # single-file probe succeeded before downgrade
        downgraded = doctor_report._doctor_apply_lsp_workspace_warnings([rust_ws_err])
        assert downgraded[0]["lsp_proof"] is False
        assert downgraded[0]["lsp_workspace_ready"] is False
        monkeypatch.delenv("TG_TEST_LSP_STDERR", raising=False)

        # Hardcase 3: latency budget exceeded on one language rejects aggregate pool proof
        ok_statuses = [
            {
                "language": lang,
                "lsp_proof": True,
                "lsp_provider_response": True,
                "probe_latency_ms": 2500.0 if lang == "cpp" else 40.0,
            }
            for lang in _REQUIRED_10_LANGUAGES
        ]
        budget_fail = doctor_proof_gates.evaluate_lsp_warm_pool_proof(
            ok_statuses, max_latency_seconds=1.0
        )
        assert budget_fail["lsp_proof"] is False
        assert budget_fail["latency_violations"] == ["cpp"]
        assert "cpp" in budget_fail["missing_or_unverified_languages"]

        # Hardcase 4: 9/10 partial matrix fails closed
        partial_fail = doctor_proof_gates.evaluate_lsp_warm_pool_proof(ok_statuses[:-1])
        assert partial_fail["lsp_proof"] is False
        assert partial_fail["missing_or_unverified_languages"] == ["php"]

        # Hardcase 5: slow initialize/probe exceeding timeout fails closed
        monkeypatch.setenv("TG_TEST_LSP_DELAY_S", "0.8")
        slow_status = manager.provider_status(
            language="typescript",
            workspace_root=tmp_path,
            verify_health=True,
            probe_timeout_seconds=0.2,
        )
        assert slow_status["lsp_proof"] is False
        assert slow_status["lsp_provider_response"] is False
        assert slow_status["health_status"] == "unhealthy"
    finally:
        manager.stop_all()


@pytest.mark.parametrize(("delay", "shutdown_lines"), [(0.3, 0), (0.0, 3), (0.0, 60)])
def test_a_workspace_error_survives_a_late_reader_and_shutdown_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delay: float, shutdown_lines: int
) -> None:
    script = _write_lsp_fixture(tmp_path)
    monkeypatch.setattr(
        lsp_external_provider,
        "_provider_command",
        lambda language: [sys.executable, str(script), language],
    )
    read_lines = lsp_external_provider._iter_lsp_stderr_lines

    def late_lines(stream: Any) -> Iterator[str]:
        for line in read_lines(stream):
            time.sleep(delay)
            yield line

    monkeypatch.setattr(lsp_external_provider, "_iter_lsp_stderr_lines", late_lines)
    monkeypatch.setenv("TG_TEST_LSP_STDERR", "FetchWorkspaceError: Cargo.toml not loaded")
    monkeypatch.setenv("TG_TEST_LSP_SHUTDOWN_LINES", str(shutdown_lines))
    status = lsp_external_provider.ExternalLSPProviderManager().provider_status(
        language="rust", workspace_root=tmp_path, verify_health=True, probe_timeout_seconds=10.0
    )
    assert status["lsp_proof"] is True
    [reported] = doctor_report._doctor_apply_lsp_workspace_warnings([status])
    assert reported["lsp_proof"] is False
