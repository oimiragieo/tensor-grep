from __future__ import annotations

import inspect
import json
import math
import os
import queue
import subprocess
import threading
import time
from collections import OrderedDict
from functools import partial
from pathlib import Path
from typing import Any, cast

from tensor_grep.cli import lsp_probe_budget as _probe
from tensor_grep.cli import lsp_session as _lsp_session
from tensor_grep.cli.lsp_probe_budget import (
    ProbeBudget,
    client_lock,
    remaining_seconds,
    scoped_timeout,
)
from tensor_grep.cli.lsp_proof_fields import (
    _attach_lsp_proof_fields as _attach_lsp_proof_fields,
)
from tensor_grep.cli.lsp_proof_fields import (
    _document_symbol_result_contains as _document_symbol_result_contains,
)
from tensor_grep.cli.lsp_proof_fields import (
    _health_probe_document,
    _lookup_configuration_section,
    build_available_unverified_provider_status,
    build_missing_provider_status,
)
from tensor_grep.cli.lsp_proof_fields import (
    _provider_health_status as _provider_health_status,
)
from tensor_grep.cli.lsp_provider_setup import (
    PROVIDER_BINARY_BY_LANGUAGE,
    binary_not_found_message,
    canonical_language,
    direct_managed_node_command,
    inspect_provider_command,
    managed_provider_env,
    wrap_windows_batch_command,
)
from tensor_grep.cli.lsp_provider_setup import (
    managed_provider_root as _managed_provider_root,
)
from tensor_grep.cli.lsp_readiness import ReadinessMixin
from tensor_grep.cli.lsp_session import (
    ProviderSession,
    SessionBackedState,
    _read_message,
    proof_request,
    reset_after_stop,
)
from tensor_grep.cli.lsp_stderr import (
    _LSP_STDERR_MAX_LINES,
    _LSP_STDERR_MAX_TEXT_BYTES,
    _iter_lsp_stderr_lines,
    _truncate_lsp_stderr_line,
    collect_closed_request_error,
)
from tensor_grep.cli.lsp_transport_writer import _DEADLINE_MESSAGE, bounded_stdin
from tensor_grep.cli.process_containment import (
    ContainmentUnavailableError,
    cleanup_budget_seconds,
    spawn_contained,
    teardown_provider,
)
from tensor_grep.core.config import configured_positive_int


class LSPTransportError(RuntimeError):
    pass


class _RustupProxyMissingComponentError(FileNotFoundError):
    """Missing rust-analyzer binary caused by a component-less rustup proxy."""

    def __init__(self, message: str, *, command_source: str, remediation: str | None) -> None:
        super().__init__(message)
        self.command_source = command_source
        self.remediation = remediation


_DEFAULT_LSP_REQUEST_TIMEOUT_SECONDS = 15.0
_DEFAULT_LSP_INITIALIZE_TIMEOUT_SECONDS = 15.0
_DEFAULT_LSP_STOP_TIMEOUT_SECONDS = 1.0
_DEFAULT_LSP_PROVIDER_CLIENT_CACHE_MAX_ENTRIES = 12
_DEFAULT_LSP_PROVIDER_OPEN_DOCUMENT_MAX_ENTRIES = 64
_LSP_REQUEST_TIMEOUT_ENV_VAR = "TENSOR_GREP_LSP_REQUEST_TIMEOUT_SECONDS"
_LSP_INITIALIZE_TIMEOUT_ENV_VAR = "TENSOR_GREP_LSP_INITIALIZE_TIMEOUT_SECONDS"
_LSP_PROVIDER_CLIENT_CACHE_MAX_ENTRIES_ENV_VAR = "TENSOR_GREP_LSP_PROVIDER_CLIENT_CACHE_MAX_ENTRIES"
_LSP_PROVIDER_OPEN_DOCUMENT_MAX_ENTRIES_ENV_VAR = (
    "TENSOR_GREP_LSP_PROVIDER_OPEN_DOCUMENT_MAX_ENTRIES"
)
_GENERATED_CACHE_EXCLUDES = [
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "artifacts",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
]

# audit B12: sentinel used as "process closed" marker in per-id response slots.
# Identity-checked (``is``), never equal to a real JSON-RPC response dict.
_CLOSED_SENTINEL: dict[str, Any] = {}
# Bound on buffered responses whose request slot is not yet registered (audit B12).
_MAX_ORPHAN_RESPONSES = 64
_MAX_ORPHAN_RESPONSE_BYTES = 1024 * 1024
_MAX_LSP_HEADER_BYTES = _lsp_session._MAX_LSP_HEADER_BYTES
_MAX_LSP_HEADER_LINES = _lsp_session._MAX_LSP_HEADER_LINES
_MAX_LSP_MESSAGE_BYTES = _lsp_session._MAX_LSP_MESSAGE_BYTES
_read_bounded_line = _lsp_session._read_bounded_line


def _configured_timeout_seconds(env_var: str, default: float) -> float:
    # audit B17: treat 0 and negative values as invalid -> use default rather
    # than instantly-timing-out every request.  None (unbounded) is expressed
    # by callers passing float("inf") explicitly; env vars cannot select that.
    raw_value = os.environ.get(env_var)
    if raw_value is None:
        return default
    try:
        parsed = float(raw_value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) and parsed > 0.0 else default


def _validate_positive_finite_seconds(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    parsed = float(value)
    if not (math.isfinite(parsed) and parsed > 0.0):
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return parsed


_configured_positive_int = configured_positive_int


def _write_message(stream: Any, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":"))
    encoded = body.encode("utf-8")
    framed = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded
    try:
        try:
            stream.write(framed)
        except TypeError:
            stream.write(framed.decode("utf-8"))
        stream.flush()
    except OSError as exc:  # broken pipe / EINVAL: the provider is gone or was killed
        raise LSPTransportError(f"LSP write failed: {exc}") from exc


def _provider_command(language: str, *, workspace_root: Path | None = None) -> list[str]:
    normalized = canonical_language(language)
    if normalized not in PROVIDER_BINARY_BY_LANGUAGE:
        raise ValueError(f"Unsupported LSP language: {language}")
    inspection = inspect_provider_command(
        normalized, managed_root=_managed_provider_root(), workspace_root=workspace_root
    )
    if inspection["available"] and inspection["command"]:
        return list(inspection["command"])
    if inspection["command_source"] == "rustup_proxy_missing_component":
        raise _RustupProxyMissingComponentError(
            "rustup proxy 'rust-analyzer' lacks the rust-analyzer component "
            "for the active toolchain",
            command_source=str(inspection["command_source"]),
            remediation=inspection["remediation"],
        )
    raise FileNotFoundError(binary_not_found_message(normalized, workspace_root))


