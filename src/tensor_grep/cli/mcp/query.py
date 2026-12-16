"""MCP text search, find, and unified tg_query meta-tool."""

from __future__ import annotations

import contextvars
import json
import os
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import (
    compute_native_walk_deadline,
)
from tensor_grep.cli import mcp_arg_validation as _av
from tensor_grep.cli import mcp_ruleset_snapshot as _mcp_snapshot
from tensor_grep.cli import mcp_search_bounds as _bounds
from tensor_grep.cli import mcp_search_scope as _search_scope
from tensor_grep.cli import mcp_tool_contract as _tool_contract
from tensor_grep.cli.incompleteness import (
    incomplete_class_fragment as _incomplete_class_fragment,
)
from tensor_grep.cli.mcp import ranked_selection as _ranked
from tensor_grep.cli.mcp.security import (
    _broad_root_scan_refusal_result,
    _confine_mcp_path,
    _envelope_base,
    _log_tool_exception,
    _mcp_broad_root_scan_refusal,
    _mcp_root,
    _meta_envelope,
    _meta_invalid_input_error,
    _meta_missing_param_error,
    _meta_unknown_action_error,
    _meta_workspace_roots_cap_error,
    _safe_exception_class_name,
    _sanitized_tool_error,
    _sanitized_tool_error_text,
)
from tensor_grep.cli.mcp.server import (
    _DEFAULT_MCP_FIND_MAX_TOKENS,
    _DEFAULT_MCP_REPO_SCAN_LIMIT,
    _register_legacy_tool,
    _register_tool,
)
from tensor_grep.cli.mcp_path_errors import PathConfinementError, SnapshotAdmissionError
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.pipeline import ConfigurationError
from tensor_grep.core.result import SearchResult, merge_runtime_routing

AuditAction = _tool_contract.AuditAction
CheckpointAction = _tool_contract.CheckpointAction
ContextAction = _tool_contract.ContextAction
ExploreAction = _tool_contract.ExploreAction
ImpactAction = _tool_contract.ImpactAction
NavigateAction = _tool_contract.NavigateAction
QueryAction = _tool_contract.QueryAction
RewriteAction = _tool_contract.RewriteAction
ScanAction = _tool_contract.ScanAction
SessionAction = _tool_contract.SessionAction
_TG_AUDIT_ACTIONS = _tool_contract.TG_AUDIT_ACTIONS
_TG_CHECKPOINT_ACTIONS = _tool_contract.TG_CHECKPOINT_ACTIONS
_TG_CONTEXT_ACTIONS = _tool_contract.TG_CONTEXT_ACTIONS
_TG_EXPLORE_ACTIONS = _tool_contract.TG_EXPLORE_ACTIONS
_TG_IMPACT_ACTIONS = _tool_contract.TG_IMPACT_ACTIONS
_TG_NAVIGATE_ACTIONS = _tool_contract.TG_NAVIGATE_ACTIONS
_TG_QUERY_ACTIONS = _tool_contract.TG_QUERY_ACTIONS
_TG_REWRITE_ACTIONS = _tool_contract.TG_REWRITE_ACTIONS
_TG_SCAN_ACTIONS = _tool_contract.TG_SCAN_ACTIONS
_TG_SESSION_ACTIONS = _tool_contract.TG_SESSION_ACTIONS
register_mcp_tool = _tool_contract.register_mcp_tool


_WORKSPACE_ROOT_RECEIPT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "mcp_workspace_root_receipt", default=None
)


def _workspace_root_receipt_for(path: str | Path) -> tuple[int, ...] | None:
    """Return the meta tool's receipt only for the exact delegated lexical path."""
    state = _WORKSPACE_ROOT_RECEIPT.get()
    if state is None:
        return None
    path_key = os.path.normcase(os.path.abspath(os.fspath(path)))
    if path_key != state["path_key"]:
        return None
    receipt = state["identity"]
    return receipt if isinstance(receipt, tuple) else None


def _mark_workspace_root_receipt_failure(path: str | Path) -> None:
    state = _WORKSPACE_ROOT_RECEIPT.get()
    if (
        state is not None
        and os.path.normcase(os.path.abspath(os.fspath(path))) == state["path_key"]
    ):
        state["failed"] = True


if TYPE_CHECKING:
    from tensor_grep.cli import mcp_server as _self
else:
    from tensor_grep.cli.mcp.security import _self

_FIND_ROUTING_BACKEND = "HybridRank"
_FIND_ROUTING_REASON = "tg-find"


