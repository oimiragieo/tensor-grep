"""Execution helpers for the bounded MCP batch tool."""

import json
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
from typing import Annotated, Any, NoReturn, cast

import anyio
from pydantic import Field

from tensor_grep.cli import mcp_search_scope
from tensor_grep.cli.incompleteness import is_positive_finite_deadline
from tensor_grep.cli.mcp_batch_pipeline import (
    PipelineRefError,
    compact_final_batch_response,
    extract_step_dependencies,
    resolve_item_arguments,
)
from tensor_grep.cli.mcp_batch_supervisor import (
    _MAX_WORKER_DIAGNOSTIC_BYTES,
    _WORKER_OPERATION_ERRORS,
    WorkerRun,
    run_contained_worker,
)
from tensor_grep.cli.mcp_path_errors import SnapshotAdmissionError
from tensor_grep.cli.mcp_ruleset_snapshot import snapshot_admission
from tensor_grep.cli.mcp_search_bounds import (
    SNAPSHOT_LIMIT_PLAIN_PREFIX,
    _PlainSearchOutput,
    mcp_plain_search_output_is_incomplete,
)

_KIND_TO_TOOL = {
    "search": "tg_search",
    "find": "tg_find",
    "defs": "tg_symbol_defs",
    "refs": "tg_symbol_refs",
    "callers": "tg_symbol_callers",
    "source": "tg_symbol_source",
    "orient": "tg_orient",
    "blast_radius": "tg_symbol_blast_radius",
    "edit_plan": "tg_edit_plan",
    "capsule": "tg_agent_capsule",
    "importers": "tg_file_importers",
    "scan": "tg_ruleset_scan",
    "sql": "tg_sql",
    "fast_context": "tg_explore",
}
_DEADLINE_KINDS = {
    "find",
    "refs",
    "callers",
    "blast_radius",
    "importers",
    "capsule",
    "sql",
    "fast_context",
}

BatchQueriesWire = Annotated[
    object,
    Field(
        json_schema_extra={
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "kind": {"type": "string", "enum": sorted(_KIND_TO_TOOL)},
                },
                "required": ["id", "kind"],
                "additionalProperties": True,
            },
            "maxItems": 16,
        },
    ),
]
_BATCH_SLOTS = threading.BoundedSemaphore(4)
_MAX_BATCH_RESPONSE_BYTES = 64 * 1024 * 1024
_BATCH_RESPONSE_LIMIT_MESSAGE = "tool result exceeded the batch response size limit"


class _BatchRejected(Exception):
    pass


def _error_item(
    item_id: str,
    kind: str,
    code: str,
    message: str,
    *,
    retryable: bool = False,
) -> dict[str, object]:
    error: dict[str, object] = {"code": code, "message": message}
    if retryable:
        error["retryable"] = True
    return {"id": item_id, "kind": kind, "error": error}


