"""MCP built-in/inline ruleset scan tools."""

import json
import os
import sys
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import TYPE_CHECKING, cast

from tensor_grep.backends.ast_backend import normalize_ast_language
from tensor_grep.cli._index_lock import (
    WriteAuthorization,
    WriteAuthorizationError,
    write_authorizations,
)
from tensor_grep.cli.main import _build_rulesets_payload, _load_inline_rule_specs
from tensor_grep.cli.mcp_artifact_guard import _authorize_artifact_write_path
from tensor_grep.cli.mcp_path_errors import SnapshotAdmissionError
from tensor_grep.cli.mcp_rewrite_tools import _ruleset_scan_error, _sanitize_inline_rules_error
from tensor_grep.cli.mcp_ruleset_snapshot import (
    _ensure_ruleset_snapshot_scope_allowed,
    _RulesetSnapshotLimitError,
    _snapshot_ruleset_scope,
    snapshot_admission,
)
from tensor_grep.cli.mcp_server import (
    _MAX_INLINE_RULES,
    _MAX_INLINE_RULES_CHARS,
    PathConfinementError,
    _confine_mcp_path,
    _json_output_version,
    _log_tool_exception,
    _mcp_root,
    _mcp_scoped_path,
    _read_confined_mcp_path,
    _register_legacy_tool,
    _safe_exception_class_name,
)
from tensor_grep.cli.scan_guardrails import BroadScanRefusedError
from tensor_grep.core.pipeline import ConfigurationError


def _bound_json_object(raw: bytes, *, label: str) -> dict[str, object]:
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return payload


if TYPE_CHECKING:
    from tensor_grep.cli import mcp_server as _self
else:
    _self = sys.modules["tensor_grep.cli.mcp_server"]


@_register_legacy_tool  # type: ignore
def tg_rulesets() -> str:
    """Return metadata for built-in security and compliance rulesets."""
    try:
        return _self._inject_mcp_contract_fields(json.dumps(_build_rulesets_payload(), indent=2))
    except Exception as exc:
        _log_tool_exception("tg_rulesets", exc)
        return _self._inject_mcp_contract_fields(
            json.dumps(
                {
                    "version": _json_output_version(),
                    "error": {
                        "code": "internal_error",
                        "message": f"Rulesets lookup failed: {_safe_exception_class_name(exc)}",
                        "retryable": False,
                    },
                },
                indent=2,
            )
        )


