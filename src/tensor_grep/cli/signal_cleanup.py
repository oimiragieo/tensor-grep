"""Turn the signals that end a command into exceptions, so that its cleanup runs.

Only Ctrl+C raises by default. ``SIGTERM``, ``SIGHUP`` and Ctrl+Break would end an undo half done.
While files are being put back, one interruption is taken and later ones are ignored: SIGKILL and,
on POSIX, ``SIGQUIT`` are the way out.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import signal
import sys
from collections.abc import Iterator

_MESSAGE = (
    b"tensor-grep: interrupted; putting files back, please wait. "
    b"Ending the process now can leave a mixed state. "
    + (b"" if sys.platform == "win32" else b"Ctrl+\\ ends it now. ")
    + b"Copies saved by an undo are in .tensor-grep/checkpoints/saved/.\n"
)
_received: int | None = None
_restoring = False  # one interruption only, and say so
_held = False  # do not interrupt: note the signal and finish
_registered = False
_console_handler: object = None


def _interruption(number: int) -> BaseException:
    # 2 is tg's "error or incomplete"
    return KeyboardInterrupt() if number == signal.SIGINT else SystemExit(2)


def _handle(number: int, frame: object) -> None:
    global _received
    first = _received is None
    if _restoring and not first:
        return
    _received = number
    if _restoring:
        with contextlib.suppress(OSError):  # a closed terminal
            os.write(2, _MESSAGE)
    if not _held:
        raise _interruption(number)


def _end_by_signal() -> None:
    """Registered first, so it runs last: end the way the signal would have ended us."""
    if _received is None:
        return
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError, AttributeError):
            stream.flush()
    if sys.platform == "win32":
        os._exit(2)  # never 1, which reads as "no match"
    signal.signal(_received, signal.SIG_DFL)
    os.kill(os.getpid(), _received)


def install(argv: list[str]) -> None:
    """Called once by the ``tg`` entry point. A signal ignored at start stays ignored."""
    global _received, _restoring, _held, _registered
    # Servers have nothing to put back, and their stdin reader thread can hold up a normal exit.
    if argv[:1] in (["mcp"], ["lsp"]) or argv[:2] == ["session", "serve"]:
        return
    _received, _held = None, False
    _restoring = argv[:2] == ["checkpoint", "undo"]
    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        number = getattr(signal, name, None)
        if number is None or signal.getsignal(number) not in (
            signal.SIG_DFL,
            signal.default_int_handler,
        ):
            continue
        try:
            signal.signal(number, _handle)
        except ValueError:  # not the main thread
            return
    if not _registered:
        _registered = True
        atexit.register(_end_by_signal)
    if sys.platform == "win32" and (_restoring or argv[:1] == ["run"]):
        _handle_console_close()


def _handle_console_close() -> None:
    """Closing the console, logging off and shutting down raise no Python signal."""
    global _console_handler
    import _thread
    import ctypes
    import time

    def closing(event: int) -> int:
        if event not in (2, 5, 6):
            return 0  # Ctrl+C and Ctrl+Break arrive as signals
        _thread.interrupt_main(signal.SIGBREAK)  # type: ignore[attr-defined]
        time.sleep(30)  # Windows ends the process when this returns, or after about 5 seconds
        return 1

    handler_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)  # type: ignore[attr-defined]
    _console_handler = handler_type(closing)
    ctypes.windll.kernel32.SetConsoleCtrlHandler(_console_handler, 1)  # type: ignore[attr-defined]


def signalled() -> bool:
    """Whether one of the handled signals arrived."""
    return _received is not None


def hold() -> None:
    """From here a signal is only noted, until the ``restoring`` block that follows."""
    global _restoring, _held
    _restoring = _held = True


@contextlib.contextmanager
def restoring(*, finish: bool = False) -> Iterator[None]:
    """Take one interruption and ignore the rest; with ``finish``, take it after the block."""
    global _restoring, _held
    before = _restoring, _held
    _restoring, _held = True, _held or finish
    try:
        yield
    finally:
        _restoring, _held = before
        if finish and not _held and _received is not None:
            raise _interruption(_received)


@contextlib.contextmanager
def deferred() -> Iterator[None]:
    """Let one file operation finish before a signal interrupts: between its system calls, a
    rollback does not yet know what was done. A signal taken earlier is not raised again.
    """
    if _received is not None:
        yield
        return
    with restoring(finish=True):
        yield


def end_hold() -> None:
    """Raise the interruption that ``hold`` kept back."""
    global _held
    if _held:
        _held = False
        if _received is not None:
            raise _interruption(_received)
