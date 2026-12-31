"""Absolute-deadline budget for one external-LSP health probe (initialize, requests, cleanup).

``deadline_monotonic`` is a ``time.monotonic()`` timestamp. Remaining time is recomputed before
EVERY phase, and a small cleanup slice (``min(max_cleanup, 10%`` of the budget) is reserved so
teardown (graceful shutdown, tree kill, pipe close) fits inside the deadline too.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


def non_negative_seconds(value: float, name: str) -> float:
    if isinstance(value, bool) or not (math.isfinite(value) and value >= 0):
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return float(value)


def positive_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


class ProbeBudget:
    def __init__(
        self, deadline_monotonic: float | None, phase_timeout_seconds: float, max_cleanup: float
    ) -> None:
        self.phase_timeout_seconds = phase_timeout_seconds
        self.cleanup_seconds: float | None = None
        self._probe_deadline: float | None = None
        if deadline_monotonic is not None:
            non_negative_seconds(deadline_monotonic, "deadline_monotonic")
            total = max(deadline_monotonic - time.monotonic(), 0.0)
            self.cleanup_seconds = min(max_cleanup, 0.1 * total)
            self._probe_deadline = deadline_monotonic - self.cleanup_seconds
        self.fired = threading.Event()
        self._cancelled = threading.Event()
        self._decision = threading.Lock()  # serializes 'watchdog fires' vs 'probe succeeds'
        self._settled = False
        self._client: Any = None
        self._bound: Any = None  # the one session this probe's watchdog may kill

    def arm(self, client: Any) -> None:
        """Cap the client's initialize/request timeouts by the time left before cleanup.

        Raises ``TimeoutError`` (an ``OSError``) once the probe budget is spent.
        """
        timeout = self.phase_timeout_seconds
        if self._probe_deadline is not None:
            remaining = self._probe_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("doctor LSP probe deadline exhausted")
            timeout = min(timeout, remaining)
        client.request_timeout_seconds = timeout
        client.initialize_timeout_seconds = timeout

    def start_watchdog(self, client: Any) -> None:
        """ONE daemon watchdog per probe: at the absolute probe deadline it kills the provider.

        Per-call timeouts cannot bound a blocking transport write (a provider that never reads
        stdin) or a lock wait. Killing the tree (Job Object terminate / killpg) makes the blocked
        write fail with a broken pipe, and ``explain`` turns that into "deadline exceeded".
        """
        if self._probe_deadline is None:
            return
        self._client = client
        client.deadline_monotonic = self._probe_deadline  # lock/write/wait bound
        client.probe_budget = self  # _start_locked binds the session this probe spawns
        live = client._session  # the session this probe starts with, if it already has one
        self._bound = live if live.process is not None else None
        threading.Thread(target=self._watch, args=(client,), daemon=True).start()

    def _watch(self, client: Any) -> None:
        assert self._probe_deadline is not None
        if self._cancelled.wait(max(self._probe_deadline - time.monotonic(), 0.0)):
            return
        with self._decision:
            if self._settled:
                return  # the probe already decided success before the deadline
            self.fired.set()
        while not self._cancelled.is_set():  # retry: the provider may still be spawning
            session = self._bound  # NEVER re-resolved from the client: a replacement is not ours
            if session is None:
                self._cancelled.wait(0.05)
                continue
            if client._session is not session:
                return  # replaced or already torn down: nothing of this probe is left to kill
            containment, process = session.containment, session.process
            if containment is not None:
                containment.kill()
            if process is not None:
                try:
                    process.kill()
                except OSError:
                    pass
                return
            self._cancelled.wait(0.05)

    def settle(self, proof: Any = None) -> str:
        """Decide success atomically with the watchdog. ``"ok"`` only if it has not fired, the
        probe deadline has not passed AND (when given) ``proof()`` -- the session's recorded
        proof, read under the same lock -- holds. ``"deadline"``: can never become ready.
        ``"no_proof"``: the response was not recorded as proof for this session."""
        with self._decision:
            if self.fired.is_set():
                return "deadline"
            if self._probe_deadline is not None and time.monotonic() >= self._probe_deadline:
                self.fired.set()
                return "deadline"
            if proof is not None and not proof():
                return "no_proof"
            self._settled = True
            return "ok"

    def bind(self, session: Any) -> None:
        """Bind the watchdog to the session THIS probe's start() just published."""
        self._bound = session

    def cancel(self) -> None:
        self._cancelled.set()
        if self._client is not None:
            self._client.deadline_monotonic = None
            if self._client.probe_budget is self:
                self._client.probe_budget = None

    def reason(self, last_error: Any, probe_error: Any) -> Any:
        """Report the deadline as the cause when the watchdog fired (the write error is its echo)."""
        if self.fired.is_set():
            return "doctor LSP probe deadline exceeded" + (f" ({last_error})" if last_error else "")
        return last_error or probe_error

    def explain(self, exc: Exception) -> Exception:
        """The watchdog's kill surfaces as a broken pipe; report the real cause."""
        # A phase timeout ends at the deadline too, and can be noticed before the watchdog runs.
        if self._probe_deadline is not None and time.monotonic() >= self._probe_deadline:
            self.fired.set()
        if self.fired.is_set():
            return TimeoutError("doctor LSP probe deadline exceeded")
        return exc