def _json_pretty_size(
    value: object,
    max_bytes: int,
    *,
    list_override: tuple[list[Any], int, object] | None = None,
) -> int | None:
    """Count `json.dumps(value, indent=2)` without building its encoded copy.

    Batch results are JSON-decoded values, so only JSON scalar/container types are accepted. The
    default encoder uses `ensure_ascii=True`, which makes its output ASCII; its character count is
    therefore also its UTF-8 byte count. `list_override` sizes one not-yet-retained item in place.
    """
    total = 0

    def add(size: int) -> bool:
        nonlocal total
        total += size
        return total <= max_bytes

    def add_string(text: str) -> bool:
        if not add(2):  # JSON quotes
            return False
        for character in text:
            codepoint = ord(character)
            if character in {'"', "\\", "\b", "\f", "\n", "\r", "\t"}:
                size = 2
            elif codepoint < 0x20:
                size = 6  # \u00xx
            elif codepoint <= 0x7E:
                size = 1
            elif codepoint <= 0xFFFF:
                size = 6  # \uxxxx, including a lone surrogate
            else:
                size = 12  # a UTF-16 surrogate pair, each encoded as \uxxxx
            if not add(size):
                return False
        return True

    def visit(current: object, depth: int) -> bool:
        if current is None:
            return add(4)
        if current is True:
            return add(4)
        if current is False:
            return add(5)
        if isinstance(current, str):
            return add_string(current)
        if isinstance(current, int):
            return add(len(str(current)))
        if isinstance(current, float):
            # Worker JSON rejects non-finite numbers. Retain json.dumps' default spellings for
            # defensive compatibility with direct unit callers of this private helper.
            token = (
                "NaN"
                if current != current
                else "Infinity"
                if current == float("inf")
                else "-Infinity"
                if current == float("-inf")
                else repr(current)
            )
            return add(len(token))
        if isinstance(current, list):
            if not current:
                return add(2)
            if not add(1):  # [
                return False
            for index, child in enumerate(current):
                if not add(1 + 2 * (depth + 1)):  # newline and nested indentation
                    return False
                if (
                    list_override is not None
                    and current is list_override[0]
                    and index == list_override[1]
                ):
                    child = list_override[2]
                if not visit(child, depth + 1):
                    return False
                if index + 1 < len(current) and not add(1):  # comma
                    return False
            return add(1 + 2 * depth + 1)  # newline, indentation, ]
        if isinstance(current, dict):
            if not current:
                return add(2)
            if not add(1):  # {
                return False
            for index, (key, child) in enumerate(current.items()):
                if not isinstance(key, str):
                    return False
                if not add(1 + 2 * (depth + 1)) or not add_string(key):
                    return False
                if not add(2):  # colon and default separator space
                    return False
                if not visit(child, depth + 1):
                    return False
                if index + 1 < len(current) and not add(1):
                    return False
            return add(1 + 2 * depth + 1)  # newline, indentation, }
        return False

    try:
        return total if visit(value, 0) else None
    except RecursionError:
        return None


def _response_payload(
    server: Any,
    results: list[dict[str, object]],
    *,
    result_incomplete: bool | None = None,
) -> dict[str, object]:
    return {
        "version": 1,
        "mcp_contract_version": server._TG_MCP_SERVER_CONTRACT_VERSION,
        "results": results,
        # False is the larger JSON literal and reserves the worst-case byte for the final value.
        "result_incomplete": (
            any(_result_is_incomplete(result) for result in results)
            if result_incomplete is None
            else result_incomplete
        ),
    }


def _response_limit_item(item: dict[str, object]) -> dict[str, object]:
    return _error_item(
        str(item["id"]), str(item["kind"]), "internal_error", _BATCH_RESPONSE_LIMIT_MESSAGE
    )


def _store_bounded_result(
    server: Any,
    results: list[dict[str, object]],
    index: int,
    candidate: dict[str, object],
    fallback: dict[str, object],
) -> None:
    """Store a result only if the complete final response remains within its byte budget."""
    size = _json_pretty_size(
        _response_payload(server, results, result_incomplete=False),
        _MAX_BATCH_RESPONSE_BYTES,
        list_override=(results, index, candidate),
    )
    results[index] = candidate if size is not None else fallback


def _result_is_incomplete(result: dict[str, object]) -> bool:
    if "error" in result or result.get("result_incomplete") is True:
        return True
    payload = result.get("result")
    if not isinstance(payload, dict):
        return False
    if any(
        payload.get(key) is True
        for key in ("result_incomplete", "truncated", "output_truncated", "compact_truncated")
    ):
        return True
    omitted = payload.get("omitted")
    if isinstance(payload.get("citations"), list) and type(omitted) is int and omitted > 0:
        return True
    incomplete = payload.get("incomplete")
    return isinstance(incomplete, dict) and incomplete.get("status") is True


def _reject(message: str) -> NoReturn:
    raise _BatchRejected(
        json.dumps({"version": 1, "error": {"code": "invalid_input", "message": message}})
    )


