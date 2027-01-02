"""Native AST rewrite and index-search subprocess helpers."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.cli import signal_cleanup
from tensor_grep.cli._index_lock import WriteAuthorization, file_identity
from tensor_grep.cli.apply_rollback import (
    checkpoint_ids,
    python_checkpoint_supported,
    roll_back_failed_apply,
)
from tensor_grep.cli.mcp_arg_validation import unsupported_ast_language_message
from tensor_grep.cli.mcp_artifact_guard import (
    _authorize_artifact_write_path as _authorize_artifact_write_path,
)
from tensor_grep.cli.mcp_primary_path import (
    _native_directory_identity as _native_directory_identity,
)
from tensor_grep.cli.mcp_primary_path import (
    _native_file_identity as _native_file_identity,
)
from tensor_grep.cli.mcp_primary_path import (
    _primary_apply_option_refusal as _primary_apply_option_refusal,
)
from tensor_grep.cli.mcp_primary_path import (
    _primary_path_authorization as _primary_path_authorization,
)
from tensor_grep.cli.mcp_primary_path import (
    _primary_path_authorization_json as _primary_path_authorization_json,
)
from tensor_grep.cli.mcp_primary_path import (
    _restore_primary_diff_paths as _restore_primary_diff_paths,
)
from tensor_grep.cli.mcp_primary_path import (
    _restore_primary_rewrite_paths as _restore_primary_rewrite_paths,
)
from tensor_grep.cli.mcp_rewrite_digest import (
    _compute_plan_digest as _compute_plan_digest,
)
from tensor_grep.cli.mcp_rewrite_digest import (
    _normalize_plan_digest_path as _normalize_plan_digest_path,
)
from tensor_grep.cli.mcp_rewrite_digest import (
    _plan_edit_site_signatures as _plan_edit_site_signatures,
)
from tensor_grep.cli.mcp_rewrite_digest import (
    _plan_match_count as _plan_match_count,
)
from tensor_grep.cli.mcp_rewrite_digest import (
    _stamp_plan_digest as _stamp_plan_digest,
)
from tensor_grep.cli.process_containment import ContainmentUnsupportedError
from tensor_grep.cli.runtime_paths import batch_override_error
from tensor_grep.io.confined import read_confined

if TYPE_CHECKING:
    from tensor_grep.cli import mcp_server as _self
else:
    _self = sys.modules["tensor_grep.cli.mcp_server"]

# Keep these late-bound re-exports compact so this split module stays reviewable.
from tensor_grep.cli.mcp_server import (  # noqa: I001
    _INDEX_ROUTING_BACKEND as _INDEX_ROUTING_BACKEND,
    _INDEX_ROUTING_REASON as _INDEX_ROUTING_REASON,
    _NATIVE_TG_REMEDIATION as _NATIVE_TG_REMEDIATION,
    _PLAN_DIGEST_VERSION as _PLAN_DIGEST_VERSION,
    _REWRITE_INTERNAL_ERROR_SIGNATURES as _REWRITE_INTERNAL_ERROR_SIGNATURES,
    _REWRITE_IO_ERROR_SIGNATURES as _REWRITE_IO_ERROR_SIGNATURES,
    _REWRITE_PATTERN_ERROR_SIGNATURES as _REWRITE_PATTERN_ERROR_SIGNATURES,
    _REWRITE_ROUTING_BACKEND as _REWRITE_ROUTING_BACKEND,
    _REWRITE_ROUTING_REASON as _REWRITE_ROUTING_REASON,
    _WINDOWS_VARIADIC_METAVAR_RE as _WINDOWS_VARIADIC_METAVAR_RE,
    PathConfinementError as PathConfinementError,
    _confine_write_path as _confine_write_path,
    _envelope_base as _envelope_base,
    _log_tool_exception as _log_tool_exception,
    _mcp_root as _mcp_root,
    _mcp_scoped_path as _mcp_scoped_path,
    _read_confined_mcp_path as _read_confined_mcp_path,
    _record_generated_audit_manifest as _record_generated_audit_manifest,
    _safe_exception_class_name as _safe_exception_class_name,
)

_MCP_AUDIT_MANIFEST_AUTH_ENV = "TG_MCP_AUDIT_MANIFEST_AUTHORIZATION"
_MCP_PRIMARY_PATH_AUTH_ENV = "TG_MCP_PRIMARY_PATH_AUTHORIZATION"
_MCP_AUTHORIZED_MANIFEST_MAX_BYTES = 256 * 1024 * 1024


def _manifest_authorization_json(authorization: WriteAuthorization) -> str:
    """Serialize the checked manifest object/parent identity for the native child.

    Existing manifests also carry a content digest.  Rust compares that digest through its
    retained no-follow handle, so a replacement between the Python check and child startup is
    refused even though OS file-identity representations differ across runtimes.
    """
    expected_sha256: str | None = None
    expected_file_identity: tuple[str, str] | None = None
    if authorization.identity is not None:
        path = Path(authorization.path)
        if file_identity(path) != authorization.identity:
            raise OSError("authorized audit manifest changed before native execution")
        if authorization.identity[2] > _MCP_AUTHORIZED_MANIFEST_MAX_BYTES:
            raise OSError("authorized audit manifest exceeds the native authorization limit")
        manifest_bytes = read_confined(
            path.parent,
            path,
            _MCP_AUTHORIZED_MANIFEST_MAX_BYTES,
            require_single_link=True,
        )
        if file_identity(path) != authorization.identity:
            raise OSError("authorized audit manifest changed before native execution")
        expected_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        expected_file_identity = _native_file_identity(
            path,
            authorization.identity,
            label="file",
        )

    ancestor = None
    if authorization.ancestor is not None:
        ancestor_path = Path(authorization.ancestor[0])
        ancestor = {
            "path": str(ancestor_path),
            "identity": list(
                _native_directory_identity(
                    ancestor_path,
                    authorization.ancestor[1],
                    label="ancestor",
                )
            ),
        }
    parent_identity = None
    if authorization.parent_identity is not None:
        parent_identity = list(
            _native_directory_identity(
                Path(authorization.path).parent,
                authorization.parent_identity,
                label="parent",
            )
        )
    return json.dumps(
        {
            "version": 2,
            "path": authorization.path,
            "expected_sha256": expected_sha256,
            "expected_file_identity": (
                list(expected_file_identity) if expected_file_identity is not None else None
            ),
            "parent_identity": parent_identity,
            "ancestor": ancestor,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _rewrite_envelope() -> dict[str, Any]:
    return _envelope_base(
        routing_backend=_REWRITE_ROUTING_BACKEND,
        routing_reason=_REWRITE_ROUTING_REASON,
    )


def _rewrite_error_payload(
    message: str,
    *,
    code: str,
    details: list[dict[str, str]] | None = None,
    retryable: bool | None = None,
) -> dict[str, Any]:
    payload = _rewrite_envelope()
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    if retryable is None and code == "internal_error":
        retryable = False
    if retryable is not None:
        error["retryable"] = retryable
    payload["error"] = error
    payload["incomplete"] = {"status": True, "cause": "error", "budget_remediable": False}
    return payload


def _rewrite_error(message: str, *, code: str, retryable: bool | None = None) -> str:
    return _self._inject_mcp_contract_fields(
        json.dumps(
            _rewrite_error_payload(message, code=code, retryable=retryable),
            indent=2,
        )
    )


_APPLY_STARTED_HINT = (
    'Files may already have been modified; check them and run tg_rewrite(action="plan") '
    "again before applying."
)


def _started_apply_error(message: str, *, code: str) -> str:
    """Every error from an apply that started: it may have written, however it ended."""
    message = f"{message.rstrip('.')}. {_APPLY_STARTED_HINT}"
    return _rewrite_error(message, code=code, retryable=False)


def _mcp_validation_commands_allowed() -> bool:
    """Whether lint_cmd/test_cmd may run over the MCP surface.

    These parameters execute a free-form shell command (sh -c / cmd /C) in the
    native apply path. Over the MCP trust boundary the tool arguments can be
    steered by untrusted repo content / prompt injection, so this shell-exec
    capability ships default-OFF (Enablement Discipline) and must be explicitly
    enabled by the operator via TG_MCP_ALLOW_VALIDATION_COMMANDS.
    """
    value = os.environ.get("TG_MCP_ALLOW_VALIDATION_COMMANDS", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _classify_native_rewrite_failure(
    stderr: str | BaseException,
    *,
    returncode: int,
) -> tuple[str, bool]:
    """Map a native rewrite failure to a (code, retryable) pair.

    - ``pattern_error``: the request itself is malformed (bad pattern, bad
      replacement, unsupported language). Not retryable without changing input.
    - ``io_error``: filesystem/permission failure. Retryable once the
      environment is fixed; caller should not rewrite the pattern.
    - ``native_internal_error``: the native engine crashed/panicked. Retryable;
      pattern is likely valid.
    - ``invalid_input``: preserved historical fallback for unrecognized
      non-zero exits (treated as a request problem, not retryable).

    These pairs describe plan and diff runs. A started apply is never retryable, whatever
    the code, because it may have written (see ``_started_apply_error``).
    """
    haystack = str(stderr).casefold()
    if any(token in haystack for token in _REWRITE_INTERNAL_ERROR_SIGNATURES):
        return "native_internal_error", True
    if any(token in haystack for token in _REWRITE_IO_ERROR_SIGNATURES):
        return "io_error", True
    if any(token in haystack for token in _REWRITE_PATTERN_ERROR_SIGNATURES):
        return "pattern_error", False
    return "invalid_input", False


def _native_unavailable_error(
    *,
    tool: str,
    payload: dict[str, Any],
    message: str | None = None,
) -> str:
    unavailable_payload = dict(payload)
    unavailable_payload["routing_reason"] = "native-tg-unavailable"
    unavailable_payload["tool"] = tool
    unavailable_payload["error"] = {
        "code": "unavailable",
        "message": batch_override_error()
        or message
        or f"{tool} requires a standalone native tg binary.",
        "remediation": _NATIVE_TG_REMEDIATION,
    }
    return json.dumps(unavailable_payload, indent=2)


def _resolve_native_tg_binary_for_mcp() -> tuple[Path | None, str | None]:
    try:
        return _self.resolve_native_tg_binary(), None
    except FileNotFoundError as exc:
        _log_tool_exception("resolve_native_tg_binary", exc)
        reason = batch_override_error()
        return None, reason or f"Native binary not found: {_safe_exception_class_name(exc)}"
    except Exception as exc:
        _log_tool_exception("resolve_native_tg_binary", exc)
        return None, f"Native binary resolution failed: {_safe_exception_class_name(exc)}"


_ALLOWED_POLICY_FIELDS = {
    "$",
    "version",
    "lint_cmd",
    "test_cmd",
    "ruleset_scan",
    "ruleset_scan.enabled",
    "ruleset_scan.pack",
    "ruleset_scan.language",
    "ruleset_scan.baseline",
    "on_failure",
    "timeout",
}


def _sanitize_policy_validation_details(details: object) -> list[dict[str, str]]:
    """Sanitize PolicyValidationError details to prevent path or secret leaks on MCP wire."""
    if not isinstance(details, list):
        return []
    sanitized: list[dict[str, str]] = []
    for item in details:
        if not isinstance(item, dict):
            continue
        field = str(item.get("field", ""))
        safe_field = field if field in _ALLOWED_POLICY_FIELDS else "policy"
        raw_msg = str(item.get("message", ""))

        if raw_msg.startswith("cannot be split into arguments: "):
            safe_msg = f"{safe_field} {raw_msg}"  # the parser's fixed texts: no path, no value
        elif "is required" in raw_msg:
            safe_msg = f"{safe_field} is required"
        elif "must be a boolean" in raw_msg:
            safe_msg = f"{safe_field} must be a boolean"
        elif "must be a string" in raw_msg:
            safe_msg = f"{safe_field} must be a string or null"
        elif "must not be empty" in raw_msg:
            safe_msg = f"{safe_field} must not be empty"
        elif "must be a positive integer" in raw_msg:
            safe_msg = f"{safe_field} must be a positive integer"
        elif "must be valid JSON" in raw_msg:
            safe_msg = f"{safe_field} must be valid JSON"
        elif "must be a JSON object" in raw_msg or "must be an object" in raw_msg:
            safe_msg = f"{safe_field} must be a JSON object"
        elif "must equal 1" in raw_msg:
            safe_msg = f"{safe_field} must equal 1"
        elif "must be one of" in raw_msg:
            safe_msg = f"{safe_field} must be one of rollback, warn, or fail"
        elif "must be provided when enabled" in raw_msg:
            safe_msg = f"{safe_field} must be provided when enabled"
        elif "within the policy directory" in raw_msg:
            safe_msg = f"{safe_field} path must be within the policy directory"
        elif "does not exist" in raw_msg:
            safe_msg = f"{safe_field} path does not exist"
        else:
            safe_msg = f"Invalid {safe_field} specification"

        sanitized.append({"field": safe_field, "message": safe_msg})
    return sanitized


def _sanitize_inline_rules_error(exc: BaseException) -> str:
    """Sanitize inline rules loading exceptions for safe MCP wire transmission (SEC-007)."""
    raw_msg = str(exc)
    if "Unsupported AST language" in raw_msg:
        prefix = "Unsupported AST language "
        part = raw_msg.split(prefix, 1)[1]
        lang = part.split(".")[0].split()[0].strip()
        return f"Unsupported AST language {lang}"
    if "Invalid inline rules YAML" in raw_msg:
        return "Invalid inline rules YAML"
    if "Inline rules YAML must contain mapping documents" in raw_msg:
        return "Inline rules YAML must contain mapping documents."
    if "justification" in raw_msg:
        return "--write-suppressions requires a non-empty --justification value."
    return "Invalid inline rules specification"


def _coded_error(message: str, code: str) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if code == "internal_error":
        error["retryable"] = False
    return error


def _audit_manifest_error(message: str, *, code: str) -> str:
    payload = _envelope_base(
        routing_backend="AuditManifest",
        routing_reason="audit-manifest-verify",
    )
    payload["error"] = _coded_error(message, code)
    return json.dumps(payload, indent=2)


def _audit_history_error(message: str, *, code: str) -> str:
    payload = _envelope_base(
        routing_backend="AuditManifest",
        routing_reason="audit-manifest-history",
    )
    payload["error"] = _coded_error(message, code)
    return json.dumps(payload, indent=2)


def _audit_diff_error(message: str, *, code: str) -> str:
    payload = _envelope_base(
        routing_backend="AuditManifest",
        routing_reason="audit-manifest-diff",
    )
    payload["error"] = _coded_error(message, code)
    return json.dumps(payload, indent=2)


def _review_bundle_error(message: str, *, code: str, routing_reason: str) -> str:
    payload = _envelope_base(
        routing_backend="AuditManifest",
        routing_reason=routing_reason,
        include_schema_version=False,
    )
    payload["error"] = _coded_error(message, code)
    return json.dumps(payload, indent=2)


def _ruleset_scan_error(
    message: str,
    *,
    code: str,
    ruleset: str | None,
    path: str,
    retryable: bool = False,
) -> str:
    payload = _envelope_base(
        routing_backend="AstBackend",
        routing_reason="builtin-ruleset-scan",
        include_schema_version=False,
    )
    payload["ruleset"] = ruleset
    payload["path"] = str(Path(path).expanduser())
    payload["error"] = {"code": code, "message": message, "retryable": retryable}
    payload["incomplete"] = {
        "status": True,
        "cause": "error",
        "budget_remediable": False,
    }
    return json.dumps(payload, indent=2)


def _index_search_envelope() -> dict[str, Any]:
    return _envelope_base(
        routing_backend=_INDEX_ROUTING_BACKEND,
        routing_reason=_INDEX_ROUTING_REASON,
        include_schema_version=False,
    )


def _index_search_error(message: str, *, code: str, pattern: str, path: str) -> str:
    payload = _index_search_envelope()
    payload["query"] = pattern
    payload["path"] = path
    payload["error"] = {"code": code, "message": message}
    return json.dumps(payload, indent=2)


def _embedded_rewrite_available() -> bool:
    try:
        from tensor_grep.rust_core import ast_rewrite_apply_json, ast_rewrite_plan_json
    except Exception:
        return False
    return callable(ast_rewrite_apply_json) and callable(ast_rewrite_plan_json)


def _normalize_rewrite_json_payload(payload: object) -> str:
    if not isinstance(payload, dict):
        return _rewrite_error("Rewrite command returned non-object JSON.", code="invalid_output")
    normalized = dict(payload)
    for key, value in _rewrite_envelope().items():
        normalized.setdefault(key, value)
    return json.dumps(normalized, indent=2)


def _plan_drift_detail(
    *,
    expected_plan_digest: str | None,
    actual_plan_digest: str | None,
    expected_match_count: int | None,
    actual_match_count: int | None,
    reason: str,
) -> list[dict[str, str]]:
    detail: dict[str, str] = {"reason": reason}
    if expected_plan_digest is not None:
        detail["expected_plan_digest"] = expected_plan_digest
    if actual_plan_digest is not None:
        detail["actual_plan_digest"] = actual_plan_digest
    if expected_match_count is not None:
        detail["expected_match_count"] = str(expected_match_count)
    if actual_match_count is not None:
        detail["actual_match_count"] = str(actual_match_count)
    return [detail]


def _extract_rewrite_error_message(
    stderr: str,
    fallback: str,
    *,
    code: str | None = None,
) -> str:
    if stderr:
        sys.stderr.write(f"[mcp] native rewrite stderr: {stderr}\n")
        sys.stderr.flush()
    if code is None and stderr:
        code, _ = _classify_native_rewrite_failure(stderr, returncode=1)
    if code == "pattern_error":
        return "Invalid rewrite pattern or syntax."
    if code == "io_error":
        return "Filesystem I/O or permission error during rewrite."
    if code == "native_internal_error":
        return "Native rewrite engine internal error."
    if code == "invalid_input":
        return "Invalid rewrite input or options."
    return fallback


def _validate_rewrite_inputs(
    pattern: str,
    lang: str,
    path: str,
    *,
    primary_authorized: bool = False,
) -> str | None:
    if not pattern.strip():
        return "Pattern must not be empty."
    if not lang.strip():
        return "Language must not be empty."
    lang_error = unsupported_ast_language_message(lang)
    if lang_error is not None:
        return lang_error
    from tensor_grep.backends.ast_backend import is_native_ast_language, normalize_ast_language

    try:
        normalized = normalize_ast_language(lang)
    except ValueError:
        return unsupported_ast_language_message(lang)
    if not is_native_ast_language(normalized):
        return f"Unsupported language: {normalized}"
    if not path.strip():
        return "Path must not be empty."
    if not primary_authorized and not Path(path).expanduser().exists():
        return f"Path not found: {path}"
    return None


def _restore_variadic_metavar_escaping(value: str) -> str:
    return _WINDOWS_VARIADIC_METAVAR_RE.sub(r"$$$\1", value)


def _build_rewrite_command(
    *,
    pattern: str,
    replacement: str,
    lang: str,
    path: str,
    mode: str,
    native_binary: str | Path,
    verify: bool = False,
    checkpoint: bool = False,
    audit_manifest: str | None = None,
    audit_signing_key: str | None = None,
    lint_cmd: str | None = None,
    test_cmd: str | None = None,
) -> list[str]:
    binary_str = str(native_binary)
    command = [
        binary_str,
        "run",
        "--lang",
        lang,
        "--rewrite",
        replacement,
    ]

    if mode == "plan":
        command.append("--json")
    elif mode == "apply":
        command.append("--apply")
        if verify:
            command.append("--verify")
        if checkpoint:
            command.append("--checkpoint")
        if audit_manifest:
            command.extend(["--audit-manifest", audit_manifest])
        if audit_signing_key:
            command.extend(["--audit-signing-key", audit_signing_key])
        if lint_cmd:
            command.extend(["--lint-cmd", lint_cmd])
        if test_cmd:
            command.extend(["--test-cmd", test_cmd])
        command.append("--json")
    elif mode == "diff":
        command.append("--diff")
    else:
        raise ValueError(f"Unsupported rewrite mode: {mode}")

    # round-3 security: end options before the user-controlled positionals so a pattern
    # beginning with `-` cannot be parsed by the native binary as a flag (argv injection).
    command.extend(["--", pattern, path])
    return command


def _build_index_search_command(*, pattern: str, path: str, native_binary: str | Path) -> list[str]:
    binary_str = str(native_binary)
    return [
        binary_str,
        "search",
        "--index",
        "--json",
        # round-3 security: end options before the user-controlled positionals so a pattern
        # beginning with `-` cannot be parsed by the native binary as a flag (argv injection).
        "--",
        pattern,
        path,
    ]


def _run_rewrite_subprocess(
    command: list[str],
    *,
    stdout_is_diagnostic: bool = False,
    write_authorization: WriteAuthorization | None = None,
    primary_authorization: dict[str, Any] | None = None,
    trusted_local_apply: bool = False,
    applying: bool | None = None,
) -> subprocess.CompletedProcess[str]:
    import sys

    from tensor_grep.cli.frontdoor_hops import FrontdoorHopLimitError, next_hop_env
    from tensor_grep.cli.process_containment import run_contained_command
    from tensor_grep.cli.subprocess_policy import (
        configured_subprocess_timeout_seconds,
        decode_diagnostic_output,
        decode_protocol_output,
    )

    try:
        env = next_hop_env()
    except FrontdoorHopLimitError as exc:
        # Constant text: the MCP wire never echoes exception formatting (SEC-007); callers map
        # OSError to a sanitized `execution_failed` envelope.
        raise OSError("TG_FRONTDOOR_HOPS limit reached; native tg not spawned") from exc
    env["TG_SIDECAR_PYTHON"] = sys.executable
    # Never inherit a caller-forged authorization.  Only the guard result for this request may
    # cross the process boundary.
    env.pop(_MCP_AUDIT_MANIFEST_AUTH_ENV, None)
    env.pop(_MCP_PRIMARY_PATH_AUTH_ENV, None)
    if write_authorization is not None:
        env[_MCP_AUDIT_MANIFEST_AUTH_ENV] = _manifest_authorization_json(write_authorization)
    if primary_authorization is not None:
        env[_MCP_PRIMARY_PATH_AUTH_ENV] = _primary_path_authorization_json(primary_authorization)
    try:
        completed = run_contained_command(
            command,
            timeout=configured_subprocess_timeout_seconds(
                env_var="TG_MCP_REWRITE_TIMEOUT_SECONDS",
                default=600.0,
            ),
            check=False,
            env=env,
            # Full tree: no descendant may write after we give up. A trusted local apply without
            # validation commands runs only tg's own steps, like native `tg run --apply`.
            require_full_tree=not trusted_local_apply
            and (
                write_authorization is not None
                or ("--apply" in command if applying is None else applying)
                or "--index" in command
            ),
            decode_output=False,
        )
    except (subprocess.TimeoutExpired, RuntimeError) as exc:  # both mean the child had started
        raise ChildProcessError("MCP rewrite subprocess exceeded its deadline or cleanup") from exc
    stderr = decode_diagnostic_output(completed.stderr)
    if stdout_is_diagnostic:
        stdout = decode_diagnostic_output(completed.stdout)
    else:
        try:
            stdout = decode_protocol_output(completed.stdout)
        except UnicodeDecodeError:
            if completed.returncode == 0:
                raise
            # On failed invocations, preserve the return code and human diagnostic. The caller's
            # established error classifier owns this path; malformed unused stdout must not mask it.
            stdout = ""
    return subprocess.CompletedProcess(
        completed.args,
        completed.returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _execute_rewrite_json_command(
    command: list[str],
    write_authorization: WriteAuthorization | None = None,
    primary_authorization: dict[str, Any] | None = None,
    *,
    trusted_local_apply: bool = False,
    applying: bool = False,
) -> str:

    def unusable(message: str) -> str:
        if applying:
            return _started_apply_error(message, code="invalid_output")
        return _rewrite_error(message, code="invalid_output")

    try:
        completed = _self._run_rewrite_subprocess(
            command,
            write_authorization=write_authorization,
            primary_authorization=primary_authorization,
            trusted_local_apply=trusted_local_apply,
            applying=applying,
        )
    except FileNotFoundError as exc:
        _log_tool_exception("rewrite_subprocess", exc)
        return _rewrite_error(
            "Rewrite command binary not found.", code="unavailable", retryable=True
        )
    except ContainmentUnsupportedError as exc:
        _log_tool_exception("rewrite_subprocess", exc)
        return _rewrite_error(
            "Rewrite command not started: durable process-tree containment is unavailable on "
            "this platform, so retrying cannot succeed; the native `tg run --apply` works here.",
            code="execution_failed",
            retryable=False,
        )
    except OSError as exc:
        _log_tool_exception("rewrite_subprocess", exc)
        message = f"Failed to execute rewrite command: {_safe_exception_class_name(exc)}"
        if applying and isinstance(exc, ChildProcessError):
            return _started_apply_error(message, code="execution_failed")
        return _rewrite_error(message, code="execution_failed", retryable=True)
    except UnicodeDecodeError as exc:
        _log_tool_exception("rewrite_subprocess_utf8", exc)
        return unusable("Rewrite command produced invalid UTF-8 JSON output.")

    if completed.returncode != 0:
        stderr = completed.stderr or ""
        code, retryable = _classify_native_rewrite_failure(
            stderr,
            returncode=completed.returncode,
        )
        fallback = f"Rewrite command failed with exit code {completed.returncode}."
        message = _extract_rewrite_error_message(stderr, fallback, code=code)
        if applying:
            # An unrecognized exit may be a failed post-write check: do not blame the input.
            message = fallback if code == "invalid_input" else message
            return _started_apply_error(message, code=code)
        return _rewrite_error(message, code=code, retryable=retryable)

    stdout = (completed.stdout or "").strip()
    if not stdout:
        return unusable("Rewrite command produced no JSON output.")

    try:  # deep nesting can exhaust the stack in any of these steps, not only the parse
        payload = json.loads(stdout)
        if not isinstance(payload, dict):
            return unusable("Rewrite command returned non-object JSON.")
        if applying and isinstance(error := payload.get("error"), dict):
            error["message"] = f"{error.get('message', '')} {_APPLY_STARTED_HINT}".lstrip()
            error["retryable"] = False
        if primary_authorization is not None:
            payload = json.loads(
                _restore_primary_rewrite_paths(json.dumps(payload), primary_authorization)
            )
        _record_generated_audit_manifest(payload)
        return _normalize_rewrite_json_payload(payload)
    except (json.JSONDecodeError, RecursionError) as exc:
        _log_tool_exception("rewrite_subprocess_json", exc)
        return unusable("Rewrite command produced invalid JSON output.")


def _execute_embedded_rewrite_json(
    *,
    pattern: str,
    replacement: str,
    lang: str,
    path: str,
    mode: str,
) -> str:
    try:
        from tensor_grep.rust_core import ast_rewrite_apply_json, ast_rewrite_plan_json
    except Exception as exc:
        _log_tool_exception("embedded_rewrite_import", exc)
        return _rewrite_error(
            f"Embedded native rewrite support unavailable: {_safe_exception_class_name(exc)}",
            code="unavailable",
            retryable=True,
        )

    try:
        if mode == "plan":
            stdout = ast_rewrite_plan_json(pattern, replacement, lang, path)
        elif mode == "apply":
            stdout = ast_rewrite_apply_json(pattern, replacement, lang, path)
        else:
            return _rewrite_error(
                f"Embedded native rewrite mode is unsupported: {mode}",
                code="unavailable",
                retryable=True,
            )
    except Exception as exc:
        # audit A2: classify the embedded engine exception so callers can tell a
        # malformed pattern (not retryable) from an IO/internal failure (retryable).
        _log_tool_exception("embedded_rewrite_execution", exc)
        code, retryable = _classify_native_rewrite_failure(exc, returncode=1)
        message = f"Embedded rewrite {mode} failed: {_safe_exception_class_name(exc)}"
        if mode == "apply":
            return _started_apply_error(message, code=code)
        return _rewrite_error(message, code=code, retryable=retryable)

    try:
        payload = json.loads(stdout)
        _record_generated_audit_manifest(payload)
        return _normalize_rewrite_json_payload(payload)
    except (json.JSONDecodeError, RecursionError) as exc:
        _log_tool_exception("embedded_rewrite_json", exc)
        message = "Embedded rewrite command produced invalid JSON output."
        if mode == "apply":
            return _started_apply_error(message, code="invalid_output")
        return _rewrite_error(message, code="invalid_output")


def _normalize_apply_result_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """M12: inject applied_edits and normalize checkpoint timestamp/id format.

    The native Rust engine stores created_at as a Unix epoch seconds string and
    checkpoint_id as ckpt-{epoch}-{hex}, while the Python checkpoint_store uses
    ISO-8601 for created_at and ckpt-{datetime}-{hex}.  Normalize the native format
    here so all tg_rewrite_apply callers see a consistent envelope regardless of
    which code-path created the checkpoint.
    """
    from datetime import UTC, datetime

    # M12 part 1: inject top-level applied_edits count.
    if "applied_edits" not in payload:
        edits = payload.get("edits")
        if isinstance(edits, list):
            payload["applied_edits"] = len(edits)
        else:
            total = payload.get("total_edits")
            if isinstance(total, int) and not isinstance(total, bool):
                payload["applied_edits"] = total
            else:
                plan = payload.get("plan")
                plan_edits = plan.get("edits") if isinstance(plan, dict) else None
                payload["applied_edits"] = len(plan_edits) if isinstance(plan_edits, list) else 0

    # M12 part 2: normalize checkpoint created_at to ISO-8601 while preserving
    # checkpoint_id verbatim so callers can pass it back to rollback/undo.
    ckpt = payload.get("checkpoint")
    if isinstance(ckpt, dict):
        created_at = ckpt.get("created_at")
        # Detect epoch string: all digits, 8-12 chars (covers seconds since 1970 for years
        # 2001-2286).
        if (
            isinstance(created_at, str)
            and created_at.strip().isdigit()
            and 8 <= len(created_at.strip()) <= 12
        ):
            epoch_s = int(created_at.strip())
            ckpt["created_at"] = datetime.fromtimestamp(epoch_s, tz=UTC).isoformat()

    return payload


def _produce_rewrite_plan_json(
    *,
    pattern: str,
    replacement: str,
    lang: str,
    path: str,
    primary_authorization: dict[str, Any] | None = None,
) -> str:
    """Run a rewrite plan and return its raw (un-stamped) JSON string.

    Shared by ``execute_rewrite_plan_json`` (which stamps the plan digest) and the
    apply-side drift check (audit A1), so both observe identical plan semantics.
    Inputs must already be validated and metavar-unescaped by the caller.
    """
    native_tg, _native_error = _self._resolve_native_tg_binary_for_mcp()
    if native_tg is None:
        if primary_authorization is not None:
            return _native_unavailable_error(
                tool="tg_rewrite_plan",
                payload=_rewrite_envelope(),
                message="tg_rewrite_plan requires native path authorization for MCP-scoped paths.",
            )
        if not _self._embedded_rewrite_available():
            return _native_unavailable_error(
                tool="tg_rewrite_plan",
                payload=_rewrite_envelope(),
                message=(
                    "tg_rewrite_plan requires a standalone native tg binary "
                    "or embedded native rewrite support."
                ),
            )
        return _self._execute_embedded_rewrite_json(
            pattern=pattern,
            replacement=replacement,
            lang=lang,
            path=path,
            mode="plan",
        )
    command = _build_rewrite_command(
        pattern=pattern,
        replacement=replacement,
        lang=lang,
        path=path,
        mode="plan",
        native_binary=native_tg,
    )
    return _execute_rewrite_json_command(command, primary_authorization=primary_authorization)


def execute_rewrite_plan_json(
    *,
    pattern: str,
    replacement: str,
    lang: str,
    path: str = ".",
    primary_authorization: dict[str, Any] | None = None,
) -> tuple[str, int]:
    try:
        validation_error = _self._validate_rewrite_inputs(
            pattern,
            lang,
            path,
            primary_authorized=primary_authorization is not None,
        )
        if validation_error:
            exit_code = 2 if validation_error.startswith("Unsupported language:") else 1
            return _rewrite_error(validation_error, code="invalid_input"), exit_code
        pattern = _restore_variadic_metavar_escaping(pattern)
        replacement = _restore_variadic_metavar_escaping(replacement)

        rewrite_json = _self._produce_rewrite_plan_json(
            pattern=pattern,
            replacement=replacement,
            lang=lang,
            path=path,
            primary_authorization=primary_authorization,
        )

        rewrite_payload = json.loads(rewrite_json)
        if rewrite_payload.get("error"):
            return rewrite_json, 1
        # audit A1: stamp a stable plan_digest so callers can pin this preview and pass
        # it back to tg_rewrite_apply as expected_plan_digest for an apply-iff-unchanged
        # edit loop.
        return _stamp_plan_digest(rewrite_json), 0
    except Exception as exc:
        _log_tool_exception("execute_rewrite_plan_json", exc)
        return (
            _rewrite_error(
                f"Rewrite plan failed: {_safe_exception_class_name(exc)}",
                code="internal_error",
            ),
            1,
        )


def _check_apply_plan_drift(
    *,
    pattern: str,
    replacement: str,
    lang: str,
    path: str,
    expected_plan_digest: str | None,
    expected_match_count: int | None,
    primary_authorization: dict[str, Any] | None = None,
) -> str | None:
    """Return a ``plan_drift`` error JSON when the live plan diverges, else None.

    Re-plans against the current tree and compares the freshly computed digest /
    match count to the caller-supplied expectations. Inputs must already be
    validated and metavar-unescaped. No files are written by this check.
    """
    plan_json = _self._produce_rewrite_plan_json(
        pattern=pattern,
        replacement=replacement,
        lang=lang,
        path=path,
        primary_authorization=primary_authorization,
    )
    try:
        plan_payload = json.loads(plan_json)
    except json.JSONDecodeError:
        plan_payload = None

    if not isinstance(plan_payload, dict) or plan_payload.get("error"):
        # Could not produce a comparable plan, so we cannot confirm the tree still
        # matches what was reviewed. Refuse rather than apply blindly.
        return json.dumps(
            _rewrite_error_payload(
                "Could not recompute the rewrite plan to verify expected_plan_digest; "
                "refusing to apply.",
                code="plan_drift",
                details=_plan_drift_detail(
                    expected_plan_digest=expected_plan_digest,
                    actual_plan_digest=None,
                    expected_match_count=expected_match_count,
                    actual_match_count=None,
                    reason="plan_unavailable",
                ),
                retryable=True,
            ),
            indent=2,
        )

    actual_plan_digest = _compute_plan_digest(plan_payload)
    actual_match_count = _plan_match_count(plan_payload)

    if expected_match_count is not None and actual_match_count != expected_match_count:
        return json.dumps(
            _rewrite_error_payload(
                "Rewrite plan drifted: expected_match_count no longer matches the "
                "current tree; refusing to apply.",
                code="plan_drift",
                details=_plan_drift_detail(
                    expected_plan_digest=expected_plan_digest,
                    actual_plan_digest=actual_plan_digest,
                    expected_match_count=expected_match_count,
                    actual_match_count=actual_match_count,
                    reason="match_count_mismatch",
                ),
                retryable=False,
            ),
            indent=2,
        )

    if expected_plan_digest is not None and actual_plan_digest != expected_plan_digest:
        return json.dumps(
            _rewrite_error_payload(
                "Rewrite plan drifted: expected_plan_digest no longer matches the "
                "current tree; refusing to apply.",
                code="plan_drift",
                details=_plan_drift_detail(
                    expected_plan_digest=expected_plan_digest,
                    actual_plan_digest=actual_plan_digest,
                    expected_match_count=expected_match_count,
                    actual_match_count=actual_match_count,
                    reason="digest_mismatch",
                ),
                retryable=False,
            ),
            indent=2,
        )

    return None


def execute_rewrite_apply_json(
    *,
    pattern: str,
    replacement: str,
    lang: str,
    path: str = ".",
    verify: bool = False,
    checkpoint: bool = False,
    audit_manifest: str | None = None,
    audit_signing_key: str | None = None,
    lint_cmd: str | None = None,
    test_cmd: str | None = None,
    policy: str | None = None,
    expected_plan_digest: str | None = None,
    expected_match_count: int | None = None,
    allow_validation_commands: bool = False,
    primary_authorization: dict[str, Any] | None = None,
    trusted_local_cli: bool = False,
) -> tuple[str, int]:
    from tensor_grep.cli.apply_policy import (
        PolicyCommandsNotAllowedError,
        PolicyValidationError,
        _decode_json_object,
        evaluate_apply_policy,
        load_apply_policy,
    )

    validation_error = _self._validate_rewrite_inputs(
        pattern,
        lang,
        path,
        primary_authorized=primary_authorization is not None,
    )
    if validation_error:
        return _rewrite_error(validation_error, code="invalid_input"), 1
    pattern = _restore_variadic_metavar_escaping(pattern)
    replacement = _restore_variadic_metavar_escaping(replacement)

    primary_option_error = (
        _primary_apply_option_refusal(checkpoint=checkpoint, lint_cmd=lint_cmd, test_cmd=test_cmd)
        if primary_authorization is not None
        else None
    )
    if primary_option_error is not None:
        return (
            _rewrite_error(
                primary_option_error,
                code="unsupported_option",
                retryable=False,
            ),
            1,
        )

    # Validate the named destination before checkpoint creation or native execution.  The exact
    # authorization is serialized into the native child's environment and consumed by its
    # retained-handle writer; a Python-only write scope cannot bind a separate process.
    manifest_auth: WriteAuthorization | None = None
    if audit_manifest is not None:
        try:
            resolved_manifest, manifest_auth = _authorize_artifact_write_path(
                audit_manifest,
                _mcp_root(),
                label="audit_manifest",
                allowed_kinds=frozenset({"rewrite-audit-manifest"}),
            )
            audit_manifest = str(resolved_manifest)
        except PathConfinementError as exc:
            return _rewrite_error(str(exc), code="invalid_input"), 1
        except ValueError as exc:
            _log_tool_exception("execute_rewrite_apply_json", exc)
            return _rewrite_error("Invalid audit_manifest path", code="invalid_input"), 1

    # round-5 security: audit_signing_key is a READ of secret HMAC material that operators
    # legitimately keep OUTSIDE the repo (~/.config, CI-injected) — confining it to cwd would
    # be a regression. Instead gate it default-OFF behind an explicit opt-in env var, mirroring
    # the lint_cmd/test_cmd -> TG_MCP_ALLOW_VALIDATION_COMMANDS posture, closing the
    # arbitrary-read-as-HMAC-key primitive without over-restricting a legit out-of-tree key.
    if (
        audit_signing_key is not None
        and os.environ.get("TG_MCP_ALLOW_AUDIT_SIGNING_KEY_READ") != "1"
    ):
        return (
            _rewrite_error(
                "audit_signing_key read requires TG_MCP_ALLOW_AUDIT_SIGNING_KEY_READ=1",
                code="unsupported_option",
                retryable=False,
            ),
            1,
        )

    # audit A1: plan-bound apply. When the caller pins the previously reviewed plan
    # via expected_plan_digest/expected_match_count, recompute the plan against the
    # CURRENT tree and refuse the apply (no files written) if reality has drifted.
    if expected_plan_digest is not None or expected_match_count is not None:
        drift_error = _check_apply_plan_drift(
            pattern=pattern,
            replacement=replacement,
            lang=lang,
            path=path,
            expected_plan_digest=expected_plan_digest,
            expected_match_count=expected_match_count,
            primary_authorization=primary_authorization,
        )
        if drift_error is not None:
            return drift_error, 1

    loaded_policy = None
    if policy is not None:
        # Policy JSON is caller-named input; bind it beneath the rewrite scan root.
        trusted_root = _mcp_root()
        if primary_authorization is not None:
            # MCP authorization already fixes a single regular file and its parent scope.
            # Reclassifying the caller path with Path.is_dir() would reopen the name after
            # confinement and could observe a replacement object.
            policy_anchor_value = primary_authorization.get("scope")
            if not isinstance(policy_anchor_value, str):
                return _rewrite_error("Invalid primary path authorization", code="invalid_input"), 1
            policy_anchor = Path(policy_anchor_value)
        else:
            policy_anchor = Path(os.path.abspath(Path(path).expanduser()))
            # A file target uses its parent so a co-located policy remains valid.
            if not policy_anchor.is_dir():
                policy_anchor = policy_anchor.parent
        try:
            policy = str(_mcp_scoped_path(policy, trusted_root, policy_anchor, label="policy"))
            confined_policy, policy_bytes = _read_confined_mcp_path(
                policy,
                trusted_root,
                label="policy",
                limit=1024 * 1024,
                scope=policy_anchor,
            )
            policy = str(confined_policy)
        except FileNotFoundError as exc:
            _log_tool_exception("load_apply_policy", exc)
            return _rewrite_error("Policy file not found.", code="not_found"), 1
        except PathConfinementError:
            return _rewrite_error(
                "policy must stay within the searched path as a regular file, and the searched path "
                "inside the current directory or TG_MCP_ROOT (refused)",
                code="invalid_input",
            ), 1
        except ValueError as exc:
            _log_tool_exception("execute_rewrite_apply_json", exc)
            return _rewrite_error("Invalid policy path", code="invalid_input"), 1
        undecoded = confined_policy
        try:
            policy_payload = _decode_json_object(policy_bytes.decode("utf-8"))
            baseline_input: tuple[Path, dict[str, object]] | None = None
            ruleset_scan = policy_payload.get("ruleset_scan")
            if isinstance(ruleset_scan, dict):
                baseline = ruleset_scan.get("baseline")
                if isinstance(baseline, str) and baseline.strip():
                    try:
                        baseline_path, baseline_bytes = _read_confined_mcp_path(
                            baseline,
                            trusted_root,
                            label="policy.ruleset_scan.baseline",
                            limit=16 * 1024 * 1024,
                            scope=confined_policy.parent,
                        )
                    except FileNotFoundError as exc:
                        raise PolicyValidationError(
                            "Invalid apply policy.",
                            details=[
                                {
                                    "field": "ruleset_scan.baseline",
                                    "message": f"baseline path does not exist: {baseline}",
                                }
                            ],
                        ) from exc
                    undecoded = baseline_path
                    baseline_input = (
                        baseline_path,
                        _decode_json_object(baseline_bytes.decode("utf-8")),
                    )
            loaded_policy = load_apply_policy(
                policy,
                legacy_lint_cmd=lint_cmd,
                legacy_test_cmd=test_cmd,
                allow_validation_commands=allow_validation_commands,
                _payload=policy_payload,
                _baseline_input=baseline_input,
            )
        except PathConfinementError:
            # Only the baseline read above can refuse here.
            return _rewrite_error(
                "policy.ruleset_scan.baseline must be a regular file inside the policy file's "
                "folder (refused)",
                code="invalid_input",
            ), 1
        except UnicodeDecodeError as exc:  # PowerShell can save UTF-16
            _log_tool_exception("load_apply_policy", exc)
            message = f"Policy validation failed: {undecoded.name} is not valid UTF-8."
            return _rewrite_error(message, code="invalid_policy"), 1
        except PolicyCommandsNotAllowedError as exc:
            # Audit HIGH (RCE): a policy file that carries lint_cmd/test_cmd is refused
            # on the gate-off surface with the same code as the direct-param rejection,
            # BEFORE any native binary or subprocess is reached.
            _log_tool_exception("load_apply_policy", exc)
            return (
                _rewrite_error(
                    "Policy validation commands are not allowed.",
                    code="unsupported_option",
                    retryable=False,
                ),
                1,
            )
        except FileNotFoundError as exc:
            _log_tool_exception("load_apply_policy", exc)
            return _rewrite_error("Policy file not found.", code="not_found"), 1
        except PolicyValidationError as exc:
            _log_tool_exception("load_apply_policy", exc)
            try:
                print(
                    f"[tensor-grep-mcp] load_apply_policy details: {json.dumps(exc.details)}",
                    file=sys.stderr,
                )
            except Exception:
                pass
            return (
                json.dumps(
                    _rewrite_error_payload(
                        "Policy validation failed.",
                        code="invalid_policy",
                        details=_sanitize_policy_validation_details(exc.details),
                    ),
                    indent=2,
                ),
                1,
            )
        if loaded_policy.on_failure == "rollback" and not checkpoint:
            return (
                _rewrite_error(
                    "Policy on_failure=rollback requires checkpoint=true.",
                    code="invalid_input",
                ),
                1,
            )
        primary_policy_error = (
            _primary_apply_option_refusal(
                checkpoint=checkpoint,
                lint_cmd=loaded_policy.lint_cmd,
                test_cmd=loaded_policy.test_cmd,
            )
            if primary_authorization is not None
            else None
        )
        if primary_policy_error is not None:
            return (
                _rewrite_error(
                    primary_policy_error,
                    code="unsupported_option",
                    retryable=False,
                ),
                1,
            )

    native_tg, _native_error = _self._resolve_native_tg_binary_for_mcp()
    checkpoint_payload: dict[str, Any] | None = None
    if native_tg is None:
        if primary_authorization is not None:
            return (
                _native_unavailable_error(
                    tool="tg_rewrite_apply",
                    payload=_rewrite_envelope(),
                    message=(
                        "tg_rewrite_apply requires a standalone native tg binary to enforce "
                        "MCP path authorization for rewrite, verify, audit, lint, or test."
                    ),
                ),
                1,
            )
        if verify or audit_manifest or audit_signing_key or lint_cmd or test_cmd:
            return (
                _native_unavailable_error(
                    tool="tg_rewrite_apply",
                    payload=_rewrite_envelope(),
                    message=(
                        "tg_rewrite_apply requires a standalone native tg binary for "
                        "verify, audit, lint, or test rewrite apply options."
                    ),
                ),
                1,
            )
        if not _self._embedded_rewrite_available():
            return (
                _native_unavailable_error(
                    tool="tg_rewrite_apply",
                    payload=_rewrite_envelope(),
                    message=(
                        "tg_rewrite_apply requires a standalone native tg binary "
                        "or embedded native rewrite support."
                    ),
                ),
                1,
            )
    # The native binary cannot create a checkpoint off Windows: Python does, for a policy too.
    # A rollback policy also needs the checkpoint's id when the apply fails; an audit manifest
    # records only a checkpoint that native tg made.
    rolls_back = loaded_policy is not None and loaded_policy.on_failure == "rollback"
    python_checkpoint = checkpoint and (
        native_tg is None
        or (loaded_policy is not None and sys.platform != "win32")
        or (rolls_back and audit_manifest is None and python_checkpoint_supported())
    )
    earlier_checkpoints = checkpoint_ids(path) if rolls_back and not python_checkpoint else set()
    if python_checkpoint:
        from tensor_grep.cli.checkpoint_store import create_checkpoint
        from tensor_grep.cli.git_project_config import GitRefused

        try:
            checkpoint_payload = create_checkpoint(path).__dict__
        except GitRefused as exc:  # expected, so no traceback
            print(f"Error: cannot create a checkpoint: {exc}", file=sys.stderr)
            return (
                _rewrite_error(
                    "Failed to create checkpoint: git was not started in this project; "
                    "the reason is on stderr.",
                    code="checkpoint",
                ),
                1,
            )
        except Exception as exc:
            _log_tool_exception("create_checkpoint", exc)
            return (
                _rewrite_error(
                    f"Failed to create checkpoint: {_safe_exception_class_name(exc)}",
                    code="checkpoint",
                ),
                1,
            )
    if native_tg is None:
        rewrite_json = _self._execute_embedded_rewrite_json(
            pattern=pattern,
            replacement=replacement,
            lang=lang,
            path=path,
            mode="apply",
        )
    else:
        if rolls_back:
            signal_cleanup.hold()  # finish the write; the checks' rollback takes the signal
        # A policy's commands run in this process after the apply, never in the native child.
        native_lint_cmd = None if loaded_policy is not None else lint_cmd
        native_test_cmd = None if loaded_policy is not None else test_cmd
        command = _build_rewrite_command(
            pattern=pattern,
            replacement=replacement,
            lang=lang,
            path=path,
            mode="apply",
            verify=verify,
            checkpoint=checkpoint and not python_checkpoint,
            audit_manifest=audit_manifest,
            audit_signing_key=audit_signing_key,
            lint_cmd=native_lint_cmd,
            test_cmd=native_test_cmd,
            native_binary=native_tg,
        )
        rewrite_json = _execute_rewrite_json_command(
            command,
            write_authorization=manifest_auth,
            primary_authorization=primary_authorization,
            applying=True,
            trusted_local_apply=(
                trusted_local_cli
                and primary_authorization is None
                and native_lint_cmd is None
                and native_test_cmd is None
            ),
        )
    rewrite_payload = json.loads(rewrite_json)
    if checkpoint_payload is not None:
        rewrite_payload["checkpoint"] = checkpoint_payload
    if rewrite_payload.get("error"):
        if rolls_back:
            roll_back_failed_apply(rewrite_payload, checkpoint_payload, path, earlier_checkpoints)
        return json.dumps(rewrite_payload, indent=2), 1
    # M12: normalize applied_edits and checkpoint timestamp/id before returning.
    rewrite_payload = _normalize_apply_result_payload(rewrite_payload)
    rewrite_json = json.dumps(rewrite_payload, indent=2)
    if loaded_policy is None:
        return rewrite_json, 0

    try:
        policy_payload, exit_code = evaluate_apply_policy(
            rewrite_payload,
            loaded_policy,
            path=path,
        )
        return json.dumps(policy_payload, indent=2), exit_code
    except Exception as exc:
        _log_tool_exception("evaluate_apply_policy", exc)
        payload = dict(rewrite_payload)
        payload["policy_evaluation_error"] = (
            f"Policy evaluation failed: {_safe_exception_class_name(exc)}"
        )
        payload["error"] = {
            "code": "policy_evaluation_failed",
            "message": (
                f"Policy evaluation failed after rewrite application. {_APPLY_STARTED_HINT}"
            ),
            "retryable": False,
        }
        return json.dumps(payload, indent=2), 1


def _execute_rewrite_diff_command(
    command: list[str], primary_authorization: dict[str, Any] | None = None
) -> str:
    try:
        completed = _self._run_rewrite_subprocess(
            command,
            stdout_is_diagnostic=True,
            primary_authorization=primary_authorization,
        )
    except FileNotFoundError as exc:
        _log_tool_exception("rewrite_diff_subprocess", exc)
        return _rewrite_error(
            "Rewrite diff command binary not found.", code="unavailable", retryable=True
        )
    except OSError as exc:
        _log_tool_exception("rewrite_diff_subprocess", exc)
        return _rewrite_error(
            f"Failed to execute rewrite diff command: {_safe_exception_class_name(exc)}",
            code="execution_failed",
            retryable=True,
        )

    if completed.returncode != 0:
        stderr = completed.stderr or ""
        code, retryable = _classify_native_rewrite_failure(
            stderr,
            returncode=completed.returncode,
        )
        return _rewrite_error(
            _extract_rewrite_error_message(
                stderr,
                f"Rewrite diff command failed with exit code {completed.returncode}.",
                code=code,
            ),
            code=code,
            retryable=retryable,
        )

    diff_preview = completed.stdout or ""
    if primary_authorization is not None:
        diff_preview = _restore_primary_diff_paths(diff_preview, primary_authorization)
    payload = _rewrite_envelope()
    if not diff_preview.strip():
        # M11: zero matches is a valid result — return normal shape, not an error.
        payload["diff"] = ""
        payload["total_edits"] = 0
        return json.dumps(payload, indent=2)

    payload["diff"] = diff_preview
    return json.dumps(payload, indent=2)
