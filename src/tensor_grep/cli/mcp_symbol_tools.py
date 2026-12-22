"""MCP tool family: pure symbol-graph navigation (defs/source/impact/refs/callers,
file imports/importers, symbol blast-radius).

Split out of mcp_server.py (late-bound module attribute reads) as a
pure code move: no wire-surface change. See mcp_rewrite_tools.py module docstring for
the full rationale of the _self-points-at-mcp_server pattern used here.
"""

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.cli.incompleteness import is_positive_finite_deadline
from tensor_grep.cli.mcp_snapshot_support import (
    confined_mcp_scan_snapshot,
    remap_mcp_snapshot_payload,
)
from tensor_grep.cli.repo_map import build_file_imports

if TYPE_CHECKING:
    from tensor_grep.cli import mcp_server as _self
else:
    _self = sys.modules["tensor_grep.cli.mcp_server"]

from tensor_grep.cli.mcp_server import (
    _DEFAULT_MCP_REPO_SCAN_LIMIT as _DEFAULT_MCP_REPO_SCAN_LIMIT,
)
from tensor_grep.cli.mcp_server import (
    PathConfinementError as PathConfinementError,
)
from tensor_grep.cli.mcp_server import (
    _confine_mcp_path as _confine_mcp_path,
)
from tensor_grep.cli.mcp_server import (
    _confine_read_path as _confine_read_path,
)
from tensor_grep.cli.mcp_server import (
    _envelope_base as _envelope_base,
)
from tensor_grep.cli.mcp_server import (
    _log_tool_exception as _log_tool_exception,
)
from tensor_grep.cli.mcp_server import (
    _mcp_root as _mcp_root,
)
from tensor_grep.cli.mcp_server import (
    _read_confined_mcp_path as _read_confined_mcp_path,
)
from tensor_grep.cli.mcp_server import (
    _register_legacy_tool as _register_legacy_tool,
)
from tensor_grep.cli.mcp_server import (
    _sanitized_tool_error as _sanitized_tool_error,
)
from tensor_grep.cli.mcp_server import (
    _sanitized_tool_error_text as _sanitized_tool_error_text,
)

_PATH_REFUSAL_INCOMPLETE = {
    "status": True,
    "cause": "error",
    "budget_remediable": False,
}
_MCP_SOURCE_INPUT_MAX_BYTES = 16 * 1024 * 1024


def _invalid_deadline_response(routing_reason: str, **fields: Any) -> str:
    payload = _envelope_base(
        routing_backend="RepoMap",
        routing_reason=routing_reason,
        include_schema_version=False,
    )
    payload.update(fields)
    payload["error"] = {
        "code": "invalid_input",
        "message": "deadline must be a positive number of seconds.",
    }
    return json.dumps(payload, indent=2)


def _snapshot_payload(
    path: str,
    build: Callable[[str], Any],
    *,
    expected_identity: tuple[int, ...] | None = None,
) -> Any:
    """Run a symbol payload builder against a bounded private source snapshot."""
    with confined_mcp_scan_snapshot(path, label="path", expected_identity=expected_identity) as (
        _,
        snapshot,
    ):
        result = build(str(snapshot.scan_path))
        if isinstance(result, str):
            result = json.loads(result)
        if isinstance(result, dict):
            return remap_mcp_snapshot_payload(result, snapshot)
        return result


def _snapshot_file_target_payload(
    path: str,
    file: str,
    build: Callable[[str, str], Any],
    *,
    expected_path_identity: tuple[int, ...] | None = None,
    expected_file_identity: tuple[int, ...] | None = None,
) -> Any:
    """Resolve a caller target to its captured copy before reverse-import analysis."""
    target_key = os.path.normcase(os.path.abspath(Path(file).expanduser()))
    source_key = os.path.normcase(os.path.abspath(Path(path).expanduser()))
    expected_entry = (
        (Path(file).expanduser(), expected_file_identity)
        if expected_file_identity is not None and target_key != source_key
        else None
    )
    with confined_mcp_scan_snapshot(
        path,
        label="path",
        expected_identity=expected_path_identity,
        expected_entry=expected_entry,
    ) as (_, snapshot):
        private_file = next(
            (
                private
                for private, public in snapshot.path_map.items()
                if os.path.normcase(os.path.abspath(Path(public).expanduser())) == target_key
            ),
            None,
        )
        if private_file is None:
            raise PathConfinementError("file target is not present in the captured scan root")
        result = build(private_file, str(snapshot.scan_path))
        if isinstance(result, str):
            result = json.loads(result)
        if isinstance(result, dict):
            return remap_mcp_snapshot_payload(result, snapshot)
        return result