def _validate(queries: object, item_deadline: float, deadline: float) -> list[dict[str, object]]:
    if not isinstance(queries, list) or len(queries) > 16:
        _reject("queries must be a list containing at most 16 items")
    if not (
        is_positive_finite_deadline(item_deadline)
        and item_deadline <= 120
        and is_positive_finite_deadline(deadline)
        and deadline <= 120
    ):
        _reject("item_deadline and deadline must be greater than 0 and at most 120 seconds")
    items: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, raw in enumerate(cast(list[object], queries)):
        if not isinstance(raw, dict):
            _reject(f"queries[{index}] must be an object")
        item = cast(dict[str, object], raw)
        item_id, kind = item.get("id"), item.get("kind")
        if not isinstance(item_id, str) or not item_id.strip() or item_id in seen:
            _reject(f"queries[{index}].id must be a unique non-empty string")
        if not isinstance(kind, str) or kind not in _KIND_TO_TOOL:
            _reject(f"queries[{index}].kind is unsupported")
        seen.add(item_id)
        items.append(item)
    return items


def _run_item(
    server: Any, item: dict[str, object], common_path: str, remaining: float | None = None
) -> dict[str, object]:
    item_id = str(item["id"])
    kind = str(item["kind"])
    tool_name = _KIND_TO_TOOL[kind]
    arguments = {key: value for key, value in item.items() if key not in {"id", "kind"}}
    if kind == "fast_context":
        arguments.setdefault("action", "fast_context")
    arguments.setdefault("path", common_path)
    if kind in _DEADLINE_KINDS:
        caller_deadline = arguments.get("deadline")
        if caller_deadline is not None:
            # Coerce as the single tools' schema does ("5" is 5.0, true is 1.0), then judge.
            seconds = 0.0
            with suppress(TypeError, ValueError, OverflowError):
                seconds = float(cast(Any, caller_deadline))
            if not is_positive_finite_deadline(seconds):
                return _error_item(
                    item_id, kind, "invalid_input", "deadline must be a positive number of seconds."
                )
            arguments["deadline"] = seconds if remaining is None else min(seconds, remaining)
        elif remaining is not None:
            arguments["deadline"] = remaining
    if kind == "sql" and "scan_deadline" in arguments:
        caller_scan_deadline = arguments.get("scan_deadline")
        if not is_positive_finite_deadline(caller_scan_deadline):
            return _error_item(
                item_id,
                kind,
                "invalid_input",
                "scan_deadline must be a positive number of seconds.",
            )
        if remaining is not None:
            arguments["scan_deadline"] = min(cast(float, caller_scan_deadline), remaining)
    try:
        output = getattr(server, tool_name)(**arguments)
        if kind == "search" and arguments.get("structured_json") is False:
            if isinstance(output, _PlainSearchOutput) and output.error_code is not None:
                return _error_item(
                    item_id,
                    kind,
                    output.error_code,
                    output.error_message or str(output),
                    retryable=output.retryable,
                )
            if output.startswith(SNAPSHOT_LIMIT_PLAIN_PREFIX):
                return _error_item(
                    item_id,
                    kind,
                    "scan_limit",
                    output.removeprefix(SNAPSHOT_LIMIT_PLAIN_PREFIX).strip() or output,
                    retryable=False,
                )
            if output.startswith("Search failed: semantic backend error"):
                return _error_item(item_id, kind, "semantic_backend_error", output)
            resource_prefix = "tg_search failed: resource_limit (retryable):"
            if output.startswith(resource_prefix):
                return _error_item(
                    item_id,
                    kind,
                    "resource_limit",
                    output[len(resource_prefix) :].strip(),
                    retryable=True,
                )
            if output.startswith("Search failed:"):
                return _error_item(
                    item_id, kind, "invalid_input", output.removeprefix("Search failed: ")
                )
            if output.startswith("tg_search failed:"):
                return _error_item(item_id, kind, "internal_error", output)
            if output.startswith("tg: "):
                return _error_item(item_id, kind, "broad_scan_refused", output)
            result: dict[str, object] = {"id": item_id, "kind": kind, "result": output}
            if mcp_plain_search_output_is_incomplete(output):
                result["result_incomplete"] = True
            return result
        else:
            payload = json.loads(output)
    except TypeError:
        return _error_item(item_id, kind, "invalid_input", "tool arguments do not match its schema")
    except Exception:
        return _error_item(item_id, kind, "internal_error", "tool execution failed")
    if not isinstance(payload, dict):
        return _error_item(
            item_id, kind, "internal_error", "tool returned a non-object JSON result"
        )
    error = payload.get("error")
    if isinstance(error, dict):
        return _error_item(
            item_id,
            kind,
            str(error.get("code", "internal_error")),
            str(error.get("message", "tool execution failed")),
            retryable=error.get("retryable") is True,
        )
    result = {"id": item_id, "kind": kind, "result": payload}
    if _result_is_incomplete(result):
        result["result_incomplete"] = True
    return result


