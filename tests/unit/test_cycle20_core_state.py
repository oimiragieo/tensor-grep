"""Cycle 20 regression tests: LSP client, daemon request and pipeline fixes."""

from __future__ import annotations

import queue
from pathlib import Path
from unittest.mock import patch

import pytest

from tensor_grep.cli import (
    lsp_external_provider,
    lsp_probe_budget,
    repo_map,
    session_daemon,
    session_store,
)
from tensor_grep.cli.lsp_external_provider import ExternalLSPClient
from tensor_grep.cli.lsp_session import ProviderSession, reset_after_stop
from tensor_grep.cli.navigation import lsp_provider
from tensor_grep.cli.state import session_serve
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError, Pipeline


def test_stop_wakes_every_waiter_when_a_request_thread_pops_mid_teardown() -> None:
    session = ProviderSession()
    sentinel: dict[str, object] = {"closed": True}

    class _PopsAnotherEntry(queue.Queue):  # type: ignore[type-arg]
        def put_nowait(self, item: object) -> None:
            session.pending_requests.pop(2, None)
            super().put_nowait(item)

    first, second = _PopsAnotherEntry(), queue.Queue()  # type: ignore[var-annotated]
    session.pending_requests = {1: first, 2: second}
    reset_after_stop(session, sentinel)
    assert first.get_nowait() is sentinel
    assert second.get_nowait() is sentinel


@pytest.mark.parametrize("command", ["orient", "agent"])
@pytest.mark.parametrize("ignore", ["vendor/**", ["vendor/**", 1]])
def test_daemon_requests_reject_a_malformed_ignore(command: str, ignore: object) -> None:
    request = {"command": command, "query": "q", "ignore": ignore}
    with pytest.raises(ValueError, match="list of glob strings"):
        session_daemon._response_cache_key_for_command(command, "sid", ".", request, {})
    with patch.object(session_store, "_ensure_session_not_stale"):
        with pytest.raises(ValueError, match="list of glob strings"):
            session_serve._serve_session_request_from_payload("sid", request, {"repo_map": {}})


def test_daemon_cache_key_still_distinguishes_ignore_lists() -> None:
    def key(ignore: object) -> object:
        request = {"command": "orient", "ignore": ignore}
        return session_daemon._response_cache_key_for_command("orient", "sid", ".", request, {})

    assert key(None) == key([])
    assert key(["vendor/**"]) != key([])


def test_pipeline_rejects_ltl_with_engine_auto() -> None:
    config = SearchConfig(query_pattern="A -> eventually B", ltl=True, engine="auto")
    with pytest.raises(ConfigurationError, match="--engine auto"):
        Pipeline(config=config)


def _client(tmp_path: Path, **kwargs: object) -> ExternalLSPClient:
    return ExternalLSPClient(language="python", workspace_root=tmp_path, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), True])
def test_probe_budget_rejects_a_non_finite_deadline(deadline: float) -> None:
    with pytest.raises(ValueError, match="deadline_monotonic"):
        lsp_probe_budget.ProbeBudget(deadline, 1.0, 0.2)


@pytest.mark.parametrize("raw", ["nan", "inf", "-inf"])
def test_non_finite_operation_budget_env_falls_back_to_default(
    raw: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(repo_map._LSP_OPERATION_BUDGET_ENV_VAR, raw)
    budget = lsp_provider._configured_lsp_operation_budget_seconds()
    assert budget == repo_map._DEFAULT_LSP_OPERATION_BUDGET_SECONDS


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("retry_cooldown_seconds", True),
        ("retry_cooldown_seconds", float("nan")),
        ("retry_cooldown_seconds", float("inf")),
        ("retry_cooldown_seconds", -0.1),
        ("max_open_documents", True),
        ("max_open_documents", 0),
        ("max_open_documents", float("inf")),
    ],
)
def test_client_rejects_invalid_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: object
) -> None:
    # The limits are checked after the command lookup, which needs an installed server.
    monkeypatch.setattr(lsp_external_provider, "_provider_command", lambda _language: ["unused"])
    with pytest.raises(ValueError, match=name):
        _client(tmp_path, **{name: value})