@_register_legacy_tool  # type: ignore
def tg_symbol_blast_radius_plan(
    symbol: str,
    path: str = ".",
    max_depth: int = 3,
    max_files: int = 3,
    max_symbols: int = 5,
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
) -> str:
    """
    Return a machine-readable blast-radius planning bundle without rendered source text.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        max_depth: Maximum reverse-import depth to include.
        max_files: Maximum files to include in the plan.
        max_symbols: Maximum ranked symbols to retain.
        provider: Semantic provider for primary target proof: native, lsp, or hybrid.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
    """
    try:
        from tensor_grep.cli.repo_map import build_symbol_blast_radius_plan

        # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
        # before any scan -- see tg_repo_map for the systemic-finding rationale.
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius-plan",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))

        try:
            # M14: build_symbol_blast_radius_plan returns a bare dict crossed the wire exactly;
            # the injector stamps (and re-serializes) the final JSON like every tool envelope.
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: build_symbol_blast_radius_plan(
                            symbol,
                            scan_path,
                            max_depth=max_depth,
                            max_files=max_files,
                            max_symbols=max_symbols,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_blast_radius_plan", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius-plan",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
        except Exception as exc:  # M11: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius-plan",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_blast_radius_plan", exc)
            return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
    except Exception as exc:
        _log_tool_exception("tg_symbol_blast_radius_plan", exc)
        return _sanitized_tool_error_text("tg_symbol_blast_radius_plan", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_defs(
    symbol: str,
    path: str = ".",
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
) -> str:
    """
    Return exact definition locations for a symbol.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        provider: Semantic provider for primary target proof: native, lsp, or hybrid.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-defs",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_defs(
                            symbol,
                            scan_path,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_defs", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-defs",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # C4: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-defs",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_defs", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_defs", exc)
        return _sanitized_tool_error_text("tg_symbol_defs", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_source(
    symbol: str,
    path: str = ".",
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
) -> str:
    """
    Return exact source blocks for a symbol definition.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        provider: Semantic provider for primary target proof: native, lsp, or hybrid.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-source",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_source(
                            symbol,
                            scan_path,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_source", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-source",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # C4: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-source",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_source", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_source", exc)
        return _sanitized_tool_error_text("tg_symbol_source", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_impact(
    symbol: str,
    path: str = ".",
    provider: str = "native",
    deadline: float | None = None,
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
) -> str:
    """
    Return likely impacted files and tests for a symbol change.

    Args:
        symbol: Exact symbol name to evaluate.
        path: File or directory to inventory.
        provider: Semantic provider for primary target proof: native, lsp, or hybrid.
        deadline: Optional wall-clock budget in seconds for the underlying repo scan. When
            exceeded, the scan stops and returns a flagged partial result instead of running
            unbounded.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-impact",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        if deadline is not None and not is_positive_finite_deadline(deadline):
            return _invalid_deadline_response("symbol-impact", symbol=symbol, path=path)

        bounded_repo_files = min(max(1, int(max_repo_files)), 50_000)
        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_impact(
                            symbol,
                            scan_path,
                            semantic_provider=provider,
                            max_repo_files=bounded_repo_files,
                            deadline_seconds=deadline,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_impact", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-impact",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # C4: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-impact",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_impact", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_impact", exc)
        return _sanitized_tool_error_text("tg_symbol_impact", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_refs(
    symbol: str,
    path: str = ".",
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    deadline: float | None = None,
) -> str:
    """
    Return references to a symbol across the inventory root, for every language in tg's symbol
    graph. Rows carry `provenance` (`python-ast`, `tree-sitter`, or `regex-heuristic`). Without the `ast`
    extra, JS/TS/Rust degrade to `regex-heuristic` rows and other languages return no rows but are
    listed in `resolution_gaps` -- treat an empty result as UNKNOWN when `resolution_gaps` is
    non-empty.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        provider: Semantic provider for primary target proof: native, lsp, or hybrid.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
        deadline: Optional wall-clock budget in seconds for the underlying repo scan. When
            exceeded, the scan stops and returns a flagged partial result instead of running
            unbounded.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-refs",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        if deadline is not None and not is_positive_finite_deadline(deadline):
            return _invalid_deadline_response("symbol-refs", symbol=symbol, path=path)

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_refs(
                            symbol,
                            scan_path,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                            deadline_seconds=deadline,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_refs", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-refs",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # C4: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-refs",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_refs", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_refs", exc)
        return _sanitized_tool_error_text("tg_symbol_refs", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_callers(
    symbol: str,
    path: str = ".",
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    deadline: float | None = None,
) -> str:
    """
    Return call sites of a symbol and the tests likely impacted by changing it, for every
    language in tg's symbol graph. Rows carry `provenance` (`python-ast`, `tree-sitter`, or `regex-heuristic`). Without the `ast`
    extra, JS/TS/Rust degrade to `regex-heuristic` rows and other languages return no rows but are
    listed in `resolution_gaps` -- treat an empty result as UNKNOWN when `resolution_gaps` is
    non-empty.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        provider: Semantic provider for primary target proof: native, lsp, or hybrid.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
        deadline: Optional wall-clock budget in seconds for the underlying repo scan. When
            exceeded, the scan stops and returns a flagged partial result instead of running
            unbounded.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-callers",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        if deadline is not None and not is_positive_finite_deadline(deadline):
            return _invalid_deadline_response("symbol-callers", symbol=symbol, path=path)

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_callers(
                            symbol,
                            scan_path,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                            deadline_seconds=deadline,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_callers", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-callers",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # C4: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-callers",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_callers", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_callers", exc)
        return _sanitized_tool_error_text("tg_symbol_callers", exc)


@_register_legacy_tool  # type: ignore
def tg_file_imports(file: str) -> str:
    """
    Return what a single FILE imports, resolved to target files where possible.

    The scoped forward file-dependency primitive: O(1) -- parses exactly one file, no repo
    scan, so it is far cheaper than `tg_repo_map` when you only need one file's dependency
    edges.

    Args:
        file: File to inspect for its own imports. Confined to the MCP server root (cwd, or
            TG_MCP_ROOT if set); a file that legitimately lives outside it must be copied in
            first (fail-closed, not a silent drop).
    """
    # round-7 security : confine file to the project root
    # (cwd) before any read -- unconfined it is a file-existence + import-string read-oracle
    # over any path reachable from any MCP client (build_file_imports below stats the file and
    # echoes its resolved path / import list back in the JSON result), same class as
    # tg_classify_logs.file_path above. Forward the RESOLVED path so build_file_imports sees
    # the same anchor-validated location this check validated.
    try:
        try:
            mcp_root = _mcp_root()
            confined_file, source_bytes = _read_confined_mcp_path(
                file,
                mcp_root,
                label="file",
                limit=_MCP_SOURCE_INPUT_MAX_BYTES,
            )
            file = str(confined_file)
        except FileNotFoundError as exc:
            _log_tool_exception("tg_file_imports", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-imports",
                include_schema_version=False,
            )
            payload["file"] = str(Path(file).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"File not found: {file}",
            }
            return json.dumps(payload, indent=2)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-imports",
                include_schema_version=False,
            )
            payload["file"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            return json.dumps(payload, indent=2)
        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    build_file_imports(
                        file,
                        _source_bytes=source_bytes,
                        _source_root=mcp_root,
                        _resolve_import_targets=False,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_file_imports", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-imports",
                include_schema_version=False,
            )
            payload["file"] = str(Path(file).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"File not found: {file}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-imports",
                include_schema_version=False,
            )
            payload["file"] = str(Path(file).expanduser())
            payload["error"] = _sanitized_tool_error("tg_file_imports", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_file_imports", exc)
        return _sanitized_tool_error_text("tg_file_imports", exc)


@_register_legacy_tool  # type: ignore
def tg_file_importers(
    file: str,
    path: str = ".",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    deadline: float | None = None,
) -> str:
    """
    Return the files that import a single FILE (the reverse of tg_file_imports).

    Prefilters candidate importers via the repo's import-alias graph, then re-parses and
    CONFIRMS each candidate against FILE before reporting it as an edge.

    Args:
        file: File to find importers of. Confined to the MCP server root (cwd, or
            TG_MCP_ROOT if set); a file that legitimately lives outside it must be copied in
            first (fail-closed, not a silent drop).
        path: Root to scan for importers.
        max_repo_files: Maximum repository files to scan before resolving importers.
        deadline: Optional wall-clock budget in seconds for the underlying repo scan. When
            exceeded, the scan stops and returns a flagged partial result instead of running
            unbounded.
    """
    # round-8 security (audit #95 gate): confine the secondary root param to the MCP root too
    # -- unconfined it is an arbitrary-directory-read primitive over the MCP protocol (the
    # design's proven example: `path` here resolved raw).
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-importers",
                include_schema_version=False,
            )
            payload["file"] = "[refused]"
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            return json.dumps(payload, indent=2)

        # round-7 security : confine file to the project root
        # (cwd) before any read, same class/rationale as tg_file_imports above.
        try:
            confined_file, file_identity = _confine_mcp_path(
                file, label="file", return_identity=True
            )
            file = str(confined_file)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-importers",
                include_schema_version=False,
            )
            payload["file"] = "[refused]"
            payload["path"] = path
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            return json.dumps(payload, indent=2)

        if deadline is not None and not is_positive_finite_deadline(deadline):
            return _invalid_deadline_response("file-importers", file=file, path=path)

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_file_target_payload(
                        path,
                        file,
                        lambda captured_file, scan_path: _self.build_file_importers(
                            captured_file,
                            scan_path,
                            max_repo_files=max_repo_files,
                            deadline_seconds=deadline,
                        ),
                        expected_path_identity=path_identity,
                        expected_file_identity=file_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_file_importers", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-importers",
                include_schema_version=False,
            )
            payload["file"] = str(Path(file).expanduser())
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"File not found: {file}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="file-importers",
                include_schema_version=False,
            )
            payload["file"] = str(Path(file).expanduser())
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_file_importers", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_file_importers", exc)
        return _sanitized_tool_error_text("tg_file_importers", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_blast_radius(
    symbol: str,
    path: str = ".",
    max_depth: int = 3,
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    deadline: float | None = None,
) -> str:
    """
    Return exact callers plus a transitive file/test blast radius for a symbol.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        max_depth: Maximum reverse-import depth to include.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
        deadline: Optional wall-clock budget in seconds for the underlying graph traversal.
            When exceeded, the scan stops and returns a flagged partial result instead of
            running unbounded.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        if deadline is not None and not is_positive_finite_deadline(deadline):
            return _invalid_deadline_response(
                "symbol-blast-radius",
                symbol=symbol,
                max_depth=max(0, int(max_depth)),
                path=path,
            )

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_blast_radius(
                            symbol,
                            scan_path,
                            max_depth=max_depth,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                            deadline_seconds=deadline,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_blast_radius", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # M11: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_blast_radius", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_blast_radius", exc)
        return _sanitized_tool_error_text("tg_symbol_blast_radius", exc)


@_register_legacy_tool  # type: ignore
def tg_symbol_blast_radius_render(
    symbol: str,
    path: str = ".",
    max_depth: int = 3,
    max_files: int = 3,
    max_sources: int = 5,
    max_symbols_per_file: int = 6,
    max_render_chars: int | None = None,
    optimize_context: bool = False,
    render_profile: str = "full",
    profile: bool = False,
    provider: str = "native",
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
) -> str:
    """
    Return a prompt-ready blast-radius bundle for a symbol.

    Args:
        symbol: Exact symbol name to resolve.
        path: File or directory to inventory.
        max_depth: Maximum reverse-import depth to include.
        max_files: Maximum files to include in the render bundle.
        max_sources: Maximum exact source blocks to include.
        max_symbols_per_file: Maximum summary symbols to include per file.
        max_render_chars: Maximum characters to emit in rendered_context.
        optimize_context: Strip blank lines and comment-only lines from rendered source blocks.
        render_profile: Render profile to use: full, compact, or llm.
        max_repo_files: Maximum repository files to scan before resolving the symbol.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, path_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
        except PathConfinementError as exc:
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius-render",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = "[refused]"
            payload["error"] = {"code": "invalid_input", "message": str(exc)}
            payload["incomplete"] = _PATH_REFUSAL_INCOMPLETE
            return json.dumps(payload, indent=2)

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    _snapshot_payload(
                        path,
                        lambda scan_path: _self.build_symbol_blast_radius_render(
                            symbol,
                            scan_path,
                            max_depth=max_depth,
                            max_files=max_files,
                            max_sources=max_sources,
                            max_symbols_per_file=max_symbols_per_file,
                            max_render_chars=max_render_chars,
                            optimize_context=optimize_context,
                            render_profile=render_profile,
                            profile=profile,
                            semantic_provider=provider,
                            max_repo_files=max_repo_files,
                        ),
                        expected_identity=path_identity,
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_symbol_blast_radius_render", exc)
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius-render",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = {
                "code": "invalid_input",
                "message": f"Path not found: {path}",
            }
            return json.dumps(payload, indent=2)
        except Exception as exc:  # M11: propagate as structured error, never a raw exception
            payload = _envelope_base(
                routing_backend="RepoMap",
                routing_reason="symbol-blast-radius-render",
                include_schema_version=False,
            )
            payload["symbol"] = symbol
            payload["max_depth"] = max(0, int(max_depth))
            payload["path"] = str(Path(path).expanduser())
            payload["error"] = _sanitized_tool_error("tg_symbol_blast_radius_render", exc)
            return json.dumps(payload, indent=2)
    except Exception as exc:
        _log_tool_exception("tg_symbol_blast_radius_render", exc)
        return _sanitized_tool_error_text("tg_symbol_blast_radius_render", exc)
