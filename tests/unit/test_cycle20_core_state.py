"""Cycle 20 regression tests: LSP client, daemon request and pipeline fixes."""

from __future__ import annotations

import queue
from unittest.mock import patch

import pytest

from tensor_grep.cli import (
    repo_map,  # noqa: F401 - must import before the lsp modules
    session_daemon,
    session_store,
)
from tensor_grep.cli.lsp_session import ProviderSession, reset_after_stop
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