_operation = threading.local()  # the deadline of the operation running on THIS thread


@contextmanager
def operation_scope(budget_seconds: float) -> Iterator[None]:
    """Bound every lock, write and response wait this thread makes by one deadline."""
    previous = getattr(_operation, "scope", None)
    scope = (time.monotonic() + budget_seconds, budget_seconds)
    _operation.scope = scope if previous is None else min(scope, previous)
    try:
        yield
    finally:
        _operation.scope = previous


def scoped_timeout(default: float) -> float:
    """``default`` capped by the running operation's budget (sizes its cleanup)."""
    scope = getattr(_operation, "scope", None)
    return default if scope is None else float(min(default, scope[1]))


def _active_deadline(client: Any) -> float | None:
    scope = getattr(_operation, "scope", None)
    deadlines = (client.deadline_monotonic, None if scope is None else scope[0])
    return min((d for d in deadlines if d is not None), default=None)


def _expired(client: Any) -> str:
    probing = client.deadline_monotonic is not None
    return "doctor LSP probe deadline exceeded" if probing else "LSP deadline exceeded"


def remaining_seconds(client: Any, default: float) -> float:
    """Time a lock wait / write / response wait may still take: ``default`` capped by the ABSOLUTE
    deadline of the running operation or probe (``client.deadline_monotonic``). Raises
    ``TimeoutError`` (an ``OSError``) once that deadline has passed."""
    deadline = _active_deadline(client)
    if deadline is None:
        return default
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError(_expired(client))
    return float(min(default, left, threading.TIMEOUT_MAX))


@contextmanager
def client_lock(
    client: Any,
    timeout: float | None = None,
    *,
    follow_deadline: bool = True,
    lock: Any = None,
) -> Iterator[None]:
    """``with client._lock`` that honours the active deadline instead of waiting unboundedly.

    Every lock acquisition reachable from a probe goes through here (a census test fails if a
    bare ``with self._lock`` reappears in those methods). With no deadline and no ``timeout``
    it is the plain blocking acquire, exactly as before. ``follow_deadline=False`` is for the
    reader thread, which must still run (to wake waiters) after the probe's deadline has passed.
    """
    wait = timeout
    if follow_deadline and _active_deadline(client) is not None:
        wait = remaining_seconds(client, timeout if timeout is not None else float("inf"))
    target = client._lock if lock is None else lock
    acquired = target.acquire() if wait is None else target.acquire(timeout=wait)
    if not acquired:
        raise TimeoutError(f"{_expired(client)} (client lock busy)")
    try:
        yield
    finally:
        target.release()
