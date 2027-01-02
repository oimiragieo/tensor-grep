"""Contain a spawned provider with the strongest process-tree primitive available.

Killing only the direct child leaves grandchildren holding the inherited stdout/stderr
handles: reader threads stay blocked and ``stream.close()`` waits on the BufferedReader
lock forever (the `tg doctor` LSP-probe hang). Platform primitives, by name:

* Windows: a Job Object (``CreateJobObjectW`` + ``SetInformationJobObject(
  JobObjectExtendedLimitInformation)`` with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` and
  NEITHER ``BREAKAWAY_OK`` flag). The child is spawned ``CREATE_SUSPENDED``, assigned with
  ``AssignProcessToJobObject`` and only then resumed (``NtResumeProcess``), so it cannot
  fork before it is contained. Teardown is ``TerminateJobObject`` (called once); survivors
  are read back with ``QueryInformationJobObject(JobObjectBasicAccountingInformation)``;
  closing the job handle also kills every member.
* POSIX: ``start_new_session=True`` + ``os.killpg(pgid, SIGTERM)`` then ``SIGKILL``;
  survivors are probed with ``os.killpg(pgid, 0)``. The level is honestly ``process_group``,
  NOT whole-tree: a descendant that calls ``setsid`` leaves the group and ``killpg`` misses it.
  It is detected only if it keeps an inherited pipe open; a child that closes those pipes can
  outlive group cleanup. Preventing that escape needs cgroups (and delegation).

FAIL CLOSED: if reliable containment is unavailable (Job Object cannot be created or
assigned, or ``os.killpg`` is missing) the provider is NOT launched and
``ContainmentUnavailableError`` is raised. Recursive PID enumeration (psutil / ``taskkill /T``)
cannot find the descendants of an already-dead root, so it is deliberately not a fallback.
The one exception is a Popen *test double* with no OS handle: it is returned with a
``direct_child_only`` containment (``degraded=True``) so callers still terminate/kill it.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

LEVEL_JOB_OBJECT = "job_object"
LEVEL_PROCESS_GROUP = "process_group"
LEVEL_DIRECT_ONLY = "direct_child_only"

_CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS = 1
_COMMAND_OUTPUT_LIMIT_BYTES = 8 * 1024 * 1024
_COMMAND_OUTPUT_READ_BYTES = 64 * 1024


ESCAPE_MESSAGE = "a descendant outside the provider's process group still holds its pipes"


class ContainmentUnavailableError(OSError):
    """The platform's supported containment primitive could not be established."""


class ContainmentCleanupError(RuntimeError):
    """The command ran, but its process-tree teardown could not be verified."""

    cleanup_unverified = True


