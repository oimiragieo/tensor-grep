"""`except BaseException` is a blind spot of the broad-handler census; this closes it.

`tests/unit/test_handler_dispositions.py` (and the ceiling in `test_silent_failure_hardening.py`)
count only a bare `except:` and `except Exception`. A handler for `BaseException` also catches
`KeyboardInterrupt` and `SystemExit`, so one that does NOT re-raise can swallow a user abort or an
interpreter exit -- and the census could not see it. The 12 that exist today were reviewed on
2026-10-02 and fall into two shapes:

* cleanup-then-re-raise (7): the last statement is a bare/explicit `raise`. These are not swallows
  and need no entry.
* deliberate non-re-raise (5): listed in `_REVIEWED_NON_RERAISING` with the reason.

Rather than add 12 ledger records (7 of them are cleanup that re-raises), the gate is: every
`except BaseException` in `src/tensor_grep` must END IN A `raise`, or be on the reviewed list. A new
swallowing one fails this test until someone reads it and writes the reason down.
"""

from __future__ import annotations

import ast
import collections
from pathlib import Path

PY_SRC = Path(__file__).resolve().parents[2] / "src" / "tensor_grep"

# (module relative to src/tensor_grep, enclosing function, index within it) -> why it may not re-raise
_REVIEWED_NON_RERAISING: dict[tuple[str, str, int], str] = {
    ("cli/mcp/security.py", "_log_tool_exception", 0): (
        "strictly non-throwing stderr diagnostics (documented in the docstring): formatting the "
        "traceback of an ALREADY-CAUGHT tool error must never raise into the MCP transport"
    ),
    ("cli/mcp/security.py", "_log_tool_exception", 1): (
        "same helper: str(exc) of a hostile exception may itself raise; falls back to '<unprintable>'"
    ),
    ("cli/mcp/security.py", "_log_tool_exception", 2): (
        "same helper: outermost guard so a failing stderr write/flush cannot escape the logger"
    ),
    ("cli/mcp/security.py", "_safe_exception_class_name", 0): (
        "type introspection hardened against hostile exceptions (spoofed metaclass / __class__): any "
        "failure degrades to the fixed string 'InternalError' and never raises into the caller"
    ),
    ("core/reranker.py", "_run_late_rerank", 0): (
        "worker-thread capture: the exception is appended to rerank_error and RE-RAISED on the "
        "caller thread unless it is the recoverable LateRerankUnavailableError (so a KeyboardInterrupt "
        "or SystemExit still propagates -- see the comment above the thread in the caller)"
    ),
    ("cli/mcp_batch_tools.py", "run", 0): (
        "the AnyIO worker thread stores KeyboardInterrupt/SystemExit and signals completion in "
        "finally; tg_batch re-raises the stored exception after the thread settles, while its "
        "cancellation path waits for cleanup and then re-raises cancellation"
    ),
    ("cli/mcp_batch_worker.py", "main", 0): (
        "the isolated worker converts failures from request parsing, tool execution, or JSON "
        "writing into exit 1; the supervisor observes the nonzero code and returns the existing "
        "internal_error item instead of accepting a partial protocol response"
    ),
    ("cli/managed_runtime_activation.py", "publish_managed_generation", 0): (
        "rollback collects exceptions during managed-generation publication and raises BaseExceptionGroup"
    ),
    ("cli/managed_runtime_activation.py", "publish_managed_generation", 1): (
        "rollback restores the previous generation descriptor and records any rollback error into failures"
    ),
    ("cli/managed_runtime_activation.py", "publish_managed_generation", 2): (
        "rollback records cleanup failure while removing temporary staged files and raises BaseExceptionGroup"
    ),
    ("cli/managed_runtime_activation.py", "publish_managed_generation", 3): (
        "rollback records cleanup failure while closing/disposing handles and raises BaseExceptionGroup"
    ),
    ("cli/managed_runtime_activation.py", "schedule_managed_activation", 1): (
        "cleanup captures failure while settling the activation child and re-raises via BaseExceptionGroup"
    ),
    ("cli/managed_runtime_activation.py", "schedule_managed_activation", 2): (
        "second cleanup capture marks the worker possibly live and propagates the exception"
    ),
    ("cli/native_download_stream.py", "download_to_open_file", 1): (
        "stream cleanup captures child/pipe teardown errors alongside the primary download error"
    ),
    ("cli/native_download_stream.py", "download_to_open_file", 2): (
        "stream finalizer captures cleanup errors so partial temp cleanup still runs before re-raising"
    ),
    ("cli/native_frontdoor.py", "_publish_native_publication_target", 1): (
        "publication rollback collects cleanup failures into BaseExceptionGroup alongside original error"
    ),
    ("cli/native_frontdoor.py", "_rollback_native_publication_transaction", 0): (
        "transaction rollback iterates every target, appending each failure and raising BaseExceptionGroup"
    ),
    ("cli/process_containment.py", "_cleanup_command_after_error", 0): (
        "containment cleanup captures drain/wait errors so process-tree termination completes before raising"
    ),
    ("cli/process_containment.py", "_run", 0): (
        "containment runner captures cleanup errors alongside the primary command exception"
    ),
    ("cli/session_store.py", "open_session", 0): (
        "session open cleanup captures handle/lock teardown errors before propagating the primary error"
    ),
    ("cli/windows_launcher.py", "_publish_windows_bridge_targets", 1): (
        "bridge publication rollback iterates remaining targets and raises BaseExceptionGroup"
    ),
    ("cli/windows_launcher.py", "_publish_windows_native_state", 1): (
        "native state publication rollback records target restore error before continuing rollback"
    ),
    ("cli/windows_launcher.py", "_publish_windows_native_state", 2): (
        "native state publication rollback records cleanup error before raising BaseExceptionGroup"
    ),
    ("cli/windows_launcher.py", "_publish_windows_native_state", 3): (
        "native state publication rollback records finalizer error before raising BaseExceptionGroup"
    ),
    ("cli/windows_launcher.py", "_restore_windows_bridge_target", 0): (
        "bridge target restore collects restore errors for BaseExceptionGroup"
    ),
    ("cli/windows_launcher.py", "_restore_windows_bridge_target", 1): (
        "bridge target restore collects marker restore errors for BaseExceptionGroup"
    ),
    ("cli/checkpoint_store.py", "undo_checkpoint", 1): (
        "rollback captures an unexpected rollback_overwrites() failure so rollback_removes() still "
        "runs; raises CheckpointUndoUnsafeError chained from overwrite_error if any removes fail, "
        "otherwise re-raises overwrite_error chained from original_error"
    ),
}