def _supervise_item(
    item: dict[str, object],
    common_path: str,
    paths_defaulted: bool,
    item_end: float,
    cancel_event: threading.Event | None = None,
) -> WorkerRun:
    try:
        with snapshot_admission() as retain_snapshot_slot:
            try:
                outcome = run_contained_worker(
                    {
                        "item": item,
                        "path": common_path,
                        "paths_defaulted": paths_defaulted,
                        "deadline_end": item_end,
                    },
                    item_end,
                    cancel_event,
                )
            except BaseException:
                retain_snapshot_slot()
                raise
            if outcome.cleanup_failed or not outcome.tree_reaped:
                retain_snapshot_slot()
            return outcome
    except SnapshotAdmissionError:
        # This item never spawned a worker, so there is no child cleanup to fail.
        result = {
            "id": str(item["id"]),
            "kind": str(item["kind"]),
            "error": {
                "code": "resource_limit",
                "message": "MCP scan snapshot capacity is busy; retry after another scan completes.",
                "retryable": True,
            },
        }
        return WorkerRun(
            exit_code=0,
            output=json.dumps(result).encode("utf-8"),
            diagnostics=b"",
            diagnostics_truncated=False,
            timed_out=False,
            output_overflow=False,
            input_too_large=False,
            tree_reaped=True,
            cleanup_failed=False,
            finished_at=time.monotonic(),
        )


def _deadline_exceeded_message(item_end: float, overall_end: float) -> str:
    return (
        "overall batch deadline exceeded" if overall_end <= item_end else "item deadline exceeded"
    )


def _worker_outcome_item(
    outcome: WorkerRun,
    item_id: str,
    kind: str,
    item_end: float,
    *,
    overall_end: float | None = None,
) -> dict[str, object]:
    if outcome.cleanup_failed or not outcome.tree_reaped:
        return _error_item(
            item_id,
            kind,
            "internal_error",
            "worker cleanup failed; batch capacity remains reserved",
        )
    if outcome.input_too_large:
        return _error_item(
            item_id, kind, "invalid_input", "tool arguments exceed the batch worker limit"
        )
    if outcome.timed_out or outcome.finished_at >= item_end:
        message = (
            _deadline_exceeded_message(item_end, overall_end)
            if overall_end is not None
            else "item deadline exceeded"
        )
        return _error_item(item_id, kind, "deadline_exceeded", message)
    if outcome.output_overflow or outcome.exit_code != 0 or outcome.output is None:
        return _error_item(item_id, kind, "internal_error", "tool execution failed")
    try:
        result = json.loads(outcome.output)
    except (UnicodeDecodeError, json.JSONDecodeError):
        result = None
    if (
        not isinstance(result, dict)
        or result.get("id") != item_id
        or result.get("kind") != kind
        or not (isinstance(result.get("error"), dict) or "result" in result)
    ):
        return _error_item(item_id, kind, "internal_error", "tool execution failed")
    return cast(dict[str, object], result)