def _normalize_fallback_reason(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _routing_summary(result: SearchResult) -> str:
    summary = (
        "Routing: "
        f"backend={result.routing_backend or 'unknown'} "
        f"reason={result.routing_reason or 'unknown'} "
        f"gpu_device_ids={result.routing_gpu_device_ids} "
        f"gpu_chunk_plan_mb={result.routing_gpu_chunk_plan_mb} "
        f"distributed={result.routing_distributed} "
        f"workers={result.routing_worker_count}"
    )
    reason = _av.sanitize_mcp_fallback_reason(getattr(result, "fallback_reason", None))
    if reason is not None:
        summary = f"{summary} fallback_reason={reason}"
    return summary


def _routing_payload(result: SearchResult) -> dict[str, object]:
    payload: dict[str, object] = {
        "backend": result.routing_backend or "unknown",
        "reason": result.routing_reason or "unknown",
        "gpu_device_ids": result.routing_gpu_device_ids,
        "gpu_chunk_plan_mb": result.routing_gpu_chunk_plan_mb,
        "distributed": result.routing_distributed,
        "workers": result.routing_worker_count,
    }
    reason = _av.sanitize_mcp_fallback_reason(getattr(result, "fallback_reason", None))
    if reason is not None:
        payload["fallback_reason"] = reason
    return payload


def _selected_gpu_execution_defaults(
    gpu_device_ids: list[int], gpu_chunk_plan_mb: list[tuple[int, int]]
) -> tuple[bool, int]:
    if gpu_device_ids:
        worker_count = len(dict.fromkeys(gpu_device_ids))
    else:
        worker_count = len(dict.fromkeys(device_id for device_id, _ in gpu_chunk_plan_mb))
    if worker_count <= 0:
        return False, 0
    return worker_count > 1, worker_count


def _merge_runtime_routing(all_results: SearchResult, result: SearchResult) -> None:
    merge_runtime_routing(all_results, result)
    if _normalize_fallback_reason(all_results.fallback_reason) is None:
        reason = _normalize_fallback_reason(getattr(result, "fallback_reason", None))
        if reason is not None:
            all_results.fallback_reason = reason


def _merge_count_metadata(all_results: SearchResult, result: SearchResult) -> None:
    for file_path, count in result.match_counts_by_file.items():
        all_results.match_counts_by_file[file_path] = (
            all_results.match_counts_by_file.get(file_path, 0) + count
        )


def _apply_selected_gpu_defaults(
    *,
    all_results: SearchResult,
    selected_backend_name: str,
    selected_backend_reason: str,
) -> None:
    runtime_override_active = (
        all_results.routing_backend is not None
        and all_results.routing_backend != selected_backend_name
    ) or (
        all_results.routing_reason is not None
        and all_results.routing_reason != selected_backend_reason
    )
    if runtime_override_active:
        return
    if all_results.routing_worker_count != 0:
        return
    if not (all_results.routing_gpu_device_ids or all_results.routing_gpu_chunk_plan_mb):
        return
    (
        all_results.routing_distributed,
        all_results.routing_worker_count,
    ) = _selected_gpu_execution_defaults(
        list(all_results.routing_gpu_device_ids),
        list(all_results.routing_gpu_chunk_plan_mb),
    )


def _finalize_aggregate_result(all_results: SearchResult) -> None:
    all_results.matched_file_paths = sorted(
        set(all_results.matched_file_paths).union(match.file for match in all_results.matches)
    )
    if not all_results.match_counts_by_file and all_results.matches:
        for match in all_results.matches:
            all_results.match_counts_by_file[match.file] = (
                all_results.match_counts_by_file.get(match.file, 0) + 1
            )


def _build_scan_limit_payload(
    scanner: Any,
    *,
    normalized_max_repo_files: int,
    files_scanned: int,
    scan_capped: bool,
) -> tuple[dict[str, Any], bool, bool]:
    """Build `scan_limit` disclosure dict and fold scanner truncation into `scan_capped`."""
    raw_unreadable = getattr(scanner, "unreadable_path_count", 0)
    unreadable_count = (
        raw_unreadable
        if isinstance(raw_unreadable, int)
        and not isinstance(raw_unreadable, bool)
        and raw_unreadable > 0
        else 0
    )
    # Coerce to a real bool: a mocked scanner in a test can auto-vivify a truthy non-bool.
    scanner_truncated = bool(getattr(scanner, "scan_truncated", False)) or unreadable_count > 0
    effective_scan_capped = scan_capped or scanner_truncated
    payload: dict[str, Any] = {
        "max_repo_files": normalized_max_repo_files,
        "scanned_files": files_scanned,
        "possibly_truncated": effective_scan_capped,
    }
    if scanner_truncated:
        cause = getattr(scanner, "scan_truncation_cause", None)
        # Unreadable paths always win over entry limits (raising budgets cannot restore access).
        if cause == "unreadable_path" or unreadable_count > 0:
            payload["truncation_cause"] = "unreadable_path"
            payload["budget_remediable"] = False
        elif cause == "max-scan-entries":
            payload["truncation_cause"] = "scan_limit"
            payload["budget_remediable"] = True
        else:
            payload["truncation_cause"] = "unknown"
            payload["budget_remediable"] = False
        if unreadable_count > 0:
            payload["unreadable_path_count"] = unreadable_count
    return payload, effective_scan_capped, scanner_truncated


def _apply_scanner_truncation_to_result(
    all_results: SearchResult,
    scan_limit_payload: dict[str, Any],
    *,
    scanner_truncated: bool,
    surface_label: str,
) -> None:
    if not scanner_truncated:
        return
    all_results.result_incomplete = True
    trunc_cause = scan_limit_payload.get("truncation_cause")
    unreadable_count = scan_limit_payload.get("unreadable_path_count", 0)
    if trunc_cause == "unreadable_path" or unreadable_count:
        scan_limit_payload["budget_remediable"] = False
        if all_results.incomplete_reason is None or all_results.incomplete_reason_class in {
            "scan_limit",
            "deadline",
            "timeout",
        }:
            all_results.incomplete_reason = (
                f"{surface_label} encountered unreadable path(s); returning partial results."
            )
            all_results.incomplete_reason_class = "unreadable_path"
    elif trunc_cause == "scan_limit":
        if all_results.incomplete_reason is None:
            all_results.incomplete_reason = (
                f"{surface_label} stopped at the scanner entry limit "
                "(TG_DIR_SCAN_MAX_ENTRIES); returning partial results."
            )
            all_results.incomplete_reason_class = "scan_limit"
        elif all_results.incomplete_reason_class is None:
            scan_limit_payload["budget_remediable"] = False
    elif all_results.incomplete_reason is None:
        all_results.incomplete_reason = f"{surface_label} stopped early; returning partial results."


def _find_invalid_input(query: str, path: str, message: str) -> str:
    payload = _envelope_base(
        routing_backend=_FIND_ROUTING_BACKEND,
        routing_reason=_FIND_ROUTING_REASON,
        include_schema_version=False,
    )
    payload.update(query=query, path=path, error={"code": "invalid_input", "message": message})
    return json.dumps(payload, indent=2)


@_register_legacy_tool  # type: ignore
def tg_find(
    query: str,
    path: str = ".",
    limit: int = 10,
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    max_tokens: int = _DEFAULT_MCP_FIND_MAX_TOKENS,
    deadline: float | None = None,
    grounding: Literal["off", "local", "registry"] = "local",
    rerank: Literal["off", "auto", "cross-encoder"] = "off",
    citations: bool = False,
) -> str:
    """
    Whole-repo hybrid semantic search with optional installed native cross-encoder ordering.

    Walks and ranks the repository without a pattern pre-filter. Dense ranking requires the
    `semantic` extra and fetched model; missing assets disclose BM25 fallback through
    `rank_fallback_reason`. Scan/file/chunk bounds disclose `result_incomplete` and its cause.

    Args:
        query: Natural-language or keyword query to rank the corpus against.
        path: Root directory (or single file) to search. Confined to the MCP server root
            (cwd, or TG_MCP_ROOT if set); a path that legitimately lives outside it must be
            copied in first (fail-closed, not a silent drop).
        limit: Maximum ranked chunks to return.
        max_repo_files: Maximum repo files to scan before ranking.
        max_tokens: Bound the result set to ~N tokens, dropping the lowest-ranked matches
            first (0 = unbounded). Defaults to the same value the CLI's `tg find --max-tokens`
            uses (a guard test pins the two equal).
        deadline: Optional wall-clock budget in seconds for the repo walk/chunk phase. When
            exceeded, ranking covers only the partial corpus scanned so far and the response
            is marked `result_incomplete=true` instead of running unbounded.
        grounding: off, local (default), or registry (explicit bounded network requests).
        rerank: off (default), auto (disclosed unavailable fallback), or cross-encoder (refusal).
    """
    try:
        snapshot_context = None
        public_path = path
        workspace_receipt: tuple[int, ...] | None = None
        try:
            source_identity: tuple[int, ...]
            confined_path, source_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            public_path = str(confined_path)
            workspace_receipt = _workspace_root_receipt_for(confined_path)
            if workspace_receipt is not None:
                if source_identity != workspace_receipt:
                    _mark_workspace_root_receipt_failure(confined_path)
                    return _find_invalid_input(
                        query, public_path, "Workspace root changed after MCP confinement."
                    )
                source_identity = workspace_receipt
        except PathConfinementError as exc:
            _mark_workspace_root_receipt_failure(path)
            return _find_invalid_input(query, "[refused]", str(exc))
        except FileNotFoundError:
            _mark_workspace_root_receipt_failure(path)
            absolute_path = str(Path(path).expanduser().absolute())
            return _find_invalid_input(query, absolute_path, f"Path not found: {absolute_path}")

        refusal = _av.investigation_options_refusal(grounding, rerank) or _av.tg_find_refusal(
            query, limit
        )
        if refusal is not None:
            return _find_invalid_input(query, public_path, refusal)

        try:
            snapshot_context = _mcp_snapshot.confined_mcp_snapshot(
                _mcp_root(), confined_path, source_identity, include_search_ignore_controls=True
            )
            try:
                snapshot = snapshot_context.__enter__()
            except (_mcp_snapshot._RulesetSnapshotLimitError, SnapshotAdmissionError):
                snapshot_context = None
                raise
            except Exception as exc:
                snapshot_context = None
                if workspace_receipt is not None:
                    _mark_workspace_root_receipt_failure(confined_path)
                raise PathConfinementError("path") from exc
            scan_path = str(snapshot.scan_path)
            result = _self._execute_find(
                query,
                scan_path,
                limit=limit,
                max_repo_files=max_repo_files,
                max_tokens=max_tokens,
                deadline=deadline,
                grounding=grounding,
                rerank=rerank,
            )
        except ConfigurationError as exc:
            return _find_invalid_input(
                query,
                public_path,
                _sanitized_tool_error("tg_find", exc, code="invalid_input")["message"],
            )
        except FileNotFoundError as exc:
            _mark_workspace_root_receipt_failure(public_path)
            _log_tool_exception("tg_find", exc)
            payload = _envelope_base(
                routing_backend=_FIND_ROUTING_BACKEND,
                routing_reason=_FIND_ROUTING_REASON,
                include_schema_version=False,
            )
            payload["query"] = query
            payload["path"] = public_path
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {public_path}",
            }
            return json.dumps(payload, indent=2)
        except BackendExecutionError as exc:
            # Preserve execution failures and sanitize private diagnostic paths on the wire.
            payload = _envelope_base(
                routing_backend=_FIND_ROUTING_BACKEND,
                routing_reason=_FIND_ROUTING_REASON,
                include_schema_version=False,
            )
            payload["query"] = query
            payload["path"] = public_path
            payload["error"] = _sanitized_tool_error(
                "tg_find",
                exc,
                code="find_backend_error",
            )
            return json.dumps(payload, indent=2)
        except (
            SnapshotAdmissionError,
            _mcp_snapshot._RulesetSnapshotLimitError,
            PathConfinementError,
        ):
            raise
        except Exception as exc:  # S2: propagate as a structured, SANITIZED error -- never raw
            payload = _envelope_base(
                routing_backend=_FIND_ROUTING_BACKEND,
                routing_reason=_FIND_ROUTING_REASON,
                include_schema_version=False,
            )
            payload["query"] = query
            payload["path"] = public_path
            payload["error"] = _sanitized_tool_error("tg_find", exc)
            return json.dumps(payload, indent=2)

        # Stamp routing on this MCP result without changing the CLI's shared pipeline output.
        result.routing_backend = _FIND_ROUTING_BACKEND
        result.routing_reason = _FIND_ROUTING_REASON

        from tensor_grep.cli.citations import serialize_mcp_find_result

        if citations:
            # Citation enrichment must read only the private snapshot, never reopen public paths.
            serialized = serialize_mcp_find_result(
                result,
                scan_path,
                query,
                citations=True,
                inject_contract_fields=_self._inject_mcp_contract_fields,
            )
            from tensor_grep.cli.mcp_snapshot_support import remap_mcp_snapshot_citations

            return json.dumps(
                remap_mcp_snapshot_citations(json.loads(serialized), snapshot), indent=2
            )

        result = _mcp_snapshot.remap_search_result_paths(result, snapshot.path_map)
        serialized = serialize_mcp_find_result(
            result,
            scan_path,
            query,
            citations=False,
            inject_contract_fields=_self._inject_mcp_contract_fields,
        )
        from tensor_grep.cli._ast_scan_paths import (
            normalize_source_path_map,
            remap_public_paths,
        )

        remapped_payload = cast(
            dict[str, Any],
            remap_public_paths(
                json.loads(serialized), normalize_source_path_map(snapshot.path_map)
            ),
        )
        return json.dumps(remapped_payload, indent=2)
    except SnapshotAdmissionError as exc:
        payload = _envelope_base(
            routing_backend=_FIND_ROUTING_BACKEND,
            routing_reason=_FIND_ROUTING_REASON,
            include_schema_version=False,
        )
        payload.update(query=query, path=public_path, error=_sanitized_tool_error("tg_find", exc))
        return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
    except _mcp_snapshot._RulesetSnapshotLimitError as exc:
        payload = _envelope_base(
            routing_backend=_FIND_ROUTING_BACKEND,
            routing_reason=_FIND_ROUTING_REASON,
            include_schema_version=False,
        )
        payload.update(
            query=query,
            path=public_path,
            result_incomplete=True,
            incomplete_reason=str(exc),
            incomplete_reason_class="scan_limit",
            snapshot_limit=str(exc),
            error={"code": "scan_limit", "message": str(exc), "retryable": False},
        )
        return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
    except PathConfinementError:
        return _find_invalid_input(
            query, public_path, "Find source could not be safely snapshotted."
        )
    except Exception as exc:
        _log_tool_exception("tg_find", exc)
        return _sanitized_tool_error_text("tg_find", exc)
    finally:
        if snapshot_context is not None:
            snapshot_context.__exit__(None, None, None)