@_register_legacy_tool  # type: ignore
def tg_ruleset_scan(
    ruleset: str | None = None,
    inline_rules: str | None = None,
    path: str = ".",
    language: str | None = None,
    glob: str | None = None,
    file_type: str | None = None,
    max_depth: int | None = None,
    allow_broad_generated_scan: bool = False,
    baseline_path: str | None = None,
    write_baseline: str | None = None,
    suppressions_path: str | None = None,
    write_suppressions: str | None = None,
    justification: str | None = None,
    include_evidence_snippets: bool = False,
    max_evidence_snippets_per_file: int = 1,
    max_evidence_snippet_chars: int = 120,
) -> str:
    """
    Execute a built-in or inline-YAML ast-grep ruleset scan and return structured findings.

    This tool is read-only by default. Some optional parameters write files to disk
    when supplied: ``write_baseline`` and ``write_suppressions`` create or overwrite
    the file at the given path. Leave them unset for a pure read-only scan.

    Exactly one of ``ruleset`` or ``inline_rules`` is required.

    Args:
        ruleset: Built-in ruleset name to execute. Mutually exclusive with ``inline_rules``.
        inline_rules: Inline ast-grep rule YAML (one or more `---`-separated documents,
            each with `id`/`rule.pattern`/optional `language`/`severity`/`message`) to
            execute WITHOUT a built-in pack or any file I/O -- mirrors the CLI's
            ``--inline-rules``. Mutually exclusive with ``ruleset``. Bounded to
            65536 characters and 100 rules to blunt a YAML anchor/alias expansion-bomb before it reaches the
            parser; fails closed (a structured ``invalid_input`` error, never a raw
            traceback) on invalid YAML or a language ast-grep does not support.
        path: Root path to scan; MCP ruleset scans accept a file or directory.
        language: Optional language override for the ruleset, or the default language
            for any inline rule that does not specify its own.
        glob: Optional include/exclude glob for bounded scans.
        file_type: Optional extension/type filter for bounded scans.
        max_depth: Optional traversal depth limit for broad roots.
        allow_broad_generated_scan: Explicit opt-in for broad temp/cache/system roots.
        baseline_path: Optional path to an existing baseline JSON file. Read-only:
            findings present in the baseline are marked as known so only new
            findings are reported. Confined to the scan root (``path``); a baseline that
            legitimately lives outside the scan root must be copied in first (fail-closed,
            not a silent drop).
        write_baseline: Optional path to write a fresh baseline JSON snapshot of the
            current findings. SIDE EFFECT: creates or overwrites this file on disk.
        suppressions_path: Optional path to an existing suppressions JSON file. Read-only:
            matching findings are suppressed from the reported results. Confined to the
            scan root (``path``) like ``baseline_path``.
        write_suppressions: Optional path to write a suppressions JSON file derived from
            the current findings. SIDE EFFECT: creates or overwrites this file on disk;
            requires ``justification``.
        justification: Reason recorded alongside ``write_suppressions`` entries.
            Required when ``write_suppressions`` is supplied.
        include_evidence_snippets: When true, include bounded source snippets as
            evidence for each finding.
        max_evidence_snippets_per_file: Maximum evidence snippets to emit per file
            (evidence cap). Defaults to 1.
        max_evidence_snippet_chars: Maximum characters per evidence snippet
            (evidence cap). Defaults to 120.

    Source files are scanned from a private snapshot. Snapshot creation is bounded to
    64 MiB per file, 128 MiB per scan, and 200,000 entries; exceeding a limit fails closed.
    """
    snapshot_owner: tempfile.TemporaryDirectory[str] | None = None
    snapshot_admission_context: AbstractContextManager[Callable[[], None]] | None = None
    retain_slot: Callable[[], None] | None = None
    source_path_map: dict[str, str] = {}
    try:
        try:
            # Confine the primary path before deriving any secondary scan/read/write anchor.
            confined_path, scan_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
            trusted_root = _mcp_root()
            original_scan_root = Path(os.path.abspath(Path(path).expanduser()))
            scan_root = original_scan_root
        except PathConfinementError as exc:
            return _ruleset_scan_error(
                str(exc),
                code="invalid_input",
                ruleset=ruleset,
                path="[refused]",
            )
        except ValueError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                f"Invalid path: {path}",
                code="invalid_input",
                ruleset=ruleset,
                path=path,
            )

        try:
            snapshot_admission_context = snapshot_admission()
            retain_slot = snapshot_admission_context.__enter__()
            snapshot_owner = tempfile.TemporaryDirectory(prefix="tensor-grep-mcp-scan-")
            snapshot_dir = Path(snapshot_owner.name).resolve()
            source_path_map, scope_is_dir = _snapshot_ruleset_scope(
                trusted_root,
                original_scan_root,
                snapshot_dir,
                expected_source_identity=scan_identity,
            )
            scan_path = snapshot_dir if scope_is_dir else snapshot_dir / original_scan_root.name
            _ensure_ruleset_snapshot_scope_allowed(
                original_scan_root,
                scan_path,
                glob=glob,
                file_type=file_type,
                max_depth=max_depth,
                allow_broad_generated_scan=allow_broad_generated_scan,
            )
            scan_root = scan_path
        except BroadScanRefusedError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "broad AST scan refused: root directory matches broad scan criteria. Pass --allow-broad-generated-scan to override.",
                code="broad_scan_refused",
                ruleset=ruleset,
                path=path,
            )
        except SnapshotAdmissionError as exc:
            snapshot_admission_context = None
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "MCP scan snapshot capacity is busy; retry after another scan completes.",
                code="resource_limit",
                retryable=True,
                ruleset=ruleset,
                path=path,
            )
        except _RulesetSnapshotLimitError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                str(exc),
                code="scan_limit",
                ruleset=ruleset,
                path=path,
            )
        except (OSError, ValueError) as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "Ruleset scan scope could not be safely snapshotted.",
                code="invalid_input",
                ruleset=ruleset,
                path=path,
            )

        # MCP exposes exactly one inline or named ruleset source; file/config sources are deferred.
        inline_source_count = sum(item is not None for item in (ruleset, inline_rules))
        if inline_source_count == 0:
            return _ruleset_scan_error(
                "Exactly one of ruleset or inline_rules is required.",
                code="invalid_input",
                ruleset=ruleset,
                path=path,
            )
        if inline_source_count > 1:
            return _ruleset_scan_error(
                "ruleset and inline_rules are mutually exclusive.",
                code="invalid_input",
                ruleset=ruleset,
                path=path,
            )

        if inline_rules is not None:
            # [SEC] bound BEFORE parsing -- see _MAX_INLINE_RULES_CHARS docstring.
            if len(inline_rules) > _MAX_INLINE_RULES_CHARS:
                return _ruleset_scan_error(
                    f"inline_rules exceeds the {_MAX_INLINE_RULES_CHARS}-character limit "
                    f"({len(inline_rules)} chars).",
                    code="invalid_input",
                    ruleset=ruleset,
                    path=path,
                )
            try:
                rules = _load_inline_rule_specs(inline_rules, default_language=language)
            except ValueError as exc:
                _log_tool_exception("tg_ruleset_scan", exc)
                return _ruleset_scan_error(
                    _sanitize_inline_rules_error(exc),
                    code="invalid_input",
                    ruleset=ruleset,
                    path=path,
                )
            if not rules:
                return _ruleset_scan_error(
                    "No valid inline rules were found.",
                    code="invalid_input",
                    ruleset=ruleset,
                    path=path,
                )
            # [SEC] bound the scan fan-out -- each rule is a separate ast-grep pass; see
            # _MAX_INLINE_RULES. Reject a rule COUNT the length cap alone would admit into a
            # multi-minute scan.
            if len(rules) > _MAX_INLINE_RULES:
                return _ruleset_scan_error(
                    f"inline_rules has {len(rules)} rules, exceeding the {_MAX_INLINE_RULES}-rule "
                    "limit (each rule is a separate scan pass). Use a named ruleset or split the scan.",
                    code="invalid_input",
                    ruleset=ruleset,
                    path=path,
                )
            try:
                inferred_language = (
                    normalize_ast_language(language) if language else str(rules[0]["language"])
                )
            except ValueError as exc:
                # [SEC] normalize_ast_language raises ValueError on an unsupported `language` override.
                # A rule carrying its OWN valid `language:` short-circuits the loader's guarded
                # default_language normalization (mcp_server.py:1986-1989), so an invalid top-level
                # `language=` override reaches here UNGUARDED -- a raw traceback on a valid-but-bogus
                # payload, violating the tool's fail-closed contract. (audit #95 Part-2 round-5 gate:
                # demonstrated with language="zzznotalang" + a rule that sets its own language.)
                _log_tool_exception("tg_ruleset_scan", exc)
                return _ruleset_scan_error(
                    f"Unsupported AST language {language}",
                    code="invalid_input",
                    ruleset=ruleset,
                    path=path,
                )
            project_cfg: dict[str, object] = {
                "config_path": "inline-rules",
                "root_dir": scan_root,
                "rule_dirs": [],
                "test_dirs": [],
                "language": inferred_language,
            }
            prepared_scope = None
            scan_ruleset_name: str | None = None
            scan_routing_reason = "ast-inline-rules-scan"
        else:
            from tensor_grep.cli.ruleset_scope import _prepare_builtin_ruleset_scan

            try:
                project_cfg, rules, prepared_scope = _prepare_builtin_ruleset_scan(
                    cast(str, ruleset),
                    language,
                    scan_paths=[str(scan_path)],
                    scan_globs=[glob] if glob else None,
                    scan_types=[file_type] if file_type else None,
                    scan_max_depth=max_depth,
                    allow_broad_generated_scan=allow_broad_generated_scan,
                )
            except BroadScanRefusedError as exc:
                _log_tool_exception("tg_ruleset_scan", exc)
                return _ruleset_scan_error(
                    "broad AST scan refused: root directory matches broad scan criteria. Pass --allow-broad-generated-scan to override.",
                    code="broad_scan_refused",
                    ruleset=ruleset,
                    path=path,
                )
            except ValueError as exc:
                _log_tool_exception("tg_ruleset_scan", exc)
                return _ruleset_scan_error(
                    f"Invalid ruleset: {ruleset}",
                    code="invalid_input",
                    ruleset=ruleset,
                    path=path,
                )
            scan_ruleset_name = str(project_cfg["name"])
            scan_routing_reason = "builtin-ruleset-scan"

        # Authorize writes and bind caller-named reads under the scan root before scanning.
        project_cfg["root_dir"] = scan_root
        write_auths: list[WriteAuthorization] = []
        baseline_bytes: bytes | None = None
        suppressions_bytes: bytes | None = None

        def scoped_artifact(candidate: str, label: str) -> str:
            return str(_mcp_scoped_path(candidate, trusted_root, original_scan_root, label=label))

        def read_artifact(candidate: str, label: str) -> tuple[Path, bytes]:
            return _read_confined_mcp_path(
                candidate,
                trusted_root,
                label=label,
                limit=16 * 1024 * 1024,
                scope=original_scan_root,
            )

        try:
            if write_baseline is not None:
                write_baseline = scoped_artifact(write_baseline, "write_baseline")
                resolved_baseline, auth = _authorize_artifact_write_path(
                    write_baseline,
                    trusted_root,
                    label="write_baseline",
                    allowed_kinds=frozenset({"ruleset-scan-baseline"}),
                )
                write_baseline = str(resolved_baseline)
                write_auths.append(auth)
            if write_suppressions is not None:
                write_suppressions = scoped_artifact(write_suppressions, "write_suppressions")
                resolved_suppressions, auth = _authorize_artifact_write_path(
                    write_suppressions,
                    trusted_root,
                    label="write_suppressions",
                    allowed_kinds=frozenset({"ruleset-scan-suppressions"}),
                )
                write_suppressions = str(resolved_suppressions)
                write_auths.append(auth)
            # Baseline and suppressions are data inputs, so consume their bound bytes below.
            if baseline_path is not None:
                confined_baseline, baseline_bytes = read_artifact(baseline_path, "baseline_path")
                baseline_path = str(confined_baseline)
            if suppressions_path is not None:
                confined_suppressions, suppressions_bytes = read_artifact(
                    suppressions_path, "suppressions_path"
                )
                suppressions_path = str(confined_suppressions)
        except FileNotFoundError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "unreadable scan path", code="invalid_input", ruleset=ruleset, path=path
            )
        except PathConfinementError as exc:
            return _ruleset_scan_error(str(exc), code="invalid_input", ruleset=ruleset, path=path)
        except ValueError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "Invalid scan path configuration", code="invalid_input", ruleset=ruleset, path=path
            )
        write_scope = write_authorizations(write_auths)
        try:
            with write_scope:
                payload = _self._run_ast_scan_payload(
                    project_cfg,
                    rules,
                    routing_reason=scan_routing_reason,
                    source_path_map=source_path_map,
                    prepared_scope=prepared_scope,
                    ruleset_name=scan_ruleset_name,
                    scan_globs=[glob] if glob else None,
                    scan_types=[file_type] if file_type else None,
                    scan_max_depth=max_depth,
                    allow_broad_generated_scan=allow_broad_generated_scan,
                    baseline_path=baseline_path,
                    baseline_payload=(
                        _bound_json_object(baseline_bytes, label="baseline_path")
                        if baseline_bytes is not None
                        else None
                    ),
                    write_baseline_path=write_baseline,
                    suppressions_path=suppressions_path,
                    suppressions_payload=(
                        _bound_json_object(suppressions_bytes, label="suppressions_path")
                        if suppressions_bytes is not None
                        else None
                    ),
                    write_suppressions_path=write_suppressions,
                    suppression_justification=justification,
                    include_evidence_snippets=include_evidence_snippets,
                    max_evidence_snippets_per_file=max_evidence_snippets_per_file,
                    max_evidence_snippet_chars=max_evidence_snippet_chars,
                )
        except WriteAuthorizationError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                write_scope.refusal_message(exc), code="invalid_input", ruleset=ruleset, path=path
            )
        except BroadScanRefusedError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "broad AST scan refused: root directory matches broad scan criteria. Pass --allow-broad-generated-scan to override.",
                code="broad_scan_refused",
                ruleset=ruleset,
                path=path,
            )
        except ValueError as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                _sanitize_inline_rules_error(exc),
                code="invalid_input",
                ruleset=ruleset,
                path=path,
            )
        except ConfigurationError as exc:
            # [SEC] ast-grep toolchain not available. ast-grep is NOT a declared dependency, so a
            # DEFAULT `pip install tensor-grep` has no ast-grep binary -- and on that install a trivial
            # one-line inline rule reaches _select_ast_backend_for_pattern, which raises
            # ConfigurationError (a RuntimeError, NOT a ValueError/BackendExecutionError). It was
            # escaping as a RAW TRACEBACK on the common default-install path. Surface it structured.
            # (audit #95 Part-2 round-4 gate; mirrors tg_ast_search's ConfigurationError handling.)
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "AST scan backend unavailable. Run 'tg doctor' or install ast extras.",
                code="unavailable",
                ruleset=ruleset,
                path=path,
            )
        except OSError as exc:
            # [SEC] a caller-supplied baseline_path/suppressions_path that is unreadable (a directory,
            # permission-denied, a race-deleted file) makes _load_ruleset_baseline/_load_ruleset_
            # suppressions' read_text raise OSError/PermissionError/IsADirectoryError (NOT a
            # ValueError) -- was a raw traceback. Fail closed. (audit #95 Part-2 round-4 gate.)
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "unreadable scan path",
                code="invalid_input",
                ruleset=ruleset,
                path=path,
            )
        except RuntimeError as exc:
            # [SEC] Backend Fail-Closed backstop: BackendExecutionError (e.g. ast-grep failing on an
            # over-long pattern, WinError 206) AND any OTHER runtime-fault sibling must be a structured
            # error, never a raw traceback. Broadened from a BackendExecutionError-only catch to the
            # whole RuntimeError class, mirroring the CLI twin's `except (ValueError, RuntimeError)`
            # (main.py). Logic bugs (KeyError/TypeError/AttributeError) are NOT RuntimeError and still
            # surface. (audit #95 Part-2 round-4 gate: BLOCK on the incomplete fault class.)
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                "scan backend failed",
                code="backend_error",
                ruleset=ruleset,
                path=path,
            )
        except Exception as exc:
            _log_tool_exception("tg_ruleset_scan", exc)
            return _ruleset_scan_error(
                f"Ruleset scan failed: {_safe_exception_class_name(exc)}",
                code="internal_error",
                ruleset=ruleset,
                path=path,
            )
        # M14: the scan success payload is assembled inline and crossed the wire un-stamped.
        return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))
    except Exception as exc:
        _log_tool_exception("tg_ruleset_scan", exc)
        return _ruleset_scan_error(
            f"Ruleset scan failed: {_safe_exception_class_name(exc)}",
            code="internal_error",
            ruleset=ruleset,
            path=".",
        )
    finally:
        cleanup_failed = False
        try:
            if snapshot_owner is not None:
                snapshot_owner.cleanup()
        except BaseException:
            cleanup_failed = True
            raise
        finally:
            if snapshot_admission_context is not None:
                if cleanup_failed and retain_slot is not None:
                    retain_slot()
                snapshot_admission_context.__exit__(None, None, None)