def _call_provider_command(language: str, *, workspace_root: Path | None = None) -> list[str]:
    params = inspect.signature(_provider_command).parameters.values()
    if any(p.name == "workspace_root" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return _provider_command(language, workspace_root=workspace_root)
    return _provider_command(language)


def _configuration_settings(language: str) -> dict[str, Any]:
    if canonical_language(language) != "python":
        return {"settings": {}}
    return {
        "settings": {
            "python": {
                "analysis": {
                    "diagnosticMode": "openFilesOnly",
                    "exclude": list(_GENERATED_CACHE_EXCLUDES),
                }
            }
        }
    }


class ExternalLSPClient(ReadinessMixin, SessionBackedState):
    def __init__(
        self,
        *,
        language: str,
        workspace_root: Path,
        request_timeout_seconds: float | None = None,
        initialize_timeout_seconds: float | None = None,
        retry_cooldown_seconds: float = 30.0,
        max_open_documents: int | None = None,
    ) -> None:
        self.language = language
        self.workspace_root = workspace_root.resolve()
        self.command = _call_provider_command(language, workspace_root=self.workspace_root)
        self._session = ProviderSession()
        self._request_id = 0
        self._lock = threading.Lock()
        # Serializes document open/change/close state + notification dispatch; always acquired
        # BEFORE _lock (never inside _lock or reader/stop paths) so lock order is fixed.
        self._doc_lock = threading.Lock()
        # Serializes start()'s check-then-spawn so concurrent daemon worker threads sharing this
        # cached client cannot both Popen (round-6 r9). SEPARATE from _lock: start()'s initialize
        # handshake calls request() which takes _lock, so reusing it would re-entrant-deadlock.
        self._start_lock = threading.RLock()
        self._max_open_documents = (
            _configured_positive_int(
                _LSP_PROVIDER_OPEN_DOCUMENT_MAX_ENTRIES_ENV_VAR,
                _DEFAULT_LSP_PROVIDER_OPEN_DOCUMENT_MAX_ENTRIES,
            )
            if max_open_documents is None
            else _probe.positive_int(max_open_documents, "max_open_documents")
        )
        self._debug_trace_enabled = False
        self._debug_trace_started_monotonic = time.monotonic()
        self._debug_trace: list[dict[str, Any]] = []
        self._stderr_trace_lock = threading.Lock()
        self._stderr_trace_lines = 0
        self._stderr_trace_bytes = 0
        self.request_timeout_seconds = (
            _configured_timeout_seconds(
                _LSP_REQUEST_TIMEOUT_ENV_VAR, _DEFAULT_LSP_REQUEST_TIMEOUT_SECONDS
            )
            if request_timeout_seconds is None
            else _validate_positive_finite_seconds(
                request_timeout_seconds, "request_timeout_seconds"
            )
        )
        self.initialize_timeout_seconds = (
            _configured_timeout_seconds(
                _LSP_INITIALIZE_TIMEOUT_ENV_VAR, _DEFAULT_LSP_INITIALIZE_TIMEOUT_SECONDS
            )
            if initialize_timeout_seconds is None
            else _validate_positive_finite_seconds(
                initialize_timeout_seconds, "initialize_timeout_seconds"
            )
        )
        self.retry_cooldown_seconds = _probe.non_negative_seconds(
            retry_cooldown_seconds, "retry_cooldown_seconds"
        )
        # When set (doctor probe under a deadline), stop() uses this slice instead of the
        # default bound -- including the stop() that start() runs after a failed initialize.
        self.stop_grace_seconds: float | None = None
        self._starting = False
        self.deadline_monotonic: float | None = None  # absolute probe deadline (see ProbeBudget)
        self.probe_budget: ProbeBudget | None = None  # the probe now running on this client
        self.unusable = False  # set when teardown could not take the client lock in time
        self.teardown_error: str | None = None
        self.containment_error: str | None = None  # set when the tree could not be contained
        self.last_error: str | None = None
        self.disabled_until_monotonic = 0.0
        self._dead_transports = 0  # replaced for a timed-out write, with no answer in between
        self._documents_sent: set[str] = set()  # what callers believe the provider has open
        self._last_stderr_tail: list[str] = []

    def enable_debug_trace(self) -> None:
        with client_lock(self, lock=self._stderr_trace_lock):
            self._debug_trace_enabled = True
            self._debug_trace_started_monotonic = time.monotonic()
            self._debug_trace = []
            self._stderr_trace_lines = 0
            self._stderr_trace_bytes = 0

    def debug_trace(self) -> list[dict[str, Any]]:
        return list(self._debug_trace)

    def current_session(self) -> ProviderSession:
        return cast(ProviderSession, self._session)

    def stderr_tail(self) -> list[str]:
        return self._snapshot_stderr_tail(self._session)

    def _record_debug_trace(
        self,
        *,
        event: str,
        method: str | None = None,
        request_id: object | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if not self._debug_trace_enabled:
            return
        diagnostic_bytes = 0
        if event in {"stderr", "stderr_error"}:
            detail = dict(detail or {})
            message = _truncate_lsp_stderr_line(str(detail.get("message", "")))
            detail["message"] = message
            diagnostic_bytes = len(message.encode("utf-8"))
        entry: dict[str, Any] = {
            "event": event,
            "elapsed_ms": round(
                (time.monotonic() - self._debug_trace_started_monotonic) * 1000.0,
                3,
            ),
        }
        if method is not None:
            entry["method"] = method
        if request_id is not None:
            entry["id"] = request_id
        if detail:
            entry.update(detail)
        if event in {"stderr", "stderr_error"}:
            with client_lock(self, lock=self._stderr_trace_lock, follow_deadline=False):
                if (
                    self._stderr_trace_lines >= _LSP_STDERR_MAX_LINES
                    or self._stderr_trace_bytes + diagnostic_bytes > _LSP_STDERR_MAX_TEXT_BYTES
                ):
                    return
                self._debug_trace.append(entry)
                self._stderr_trace_lines += 1
                self._stderr_trace_bytes += diagnostic_bytes
            return
        self._debug_trace.append(entry)

    def start(self) -> None:
        self._ensure_started()

    def _ensure_started(self) -> None:
        if self.unusable and self._lifecycle_locks_busy():
            raise LSPTransportError(
                self.last_error or "LSP client is unusable after failed teardown"
            )
        session = self._session
        if self._reusable(session):  # fast path (no lock): already running
            return
        # Serialize the check-then-spawn (round-6 r9): two daemon worker threads calling into the
        # SAME cached client (get_client is shared per (root,language)) must not both pass the None
        # check and both Popen, orphaning one child. Double-checked under _start_lock.
        with client_lock(self, lock=self._start_lock):
            if self._starting:  # re-entered by our own initialize handshake: never respawn
                return
            if self._reusable(self._session):
                return
            self._starting = True
            try:
                self._start_locked()
            finally:
                self._starting = False

    def _lifecycle_locks_busy(self) -> bool:
        for lock in (self._doc_lock, self._lock):
            # a short wait: the old session's reader takes these for an instant as teardown lets go
            if not lock.acquire(timeout=remaining_seconds(self, 0.2)):
                return True
            lock.release()
        return False

    def _count_dead_transport(self) -> None:
        self._dead_transports += 1
        if self._dead_transports > 1:  # twice running: stop restarting it for a while
            self.disabled_until_monotonic = time.monotonic() + self.retry_cooldown_seconds

    @staticmethod
    def _reusable(session: ProviderSession) -> bool:
        process = session.process
        # A write that timed out leaves the process alive but its transport dead for good.
        if session.unusable or getattr(session.writer, "dead", False):
            return False
        return process is not None and process.poll() is None

    def _start_locked(self) -> None:
        if getattr(self._session.writer, "dead", False):
            self._count_dead_transport()
            self._stop_after_failure(self._session, _DEADLINE_MESSAGE)
        if self.disabled_until_monotonic > time.monotonic():
            raise LSPTransportError(self.last_error or "LSP provider temporarily unavailable")
        if self._session.process is not None:
            self._stop(self._session)
        managed_root = _managed_provider_root()
        try:
            spawn_argv = direct_managed_node_command(list(self.command), root=managed_root)
        except (ValueError, FileNotFoundError, OSError) as exc:
            # Fail CLOSED (CWE-427): a managed Node cmd-shim whose trusted node.exe / JS
            # entrypoint cannot be resolved must NOT fall back to the cmd.exe/.cmd path —
            # that path's bare `node` resolves CWD-first against the attacker-controlled
            # workspace_root. Silent fallback would re-open the exact hole we are closing.
            raise LSPTransportError(
                f"managed LSP provider could not be resolved to a trusted node runtime: {exc}"
            ) from exc
        if spawn_argv is None:
            # External/PATH providers, managed native .exe binaries, and all POSIX are
            # unchanged (wrap_windows_batch_command is a no-op except for a real .cmd/.bat).
            spawn_argv = wrap_windows_batch_command(list(self.command))
        # cwd is the repository: the env keeps the server's own lookups out; contained spawn.
        session = ProviderSession(self._session.generation + 1)
        try:
            session.process, session.containment = spawn_contained(
                spawn_argv,
                cwd=str(self.workspace_root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=managed_provider_env(
                    self.command, managed_root=managed_root, workspace_root=self.workspace_root
                ),
            )
        except ContainmentUnavailableError as exc:  # fail closed: the provider was NOT launched
            self.containment_error = str(exc)
            self.last_error = f"containment_unavailable: {exc}"
            raise LSPTransportError(self.last_error) from exc
        try:
            with client_lock(self):
                self._session = session  # NEW state: stale teardowns/readers cannot reach it
                self.unusable = False
                with client_lock(self, lock=self._stderr_trace_lock, follow_deadline=False):
                    self._last_stderr_tail = []
                if self.probe_budget is not None:
                    self.probe_budget.bind(session)
        except BaseException:
            # `session` owns the spawned provider from the moment of spawn. If it cannot be
            # published (the lock wait hit the probe deadline) it must not leak: kill the tree,
            # release containment and pipes inside the cleanup budget, then re-raise.
            teardown_provider(
                session.process,
                session.containment,
                deadline=time.monotonic()
                + cleanup_budget_seconds(
                    scoped_timeout(self.request_timeout_seconds),
                    _DEFAULT_LSP_STOP_TIMEOUT_SECONDS,
                    self.stop_grace_seconds,
                ),
            )
            raise
        self._record_debug_trace(
            event="process_start",
            detail={"command": spawn_argv, "cwd": str(self.workspace_root)},
        )
        session.reader_thread = threading.Thread(
            target=self._reader_loop, args=(session,), daemon=True
        )
        session.reader_thread.start()
        session.stderr_thread = threading.Thread(
            target=self._stderr_loop, args=(session,), daemon=True
        )
        session.stderr_thread.start()
        try:
            result = self._request(
                session,
                "initialize",
                {
                    "processId": None,
                    "rootUri": self.workspace_root.as_uri(),
                    "capabilities": {
                        "general": {"positionEncodings": ["utf-16", "utf-8", "utf-32"]},
                        "workspace": {
                            "configuration": True,
                            "workspaceFolders": True,
                        },
                        "window": {
                            "workDoneProgress": True,
                        },
                    },
                    "initializationOptions": _configuration_settings(self.language).get(
                        "settings", {}
                    ),
                    "workspaceFolders": [
                        {
                            "uri": self.workspace_root.as_uri(),
                            "name": self.workspace_root.name,
                        }
                    ],
                },
            )
        except BaseException as exc:
            # a failed write cools down; a lock timeout does not
            if isinstance(exc, LSPTransportError):
                self.disabled_until_monotonic = time.monotonic() + self.retry_cooldown_seconds
            self._stop_after_failure(session, str(exc) or type(exc).__name__)
            raise
        if isinstance(result, dict):
            session.capabilities = dict(result.get("capabilities", {}))
            raw_enc = session.capabilities.get("positionEncoding")
            if raw_enc is None or (isinstance(raw_enc, str) and not raw_enc.strip()):
                session.position_encoding = "utf-16"
            elif isinstance(raw_enc, str):
                session.position_encoding = raw_enc.strip().lower()
            else:
                session.position_encoding = "invalid"
        try:
            self._notify(session, "initialized", {})
            session.initialized = True
            self._notify(
                session,
                "workspace/didChangeConfiguration",
                _configuration_settings(self.language),
            )
        except BaseException as exc:
            if getattr(session.writer, "dead", False):
                self._count_dead_transport()
            self._stop_after_failure(session, str(exc) or type(exc).__name__)
            raise

    def stop(self, grace_seconds: float | None = None) -> None:
        self._stop(self._session, grace_seconds)

    def _stop_after_failure(self, session: ProviderSession, cause: str) -> None:
        """Stop a failed session without letting cleanup noise replace why it failed."""
        self._stop(session)  # a repeat finds no process and keeps the first teardown error
        self.last_error = "; ".join(filter(None, (cause, self.teardown_error)))

    def _stop(self, session: ProviderSession, grace_seconds: float | None = None) -> None:
        # everything below touches ONLY the captured session
        process = session.process
        if process is None:
            return
        reader_thread = session.reader_thread
        stderr_thread = session.stderr_thread
        grace = grace_seconds if grace_seconds is not None else self.stop_grace_seconds
        budget = cleanup_budget_seconds(
            scoped_timeout(self.request_timeout_seconds), _DEFAULT_LSP_STOP_TIMEOUT_SECONDS, grace
        )
        deadline = time.monotonic() + budget
        errors = teardown_provider(
            process,
            session.containment,
            deadline=deadline,
            graceful=partial(self._graceful_shutdown_for_stop, session),
        )
        self.teardown_error = None
        if errors:  # the handle is dropped below; keep the pid and the root cause visible
            self.teardown_error = (
                f"LSP child pid {getattr(process, 'pid', '?')} not stopped ({'; '.join(errors)})"
            )
            self.last_error = self.teardown_error
        stop_timeout_seconds = max(deadline - time.monotonic(), 0.05)
        if reader_thread is not None and reader_thread.is_alive():
            reader_thread.join(timeout=stop_timeout_seconds)
        if stderr_thread is not None and stderr_thread.is_alive():
            stderr_thread.join(timeout=stop_timeout_seconds)
        if not self._doc_lock.acquire(timeout=max(deadline - time.monotonic(), 0.0)):
            self.unusable = True
            self.teardown_error = self.last_error = "teardown lock unavailable: client unusable"
            return
        try:
            if not self._lock.acquire(timeout=max(deadline - time.monotonic(), 0.0)):
                self.unusable = True
                self.teardown_error = self.last_error = "teardown lock unavailable: client unusable"
                return
            try:
                if (
                    self._session is session
                ):  # the ONLY shared write; a replacement is never touched
                    with client_lock(self, lock=self._stderr_trace_lock, follow_deadline=False):
                        self._last_stderr_tail = list(session.stderr_tail)
                    self._session = ProviderSession(session.generation)
            finally:
                self._lock.release()
            reset_after_stop(session, _CLOSED_SENTINEL)
        finally:
            self._doc_lock.release()

    def _graceful_shutdown_for_stop(self, session: ProviderSession, timeout: float) -> None:
        self._request_shutdown_for_stop(session, timeout)
        try:
            with client_lock(self, timeout):
                if self._session is not session:
                    return  # abandoned: a replacement provider owns this client now
                try:
                    self._write_notification("exit", None)
                except Exception:
                    pass
        except TimeoutError:
            return

    def _request_shutdown_for_stop(self, session: ProviderSession, timeout: float) -> None:
        # audit B12: per-id slot so the shutdown cannot race concurrent request() calls.
        if session.process is None or session.process.stdin is None:
            return
        slot: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        request_id: int | None = None
        try:
            with client_lock(self, timeout):
                if self._session is not session:
                    return
                self._request_id += 1
                request_id = self._request_id
                session.pending_requests[request_id] = slot
                self._write_request(request_id, "shutdown", None)
                buffered = session.pop_orphan_response(request_id)
            if buffered is not None:
                try:
                    slot.put_nowait(buffered)
                except queue.Full:
                    pass
            try:
                slot.get(timeout=timeout)
            except queue.Empty:
                pass
        except Exception:
            return
        finally:
            if request_id is not None:
                session.pending_requests.pop(request_id, None)

    def request(self, method: str, params: dict[str, Any], *, proof: bool = False) -> Any:
        self.start()  # lifecycle entry: the one public->public call (see the census test)
        session = self._session
        document = params.get("textDocument") if isinstance(params, dict) else None
        uri = document.get("uri") if isinstance(document, dict) else None
        if uri in self._documents_sent and uri not in session.opened_documents:
            # refused for every caller until ensure_document reopens it
            reason = "LSP provider was restarted without this document; retry the operation"
            raise self._reject("request_without_document", method, None, reason)
        return self._request(session, method, params, proof)

    def _reject(
        self, event: str, method: str, request_id: int | None, reason: str, **detail: Any
    ) -> LSPTransportError:
        self.last_error = reason
        self._record_debug_trace(
            event=event, method=method, request_id=request_id, detail=detail or None
        )
        return LSPTransportError(reason)

    def _request(
        self, session: ProviderSession, method: str, params: dict[str, Any], proof: bool = False
    ) -> Any:
        # audit B12: each in-flight request gets its own one-shot Queue so that
        # concurrent calls cannot steal each other's responses.
        process = session.process
        if process is None or process.stdin is None or process.stdout is None:
            raise LSPTransportError("LSP process is not available")
        timeout_seconds = (
            self.initialize_timeout_seconds
            if method == "initialize"
            else self.request_timeout_seconds
        )
        slot: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        pending = session.pending_requests
        request_id: int | None = None
        try:  # registration, the write and the wait share ONE cleanup scope: no slot can leak
            with client_lock(self):
                if session.unusable:
                    raise LSPTransportError("LSP session is unusable")
                self._request_id += 1
                request_id = self._request_id
                pending[request_id] = slot
                self._write_request(request_id, method, params, session=session)
                # Claim a response that the reader dispatched before this slot existed.
                buffered = session.pop_orphan_response(request_id)
            if buffered is not None:
                try:
                    slot.put_nowait(buffered)
                except queue.Full:
                    pass
            timeout_seconds = remaining_seconds(self, timeout_seconds)  # after lock + write
            request_deadline = time.monotonic() + timeout_seconds
            try:
                message = slot.get(timeout=timeout_seconds)
            except queue.Empty as exc:
                error = self._reject(
                    "request_timeout",
                    method,
                    request_id,
                    f"timeout waiting for LSP response: {method}",
                    timeout_seconds=timeout_seconds,
                )
                session.unusable = True  # no lock: its holder must not extend this deadline
                try:
                    with client_lock(
                        self,
                        cleanup_budget_seconds(
                            scoped_timeout(self.request_timeout_seconds),
                            _DEFAULT_LSP_STOP_TIMEOUT_SECONDS,
                            self.stop_grace_seconds,
                        ),
                        follow_deadline=False,
                        lock=self._start_lock,
                    ):
                        self._stop_after_failure(session, str(error))
                except TimeoutError as cleanup_error:
                    self.last_error = f"{error}; provider teardown deferred: {cleanup_error}"
                raise error from exc
            if message is _CLOSED_SENTINEL:
                closed_deadline = (
                    min(request_deadline, self.deadline_monotonic)
                    if self.deadline_monotonic is not None
                    else request_deadline
                )
                reason, returncode = collect_closed_request_error(
                    session, method, deadline_monotonic=closed_deadline
                )
                detail: dict[str, Any] = {}
                if returncode is not None:
                    detail["returncode"] = returncode
                raise self._reject("request_closed", method, request_id, reason, **detail)
            if method != "initialize":  # every restart initializes; that proves no recovery
                self._dead_transports = 0
            if "error" in message:
                raise self._reject(
                    "receive_error",
                    method,
                    request_id,
                    str(message["error"]),
                    error=message["error"],
                )
            self.last_error = None
            self._record_debug_trace(
                event="receive_response",
                method=method,
                request_id=request_id,
                detail={"result_type": type(message.get("result")).__name__},
            )
            if proof:  # recorded on the session that ANSWERED, with no later step to fail
                session.lsp_provider_response = True
            return message.get("result")
        finally:
            if request_id is not None:
                try:
                    with client_lock(self, timeout=0.0, follow_deadline=False):
                        pending.pop(request_id, None)
                        session.pop_orphan_response(request_id)
                except TimeoutError:
                    # Do not hold a completed request; orphan retention has a strict byte cap.
                    pending.pop(request_id, None)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.start()
        self._notify(self._session, method, params)

    def _notify(self, session: ProviderSession, method: str, params: dict[str, Any]) -> None:
        if session.process is None or session.process.stdin is None:
            raise LSPTransportError("LSP process is not available")
        with client_lock(self):
            if session.unusable:
                raise LSPTransportError("LSP session is unusable")
            self._write_notification(method, params, session=session)

    def ensure_document(self, *, uri: str, text: str, language_id: str) -> None:
        self.start()
        with client_lock(self, lock=self._doc_lock):
            session = self._session
            if uri in session.opened_documents:
                session.opened_documents.move_to_end(uri)
                return
            evicted_uri = (
                next(iter(session.opened_documents), None)
                if len(session.opened_documents) >= self._max_open_documents
                else None
            )
            # audit B15: record the initial version so did_change can monotonically
            # increment from it.
            with client_lock(self):
                session.doc_versions[uri] = 1
            try:
                self._notify(
                    session,
                    "textDocument/didOpen",
                    {
                        "textDocument": {
                            "uri": uri,
                            "languageId": language_id,
                            "version": 1,
                            "text": text,
                        }
                    },
                )
            except BaseException:
                session.doc_versions.pop(uri, None)  # no lock: the failure may BE the deadline
                raise
            session.opened_documents[uri] = None
            self._documents_sent.add(uri)
            if evicted_uri is not None and self._notify_document_closed(evicted_uri, session):
                session.opened_documents.pop(evicted_uri, None)
                self._documents_sent.discard(evicted_uri)

    def _notify_document_closed(self, uri: str, session: ProviderSession | None = None) -> bool:
        """Send didClose. False: undelivered, so the server still has the document open."""
        session = session or self._session
        # Audit LOW (leak): evict the per-URI version counter on close, mirroring the
        # _opened_documents cleanup. Both removal paths (open-eviction and close_document)
        # funnel through here, so _doc_versions no longer grows unbounded across a
        # long-lived client's lifetime. _doc_versions is _lock-guarded (see did_change).
        try:
            self._notify(session, "textDocument/didClose", {"textDocument": {"uri": uri}})
        except Exception:
            self._record_debug_trace(
                event="document_close_failed",
                method="textDocument/didClose",
                detail={"uri": uri},
            )
            if session.process is not None:  # with no server there is nothing to disagree with
                return False
        session.doc_versions.pop(uri, None)  # no lock: bookkeeping must finish past a deadline
        return True

    def close_document(self, *, uri: str) -> None:
        with client_lock(self, lock=self._doc_lock):
            session = self._session
            self._documents_sent.discard(uri)
            if uri in session.opened_documents and self._notify_document_closed(uri, session):
                session.opened_documents.pop(uri, None)

    def did_change(self, *, uri: str, text: str, version: int = 1) -> None:
        # audit B15: ignore the caller-supplied version (which can be non-monotonic
        # when multiple editors send version=1) and use an internal counter instead.
        with client_lock(self, lock=self._doc_lock):
            session = self._session
            if uri not in session.opened_documents:
                return
            with client_lock(self):
                current_version = session.doc_versions.get(uri, 1)
                next_version = max(current_version + 1, version + 1)
                session.doc_versions[uri] = next_version
            self._notify(
                session,
                "textDocument/didChange",
                {
                    "textDocument": {"uri": uri, "version": next_version},
                    "contentChanges": [{"text": text}],
                },
            )

    def did_save(self, *, uri: str) -> None:
        with client_lock(self, lock=self._doc_lock):
            session = self._session
            if uri not in session.opened_documents:
                return
            self._notify(session, "textDocument/didSave", {"textDocument": {"uri": uri}})

    def status(self) -> dict[str, Any]:
        session = self._session
        return {
            "language": self.language,
            "workspace_root": str(self.workspace_root),
            "command": list(self.command),
            "command_source": _command_source(self.command),
            "managed_provider_root": str(_managed_provider_root()),
            "running": session.process is not None and session.process.poll() is None,
            "process_containment": session.containment.level if session.containment else None,
            "initialized": session.initialized,
            "capabilities": dict(session.capabilities),
            "lsp_provider_response": session.lsp_provider_response,
            "last_error": self.last_error
            or (_DEADLINE_MESSAGE if getattr(session.writer, "dead", False) else None),
            "opened_documents": len(session.opened_documents),
            "max_open_documents": self._max_open_documents,
            "stderr_tail": self._snapshot_stderr_tail(session),
            "request_timeout_seconds": self.request_timeout_seconds,
            "initialize_timeout_seconds": self.initialize_timeout_seconds,
            "cooldown_remaining_s": max(0.0, self.disabled_until_monotonic - time.monotonic()),
        }

    def _snapshot_stderr_tail(self, session: ProviderSession) -> list[str]:
        with client_lock(self, lock=self._stderr_trace_lock, follow_deadline=False):
            return list(session.stderr_tail or self._last_stderr_tail)

    def _writable(self, session: ProviderSession | None) -> ProviderSession:
        """The session a transport write targets; the caller holds the client lock. A write for a
        session that is no longer current is refused, so nothing reaches a replacement provider."""
        session = session or self._session
        if session.process is None or session.process.stdin is None:
            raise LSPTransportError("LSP process is not available")
        if self._session is not session:
            raise LSPTransportError("LSP session was replaced")
        return session

    def _write_request(
        self,
        request_id: int,
        method: str,
        params: dict[str, Any] | None,
        session: ProviderSession | None = None,
    ) -> None:
        session = self._writable(session)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._record_debug_trace(
            event="send_request",
            method=method,
            request_id=request_id,
            detail={"params_keys": sorted(params.keys()) if isinstance(params, dict) else []},
        )
        _write_message(bounded_stdin(self, session), payload)

    def _write_notification(
        self, method: str, params: dict[str, Any] | None, session: ProviderSession | None = None
    ) -> None:
        session = self._writable(session)
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._record_debug_trace(
            event="send_notification",
            method=method,
            detail={"params_keys": sorted(params.keys()) if isinstance(params, dict) else []},
        )
        _write_message(bounded_stdin(self, session), payload)

    def _write_response(
        self, request_id: object, result: Any, session: ProviderSession | None = None
    ) -> None:
        session = self._writable(session)
        payload = {"jsonrpc": "2.0", "id": request_id, "result": result}
        self._record_debug_trace(
            event="send_response",
            request_id=request_id,
            detail={"result_type": type(result).__name__},
        )
        _write_message(bounded_stdin(self, session), payload)

    def _write_error_response(
        self,
        request_id: object,
        *,
        code: int,
        message: str,
        session: ProviderSession | None = None,
    ) -> None:
        session = self._writable(session)
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }
        self._record_debug_trace(
            event="send_error_response",
            request_id=request_id,
            detail={"code": code, "message": message},
        )
        _write_message(bounded_stdin(self, session), payload)

    def _configuration_response(self, params: object) -> list[Any]:
        settings = _configuration_settings(self.language).get("settings", {})
        if not isinstance(params, dict):
            return [settings]
        items = params.get("items")
        if not isinstance(items, list):
            return [settings]
        return [
            _lookup_configuration_section(
                settings,
                item.get("section") if isinstance(item, dict) else None,
            )
            for item in items
        ]

    def _handle_server_request(
        self, message: dict[str, Any], session: ProviderSession | None = None
    ) -> bool:
        if "id" not in message or "method" not in message:
            return False
        session = session or self._session
        if self._session is not session:
            return True  # stale reader: its provider was replaced; answer nothing
        method = str(message.get("method"))
        request_id = message.get("id")
        try:
            if method == "workspace/configuration":
                result = self._configuration_response(message.get("params"))
            elif method == "workspace/workspaceFolders":
                result = [{"uri": self.workspace_root.as_uri(), "name": self.workspace_root.name}]
            elif method in {
                "client/registerCapability",
                "client/unregisterCapability",
            }:
                result = None
            elif method == "window/workDoneProgress/create":
                # P0-2: register the token as an in-flight indexing round (not just ACK it) so
                # wait_until_ready blocks until its $/progress end arrives. A created-but-not-yet-
                # begun token counts as active: the create->begin window must not read as "ready".
                token = (message.get("params") or {}).get("token")
                if token is not None:
                    self._note_progress_started(token, session)
                result = None
            else:
                with client_lock(self, follow_deadline=False):
                    self._write_error_response(
                        request_id,
                        code=-32601,
                        message=f"Unsupported LSP server request: {method}",
                        session=session,
                    )
                return True
            with client_lock(self, follow_deadline=False):
                self._write_response(request_id, result, session=session)
            return True
        except Exception as exc:
            try:
                with client_lock(self, follow_deadline=False):
                    self._write_error_response(
                        request_id, code=-32603, message=str(exc), session=session
                    )
            except Exception:
                pass
            return True

    def _reader_loop(self, session: ProviderSession | None = None) -> None:
        # audit B12: route each response to the per-id slot registered by request().
        session = session or self._session
        process = session.process
        if process is None or process.stdout is None:
            self._broadcast_closed(session)
            return
        try:
            while True:
                message = _read_message(process.stdout)
                if message is None:
                    self._record_debug_trace(event="process_stdout_closed")
                    self._broadcast_closed(session)
                    self._terminate_after_reader_exit(process)
                    return
                if self._session is not session:
                    return  # stale reader: its process was replaced
                if self._handle_server_request(message, session):
                    continue
                self._record_debug_trace(
                    event="receive_message",
                    method=str(message.get("method")) if "method" in message else None,
                    request_id=message.get("id"),
                    detail={
                        "has_result": "result" in message,
                        "has_error": "error" in message,
                    },
                )
                self._dispatch_response(
                    message,
                    session,
                    encoded_bytes=getattr(message, "encoded_json_bytes", None),
                )
        except Exception as exc:
            self.last_error = str(exc)
            self._record_debug_trace(event="reader_error", detail={"message": str(exc)})
            self._broadcast_closed(session)
            self._terminate_after_reader_exit(process)

    def _terminate_after_reader_exit(self, process: Any) -> None:
        # Nothing drains the child's stdout or routes its replies any more, so it is unusable. A
        # live child here made start() (poll() is None) reuse it: status() said running, and every
        # request waited out its full timeout. Terminating makes poll() truthful so the existing
        # restart path respawns; it also stops an undrained pipe from blocking the child.
        terminate = getattr(process, "terminate", None)
        if callable(terminate):
            try:
                terminate()
            except OSError:
                pass  # already gone (or not ours to signal); stop() owns the escalation

    def _dispatch_response(
        self,
        message: dict[str, Any],
        session: ProviderSession | None = None,
        *,
        encoded_bytes: int | None = None,
    ) -> None:
        """Route a response message to the correct per-id slot (audit B12)."""
        session = session or self._session
        if self._handle_progress_notification(message, session):
            return
        raw_id = message.get("id")
        if raw_id is None:
            # Notification from server with no id — drop (already handled upstream).
            return
        try:
            request_id = int(raw_id)
        except (TypeError, ValueError):
            return
        with client_lock(self, follow_deadline=False):
            if self._session is not session:
                return  # stale reader: never touch a replacement's slots or orphan buffer
            slot = session.pending_requests.get(request_id)
            if slot is None:
                # The response arrived before request() registered its slot (e.g. a
                # pre-queued response). Buffer it so request() can claim it on
                # registration; bound the buffer so late/duplicate responses for
                # ids that will never be requested cannot leak.
                session.retain_orphan_response(
                    request_id,
                    message,
                    encoded_bytes,
                    max_count=_MAX_ORPHAN_RESPONSES,
                    max_bytes=_MAX_ORPHAN_RESPONSE_BYTES,
                )
                return
        try:
            slot.put_nowait(message)
        except queue.Full:
            pass  # duplicate response; ignore

    def _broadcast_closed(self, session: ProviderSession | None = None) -> None:
        """Signal all pending request slots that the process has closed (audit B12)."""
        session = session or self._session
        with client_lock(self, follow_deadline=False):
            pending = list(session.pending_requests.values())
        for slot in pending:
            try:
                slot.put_nowait(_CLOSED_SENTINEL)
            except queue.Full:
                pass

    def _stderr_loop(self, session: ProviderSession | None = None) -> None:
        session = session or self._session
        if self._session is not session:
            return
        process = session.process
        if process is None or process.stderr is None:
            return
        try:
            for text in _iter_lsp_stderr_lines(process.stderr):
                if self._session is not session:
                    return
                if not text:
                    continue
                text_bytes = len(text.encode("utf-8", errors="replace"))
                with client_lock(self, lock=self._stderr_trace_lock, follow_deadline=False):
                    while session.stderr_tail and (
                        len(session.stderr_tail) >= _LSP_STDERR_MAX_LINES
                        or session.stderr_tail_bytes + text_bytes > _LSP_STDERR_MAX_TEXT_BYTES
                    ):
                        if self._session is not session:
                            return
                        removed = session.stderr_tail.pop(0)
                        session.stderr_tail_bytes -= len(removed.encode("utf-8", errors="replace"))
                    if self._session is not session:
                        return
                    session.stderr_tail.append(text)
                    session.stderr_tail_bytes += text_bytes
                self._record_debug_trace(event="stderr", detail={"message": text})
        except Exception as exc:
            if self._session is not session:
                return
            self._record_debug_trace(
                event="stderr_error", detail={"message": _truncate_lsp_stderr_line(str(exc))}
            )


class ExternalLSPProviderManager:
    def __init__(self, max_clients: int | None = None) -> None:
        self._max_clients = (
            _configured_positive_int(
                _LSP_PROVIDER_CLIENT_CACHE_MAX_ENTRIES_ENV_VAR,
                _DEFAULT_LSP_PROVIDER_CLIENT_CACHE_MAX_ENTRIES,
            )
            if max_clients is None
            else max(1, int(max_clients))
        )
        self._clients: OrderedDict[tuple[str, str], ExternalLSPClient] = OrderedDict()
        self._clients_lock = threading.Lock()

    def get_client(self, *, language: str, workspace_root: Path) -> ExternalLSPClient:
        key = (language.lower(), str(workspace_root.resolve()))
        with self._clients_lock:
            current = self._clients.pop(key, None)
            if current is not None:
                self._clients[key] = current
                return current

        current = ExternalLSPClient(language=language, workspace_root=workspace_root)
        evicted_clients: list[ExternalLSPClient] = []
        with self._clients_lock:
            cached = self._clients.pop(key, None)
            if cached is not None:
                current = cached
            self._clients[key] = current
            while len(self._clients) > self._max_clients:
                _, evicted = self._clients.popitem(last=False)
                evicted_clients.append(evicted)
        for evicted in evicted_clients:
            evicted.stop()
        return current

    def _cached_client(self, key: tuple[str, str]) -> ExternalLSPClient | None:
        with self._clients_lock:
            current = self._clients.pop(key, None)
            if current is not None:
                self._clients[key] = current
            return current

    def _pop_all_clients(self) -> list[ExternalLSPClient]:
        with self._clients_lock:
            clients = list(self._clients.values())
            self._clients.clear()
        return clients

    def provider_status(
        self,
        *,
        language: str,
        workspace_root: Path,
        verify_health: bool = False,
        probe_timeout_seconds: float | None = None,
        deadline_monotonic: float | None = None,
    ) -> dict[str, Any]:
        key = (language.lower(), str(workspace_root.resolve()))
        current = self._cached_client(key)
        if current is not None:
            if verify_health:
                return self._verified_provider_status(
                    client=current,
                    language=language,
                    workspace_root=workspace_root,
                    probe_timeout_seconds=probe_timeout_seconds,
                    deadline_monotonic=deadline_monotonic,
                )
            status = current.status()
            status["available"] = True
            status["health_status"] = _provider_health_status(status)
            status["health_check"] = "cached-client"
            return _attach_lsp_proof_fields(status)
        request_timeout_seconds, initialize_timeout_seconds = _configured_timeouts()
        try:
            command = _call_provider_command(language, workspace_root=workspace_root)
        except (FileNotFoundError, ValueError) as exc:
            return build_missing_provider_status(
                language=language,
                workspace_root=str(workspace_root.resolve()),
                managed_provider_root=str(_managed_provider_root()),
                last_error=str(exc),
                request_timeout_seconds=request_timeout_seconds,
                initialize_timeout_seconds=initialize_timeout_seconds,
                command_source=getattr(exc, "command_source", "missing"),
                remediation=getattr(exc, "remediation", None),
            )
        if verify_health:
            probe_request_timeout = (
                _validate_positive_finite_seconds(probe_timeout_seconds, "probe_timeout_seconds")
                if probe_timeout_seconds is not None
                else request_timeout_seconds
            )
            client = ExternalLSPClient(
                language=language,
                workspace_root=workspace_root,
                request_timeout_seconds=request_timeout_seconds,
                initialize_timeout_seconds=initialize_timeout_seconds,
            )
            return self._verified_provider_status(
                client=client,
                language=language,
                workspace_root=workspace_root,
                probe_timeout_seconds=probe_request_timeout,
                stop_after_probe=True,
                deadline_monotonic=deadline_monotonic,
            )
        return build_available_unverified_provider_status(
            language=language,
            workspace_root=str(workspace_root.resolve()),
            command=command,
            command_source=_command_source(command),
            managed_provider_root=str(_managed_provider_root()),
            request_timeout_seconds=request_timeout_seconds,
            initialize_timeout_seconds=initialize_timeout_seconds,
        )

    def provider_debug_trace(
        self,
        *,
        language: str,
        workspace_root: Path,
        probe_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        request_timeout_seconds, initialize_timeout_seconds = _configured_timeouts()
        timeout = (
            _validate_positive_finite_seconds(probe_timeout_seconds, "probe_timeout_seconds")
            if probe_timeout_seconds is not None
            else request_timeout_seconds
        )
        trace: list[dict[str, Any]] = []
        stderr_tail: list[str] = []
        name = language
        # The client and `tg doctor` look the server up from the resolved folder: so does this.
        workspace_root = workspace_root.resolve()
        try:
            name = canonical_language(language)
            _call_provider_command(language, workspace_root=workspace_root)
        except (FileNotFoundError, ValueError):
            # No server can start: the same status as `tg doctor --with-lsp`, and an empty trace.
            status = self.provider_status(language=language, workspace_root=workspace_root)
        else:
            client = ExternalLSPClient(
                language=language,
                workspace_root=workspace_root,
                request_timeout_seconds=request_timeout_seconds,
                initialize_timeout_seconds=initialize_timeout_seconds,
            )
            client.enable_debug_trace()
            status = self._verified_provider_status(
                client=client,
                language=language,
                workspace_root=workspace_root,
                probe_timeout_seconds=timeout,
                stop_after_probe=True,
            )
            trace, stderr_tail = client.debug_trace(), client.stderr_tail()
        return {
            "schema_version": 1,
            "language": name,
            "workspace_root": str(workspace_root.resolve()),
            "probe_timeout_seconds": timeout,
            "initialize_timeout_seconds": initialize_timeout_seconds,
            "request_timeout_seconds": request_timeout_seconds,
            "status": status,
            "trace": trace,
            "stderr_tail": stderr_tail,
        }

    def _verified_provider_status(
        self,
        *,
        client: ExternalLSPClient,
        language: str,
        workspace_root: Path,
        probe_timeout_seconds: float | None,
        stop_after_probe: bool = False,
        deadline_monotonic: float | None = None,
    ) -> dict[str, Any]:
        timeout = (
            _validate_positive_finite_seconds(probe_timeout_seconds, "probe_timeout_seconds")
            if probe_timeout_seconds is not None
            else min(client.request_timeout_seconds, client.initialize_timeout_seconds)
        )
        probe = _health_probe_document(language, workspace_root)
        started_monotonic = time.monotonic()
        phase = "initialize"
        original_request_timeout = client.request_timeout_seconds
        original_initialize_timeout = client.initialize_timeout_seconds
        probe_succeeded = False
        probe_error: Exception | None = None
        stopped = False
        budget = ProbeBudget(deadline_monotonic, timeout, _DEFAULT_LSP_STOP_TIMEOUT_SECONDS)
        client.stop_grace_seconds = budget.cleanup_seconds
        probe_session: ProviderSession | None = None
        budget.start_watchdog(client)
        try:
            try:
                budget.arm(client)
                client.start()
                probe_session = client.current_session()
                phase = "did_open"
                client.ensure_document(
                    uri=probe["uri"],
                    text=probe["text"],
                    language_id=probe["language_id"],
                )
                phase = "document_symbol"
                budget.arm(client)
                result = proof_request(
                    client,
                    "textDocument/documentSymbol",
                    {"textDocument": {"uri": probe["uri"]}},
                )
                if not _document_symbol_result_contains(result, probe["symbol"]):
                    raise LSPTransportError(
                        "semantic documentSymbol probe returned no matching symbol"
                    )
                held = probe_session  # success needs THIS session's recorded proof, read under
                verdict = budget.settle(  # the same lock as the watchdog decision
                    lambda: held.lsp_provider_response and client.current_session() is held
                )
                if verdict == "deadline":
                    raise TimeoutError("doctor LSP probe deadline exceeded")
                if verdict == "no_proof":
                    raise LSPTransportError("the provider response was not recorded as proof")
                probe_succeeded = True
            except (FileNotFoundError, LSPTransportError, OSError, ValueError) as exc:
                probe_error = budget.explain(exc)
                if probe_session is not None:
                    probe_session.lsp_provider_response = False
            finally:
                budget.cancel()
                client.request_timeout_seconds = original_request_timeout
                client.initialize_timeout_seconds = original_initialize_timeout
            status = client.status()  # snapshot BEFORE teardown clears the client's state
            status["available"] = True
            status["health_check"] = "semantic-document-symbol"
            status["health_phase"] = phase
            status["probe_timeout_seconds"] = timeout
            status["probe_latency_ms"] = round(
                max(0.0, (time.monotonic() - started_monotonic) * 1000.0), 3
            )
            status["probe_document_uri"] = probe["uri"]
            status["probe_symbol"] = probe["symbol"]
            if stop_after_probe:  # finish teardown FIRST so its failures reach the report
                client.stop()
                stopped = True
                seen = status["stderr_tail"]  # stop() waited for late warnings: add those
                status["stderr_tail"] = seen + [x for x in client.stderr_tail() if x not in seen]
            teardown_error = client.teardown_error if stop_after_probe else None
            if probe_succeeded and not teardown_error:
                status["health_status"] = "ready"
            else:
                unhealthy = "containment_unavailable" if client.containment_error else "unhealthy"
                status["health_status"] = unhealthy
                status["lsp_provider_response"] = False
                if teardown_error:
                    status["cleanup_error"] = teardown_error
                reasons = [budget.reason(status.get("last_error"), probe_error), teardown_error]
                status["last_error"] = "; ".join(str(r) for r in reasons if r) or None
            return _attach_lsp_proof_fields(status)
        finally:
            if stop_after_probe and not stopped:
                client.stop()  # honours client.stop_grace_seconds (set above under a deadline)
            client.stop_grace_seconds = None

    def stop_all(self) -> None:
        clients = self._pop_all_clients()
        for client in clients:
            client.stop()


def _configured_timeouts() -> tuple[float, float]:
    return (
        _configured_timeout_seconds(
            _LSP_REQUEST_TIMEOUT_ENV_VAR, _DEFAULT_LSP_REQUEST_TIMEOUT_SECONDS
        ),
        _configured_timeout_seconds(
            _LSP_INITIALIZE_TIMEOUT_ENV_VAR, _DEFAULT_LSP_INITIALIZE_TIMEOUT_SECONDS
        ),
    )


def _command_source(command: list[str]) -> str:
    if not command:
        return "missing"
    try:
        command_path = Path(command[0]).resolve()
        command_path.relative_to(_managed_provider_root())
    except ValueError:
        return "path"
    except OSError:
        return "path"
    return "managed"