_search_invalid_input_response = _av.search_invalid_input_response


@_register_legacy_tool  # type: ignore
@_bounds.bounded_response
def tg_search(
    pattern: str | None = None,
    path: str = ".",
    case_sensitive: bool = False,
    ignore_case: bool = False,
    fixed_strings: bool = False,
    word_regexp: bool = False,
    context: int | None = None,
    max_count: int | None = None,
    max_results: int | None = None,
    max_files: int | None = None,
    count_matches: bool = False,
    glob: str | None = None,
    type_filter: str | None = None,
    query: str | None = None,
    structured_json: bool = True,
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    rank: bool = False,
    semantic: bool = False,
    citations: bool = False,
) -> str:
    """
    Search files for a regex or literal pattern and return bounded structured JSON. Routing,
    when applicable: ripgrep by default; count_matches uses the Rust backend; fixed_strings may
    use StringZilla when installed; without rg, the Rust backend, then a Python fallback
    (experimental GPU heuristic only when rg is absent). Optional BM25 `rank` / `semantic` re-rank.

    Args:
        pattern: A regular expression or exact string used for searching.
        query: Alias for pattern, accepted for agent callers that use query-shaped tools.
        path: A file or directory to search. Defaults to current directory.
        case_sensitive: Execute the search case sensitively.
        ignore_case: Search case insensitively (-i).
        fixed_strings: Treat pattern as a literal string instead of regex (-F).
        word_regexp: Only show matches surrounded by word boundaries (-w).
        context: Show NUM lines before and after each match (-C).
        max_count: Limit the number of matching lines per file (-m).
        max_results: Maximum materialized result rows to return. Defaults to 150.
        max_files: Maximum files to render. Defaults to 15.
        count_matches: Just count the matches using ultra-fast Rust backend (-c).
        glob: Include/exclude files matching glob (e.g. '*.py').
        type_filter: Only search files matching TYPE (e.g. 'py', 'js').
        structured_json: Return bounded structured JSON (default true). Set to false for
            plain-text output.
        max_repo_files: Maximum files the directory walk searches when the backend is not
            ripgrep (rg absent / GPU / hybrid / python-regex). Ignored when RipgrepBackend
            handles the whole-path search natively. Protects against an unscoped full-repo
            per-file search loop.
        rank: Re-rank results by BM25 lexical relevance to the query terms instead of grep
            order (pure-CPU ranking; no API key, no model download).
        semantic: Re-rank results by a hybrid of BM25 + local CPU dense-embedding relevance
            (RRF fusion), instead of grep order. No API key, no GPU. Requires the `semantic`
            extra and a fetched model; falls back to BM25-only (visibly, never silently, via
            `rank_fallback_reason`) when either is missing. Takes priority over `rank` when
            both are set.
    """
    try:
        snapshot_context = None
        snapshot_path_map: dict[str, str] = {}
        scan_path = Path(path)
        source_identity: tuple[int, ...] | None = None
        workspace_receipt: tuple[int, ...] | None = None
        source_is_directory = False
        source_name: str | None = None
        search_pattern = pattern or query or ""

        # Meta dispatch carries original scope evidence alongside the confined absolute path.
        paths_defaulted = _search_scope.paths_defaulted(path)

        # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
        # before any scan -- see tg_repo_map for the systemic-finding rationale.
        try:
            confined_path, source_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
            scan_path = confined_path
            workspace_receipt = _workspace_root_receipt_for(confined_path)
            if workspace_receipt is not None:
                if source_identity != workspace_receipt:
                    _mark_workspace_root_receipt_failure(confined_path)
                    return _search_invalid_input_response(
                        search_pattern,
                        "Workspace root changed after MCP confinement.",
                        path=path,
                        structured_json=structured_json,
                    )
                source_identity = workspace_receipt
            source_is_directory = stat.S_ISDIR(source_identity[4])
            source_name = confined_path.name
        except PathConfinementError as exc:
            _mark_workspace_root_receipt_failure(path)
            return _search_invalid_input_response(
                search_pattern, str(exc), path="[refused]", structured_json=structured_json
            )
        except FileNotFoundError:
            _mark_workspace_root_receipt_failure(path)
            return _search_invalid_input_response(
                search_pattern, "Search path not found.", path=path, structured_json=structured_json
            )

        invalid_arg = _av.search_arg_error(
            search_pattern, context, max_count, type_filter, count_matches, citations
        )
        if invalid_arg is not None:
            return _search_invalid_input_response(
                search_pattern, invalid_arg, path=path, structured_json=structured_json
            )

        rendered_file_limit = max(0, max_files if max_files is not None else 15)
        rendered_result_limit = min(
            max(0, max_results if max_results is not None else 150), _bounds._MCP_MAX_RENDERED_ROWS
        )
        normalized_max_repo_files = max(1, int(max_repo_files))
        config = SearchConfig(
            case_sensitive=case_sensitive,
            ignore_case=ignore_case,
            fixed_strings=fixed_strings,
            word_regexp=word_regexp,
            context=context,
            max_count=max_count,
            count=count_matches,
            glob=[glob] if glob else None,
            file_type=[type_filter] if type_filter else None,
            no_messages=True,
        )

        pipeline = _self.Pipeline(config=config)
        backend = pipeline.get_backend()
        selected_backend_name = getattr(
            pipeline, "selected_backend_name", backend.__class__.__name__
        )
        selected_backend_reason = getattr(pipeline, "selected_backend_reason", "unknown")

        all_results = SearchResult(matches=[], total_files=0, total_matches=0)
        all_results.routing_backend = selected_backend_name
        all_results.routing_reason = selected_backend_reason
        all_results.routing_gpu_device_ids = list(
            getattr(pipeline, "selected_gpu_device_ids", []) or []
        )
        all_results.routing_gpu_chunk_plan_mb = list(
            getattr(pipeline, "selected_gpu_chunk_plan_mb", []) or []
        )
        all_results.fallback_reason = _normalize_fallback_reason(
            getattr(pipeline, "fallback_reason", None)
        )
        scan_limit_payload: dict[str, Any] | None = None
        file_cap_hit = False
        try:
            from tensor_grep.backends.ripgrep_backend import RipgrepBackend

            if isinstance(backend, RipgrepBackend):
                snapshot_context = _mcp_snapshot.confined_mcp_snapshot(
                    _mcp_root(),
                    Path(path),
                    source_identity,
                    include_search_ignore_controls=True,
                )
                try:
                    snapshot = snapshot_context.__enter__()
                except _mcp_snapshot._RulesetSnapshotLimitError:
                    snapshot_context = None
                    raise
                except SnapshotAdmissionError:
                    snapshot_context = None
                    raise
                except Exception as exc:
                    snapshot_context = None
                    if workspace_receipt is not None:
                        _mark_workspace_root_receipt_failure(confined_path)
                    raise PathConfinementError("path") from exc
                scan_path = snapshot.scan_path
                snapshot_path_map = snapshot.path_map
                if source_is_directory:
                    refusal_message, _scanner, _walker = _mcp_broad_root_scan_refusal(
                        str(scan_path),
                        config,
                        normalized_max_repo_files=normalized_max_repo_files,
                        check_large_root=True,
                        paths_defaulted=paths_defaulted,
                        source_name=source_name,
                    )
                    if refusal_message is not None:
                        return _broad_root_scan_refusal_result(
                            refusal_message,
                            pattern=search_pattern,
                            path=path,
                            structured_json=structured_json,
                        )
                pipeline_fallback_reason = all_results.fallback_reason
                all_results = backend.search(str(scan_path), search_pattern, config=config)
                all_results.routing_backend = all_results.routing_backend or selected_backend_name
                all_results.routing_reason = all_results.routing_reason or selected_backend_reason
                all_results.fallback_reason = (
                    _normalize_fallback_reason(all_results.fallback_reason)
                    or pipeline_fallback_reason
                )
            else:
                # H3 : before PR #400's fix landed here, this walk had
                # NO per-file wall-clock deadline, no BackendExecutionError fallback, and no
                # broad/vendored/large-root refusal -- an unscoped root could hang, and a mid-walk
                # backend fault fell through to the outer `except Exception` below and discarded
                # every match already collected. All three are now ported from the CLI (imported,
                # not reimplemented) so the two surfaces can't drift again.
                snapshot_context = _mcp_snapshot.confined_mcp_snapshot(
                    _mcp_root(),
                    Path(path),
                    source_identity,
                    include_search_ignore_controls=True,
                )
                try:
                    snapshot = snapshot_context.__enter__()
                except _mcp_snapshot._RulesetSnapshotLimitError:
                    snapshot_context = None
                    raise
                except SnapshotAdmissionError:
                    snapshot_context = None
                    raise
                except Exception as exc:
                    snapshot_context = None
                    if workspace_receipt is not None:
                        _mark_workspace_root_receipt_failure(confined_path)
                    raise PathConfinementError("path") from exc
                scan_path = snapshot.scan_path
                snapshot_path_map = snapshot.path_map
                if source_is_directory:
                    refusal_message, scanner, walker = _mcp_broad_root_scan_refusal(
                        str(scan_path),
                        config,
                        normalized_max_repo_files=normalized_max_repo_files,
                        check_large_root=True,
                        paths_defaulted=paths_defaulted,
                        source_name=source_name,
                    )
                else:
                    refusal_message = None
                    scanner = _self.DirectoryScanner(config)
                    walker = scanner.walk(str(scan_path))
                if refusal_message is not None:
                    return _broad_root_scan_refusal_result(
                        refusal_message,
                        pattern=search_pattern,
                        path=path,
                        structured_json=structured_json,
                    )
                files_scanned = 0
                scan_capped = False
                native_walk_deadline = compute_native_walk_deadline()
                for current_file in walker:
                    if files_scanned >= normalized_max_repo_files:
                        scan_capped = True
                        file_cap_hit = True
                        break
                    if _self.native_walk_deadline_exceeded(native_walk_deadline):
                        scan_capped = True
                        all_results.result_incomplete = True
                        all_results.incomplete_reason = (
                            "native search exceeded the wall-clock deadline and was stopped; "
                            "returning partial results. Scope the search to a smaller path, or "
                            "lower max_repo_files."
                        )
                        all_results.incomplete_reason_class = "deadline"
                        break
                    try:
                        result = backend.search(current_file, search_pattern, config=config)
                    except BackendExecutionError as exc:
                        # A native backend failed at runtime; retry on the always-available CPU
                        # backend so the search returns correct partial results instead of
                        # silently discarding everything collected so far (audit B2/I1, ported).
                        result = _self._search_with_cpu_fallback(
                            current_file, search_pattern, config, exc, backend
                        )
                    files_scanned += 1
                    all_results.matches.extend(result.matches)
                    all_results.matched_file_paths.extend(result.matched_file_paths)
                    _merge_count_metadata(all_results, result)
                    all_results.total_matches += result.total_matches
                    if result.total_files > 0 or result.total_matches > 0:
                        all_results.total_files += 1
                    _merge_runtime_routing(all_results, result)
                files_scanned or _av.probe_backend(backend, search_pattern, config)
                scan_limit_payload, scan_capped, scanner_truncated = _build_scan_limit_payload(
                    scanner,
                    normalized_max_repo_files=normalized_max_repo_files,
                    files_scanned=files_scanned,
                    scan_capped=scan_capped,
                )
                _apply_scanner_truncation_to_result(
                    all_results,
                    scan_limit_payload,
                    scanner_truncated=scanner_truncated,
                    surface_label="Directory scan",
                )

            _apply_selected_gpu_defaults(
                all_results=all_results,
                selected_backend_name=selected_backend_name,
                selected_backend_reason=selected_backend_reason,
            )
            _self._finalize_aggregate_result(all_results)

            # audit #95 Part 2: mirror main.py search_command's --rank/--semantic post-processing
            # (`if config.semantic_rank: ... elif config.rank_bm25 and all_results.matches:`) so an
            # MCP agent caller gets the same BM25/hybrid-semantic relevance reordering as the CLI.
            # Applied once here, before the empty/count/full-result branches below, so every render
            # path sees the same reranked all_results -- matches main.py's ordering (rerank runs
            # before any output-mode branching, not duplicated per branch).
            if semantic:
                if all_results.matches:
                    try:
                        all_results = _self._apply_semantic_rerank(all_results, search_pattern)
                    except BackendExecutionError as exc:
                        # Backend Fail-Closed Contract boundary (mirrors main.py's search_command):
                        # _apply_semantic_rerank deliberately does NOT catch a genuine dense-backend
                        # fault (e.g. a corrupt model directory) -- it must surface here as a
                        # distinguishable structured error, never fall through to the generic
                        # internal_error catch-all at the bottom of this tool, which would lose the
                        # fail-closed signal (an agent needs to tell "the backend broke" apart from
                        # an ordinary internal_error).
                        if structured_json:
                            error_payload = {
                                "pattern": search_pattern,
                                "path": path,
                                "error": _sanitized_tool_error(
                                    "tg_search",
                                    exc,
                                    code="semantic_backend_error",
                                ),
                            }
                            # M14: error envelope crossed the wire un-stamped.
                            return _self._inject_mcp_contract_fields(
                                json.dumps(error_payload, indent=2)
                            )
                        _log_tool_exception("tg_search", exc)
                        cls_name = _safe_exception_class_name(exc)
                        return (
                            f"Search failed: semantic backend error ({cls_name}). "
                            "See server logs for detail."
                        )
                else:
                    # F16 parity (main.py _set_semantic_rank_fallback_reason): probe dense-leg
                    # availability even on a 0-match search so rank_fallback_reason is set whenever
                    # the leg is unavailable, regardless of match count.
                    _self._set_semantic_rank_fallback_reason(all_results)
            elif rank and all_results.matches:
                from tensor_grep.core.reranker import rerank_by_bm25

                all_results = rerank_by_bm25(
                    all_results, search_pattern, all_results.matched_file_paths
                )

            if citations:
                from tensor_grep.cli.citations import result_citations_json

                citation_result = result_citations_json(
                    all_results,
                    str(scan_path),
                    scan_limit=scan_limit_payload,
                    max_results=rendered_result_limit,
                    max_files=rendered_file_limit,
                )
                from tensor_grep.cli.mcp_snapshot_support import remap_mcp_snapshot_citations

                return json.dumps(
                    remap_mcp_snapshot_citations(json.loads(citation_result), snapshot),
                    indent=2,
                )

            all_results = _mcp_snapshot.remap_search_result_paths(all_results, snapshot_path_map)

            empty_scan_capped = bool(
                scan_limit_payload and scan_limit_payload["possibly_truncated"]
            )
            if all_results.is_empty:
                if structured_json:
                    payload: dict[str, Any] = {
                        "pattern": search_pattern,
                        "path": path,
                        "total_matches": 0,
                        "total_files": all_results.total_files,
                        "rendered_match_count": 0,
                        "rendered_file_count": 0,
                        "matches": [],
                        "truncated": empty_scan_capped,
                        "omitted_matches": 0,
                        "omitted_files": 0,
                        # Partial results (rg exit 2 soft error, or a mid-walk deadline/fault) --
                        # top-level so an agent caller can't read a truncated result as complete.
                        "result_incomplete": all_results.result_incomplete,
                        "incomplete_reason": all_results.incomplete_reason,
                        **_incomplete_class_fragment(all_results),
                        "routing": _routing_payload(all_results),
                    }
                    if scan_limit_payload is not None:
                        payload["scan_limit"] = scan_limit_payload
                    # `--semantic` fail-closed degrade signal (audit #95 Part 2): emitted ONLY when
                    # set, mirroring json_fmt.py's own "omitted entirely, not null" rule so every
                    # OTHER (non-rank/non-semantic) search's envelope shape stays byte-identical.
                    if all_results.rank_fallback_reason:
                        payload["rank_fallback_reason"] = all_results.rank_fallback_reason
                    # M14: the no-match structured envelope crossed the wire un-stamped.
                    return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
                plain_lines = [
                    f"No matches found for '{search_pattern}' in {path}.",
                    _routing_summary(all_results),
                ]
                if file_cap_hit:
                    plain_lines.append(
                        f"\nScan capped at {normalized_max_repo_files} files; results may be incomplete."
                    )
                return _bounds.emit_mcp_plain_search_output(
                    plain_lines,
                    result_incomplete=all_results.result_incomplete,
                    incomplete_reason=all_results.incomplete_reason,
                    truncated=empty_scan_capped,
                )

            if count_matches:
                # M10 : this branch used to ALWAYS return plain text,
                # ignoring `structured_json` (default True) -- a default caller doing
                # `json.loads()` on the response would fail. Honor the flag like every other
                # branch of this tool.
                if structured_json:
                    count_payload = {
                        "pattern": search_pattern,
                        "path": path,
                        "total_matches": all_results.total_matches,
                        "total_files": all_results.total_files,
                        # Same top-level truncated field the is_empty branch above already
                        # stamps from this exact value -- omitting it here (pre-fix) let a
                        # genuinely capped count-mode scan report incomplete.status=False,
                        # since result_incomplete alone stays False on a max_repo_files cap.
                        "truncated": empty_scan_capped,
                        "result_incomplete": all_results.result_incomplete,
                        "incomplete_reason": all_results.incomplete_reason,
                        **_incomplete_class_fragment(all_results),
                        "routing": _routing_payload(all_results),
                    }
                    if scan_limit_payload is not None:
                        count_payload["scan_limit"] = scan_limit_payload
                    if all_results.rank_fallback_reason:
                        count_payload["rank_fallback_reason"] = all_results.rank_fallback_reason
                    # M14: the count envelope crossed the wire un-stamped.
                    return _self._inject_mcp_contract_fields(json.dumps(count_payload, indent=2))
                plain_lines = [
                    f"Found a total of {all_results.total_matches} matches across {all_results.total_files} files in {path}.",
                    _routing_summary(all_results),
                ]
                if file_cap_hit:
                    plain_lines.append(
                        f"\nScan capped at {normalized_max_repo_files} files; results may be incomplete."
                    )
                return _bounds.emit_mcp_plain_search_output(
                    plain_lines,
                    result_incomplete=all_results.result_incomplete,
                    incomplete_reason=all_results.incomplete_reason,
                    truncated=empty_scan_capped,
                )

            rendered_by_file, ranked_matches, rendered_match_count, rendered_file_count = (
                _ranked.select_matches(
                    all_results.matches,
                    ranked=bool(rank or semantic),
                    rendered_file_limit=rendered_file_limit,
                    rendered_result_limit=rendered_result_limit,
                    context_lines=context or 0,
                )
            )
            omitted_matches = max(0, all_results.total_matches - rendered_match_count)
            omitted_files = max(0, all_results.total_files - rendered_file_count)
            scan_capped = bool(scan_limit_payload and scan_limit_payload["possibly_truncated"])
            truncated = omitted_matches > 0 or omitted_files > 0 or scan_capped

            if structured_json:
                payload_matches, byte_cap = _bounds._render_selected_rows(
                    rendered_by_file, ranked_matches, all_results
                )
                if byte_cap:
                    omitted_matches, omitted_files, rendered_file_count = byte_cap
                    truncated = True
                rendered_match_count = len(_bounds._actual_match_rows(payload_matches))
                payload = {
                    "pattern": search_pattern,
                    "path": path,
                    "total_matches": all_results.total_matches,
                    "total_files": all_results.total_files,
                    "rendered_match_count": rendered_match_count,
                    "rendered_file_count": rendered_file_count,
                    "matches": payload_matches,
                    "truncated": truncated,
                    "omitted_matches": omitted_matches,
                    "omitted_files": omitted_files,
                    # Partial results (rg exit 2 soft error) â€” top-level so an agent caller can't
                    # read a truncated result as complete (suppression != absence).
                    "result_incomplete": all_results.result_incomplete,
                    "incomplete_reason": all_results.incomplete_reason,
                    **_incomplete_class_fragment(all_results),
                    "routing": _routing_payload(all_results),
                }
                if scan_limit_payload is not None:
                    payload["scan_limit"] = scan_limit_payload
                if all_results.rank_fallback_reason:
                    payload["rank_fallback_reason"] = all_results.rank_fallback_reason
                if all_results.rank_fusion is not None:
                    payload["rank_fusion"] = all_results.rank_fusion
                if byte_cap or _bounds._hit_rendering_ceiling(max_results, all_results):
                    payload["output_truncated"] = True
                # M14: the results envelope crossed the wire un-stamped.
                return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))

            # Format the results into a readable string for the LLM
            output = [
                f"Found {all_results.total_matches} matches across {all_results.total_files} files:",
                _routing_summary(all_results),
            ]

            plain_truncated = False
            if all_results.matches:
                scan_capped_footer = (
                    f"\nScan capped at {normalized_max_repo_files} files; "
                    "results may be incomplete."
                    if file_cap_hit
                    else None
                )
                has_omitted_output = omitted_matches > 0 or omitted_files > 0
                plain_capped = False
                if rendered_by_file:
                    pass1_omission_footer = (
                        f"\n... output truncated to {rendered_match_count} results across "
                        f"{rendered_file_count} files; omitted {omitted_matches} matches "
                        f"across {omitted_files} files."
                        if has_omitted_output
                        else None
                    )
                    worst_omission_footer = (
                        f"\n... output truncated to {all_results.total_matches} results across "
                        f"{all_results.total_files} files; omitted {all_results.total_matches} "
                        f"matches across {all_results.total_files} files."
                    )
                    reserved_bytes = _bounds._plain_footer_reserved_bytes(
                        omission_footer=pass1_omission_footer,
                        scan_capped_footer=scan_capped_footer,
                        result_incomplete=all_results.result_incomplete,
                        incomplete_reason=all_results.incomplete_reason,
                    )
                    capped_reserved_bytes = _bounds._plain_footer_reserved_bytes(
                        omission_footer=worst_omission_footer,
                        scan_capped_footer=scan_capped_footer,
                        result_incomplete=all_results.result_incomplete,
                        incomplete_reason=all_results.incomplete_reason,
                    )
                    rendered_match_count, rendered_file_count, plain_capped = _bounds._render_plain(
                        output,
                        rendered_by_file,
                        reserved_bytes=reserved_bytes,
                        capped_reserved_bytes=capped_reserved_bytes,
                        ranked_matches=ranked_matches,
                    )
                    if plain_capped:
                        omitted_matches = max(0, all_results.total_matches - rendered_match_count)
                        omitted_files = max(0, all_results.total_files - rendered_file_count)
                        truncated = True

                if has_omitted_output or plain_capped:
                    output.append(
                        f"\n... output truncated to {rendered_match_count} results across "
                        f"{rendered_file_count} files; omitted {omitted_matches} matches "
                        f"across {omitted_files} files."
                    )
                if scan_capped_footer is not None:
                    output.append(scan_capped_footer)
                plain_truncated = bool(truncated or scan_capped)
            elif all_results.match_counts_by_file:
                rendered_counts = list(all_results.match_counts_by_file.items())[
                    :rendered_file_limit
                ]
                for filepath, count in rendered_counts:
                    output.append(f"\n{filepath}:")
                    output.append(f"  count={count}")
                omitted_count_files = max(
                    0, len(all_results.match_counts_by_file) - len(rendered_counts)
                )
                if omitted_count_files:
                    output.append(f"\n... and {omitted_count_files} more files.")
                if file_cap_hit:
                    output.append(
                        f"\nScan capped at {normalized_max_repo_files} files; results may be incomplete."
                    )
                plain_truncated = bool(omitted_count_files > 0 or scan_capped)
            elif all_results.matched_file_paths:
                rendered_paths = all_results.matched_file_paths[:rendered_file_limit]
                for filepath in rendered_paths:
                    output.append(f"\n{filepath}:")
                omitted_path_files = max(
                    0, len(all_results.matched_file_paths) - len(rendered_paths)
                )
                if omitted_path_files:
                    output.append(f"\n... and {omitted_path_files} more files.")
                if file_cap_hit:
                    output.append(
                        f"\nScan capped at {normalized_max_repo_files} files; results may be incomplete."
                    )
                plain_truncated = bool(omitted_path_files > 0 or scan_capped)

            return _bounds.emit_mcp_plain_search_output(
                output,
                result_incomplete=all_results.result_incomplete,
                incomplete_reason=all_results.incomplete_reason,
                truncated=plain_truncated,
            )

        except SnapshotAdmissionError as exc:
            if structured_json:
                payload = {
                    "pattern": search_pattern,
                    "path": path,
                    "error": _sanitized_tool_error("tg_search", exc),
                }
                return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
            return _sanitized_tool_error_text("tg_search", exc)
        except _mcp_snapshot._RulesetSnapshotLimitError as exc:
            detail = str(exc)
            if structured_json:
                payload = {
                    "pattern": search_pattern,
                    "path": path,
                    "total_matches": 0,
                    "total_files": 0,
                    "rendered_match_count": 0,
                    "rendered_file_count": 0,
                    "matches": [],
                    "truncated": True,
                    "result_incomplete": True,
                    "incomplete_reason": detail,
                    "incomplete_reason_class": "scan_limit",
                    "snapshot_limit": detail,
                    "error": {"code": "scan_limit", "message": detail, "retryable": False},
                }
                return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
            return _bounds._PlainSearchOutput(
                f"{_bounds.SNAPSHOT_LIMIT_PLAIN_PREFIX} {detail}",
                is_incomplete=True,
                error_code="scan_limit",
                error_message=detail,
                retryable=False,
            )
        except PathConfinementError:
            return _search_invalid_input_response(
                search_pattern,
                "Search source could not be safely snapshotted.",
                path=path,
                structured_json=structured_json,
            )
        except _av.SEARCH_ERRORS as e:
            invalid = _av.search_error_message(e)
            if invalid is None:
                return _sanitized_tool_error_text("tg_search", e)
            return _search_invalid_input_response(
                search_pattern, invalid, path=path, structured_json=structured_json
            )
        except Exception as e:
            return _sanitized_tool_error_text("tg_search", e)
    except Exception as exc:
        _log_tool_exception("tg_search", exc)
        return _sanitized_tool_error_text("tg_search", exc)
    finally:
        if snapshot_context is not None:
            snapshot_context.__exit__(None, None, None)