def _forward_worker_diagnostics(outcome: WorkerRun) -> None:
    """Forward bounded tool warnings to MCP server stderr, as direct handlers did before."""
    if not outcome.diagnostics and not outcome.diagnostics_truncated:
        return
    message = outcome.diagnostics.decode("utf-8", errors="replace")
    marker = "\n[tensor-grep MCP batch worker diagnostics truncated after 65536 bytes]\n"
    encoded = message.encode("utf-8")
    marker_bytes = marker.encode("utf-8")
    truncated = outcome.diagnostics_truncated
    prefix_limit = _MAX_WORKER_DIAGNOSTIC_BYTES - len(marker_bytes)
    if len(encoded) > prefix_limit:
        truncated = True
    if truncated:
        message = encoded[:prefix_limit].decode("utf-8", errors="ignore") + marker
    try:
        sys.stderr.write(message)
        sys.stderr.flush()
    except (OSError, ValueError):
        # Diagnostics must not replace the tool's result when the server log stream is closing.
        pass


def run_tg_batch(
    server: Any,
    queries: object,
    path: str = ".",
    citations: bool = False,
    item_deadline: float = 10.0,
    deadline: float = 30.0,
    return_final_only: bool = False,
    *,
    cancel_event: threading.Event | None = None,
) -> str:
    try:
        items = _validate(queries, item_deadline, deadline)
        if not isinstance(return_final_only, bool):
            _reject("return_final_only must be a boolean")
    except _BatchRejected as exc:
        payload = json.loads(str(exc))
        payload["mcp_contract_version"] = server._TG_MCP_SERVER_CONTRACT_VERSION
        return json.dumps(payload, indent=2)
    del citations
    fallback_results = [_response_limit_item(item) for item in items]
    if (
        _json_pretty_size(
            _response_payload(server, fallback_results, result_incomplete=False),
            _MAX_BATCH_RESPONSE_BYTES,
        )
        is None
    ):
        # Preserve the existing top-level invalid-input envelope when caller IDs alone cannot fit.
        return json.dumps(
            {
                "version": 1,
                "mcp_contract_version": server._TG_MCP_SERVER_CONTRACT_VERSION,
                "error": {
                    "code": "invalid_input",
                    "message": "query IDs exceed the batch response size limit",
                },
            },
            indent=2,
        )
    started = time.monotonic()
    overall_end = started + deadline
    result_slots = list(fallback_results)
    futures: dict[int, Future[WorkerRun]] = {}
    queued_results: dict[int, dict[str, object]] = {}
    step_deps: dict[int, set[int]] = {}
    for idx, item in enumerate(items):
        try:
            step_deps[idx] = extract_step_dependencies(item, idx)
        except PipelineRefError as exc:
            queued_results[idx] = _error_item(
                str(item["id"]), str(item["kind"]), "invalid_input", str(exc)
            )
            step_deps[idx] = set()
    item_ends: dict[int, float] = {
        idx: min(started + item_deadline, overall_end) for idx in range(len(items))
    }
    held_slots: set[int] = set()
    slots = _BATCH_SLOTS
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tg-mcp-batch-supervisor")
    next_to_schedule = 0
    next_to_consume = 0

    def consume_ready_prefix() -> bool:
        """Consume completed outcomes in request order before releasing their global slots."""
        nonlocal next_to_consume, next_to_schedule
        progressed = False
        while next_to_consume < len(items):
            index = next_to_consume
            queued = queued_results.pop(index, None)
            if queued is not None:
                _store_bounded_result(server, result_slots, index, queued, fallback_results[index])
                next_to_consume += 1
                if next_to_schedule < next_to_consume:
                    next_to_schedule = next_to_consume
                progressed = True
                continue
            future = futures.get(index)
            if future is None or not future.done():
                break
            item = items[index]
            item_id, kind = str(item["id"]), str(item["kind"])
            tree_reaped = False
            try:
                outcome = future.result()
            except _WORKER_OPERATION_ERRORS:
                candidate = _error_item(
                    item_id,
                    kind,
                    "internal_error",
                    "worker cleanup could not be confirmed; batch capacity remains reserved",
                )
            else:
                _forward_worker_diagnostics(outcome)
                candidate = _worker_outcome_item(
                    outcome, item_id, kind, item_ends[index], overall_end=overall_end
                )
                tree_reaped = outcome.tree_reaped
            _store_bounded_result(server, result_slots, index, candidate, fallback_results[index])
            del futures[index]
            if tree_reaped:
                if index in held_slots:
                    slots.release()
                    held_slots.remove(index)
            next_to_consume += 1
            progressed = True
        return progressed

    try:
        while next_to_consume < len(items):
            if cancel_event is not None and cancel_event.is_set():
                break
            if consume_ready_prefix():
                continue

            if next_to_schedule < len(items):
                index = next_to_schedule
                if index in queued_results:
                    next_to_schedule += 1
                    continue
                item_end = item_ends[index]
                now = time.monotonic()
                if now >= item_end:
                    queued_results[index] = _error_item(
                        str(items[index]["id"]),
                        str(items[index]["kind"]),
                        "deadline_exceeded",
                        _deadline_exceeded_message(item_end, overall_end),
                    )
                    next_to_schedule += 1
                    continue
                deps = step_deps.get(index, set())
                if any(dep >= next_to_consume for dep in deps):
                    waiting_future = futures.get(next_to_consume)
                    wait_budget = min(0.05, max(0.0, item_end - now))
                    if waiting_future is not None and not waiting_future.done():
                        wait({waiting_future}, timeout=wait_budget, return_when=FIRST_COMPLETED)
                    else:
                        time.sleep(wait_budget)
                    continue
                item = items[index]
                if deps:
                    try:
                        item = resolve_item_arguments(
                            item, index, {dep: result_slots[dep] for dep in deps}
                        )
                    except PipelineRefError as exc:
                        queued_results[index] = _error_item(
                            str(item["id"]), str(item["kind"]), "invalid_input", str(exc)
                        )
                        next_to_schedule += 1
                        continue
                if slots.acquire(blocking=False):
                    held_slots.add(index)
                    if time.monotonic() >= item_end:
                        slots.release()
                        held_slots.remove(index)
                        queued_results[index] = _error_item(
                            str(item["id"]),
                            str(item["kind"]),
                            "deadline_exceeded",
                            _deadline_exceeded_message(item_end, overall_end),
                        )
                        next_to_schedule += 1
                        continue
                    try:
                        effective_path = item.get("path", path)
                        paths_defaulted = (
                            mcp_search_scope.paths_defaulted(effective_path)
                            if isinstance(effective_path, str)
                            else False
                        )
                        future = executor.submit(
                            _supervise_item, item, path, paths_defaulted, item_end, cancel_event
                        )
                    except Exception:
                        slots.release()
                        held_slots.remove(index)
                        queued_results[index] = _error_item(
                            str(item["id"]),
                            str(item["kind"]),
                            "internal_error",
                            "tool execution failed",
                        )
                    else:
                        futures[index] = future
                    next_to_schedule += 1
                    continue

            # Wait briefly for the next ordered result or a global slot. The item deadline above
            # continues to include this queue wait, while completed later results remain capped by
            # the four globally owned slots.
            waiting_future = futures.get(next_to_consume)
            if waiting_future is not None and not waiting_future.done():
                wait({waiting_future}, timeout=0.05, return_when=FIRST_COMPLETED)
            else:
                time.sleep(0.05)
    finally:
        for future in futures.values():
            if not future.done():
                future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        for index, future in list(futures.items()):
            if future.cancelled():
                if index in held_slots:
                    slots.release()
                    held_slots.remove(index)
                continue
            try:
                outcome = future.result()
            except _WORKER_OPERATION_ERRORS:
                continue
            if outcome.tree_reaped and index in held_slots:
                slots.release()
                held_slots.remove(index)

    base_incomplete = any(_result_is_incomplete(result) for result in result_slots)
    final_results = (
        compact_final_batch_response(result_slots) if return_final_only else result_slots
    )
    final_incomplete = base_incomplete or any(_result_is_incomplete(r) for r in final_results)
    payload = _response_payload(server, final_results, result_incomplete=final_incomplete)
    response_size = _json_pretty_size(payload, _MAX_BATCH_RESPONSE_BYTES)
    if response_size is None:
        # Defensive fallback for an encoder-accounting defect; all preflight fallback IDs fit.
        payload = _response_payload(
            server,
            fallback_results[-1:] if return_final_only else fallback_results,
            result_incomplete=True,
        )
    response = json.dumps(payload, indent=2)
    if return_final_only and len(response.encode("utf-8")) > 4000:
        # Enforce <= 4,000 B total response for return_final_only including outer envelope.
        for inner_budget in (3200, 2400, 1600, 800, 256, 64):
            compacted_results = compact_final_batch_response(result_slots, max_bytes=inner_budget)
            candidate_incomplete = base_incomplete or any(
                _result_is_incomplete(r) for r in compacted_results
            )
            candidate_payload = _response_payload(
                server, compacted_results, result_incomplete=candidate_incomplete
            )
            candidate_response = json.dumps(candidate_payload, indent=2)
            if len(candidate_response.encode("utf-8")) <= 4000:
                response = candidate_response
                break
        else:
            minimal_payload = _response_payload(
                server,
                [
                    {
                        "id": str(item.get("id", ""))[:64],
                        "kind": str(item.get("kind", "")),
                        "result_incomplete": True,
                        "compact_truncated": True,
                    }
                    for item in compacted_results[-1:]
                ],
                result_incomplete=True,
            )
            response = json.dumps(minimal_payload, indent=2)
            if len(response.encode("utf-8")) > 4000:
                response = json.dumps(
                    {
                        "version": 1,
                        "mcp_contract_version": server._TG_MCP_SERVER_CONTRACT_VERSION,
                        "results": [],
                        "result_incomplete": True,
                        "compact_truncated": True,
                    },
                    indent=2,
                )
    if len(response) > _MAX_BATCH_RESPONSE_BYTES:
        # ensure_ascii=True makes len(response) the UTF-8 byte count without an extra copy.
        payload = {
            "version": 1,
            "mcp_contract_version": server._TG_MCP_SERVER_CONTRACT_VERSION,
            "error": {
                "code": "internal_error",
                "message": "batch response size accounting failed",
            },
        }
        response = json.dumps(payload, indent=2)
    return response