def _catches_base_exception(handler: ast.ExceptHandler) -> bool:
    caught = handler.type
    if isinstance(caught, ast.Name):
        return caught.id == "BaseException"
    if isinstance(caught, ast.Tuple):
        return any(
            isinstance(item, ast.Name) and item.id == "BaseException" for item in caught.elts
        )
    return False


def _enclosing_function(
    tree: ast.AST, handler: ast.ExceptHandler
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    best: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= handler.lineno <= (node.end_lineno or node.lineno):
                if best is None or node.lineno > best.lineno:
                    best = node
    return best


def _non_reraising_base_exception_handlers(source: str, module: str) -> list[tuple[str, str, int]]:
    """(module, enclosing function, index) of each `except BaseException` that does NOT end in a
    `raise` -- i.e. can swallow KeyboardInterrupt / SystemExit. Index counts ALL BaseException
    handlers in that function, in source order, so it stays stable when a re-raising one is added."""

    tree = ast.parse(source)
    handlers: list[ast.ExceptHandler] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            handlers.extend(h for h in node.handlers if _catches_base_exception(h))
    counter: collections.Counter[str] = collections.Counter()
    flagged: list[tuple[str, str, int]] = []
    for handler in sorted(handlers, key=lambda h: h.lineno):
        enclosing = _enclosing_function(tree, handler)
        symbol = enclosing.name if enclosing is not None else "<module>"
        index = counter[symbol]
        counter[symbol] += 1
        if not (handler.body and isinstance(handler.body[-1], ast.Raise)):
            flagged.append((module, symbol, index))
    return flagged


def _scan_tree() -> set[tuple[str, str, int]]:
    found: set[tuple[str, str, int]] = set()
    for path in sorted(PY_SRC.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        module = path.relative_to(PY_SRC).as_posix()
        found.update(
            _non_reraising_base_exception_handlers(path.read_text(encoding="utf-8"), module)
        )
    return found


def test_every_non_reraising_base_exception_handler_is_reviewed() -> None:
    unreviewed = _scan_tree() - set(_REVIEWED_NON_RERAISING)
    assert not unreviewed, (
        "an `except BaseException` that does not end in `raise` can swallow KeyboardInterrupt / "
        f"SystemExit. Read it, then either re-raise or add it to _REVIEWED_NON_RERAISING with the "
        f"reason: {sorted(unreviewed)}"
    )


def test_the_reviewed_list_has_no_stale_entries() -> None:
    # An entry whose handler was removed (or now re-raises) must be retired, or the list silently
    # rots into a general exemption.
    stale = set(_REVIEWED_NON_RERAISING) - _scan_tree()
    assert not stale, f"reviewed entries with no matching non-re-raising handler: {sorted(stale)}"


def test_every_reviewed_entry_states_a_reason() -> None:
    blank = [key for key, reason in _REVIEWED_NON_RERAISING.items() if len(reason.strip()) < 30]
    assert not blank, f"reviewed entries without a real reason: {blank}"


# --- perturbation arms: the scanner must be able to fail ------------------------------------------


def test_arm_a_swallowing_base_exception_handler_is_flagged() -> None:
    source = "def f():\n    try:\n        g()\n    except BaseException:\n        pass\n"
    assert _non_reraising_base_exception_handlers(source, "m.py") == [("m.py", "f", 0)]


def test_arm_a_tuple_handler_containing_base_exception_is_flagged() -> None:
    source = "def f():\n    try:\n        g()\n    except (OSError, BaseException):\n        pass\n"
    assert _non_reraising_base_exception_handlers(source, "m.py") == [("m.py", "f", 0)]


def test_arm_cleanup_then_reraise_is_not_flagged() -> None:
    # CONTROL: the shape that makes up 7 of the 12 must stay quiet.
    source = "def f():\n    try:\n        g()\n    except BaseException:\n        cleanup()\n        raise\n"
    assert _non_reraising_base_exception_handlers(source, "m.py") == []


def test_arm_plain_exception_handler_is_out_of_scope() -> None:
    # CONTROL: `except Exception` belongs to the other census, not this one.
    source = "def f():\n    try:\n        g()\n    except Exception:\n        pass\n"
    assert _non_reraising_base_exception_handlers(source, "m.py") == []


def test_arm_index_is_stable_when_a_reraising_handler_is_added_first() -> None:
    source = (
        "def f():\n"
        "    try:\n        a()\n    except BaseException:\n        raise\n"
        "    try:\n        b()\n    except BaseException:\n        pass\n"
    )
    # the swallowing handler is the SECOND BaseException handler in f -> index 1
    assert _non_reraising_base_exception_handlers(source, "m.py") == [("m.py", "f", 1)]