_MAX_WORKSPACE_ROOTS = 8


def _tg_query_dispatch(
    action: str,
    *,
    pattern: str | None,
    query: str | None,
    lang: str | None,
    path: str,
    case_sensitive: bool,
    ignore_case: bool,
    fixed_strings: bool,
    word_regexp: bool,
    context: int | None,
    max_count: int | None,
    max_results: int | None,
    max_files: int | None,
    count_matches: bool,
    glob: str | None,
    type_filter: str | None,
    structured_json: bool,
    max_repo_files: int,
    rank: bool,
    semantic: bool,
    limit: int,
    max_tokens: int | None,
    deadline: float | None,
    paths_defaulted: bool = False,
    grounding: str = "local",
    rerank: str = "off",
    citations: bool = False,
) -> str:
    """Single-root dispatch core for `tg_query`, shared by the direct call and the per-root
    `workspace_roots` loop below. Assumes `path` is ALREADY confined."""
    if action in {"text", "search"}:
        search_pattern = pattern if pattern is not None else query
        return _search_scope.call(
            _self.tg_search,
            paths_defaulted=paths_defaulted,
            pattern=search_pattern,
            path=path,
            case_sensitive=case_sensitive,
            ignore_case=ignore_case,
            fixed_strings=fixed_strings,
            word_regexp=word_regexp,
            context=context,
            max_count=max_count,
            max_results=max_results,
            max_files=max_files,
            count_matches=count_matches,
            glob=glob,
            type_filter=type_filter,
            query=query,
            structured_json=structured_json,
            max_repo_files=max_repo_files,
            rank=rank,
            semantic=semantic,
            citations=citations,
        )
    if action == "ast":
        if pattern is None or lang is None:
            return _meta_missing_param_error("tg_query", action, "pattern and lang")
        return _self.tg_ast_search(
            pattern=pattern,
            lang=lang,
            path=path,
            structured_json=structured_json,
            max_repo_files=max_repo_files,
        )
    if action == "find":
        query_text = query if query is not None else pattern
        if query_text is None:
            return _meta_missing_param_error("tg_query", action, "query")
        effective_max_tokens = (
            max_tokens if max_tokens is not None else _DEFAULT_MCP_FIND_MAX_TOKENS
        )
        return _self.tg_find(
            query=query_text,
            path=path,
            limit=limit,
            max_repo_files=max_repo_files,
            max_tokens=effective_max_tokens,
            deadline=deadline,
            grounding=grounding,
            rerank=rerank,
            citations=citations,
        )
    if action == "index":
        if pattern is None:
            return _meta_missing_param_error("tg_query", action, "pattern")
        return _self.tg_index_search(pattern=pattern, path=path)
    return _meta_unknown_action_error("tg_query", action, _TG_QUERY_ACTIONS)