async def tg_batch(
    queries: BatchQueriesWire,
    path: str = ".",
    citations: bool = False,
    item_deadline: float = 10.0,
    deadline: float = 30.0,
    return_final_only: bool = False,
) -> str:
    """Run up to 16 search/find/defs/refs/callers/source steps (max 4 concurrent) with optional $prev/$steps[i] chaining and return_final_only.

    Invalid top-level requests raise an MCP tool error; per-item errors set result_incomplete=true. item_deadline and deadline are capped at 120 seconds.
    """
    cancelled = threading.Event()
    finished = anyio.Event()
    result: list[str] = []
    errors: list[BaseException] = []

    def execute() -> str:
        return run_tg_batch(
            sys.modules["tensor_grep.cli.mcp_server"],
            queries,
            path,
            citations,
            item_deadline,
            deadline,
            return_final_only,
            cancel_event=cancelled,
        )

    async def run() -> None:
        try:
            result.append(await anyio.to_thread.run_sync(execute))
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()

    async with anyio.create_task_group() as workers:
        workers.start_soon(run)
        try:
            await finished.wait()
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            with anyio.CancelScope(shield=True):
                await finished.wait()
            raise
    if errors:
        if not isinstance(errors[0], Exception):
            raise errors[0]
        # Answer like every other tool: the error envelope, without exception text (SEC-007).
        server = sys.modules["tensor_grep.cli.mcp_server"]
        return str(server._sanitized_tool_error_text("tg_batch", errors[0]))
    return result[0]