def _win_api() -> Any:
    """kernel32/ntdll bindings with explicit 64-bit-safe prototypes (Windows only)."""
    from ctypes import wintypes

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("a", "b", "c", "d", "e", "f")]

    class _Basic(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _Extended(ctypes.Structure):
        _fields_ = [
            ("Basic", _Basic),
            ("Io", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _Accounting(ctypes.Structure):
        _fields_ = [
            ("TotalUserTime", ctypes.c_longlong),
            ("TotalKernelTime", ctypes.c_longlong),
            ("ThisPeriodTotalUserTime", ctypes.c_longlong),
            ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
            ("TotalPageFaultCount", wintypes.DWORD),
            ("TotalProcesses", wintypes.DWORD),
            ("ActiveProcesses", wintypes.DWORD),
            ("TotalTerminatedProcesses", wintypes.DWORD),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.SetInformationJobObject.restype = wintypes.BOOL
    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.QueryInformationJobObject.restype = wintypes.BOOL
    k32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL
    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.TerminateJobObject.restype = wintypes.BOOL
    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    nt = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    nt.NtResumeProcess.restype = ctypes.c_long
    nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
    return k32, nt, _Extended, _Accounting


def _create_kill_on_close_job() -> tuple[Any, Any, Any]:
    k32, nt, extended, _accounting = _win_api()
    job = k32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")  # type: ignore[attr-defined]
    info = extended()
    info.Basic.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE  # no BREAKAWAY_OK flags
    ok = k32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok:
        err = ctypes.get_last_error()  # type: ignore[attr-defined]
        k32.CloseHandle(job)
        raise OSError(err, "SetInformationJobObject failed")
    return job, k32, nt


def _job_active_processes(k32: Any, job: Any) -> int | None:
    accounting = _win_api()[3]()
    ok = k32.QueryInformationJobObject(
        job,
        _JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION_CLASS,
        ctypes.byref(accounting),
        ctypes.sizeof(accounting),
        None,
    )
    return int(accounting.ActiveProcesses) if ok else None


class Containment:
    """Handle for the strongest process containment available on this platform.

    ``terminate``/``kill``/``survivors`` return a list of failure strings (empty = clean).
    Windows tracks all Job members. POSIX tracks only the initial process group; a ``setsid``
    descendant that closes inherited pipes can outlive cleanup without being detected.
    """

    def __init__(self, level: str, *, degraded: bool, pid: int, job: Any = None, k32: Any = None):
        self.level = level
        self.degraded = degraded
        self.pid = pid
        self._job = job
        self._k32 = k32
        self._lock = threading.Lock()
        self._job_terminated = False

    def terminate(self) -> list[str]:
        """Begin teardown of the tracked group or Job (Windows termination is forceful)."""
        if self.level == LEVEL_PROCESS_GROUP:
            return self._killpg(signal.SIGTERM, "process-group terminate")
        return self.kill()

    def kill(self) -> list[str]:
        """Force-kill the tracked POSIX group or Windows Job. Never raises."""
        if self.level == LEVEL_PROCESS_GROUP:
            return self._killpg(getattr(signal, "SIGKILL", signal.SIGTERM), "process-group kill")
        with self._lock:
            if self._job is None or self._job_terminated:
                return []
            self._job_terminated = True
            if not self._k32.TerminateJobObject(self._job, 1):
                return [f"TerminateJobObject failed (winerror {ctypes.get_last_error()})"]  # type: ignore[attr-defined]
        return []

    def survivors(self, deadline: float) -> list[str]:
        """Poll tracked group/Job members until the absolute monotonic ``deadline``."""
        while True:
            alive = self._alive_count()
            if alive is None:  # a failed query is NOT "zero survivors"
                return ["could not verify the provider tree exited (job query failed)"]
            if not alive:
                return []
            if time.monotonic() >= deadline:
                return [f"{alive} tracked process(es) still alive (pgid/job {self.pid})"]
            time.sleep(0.01)

    def release(self) -> None:
        """Close the job handle (KILL_ON_JOB_CLOSE kills any remaining member)."""
        with self._lock:
            if self._job is not None:
                self._k32.CloseHandle(self._job)
                self._job = None

    def _alive_count(self) -> int | None:
        if self.level == LEVEL_PROCESS_GROUP:
            if self.pid <= 0:
                return 0
            try:
                os.killpg(self.pid, 0)  # type: ignore[attr-defined,unused-ignore]
            except ProcessLookupError:
                return 0
            except OSError:
                return 1
            return 0 if _only_zombies(self.pid) else 1
        with self._lock:
            if self._job is None:
                return 0
            active = _job_active_processes(self._k32, self._job)
        return active

    def _killpg(self, sig: int, what: str) -> list[str]:
        if self.pid <= 0:  # killpg(0) would signal OUR OWN group
            return []
        try:
            os.killpg(self.pid, sig)  # type: ignore[attr-defined,unused-ignore]
        except ProcessLookupError:
            return []
        except OSError as exc:
            return [f"{what} failed: {exc}"]
        return []


def _only_zombies(pgid: int) -> bool:
    """Whether Linux ``/proc`` shows members of ``pgid`` and every one of them has finished.

    A finished child stays in its group until its parent collects it, which a container's PID 1
    may never do. ``False`` whenever that cannot be established. The scan is not atomic, so kill
    the group first: a member could otherwise start another process while it runs.
    """
    found = False
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                with open(f"/proc/{entry.name}/stat", "rb") as stat:
                    fields = stat.read().rpartition(b")")[2].split()
            except (FileNotFoundError, ProcessLookupError):
                continue
            if int(fields[2]) == pgid:
                # A zombie main thread whose other threads still run has not finished.
                if fields[0] != b"Z" or int(fields[17]) > 1:
                    return False
                found = True
    except OSError:
        return False
    return found


def spawn_contained(
    argv: list[str], **popen_kwargs: Any
) -> tuple[subprocess.Popen[Any], Containment]:
    """Spawn a child with a controllable Windows Job or POSIX process group.

    POSIX descendants that leave the group and close inherited pipes are outside that guarantee.
    Raises ``ContainmentUnavailableError`` if the platform primitive cannot be established.
    """
    if sys.platform != "win32":
        return _spawn_posix(argv, popen_kwargs)
    return _spawn_windows(argv, popen_kwargs)


def _read_command_output_chunk(stream: Any, size: int) -> bytes | str:
    """Test seam for a blocking pipe read used by the bounded drain threads."""
    chunk = stream.read(size)
    if not isinstance(chunk, (bytes, str)):
        raise TypeError("command output stream returned a non-byte value")
    return chunk


class _BoundedCommandOutput:
    """Drain a child pipe continuously while retaining only a fixed prefix."""

    def __init__(self, stream: Any, label: str):
        self._stream = stream
        self._label = label
        self._data = bytearray()
        self._omitted = 0
        self._error: BaseException | None = None
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def join(self, timeout: float) -> bool:
        if self._thread.ident is None:
            return True
        self._thread.join(timeout=max(timeout, 0.0))
        return not self._thread.is_alive()

    def _run(self) -> None:
        try:
            while True:
                chunk = _read_command_output_chunk(self._stream, _COMMAND_OUTPUT_READ_BYTES)
                if not chunk:
                    return
                encoded = chunk.encode("utf-8", "replace") if isinstance(chunk, str) else chunk
                with self._lock:
                    keep = min(
                        len(encoded),
                        max(_COMMAND_OUTPUT_LIMIT_BYTES - len(self._data), 0),
                    )
                    if keep:
                        self._data.extend(encoded[:keep])
                    self._omitted += len(encoded) - keep
        except BaseException as exc:
            with self._lock:
                self._error = exc

    def result(self, *, decode_output: bool = True) -> tuple[str | bytes, str | None]:
        with self._lock:
            data = bytes(self._data)
            omitted = self._omitted
            error = self._error
        if omitted:
            data += f"\n...[{self._label} truncated; omitted {omitted} bytes]...\n".encode()
        message = f"{self._label} drain failed: {error}" if error is not None else None
        return (data.decode("utf-8", "replace") if decode_output else data), message


def _finish_command_output(
    drains: list[_BoundedCommandOutput], deadline: float, *, decode_output: bool = True
) -> tuple[list[str | bytes], list[str]]:
    errors: list[str] = []
    results: list[str | bytes] = []
    for drain in drains:
        if not drain.join(max(deadline - time.monotonic(), 0.0)):
            errors.append("command output drain did not finish before cleanup deadline")
        output, error = drain.result(decode_output=decode_output)
        results.append(output)
        if error is not None:
            errors.append(error)
    return results, errors


def _cleanup_command_after_error(
    process: Any,
    containment: Containment,
    drains: list[_BoundedCommandOutput],
    deadline: float,
    *,
    decode_output: bool = True,
) -> tuple[list[str | bytes], list[str]]:
    errors: list[str] = []
    try:
        errors.extend(teardown_provider(process, containment, deadline=deadline))
    except BaseException as cleanup_error:
        errors.append(f"process tree teardown raised: {cleanup_error}")
    finally:
        containment.release()
    outputs, drain_errors = _finish_command_output(drains, deadline, decode_output=decode_output)
    errors.extend(drain_errors)
    return outputs, errors


class ContainmentUnsupportedError(ContainmentUnavailableError):
    """This platform lacks the required containment, so retrying cannot succeed."""


def run_contained_command(
    argv: list[str],
    *,
    timeout: float,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = False,
    require_full_tree: bool = False,
    decode_output: bool = True,
    creationflags: int = 0,
) -> subprocess.CompletedProcess[Any]:
    """Run a bounded command with capped output and verified process-tree teardown."""
    timeout = max(float(timeout), 0.001)
    if require_full_tree and sys.platform != "win32":
        raise ContainmentUnsupportedError(
            "durable whole-process-tree containment is unavailable on POSIX; "
            "refusing to launch executable installer code"
        )
    deadline = time.monotonic() + timeout
    cleanup_slice = min(2.0, max(timeout / 5, 0.05))
    process, containment = spawn_contained(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        cwd=cwd,
        env=env,
        **({"creationflags": creationflags} if creationflags else {}),
    )
    if process.stdout is None or process.stderr is None:
        cleanup_errors = teardown_provider(process, containment, deadline=deadline)
        if cleanup_errors:
            raise ContainmentCleanupError(
                "process tree cleanup failed: " + "; ".join(cleanup_errors)
            )
        raise RuntimeError("contained command did not expose captured output pipes")
    drains: list[_BoundedCommandOutput] = []
    try:
        drains = [
            _BoundedCommandOutput(process.stdout, "stdout"),
            _BoundedCommandOutput(process.stderr, "stderr"),
        ]
        for drain in drains:
            drain.start()
        # In short steps: on Windows a signal is only seen between two waits.
        while True:
            left = (deadline - cleanup_slice) - time.monotonic()
            try:
                process.wait(timeout=max(min(left, 0.05), 0.001))
                break
            except subprocess.TimeoutExpired:
                if left <= 0.05:
                    raise
    except subprocess.TimeoutExpired as exc:
        outputs, cleanup_errors = _cleanup_command_after_error(
            process, containment, drains, deadline, decode_output=decode_output
        )
        if cleanup_errors:
            raise ContainmentCleanupError(
                "process tree cleanup failed: " + "; ".join(cleanup_errors)
            ) from exc
        raise subprocess.TimeoutExpired(
            argv,
            timeout,
            output=outputs[0],
            stderr=outputs[1],
        ) from None
    except BaseException as exc:
        # Interrupted: stop the command now, not after a share of its whole time limit.
        deadline = min(deadline, time.monotonic() + cleanup_slice)
        _outputs, cleanup_errors = _cleanup_command_after_error(
            process, containment, drains, deadline, decode_output=decode_output
        )
        note = "process tree cleanup after command failure: " + "; ".join(cleanup_errors)
        if cleanup_errors:
            add_note = getattr(exc, "add_note", None)
            if add_note is not None:
                add_note(note)
            else:
                exc.args = (*exc.args, note)
            exc.cleanup_unverified = True  # type: ignore[attr-defined]
        if isinstance(exc, OSError):  # the child had started; callers must not read "not launched"
            message = f"contained command failed after launch: {exc}"
            failure = ChildProcessError(f"{message}; {note}" if cleanup_errors else message)
            failure.cleanup_unverified = bool(cleanup_errors)  # type: ignore[attr-defined]
            raise failure from exc
        raise

    kill_errors = containment.kill()
    cleanup_errors = containment.survivors(deadline)
    if cleanup_errors:  # macOS refuses to signal a group that has just finished; that is no failure
        cleanup_errors = [*kill_errors, *cleanup_errors]
    containment.release()
    outputs, drain_errors = _finish_command_output(drains, deadline, decode_output=decode_output)
    cleanup_errors.extend(drain_errors)
    abandoned, close_errors = close_streams_bounded(
        [process.stdin, process.stdout, process.stderr], max(deadline - time.monotonic(), 0.0)
    )
    cleanup_errors.extend(close_errors)
    cleanup_errors.extend(f"pipe close abandoned ({name})" for name in abandoned)
    if cleanup_errors:
        raise ContainmentCleanupError("process tree cleanup failed: " + "; ".join(cleanup_errors))
    result = subprocess.CompletedProcess(argv, process.returncode, outputs[0], outputs[1])
    if check:
        result.check_returncode()
    return result


def _spawn_posix(
    argv: list[str], popen_kwargs: dict[str, Any]
) -> tuple[subprocess.Popen[Any], Containment]:
    if not hasattr(os, "killpg"):
        raise ContainmentUnavailableError("os.killpg is unavailable: no process-group kill")
    posix_process = subprocess.Popen(argv, start_new_session=True, **popen_kwargs)
    return posix_process, Containment(
        LEVEL_PROCESS_GROUP, degraded=False, pid=_pid_of(posix_process)
    )


def _spawn_windows(
    argv: list[str], popen_kwargs: dict[str, Any]
) -> tuple[subprocess.Popen[Any], Containment]:
    try:
        job, k32, nt = _create_kill_on_close_job()
    except (OSError, AttributeError, ImportError) as exc:
        raise ContainmentUnavailableError(f"Job Object could not be created: {exc}") from exc
    flags = int(popen_kwargs.pop("creationflags", 0)) | _CREATE_SUSPENDED
    owned = True  # until ownership of the Job handle moves into the Containment
    process: subprocess.Popen[Any] | None = None
    try:
        process = subprocess.Popen(argv, creationflags=flags, **popen_kwargs)
        raw_handle = getattr(process, "_handle", None)
        if raw_handle is None:  # a Popen test double: no OS handle to contain
            return process, Containment(LEVEL_DIRECT_ONLY, degraded=True, pid=_pid_of(process))
        handle = int(raw_handle)
        if not k32.AssignProcessToJobObject(job, handle):
            raise ContainmentUnavailableError("AssignProcessToJobObject refused the provider")
        if nt.NtResumeProcess(handle) < 0:
            raise ContainmentUnavailableError("NtResumeProcess failed for a suspended provider")
        contained = Containment(LEVEL_JOB_OBJECT, degraded=False, pid=process.pid, job=job, k32=k32)
        owned = False
        return process, contained
    except BaseException:
        if process is not None:  # never leave a suspended/orphaned child behind
            _reap_bounded(process)
        raise
    finally:
        if owned:
            k32.CloseHandle(job)  # KILL_ON_JOB_CLOSE also reaps an assigned suspended child


def _reap_bounded(process: Any) -> None:
    try:
        process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=2)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _pid_of(process: Any) -> int:
    pid = getattr(process, "pid", None)
    return pid if isinstance(pid, int) else 0


def _call(fn: Callable[[], Any], what: str, errors: list[str]) -> None:
    try:
        fn()
    except OSError as exc:
        errors.append(f"{what} failed: {exc}")


def close_streams_bounded(
    streams: list[Any], timeout_seconds: float
) -> tuple[list[str], list[str]]:
    """Close each stream on a daemon thread. Returns ``(abandoned, failed)``.

    ``abandoned`` = closes still blocked at the deadline (not proof of anything by themselves);
    ``failed`` = closes that raised ``OSError`` (a cleanup failure, collected thread-safely).
    Terminate tracked group/Job members FIRST: once pipe holders exit, close() returns. A POSIX
    descendant that escapes with ``setsid`` and closes its pipes is not visible to this handle.
    """
    started: list[tuple[threading.Thread, str]] = []
    failed: list[str] = []
    failed_lock = threading.Lock()
    for index, stream in enumerate(streams):
        if stream is None:
            continue
        name = f"stream[{index}]"

        def _close(target: Any = stream, label: str = name) -> None:
            try:
                target.close()
            except OSError as exc:
                with failed_lock:
                    failed.append(f"stream close failed ({label}): {exc}")
            except ValueError:  # already closed
                pass

        thread = threading.Thread(target=_close, daemon=True)
        thread.start()
        started.append((thread, name))
    end = time.monotonic() + max(timeout_seconds, 0.0)
    abandoned: list[str] = []
    for thread, name in started:
        thread.join(timeout=max(end - time.monotonic(), 0.0))
        if thread.is_alive():
            abandoned.append(name)
    with failed_lock:
        return abandoned, list(failed)


def teardown_provider(
    process: Any,
    containment: Containment | None,
    *,
    deadline: float,
    graceful: Callable[[float], None] | None = None,
) -> list[str]:
    """Stop a provider at the strongest available containment level before one deadline.

    The slice is split so no phase starves the next: graceful shutdown <= 30% of the total,
    then the exit wait <= 40% of what is left; forced kill, exit verification, the survivor
    check and the pipe close share the rest. Order: graceful (own thread) -> terminate group/Job,
    then the direct child (each at most once) -> wait -> escalate to kill (once) -> final
    group/Job kill, survivor check, release -> close stdin/stdout/stderr TOGETHER, bounded.

    A POSIX descendant outside the process group is reported only while it still holds an
    inherited pipe; one that closes its pipes can outlive group cleanup undetected.
    Running out of time is a plain ``cleanup timed out``.
    """

    def left() -> float:
        return max(deadline - time.monotonic(), 0.0)

    errors: list[str] = []
    if graceful is not None:
        budget = left() * 0.3
        worker = threading.Thread(target=graceful, args=(budget * 0.8,), daemon=True)
        worker.start()
        worker.join(timeout=budget)  # an abandoned graceful thread dies when the pipes do
    if containment is not None:
        errors += containment.terminate()
    _call(process.terminate, "terminate", errors)
    exited = False
    try:
        process.wait(timeout=left() * 0.4)
        exited = True
    except subprocess.TimeoutExpired:
        if containment is not None:
            errors += containment.kill()
        _call(process.kill, "kill", errors)
        try:
            process.wait(timeout=left() * 0.6)
            exited = True
        except subprocess.TimeoutExpired:
            errors.append("direct child did not exit after kill")
        except OSError as exc:
            errors.append(f"wait after kill failed: {exc}")
    except OSError as exc:
        errors.append(f"wait failed: {exc}")
    tree_dead = exited
    if containment is not None:
        errors += containment.kill()  # stragglers that outlived the leader (Job: no-op)
        survivor_errors = containment.survivors(time.monotonic() + left() * 0.5)
        tree_dead = tree_dead and not survivor_errors
        errors += survivor_errors
        containment.release()
    streams = [process.stdin, process.stdout, process.stderr]
    group_only = containment is not None and containment.level == LEVEL_PROCESS_GROUP
    close_window = left()
    abandoned, close_failures = close_streams_bounded(streams, close_window)
    # stdin: closing flushes buffered bytes into a pipe nobody reads any more; once the tree
    # is verified dead that EPIPE/EINVAL is the expected consequence, not a cleanup failure.
    errors += [f for f in close_failures if not (tree_dead and "(stream[0])" in f)]
    for name in abandoned:
        if group_only and tree_dead and close_window >= 0.05:
            # The group is verified dead yet its output pipe is still held: a descendant left
            # the process group (setsid). POSIX has no general primitive to stop that; detect it.
            errors.append(ESCAPE_MESSAGE)
        else:
            errors.append(f"cleanup timed out: pipe close abandoned ({name})")
    return list(dict.fromkeys(errors))


def cleanup_budget_seconds(
    request_timeout: float, default_stop: float, grace: float | None
) -> float:
    """Total teardown budget: the explicit ``grace`` slice, else twice the default stop bound."""
    if grace is not None:
        return max(float(grace), 0.05)
    return 2.0 * max(min(max(float(request_timeout), 0.0), default_stop), 0.05)


def wake_waiters(slots: Any, sentinel: Any) -> None:
    """Hand ``sentinel`` to every waiting one-shot queue; a slot that is already full has a
    response queued, so its waiter wakes anyway (and ``queue.Full`` must not abort teardown)."""
    import queue

    # Copy first: callers pass live dict views that request threads pop from concurrently.
    for slot in list(slots):
        try:
            slot.put_nowait(sentinel)
        except queue.Full:
            pass