@_register_tool  # type: ignore
def tg_query(
    action: QueryAction,
    pattern: str | None = None,
    query: str | None = None,
    lang: str | None = None,
    path: str = ".",
    case_sensitive: bool = False,
    ignore_case: bool = False,
    fixed_strings: bool = False,
    word_regexp: bool = False,
    context: int | None = None,
    max_count: int | None = None,
    max_results: int | None = None,
    max_files: int | None = None,
    count_matches: bool = False,
    glob: str | None = None,
    type_filter: str | None = None,
    structured_json: bool = True,
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    rank: bool = False,
    semantic: bool = False,
    citations: bool = False,
    limit: int = 10,
    max_tokens: int | None = None,
    deadline: float | None = None,
    workspace_roots: list[str] | None = None,
    grounding: Literal["off", "local", "registry"] = "local",
    rerank: Literal["off", "auto", "cross-encoder"] = "off",
) -> str:
    """Code search: text, AST, semantic find; the index action is unavailable on MCP."""
    try:
        if action == "index":
            if pattern is None:
                return _meta_missing_param_error("tg_query", action, "pattern")
            payload = _meta_envelope(tool="tg_query", action=action)
            payload["error"] = {
                "code": "unsupported_option",
                "message": "MCP index search is unavailable until its index root is retained through traversal.",
            }
            return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
        # The selected query route owns confinement and the identity receipt that binds its
        # snapshot. Do not pre-resolve the path here and then pass only its name downstream.
        confined_path = path

        refusal = _av.investigation_options_refusal(grounding, rerank)
        if refusal is not None:
            return _meta_invalid_input_error("tg_query", action, refusal)
        confined_roots: list[tuple[str, bool, tuple[int, ...]]] | None = None
        if workspace_roots:
            max_roots = _self._MAX_WORKSPACE_ROOTS
            if len(workspace_roots) > max_roots:
                return _meta_workspace_roots_cap_error(
                    "tg_query",
                    action,
                    count=len(workspace_roots),
                    cap=max_roots,
                )
            # Reject the whole fan-out before starting any root if one escapes. This check
            # authorizes no read; each leaf captures its own receipt immediately before scanning.
            confined_roots = []
            for root in workspace_roots:
                try:
                    root_identity: tuple[int, ...]
                    validated_root, root_identity = _confine_mcp_path(
                        root, label="workspace_roots", return_identity=True
                    )
                except PathConfinementError as exc:
                    return _meta_invalid_input_error("tg_query", action, str(exc))
                confined_roots.append((str(validated_root), root == ".", root_identity))

        try:
            if confined_roots is None:
                return _self._tg_query_dispatch(
                    action,
                    pattern=pattern,
                    query=query,
                    lang=lang,
                    path=confined_path,
                    paths_defaulted=path == ".",
                    case_sensitive=case_sensitive,
                    ignore_case=ignore_case,
                    fixed_strings=fixed_strings,
                    word_regexp=word_regexp,
                    context=context,
                    max_count=max_count,
                    max_results=max_results,
                    max_files=max_files,
                    count_matches=count_matches,
                    glob=glob,
                    type_filter=type_filter,
                    structured_json=structured_json,
                    max_repo_files=max_repo_files,
                    rank=rank,
                    semantic=semantic,
                    citations=citations,
                    limit=limit,
                    max_tokens=max_tokens,
                    deadline=deadline,
                    grounding=grounding,
                    rerank=rerank,
                )

            from tensor_grep.cli.repo_map import _deadline_monotonic_from_seconds

            results_by_root: dict[str, Any] = {}
            omitted_roots: list[str] = []
            # Share one absolute deadline across roots; later roots get only the remaining budget.
            loop_deadline_monotonic = _deadline_monotonic_from_seconds(deadline)
            for root, paths_defaulted, root_identity in confined_roots:
                if (
                    loop_deadline_monotonic is not None
                    and time.monotonic() >= loop_deadline_monotonic
                ):
                    # The shared budget is already spent -- skip (never dispatch) rather than
                    # silently granting this root its own fresh deadline or silently dropping it
                    # from the response with no signal (reported via omitted_roots/partial below).
                    omitted_roots.append(root)
                    continue
                root_deadline = (
                    None
                    if loop_deadline_monotonic is None
                    else max(0.1, loop_deadline_monotonic - time.monotonic())
                )
                receipt_state = {
                    "path_key": os.path.normcase(os.path.abspath(root)),
                    "identity": root_identity,
                    "failed": False,
                }
                receipt_token = _WORKSPACE_ROOT_RECEIPT.set(receipt_state)
                try:
                    single_text = _self._tg_query_dispatch(
                        action,
                        pattern=pattern,
                        query=query,
                        lang=lang,
                        path=root,
                        paths_defaulted=paths_defaulted,
                        case_sensitive=case_sensitive,
                        ignore_case=ignore_case,
                        fixed_strings=fixed_strings,
                        word_regexp=word_regexp,
                        context=context,
                        max_count=max_count,
                        max_results=max_results,
                        max_files=max_files,
                        count_matches=count_matches,
                        glob=glob,
                        type_filter=type_filter,
                        structured_json=structured_json,
                        max_repo_files=max_repo_files,
                        rank=rank,
                        semantic=semantic,
                        citations=citations,
                        limit=limit,
                        max_tokens=max_tokens,
                        deadline=root_deadline,
                        grounding=grounding,
                        rerank=rerank,
                    )
                finally:
                    _WORKSPACE_ROOT_RECEIPT.reset(receipt_token)
                if receipt_state["failed"]:
                    return _meta_invalid_input_error(
                        "tg_query",
                        action,
                        "A workspace root changed after MCP confinement; no workspace results were returned.",
                    )
                try:
                    results_by_root[root] = json.loads(single_text)
                except json.JSONDecodeError:
                    results_by_root[root] = single_text

            if citations and action in {"text", "search", "find"}:
                from tensor_grep.cli.citations import serialize_workspace_citations

                return serialize_workspace_citations(
                    results_by_root, omitted_roots, _mcp_root(), path_anchor=_mcp_root()
                )

            extra: dict[str, Any] = {
                "path": confined_path,
                "workspace_roots": [root for root, _, _ in confined_roots],
                "results_by_root": results_by_root,
            }
            if omitted_roots:
                # Schema-additive: only present when the shared deadline actually truncated the
                # root fan-out, so a call that never hits the budget keeps the exact pre-existing
                # response shape.
                extra["omitted_roots"] = omitted_roots
                extra["partial"] = True
            payload = _meta_envelope(
                tool="tg_query",
                action=action,
                extra=extra,
            )
            return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
        except Exception as exc:
            payload = _meta_envelope(tool="tg_query", action=action)
            payload["error"] = _sanitized_tool_error("tg_query", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_query", exc)
        return _sanitized_tool_error_text("tg_query", exc)
