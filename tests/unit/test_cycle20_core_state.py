"""Cycle 20 regression tests: LSP client, daemon request and pipeline fixes."""

from __future__ import annotations

import queue

from tensor_grep.cli import repo_map  # noqa: F401 - must import before the lsp modules
from tensor_grep.cli.lsp_session import ProviderSession, reset_after_stop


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
