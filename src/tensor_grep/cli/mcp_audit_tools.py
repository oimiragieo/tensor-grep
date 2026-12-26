"""MCP tools for AST rewrites/scans, audit manifests, review bundles, and checkpoints.

``_self`` stays bound to ``mcp_server`` so its established monkeypatch seams remain live;
rewrite engines without tool decorators live in ``mcp_rewrite_tools``.
"""

import json
import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tensor_grep.cli import mcp_server as _self
else:
    _self = sys.modules["tensor_grep.cli.mcp_server"]

# Keep late-bound re-exports compact so this split module stays reviewable.
from tensor_grep.cli._index_lock import (  # noqa: I001
    WriteAuthorization,
    WriteAuthorizationError,
    write_authorizations,
)
from tensor_grep.cli.mcp_artifact_guard import (
    _authorize_artifact_write_path as _authorize_artifact_write_path,
)
from tensor_grep.cli.mcp_rewrite_tools import (
    _audit_diff_error as _audit_diff_error,
    _audit_history_error as _audit_history_error,
    _audit_manifest_error as _audit_manifest_error,
    _build_index_search_command as _build_index_search_command,
    _build_rewrite_command as _build_rewrite_command,
    _execute_rewrite_diff_command as _execute_rewrite_diff_command,
    _index_search_envelope as _index_search_envelope,
    _index_search_error as _index_search_error,
    _mcp_validation_commands_allowed as _mcp_validation_commands_allowed,
    _native_unavailable_error as _native_unavailable_error,
    _primary_path_authorization as _primary_path_authorization,
    _resolve_native_tg_binary_for_mcp as _resolve_native_tg_binary_for_mcp,
    _review_bundle_error as _review_bundle_error,
    _rewrite_envelope as _rewrite_envelope,
    _rewrite_error as _rewrite_error,
    _ruleset_scan_error as _ruleset_scan_error,
    _sanitize_inline_rules_error as _sanitize_inline_rules_error,
    _started_apply_error as _started_apply_error,
    _validate_rewrite_inputs as _validate_rewrite_inputs,
    execute_rewrite_apply_json as execute_rewrite_apply_json,
    execute_rewrite_plan_json as execute_rewrite_plan_json,
)
from tensor_grep.cli.mcp_server import (
    _MAX_INLINE_RULES as _MAX_INLINE_RULES,
    _MAX_INLINE_RULES_CHARS as _MAX_INLINE_RULES_CHARS,
    _TG_MCP_SERVER_CONTRACT_VERSION as _TG_MCP_SERVER_CONTRACT_VERSION,
    PathConfinementError as PathConfinementError,
    _confine_mcp_path as _confine_mcp_path,
    _confine_read_path as _confine_read_path,
    _json_output_version as _json_output_version,
    _log_tool_exception as _log_tool_exception,
    _mcp_root as _mcp_root,
    _mcp_scoped_path as _mcp_scoped_path,
    _read_confined_mcp_path as _read_confined_mcp_path,
    _register_legacy_tool as _register_legacy_tool,
    _safe_exception_class_name as _safe_exception_class_name,
    _sanitized_tool_error as _sanitized_tool_error,
    _sanitized_tool_error_text as _sanitized_tool_error_text,
)

_MCP_AUDIT_INPUT_MAX_BYTES = 64 * 1024 * 1024


def _bound_json_object(raw: bytes, *, label: str) -> dict[str, Any]:
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return payload


def _is_missing_path_value_error(exc: ValueError) -> bool:
    return str(exc) == "path does not exist"


@_register_legacy_tool  # type: ignore
def tg_index_search(pattern: str, path: str = ".") -> str:
    """Fail closed until MCP index traversal retains its authorized root."""
    try:
        return _index_search_error(
            "MCP index search is unavailable until its index root is retained through traversal.",
            code="unsupported_option",
            pattern=pattern,
            path="[refused]",
        )
    except Exception as exc:
        _log_tool_exception("tg_index_search", exc)
        return _sanitized_tool_error_text("tg_index_search", exc)


@_register_legacy_tool  # type: ignore
def tg_rewrite_plan(pattern: str, replacement: str, lang: str, path: str = ".") -> str:
    """
    Return the native AST rewrite plan JSON for the requested pattern and replacement.

    Args:
        pattern: AST pattern to rewrite.
        replacement: Rewrite template.
        lang: Tree-sitter language name.
        path: One regular single-link file to rewrite (MCP directory roots are refused).
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, confined_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
            primary_authorization = _primary_path_authorization(
                path, confined_identity=confined_identity
            )
        except PathConfinementError as exc:
            return _rewrite_error(str(exc), code="invalid_input")
        except FileNotFoundError as exc:
            _log_tool_exception("tg_rewrite_plan", exc)
            return _rewrite_error(f"Path not found: {path}", code="invalid_input")
        except OSError as exc:
            _log_tool_exception("tg_rewrite_plan", exc)
            return _rewrite_error("Invalid path", code="invalid_input")
        except ValueError as exc:
            _log_tool_exception("tg_rewrite_plan", exc)
            if _is_missing_path_value_error(exc):
                return _rewrite_error(f"Path not found: {path}", code="invalid_input")
            return _rewrite_error("Invalid path", code="invalid_input")

        validation_error = _self._validate_rewrite_inputs(
            pattern, lang, path, primary_authorized=primary_authorization is not None
        )
        if validation_error:
            return _rewrite_error(validation_error, code="invalid_input")

        # Route via `_self` (bound to mcp_server) rather than a bare call: this name is
        # re-exported into mcp_server.py and `ast_workflows.py` patches it there too.
        try:
            payload, _exit_code = _self.execute_rewrite_plan_json(
                pattern=pattern,
                replacement=replacement,
                lang=lang,
                path=path,
                primary_authorization=primary_authorization,
            )
            return payload
        except Exception as exc:
            _log_tool_exception("tg_rewrite_plan", exc)
            return _rewrite_error(
                f"Rewrite plan failed: {_safe_exception_class_name(exc)}",
                code="internal_error",
            )
    except Exception as exc:
        _log_tool_exception("tg_rewrite_plan", exc)
        return _rewrite_error(
            f"Rewrite plan failed: {_safe_exception_class_name(exc)}",
            code="internal_error",
            retryable=False,
        )


@_register_legacy_tool  # type: ignore
def tg_rewrite_apply(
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
) -> str:
    """
    Apply native AST rewrites and optionally verify the written bytes.

    For an agent-safe edit loop, call tg_rewrite_plan first, then pass the plan's
    ``plan_digest`` back here as ``expected_plan_digest``. When supplied, the plan
    is recomputed against the current tree before any edit is written and the apply
    fails with code="plan_drift" (no files modified) if the tree changed since the
    preview. Omit both expectation parameters for the original apply behavior.

    Args:
        pattern: AST pattern to rewrite.
        replacement: Rewrite template.
        lang: Tree-sitter language name.
        path: One regular single-link file to rewrite (MCP directory roots are refused).
        verify: When true, request post-apply verification from the native CLI.
        checkpoint: Unsupported for MCP file-scoped rewrites; returns `unsupported_option`.
        audit_manifest: Optional path for a deterministic rewrite audit manifest.
        audit_signing_key: Optional path to an HMAC signing key for the audit manifest.
        lint_cmd: Unsupported for MCP file-scoped rewrites because it runs after the retained
            source capability is released; returns `unsupported_option`.
        test_cmd: Unsupported for MCP file-scoped rewrites for the same reason; returns
            `unsupported_option`.
        policy: Optional path to an apply policy JSON file for post-apply checks and rollback.
            Confined to the rewrite scan root (``path``); a policy file that legitimately
            lives outside the scan root must be copied in first (fail-closed, not a silent
            drop).
        expected_plan_digest: Optional plan_digest from a prior tg_rewrite_plan. When
            supplied, the apply is refused with code="plan_drift" if the recomputed
            digest no longer matches the current tree.
        expected_match_count: Optional expected number of edit sites from a prior plan.
            When supplied, the apply is refused with code="plan_drift" if the current
            tree no longer yields exactly this many edits.
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # BEFORE any of the checks below -- execute_rewrite_apply_json derives policy's
    # confinement anchor from this same `path` (policy_anchor), so an unconfined path here
    # would make that downstream anchor unconfined too (see tg_repo_map for the systemic
    # rationale, and tg_session_file_importers for the exact class of bug this order avoids).
    try:
        # Reject shell execution options before path authorization; this gate is independent
        # of filesystem scope and keeps its established unsupported_option response.
        if (
            lint_cmd is not None or test_cmd is not None
        ) and not _mcp_validation_commands_allowed():
            return _rewrite_error(
                "lint_cmd/test_cmd execute a shell command and are unsupported for MCP "
                "file-scoped rewrites. Run validation via the CLI (`tg run --apply "
                "--lint-cmd ... / --test-cmd ...`) instead (the agent-safe edit loop "
                "does not require them).",
                code="unsupported_option",
                retryable=False,
            )
        try:
            confined_path, confined_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
            primary_authorization = _primary_path_authorization(
                path, confined_identity=confined_identity
            )
        except PathConfinementError as exc:
            return _rewrite_error(str(exc), code="invalid_input")
        except FileNotFoundError as exc:
            _log_tool_exception("tg_rewrite_apply", exc)
            return _rewrite_error(f"Path not found: {path}", code="invalid_input")
        except OSError as exc:
            _log_tool_exception("tg_rewrite_apply", exc)
            return _rewrite_error("Invalid path", code="invalid_input")
        except ValueError as exc:
            _log_tool_exception("tg_rewrite_apply", exc)
            if _is_missing_path_value_error(exc):
                return _rewrite_error(f"Path not found: {path}", code="invalid_input")
            return _rewrite_error("Invalid path", code="invalid_input")

        # Route via `_self` (bound to mcp_server): tests patch
        # "tensor_grep.cli.mcp_server.execute_rewrite_apply_json" directly.
        try:
            payload, _exit_code = _self.execute_rewrite_apply_json(
                pattern=pattern,
                replacement=replacement,
                lang=lang,
                path=path,
                verify=verify,
                checkpoint=checkpoint,
                audit_manifest=audit_manifest,
                audit_signing_key=audit_signing_key,
                lint_cmd=lint_cmd,
                test_cmd=test_cmd,
                policy=policy,
                expected_plan_digest=expected_plan_digest,
                expected_match_count=expected_match_count,
                # Audit HIGH (RCE): a policy file's lint_cmd/test_cmd is a shell-exec sink on
                # the (agent-steerable) MCP boundary; gate it on the same operator opt-in as
                # the direct lint_cmd/test_cmd params above.
                allow_validation_commands=_mcp_validation_commands_allowed(),
                primary_authorization=primary_authorization,
            )
            return payload
        except Exception as exc:
            _log_tool_exception("tg_rewrite_apply", exc)
            return _started_apply_error(
                f"Rewrite apply failed: {_safe_exception_class_name(exc)}",
                code="internal_error",
            )
    except Exception as exc:
        _log_tool_exception("tg_rewrite_apply", exc)
        return _rewrite_error(
            f"Rewrite apply failed: {_safe_exception_class_name(exc)}",
            code="internal_error",
            retryable=False,
        )


@_register_legacy_tool  # type: ignore
def tg_audit_manifest_verify(
    manifest_path: str,
    signing_key: str | None = None,
    previous_manifest: str | None = None,
) -> str:
    """
    Verify a rewrite audit manifest digest, chain, and optional signature.

    Args:
        manifest_path: Path to the rewrite audit manifest JSON file. Confined to the
            MCP server root (cwd, or TG_MCP_ROOT if set); a manifest that legitimately
            lives outside it must be copied in first (fail-closed, not a silent drop).
        signing_key: Optional HMAC signing key path for signed manifests. A READ of
            secret HMAC material; disabled on the MCP surface by default -- set
            TG_MCP_ALLOW_AUDIT_SIGNING_KEY_READ=1 in the server environment to opt in
            (the same gate as tg_rewrite_apply's audit_signing_key).
        previous_manifest: Optional previous manifest path for validating manifest
            chaining. Confined to the MCP server root like manifest_path.
    """
    try:
        from tensor_grep.cli.audit_manifest import verify_audit_manifest_json

        if not manifest_path.strip():
            return _audit_manifest_error("manifest_path must not be empty.", code="invalid_input")

        # Signing keys may live outside the repo, so require an explicit operator opt-in.
        if signing_key is not None and os.environ.get("TG_MCP_ALLOW_AUDIT_SIGNING_KEY_READ") != "1":
            return _audit_manifest_error(
                "signing_key read requires TG_MCP_ALLOW_AUDIT_SIGNING_KEY_READ=1",
                code="unsupported_option",
            )

        # Validate every path first, then consume each file through a bound confined read.
        try:
            mcp_root = _mcp_root()
            confined_manifest = _confine_read_path(manifest_path, mcp_root, label="manifest_path")
            confined_previous = (
                _confine_read_path(previous_manifest, mcp_root, label="previous_manifest")
                if previous_manifest is not None
                else None
            )
            confined_manifest, manifest_bytes = _read_confined_mcp_path(
                str(confined_manifest),
                mcp_root,
                label="manifest_path",
                limit=_MCP_AUDIT_INPUT_MAX_BYTES,
            )
            manifest_path = str(confined_manifest)
            previous_manifest_bytes: bytes | None = None
            if confined_previous is not None:
                confined_previous, previous_manifest_bytes = _read_confined_mcp_path(
                    str(confined_previous),
                    mcp_root,
                    label="previous_manifest",
                    limit=_MCP_AUDIT_INPUT_MAX_BYTES,
                )
                previous_manifest = str(confined_previous)
        except FileNotFoundError as exc:
            _log_tool_exception("tg_audit_manifest_verify", exc)
            return _audit_manifest_error("Manifest file not found", code="not_found")
        except PathConfinementError as exc:
            return _audit_manifest_error(str(exc), code="invalid_input")
        except ValueError as exc:
            _log_tool_exception("tg_audit_manifest_verify", exc)
            return _audit_manifest_error("Invalid manifest path", code="invalid_input")

        try:
            # M14: verify_audit_manifest_json serializes a flat CLI payload with no MCP
            # envelope -- stamp at the tool seam (the error arms above already embed the
            # const via _audit_manifest_error).
            return _self._inject_mcp_contract_fields(
                verify_audit_manifest_json(
                    manifest_path,
                    signing_key=signing_key,
                    previous_manifest=previous_manifest,
                    _manifest_object=_bound_json_object(
                        manifest_bytes,
                        label="manifest_path",
                    ),
                    _previous_manifest_bytes=previous_manifest_bytes,
                    _record_history=False,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_audit_manifest_verify", exc)
            return _audit_manifest_error("Manifest file not found", code="not_found")
        except ValueError as exc:
            _log_tool_exception("tg_audit_manifest_verify", exc)
            return _audit_manifest_error("Invalid manifest payload", code="invalid_input")
        except Exception as exc:
            _log_tool_exception("tg_audit_manifest_verify", exc)
            return _audit_manifest_error(
                "Audit manifest verification failed due to an internal error.",
                code="internal_error",
            )
    except Exception as exc:
        _log_tool_exception("tg_audit_manifest_verify", exc)
        return _sanitized_tool_error_text("tg_audit_manifest_verify", exc)


@_register_legacy_tool  # type: ignore
def tg_audit_history(path: str = ".") -> str:
    """Fail closed until the MCP audit history directory remains retained."""
    try:
        return _audit_history_error(
            "MCP audit history is unavailable until its directory is read through a retained scope.",
            code="unsupported_option",
        )
    except Exception as exc:
        _log_tool_exception("tg_audit_history", exc)
        return _sanitized_tool_error_text("tg_audit_history", exc)


@_register_legacy_tool  # type: ignore
def tg_audit_diff(previous_manifest: str, current_manifest: str) -> str:
    """
    Compute a semantic diff between two audit manifest JSON files.

    Args:
        previous_manifest: Path to the previous audit manifest JSON file. Confined to
            the MCP server root (cwd, or TG_MCP_ROOT if set); a manifest outside it must be
            copied in first (fail-closed, not a silent drop).
        current_manifest: Path to the current audit manifest JSON file. Confined to
            the MCP server root like previous_manifest.
    """
    try:
        from tensor_grep.cli.audit_manifest import diff_audit_manifests_payload

        if not previous_manifest.strip() or not current_manifest.strip():
            return _audit_diff_error(
                "previous_manifest and current_manifest must not be empty.",
                code="invalid_input",
            )

        # Bind both JSON inputs because their values are echoed in the returned diff.
        try:
            mcp_root = _mcp_root()
            confined_previous = _confine_read_path(
                previous_manifest, mcp_root, label="previous_manifest"
            )
            confined_current = _confine_read_path(
                current_manifest, mcp_root, label="current_manifest"
            )
            confined_previous, previous_bytes = _read_confined_mcp_path(
                str(confined_previous),
                mcp_root,
                label="previous_manifest",
                limit=_MCP_AUDIT_INPUT_MAX_BYTES,
            )
            previous_manifest = str(confined_previous)
            confined_current, current_bytes = _read_confined_mcp_path(
                str(confined_current),
                mcp_root,
                label="current_manifest",
                limit=_MCP_AUDIT_INPUT_MAX_BYTES,
            )
            current_manifest = str(confined_current)
        except FileNotFoundError as exc:
            _log_tool_exception("tg_audit_diff", exc)
            return _audit_diff_error("Manifest file not found", code="not_found")
        except PathConfinementError as exc:
            return _audit_diff_error(str(exc), code="invalid_input")
        except ValueError as exc:
            _log_tool_exception("tg_audit_diff", exc)
            return _audit_diff_error("Invalid manifest path", code="invalid_input")

        try:
            return _self._inject_mcp_contract_fields(
                json.dumps(
                    diff_audit_manifests_payload(
                        previous_manifest,
                        current_manifest,
                        _previous_manifest_object=_bound_json_object(
                            previous_bytes,
                            label="previous_manifest",
                        ),
                        _current_manifest_object=_bound_json_object(
                            current_bytes,
                            label="current_manifest",
                        ),
                    ),
                    indent=2,
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_audit_diff", exc)
            return _audit_diff_error("Manifest file not found", code="not_found")
        except (json.JSONDecodeError, ValueError) as exc:
            _log_tool_exception("tg_audit_diff", exc)
            return _audit_diff_error("Invalid JSON in manifest", code="invalid_json")
        except Exception as exc:
            _log_tool_exception("tg_audit_diff", exc)
            return _audit_diff_error(
                "Audit diff failed due to an internal error.",
                code="internal_error",
            )
    except Exception as exc:
        _log_tool_exception("tg_audit_diff", exc)
        return _sanitized_tool_error_text("tg_audit_diff", exc)


@_register_legacy_tool  # type: ignore
def tg_review_bundle_create(
    manifest_path: str,
    scan_path: str | None = None,
    checkpoint_id: str | None = None,
    previous_manifest: str | None = None,
    output_path: str | None = None,
) -> str:
    """
    Create a review bundle containing audit, scan, checkpoint, and diff artifacts.

    Args:
        manifest_path: Path to the rewrite audit manifest JSON file. Confined to the
            MCP server root (cwd, or TG_MCP_ROOT if set); a manifest outside it must be
            copied in first (fail-closed, not a silent drop).
        scan_path: Optional path to the ruleset scan JSON file. Confined to the MCP server
            root like manifest_path.
        checkpoint_id: Optional checkpoint ID to include.
        previous_manifest: Optional previous audit manifest JSON for diff generation.
            Confined to the MCP server root like manifest_path.
        output_path: Optional file path where the bundle JSON should be written.
    """
    try:
        if checkpoint_id is not None:
            return _review_bundle_error(
                "MCP review bundles do not support checkpoint artifacts until their bytes are bound.",
                code="unsupported_option",
                routing_reason="review-bundle-create",
            )
        from tensor_grep.cli.audit_manifest import create_review_bundle_json

        if not manifest_path.strip():
            return _review_bundle_error(
                "manifest_path must not be empty.",
                code="invalid_input",
                routing_reason="review-bundle-create",
            )

        # Validate all inputs and the output before consuming any caller-named file.
        try:
            mcp_root = _mcp_root()
            confined_manifest = _confine_read_path(manifest_path, mcp_root, label="manifest_path")
            confined_scan = (
                _confine_read_path(scan_path, mcp_root, label="scan_path")
                if scan_path is not None
                else None
            )
            confined_previous = (
                _confine_read_path(previous_manifest, mcp_root, label="previous_manifest")
                if previous_manifest is not None
                else None
            )
            output_auths: list[WriteAuthorization] = []
            if output_path is not None:
                try:
                    resolved_output, output_auth = _authorize_artifact_write_path(
                        output_path,
                        mcp_root,
                        label="output_path",
                        allowed_routing_reasons=frozenset({"review-bundle-create"}),
                    )
                    output_path = str(resolved_output)
                    output_auths.append(output_auth)
                except PathConfinementError as exc:
                    return _review_bundle_error(
                        str(exc),
                        code="invalid_input",
                        routing_reason="review-bundle-create",
                    )
                except ValueError as exc:
                    _log_tool_exception("tg_review_bundle_create", exc)
                    return _review_bundle_error(
                        "Invalid output path",
                        code="invalid_input",
                        routing_reason="review-bundle-create",
                    )
            confined_manifest, manifest_bytes = _read_confined_mcp_path(
                str(confined_manifest),
                mcp_root,
                label="manifest_path",
                limit=_MCP_AUDIT_INPUT_MAX_BYTES,
            )
            manifest_path = str(confined_manifest)
            scan_bytes: bytes | None = None
            if confined_scan is not None:
                confined_scan, scan_bytes = _read_confined_mcp_path(
                    str(confined_scan),
                    mcp_root,
                    label="scan_path",
                    limit=_MCP_AUDIT_INPUT_MAX_BYTES,
                )
                scan_path = str(confined_scan)
            previous_bytes: bytes | None = None
            if confined_previous is not None:
                confined_previous, previous_bytes = _read_confined_mcp_path(
                    str(confined_previous),
                    mcp_root,
                    label="previous_manifest",
                    limit=_MCP_AUDIT_INPUT_MAX_BYTES,
                )
                previous_manifest = str(confined_previous)
        except FileNotFoundError as exc:
            _log_tool_exception("tg_review_bundle_create", exc)
            return _review_bundle_error(
                "Bundle input file not found",
                code="not_found",
                routing_reason="review-bundle-create",
            )
        except PathConfinementError as exc:
            return _review_bundle_error(
                str(exc),
                code="invalid_input",
                routing_reason="review-bundle-create",
            )
        except ValueError as exc:
            _log_tool_exception("tg_review_bundle_create", exc)
            return _review_bundle_error(
                "Invalid bundle input path",
                code="invalid_input",
                routing_reason="review-bundle-create",
            )

        output_scope = write_authorizations(output_auths)
        try:
            # M14: create_review_bundle_json serializes a flat CLI payload with no MCP envelope --
            # stamp at the tool seam (the error arms above already embed the const via
            # _review_bundle_error).
            with output_scope:
                bundle_json = create_review_bundle_json(
                    manifest_path,
                    scan_path=scan_path,
                    checkpoint_id=checkpoint_id,
                    previous_manifest=previous_manifest,
                    output_path=output_path,
                    _manifest_object=_bound_json_object(
                        manifest_bytes,
                        label="manifest_path",
                    ),
                    _scan_results_object=(
                        json.loads(scan_bytes.decode("utf-8")) if scan_bytes is not None else None
                    ),
                    _previous_manifest_object=(
                        _bound_json_object(previous_bytes, label="previous_manifest")
                        if previous_bytes is not None
                        else None
                    ),
                    _trusted_root=mcp_root,
                )
            return _self._inject_mcp_contract_fields(bundle_json)
        except WriteAuthorizationError as exc:
            _log_tool_exception("tg_review_bundle_create", exc)
            return _review_bundle_error(
                output_scope.refusal_message(exc),
                code="invalid_input",
                routing_reason="review-bundle-create",
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_review_bundle_create", exc)
            return _review_bundle_error(
                "Bundle input file not found",
                code="not_found",
                routing_reason="review-bundle-create",
            )
        except (json.JSONDecodeError, ValueError) as exc:
            _log_tool_exception("tg_review_bundle_create", exc)
            return _review_bundle_error(
                "Invalid JSON in bundle inputs",
                code="invalid_json",
                routing_reason="review-bundle-create",
            )
        except Exception as exc:
            _log_tool_exception("tg_review_bundle_create", exc)
            return _review_bundle_error(
                "Review bundle creation failed due to an internal error.",
                code="internal_error",
                routing_reason="review-bundle-create",
            )
    except Exception as exc:
        _log_tool_exception("tg_review_bundle_create", exc)
        return _sanitized_tool_error_text("tg_review_bundle_create", exc)


@_register_legacy_tool  # type: ignore
def tg_review_bundle_verify(bundle_path: str) -> str:
    """
    Verify review bundle integrity and component checksums.

    Args:
        bundle_path: Path to the review bundle JSON file. Confined to the MCP server root
            (cwd, or TG_MCP_ROOT if set); a bundle outside it must be copied in first
            (fail-closed, not a silent drop).
    """
    try:
        from tensor_grep.cli.audit_manifest import verify_review_bundle_json

        if not bundle_path.strip():
            return _review_bundle_error(
                "bundle_path must not be empty.",
                code="invalid_input",
                routing_reason="review-bundle-verify",
            )

        # round-6 security (audit #7): confine bundle_path to the project root (cwd) --
        # unconfined it is an arbitrary-file-read/exfil primitive (see the audit #7 note on
        # tg_review_bundle_create above / _confine_write_path docstring).
        try:
            confined_bundle, bundle_bytes = _read_confined_mcp_path(
                bundle_path,
                _mcp_root(),
                label="bundle_path",
                limit=_MCP_AUDIT_INPUT_MAX_BYTES,
            )
            bundle_path = str(confined_bundle)
        except FileNotFoundError as exc:
            _log_tool_exception("tg_review_bundle_verify", exc)
            return _review_bundle_error(
                "Bundle file not found",
                code="not_found",
                routing_reason="review-bundle-verify",
            )
        except PathConfinementError as exc:
            return _review_bundle_error(
                str(exc),
                code="invalid_input",
                routing_reason="review-bundle-verify",
            )
        except ValueError as exc:
            _log_tool_exception("tg_review_bundle_verify", exc)
            return _review_bundle_error(
                "Invalid bundle path",
                code="invalid_input",
                routing_reason="review-bundle-verify",
            )

        try:
            # M14: verify_review_bundle_json serializes a flat CLI payload with no MCP envelope --
            # stamp at the tool seam (the error arms above already embed the const via
            # _review_bundle_error).
            return _self._inject_mcp_contract_fields(
                verify_review_bundle_json(
                    bundle_path,
                    _bundle_object=_bound_json_object(
                        bundle_bytes,
                        label="bundle_path",
                    ),
                )
            )
        except FileNotFoundError as exc:
            _log_tool_exception("tg_review_bundle_verify", exc)
            return _review_bundle_error(
                "Bundle file not found",
                code="not_found",
                routing_reason="review-bundle-verify",
            )
        except (json.JSONDecodeError, ValueError) as exc:
            _log_tool_exception("tg_review_bundle_verify", exc)
            return _review_bundle_error(
                "Invalid JSON in review bundle",
                code="invalid_json",
                routing_reason="review-bundle-verify",
            )
        except Exception as exc:
            _log_tool_exception("tg_review_bundle_verify", exc)
            return _review_bundle_error(
                "Review bundle verification failed due to an internal error.",
                code="internal_error",
                routing_reason="review-bundle-verify",
            )
    except Exception as exc:
        _log_tool_exception("tg_review_bundle_verify", exc)
        return _sanitized_tool_error_text("tg_review_bundle_verify", exc)


def _checkpoint_response(payload: dict[str, Any]) -> str:
    return _self._inject_mcp_contract_fields(json.dumps(payload, indent=2))


def _checkpoint_unavailable(tool: str) -> str:
    return _checkpoint_response({
        "version": _json_output_version(),
        "error": {
            "code": "unsupported_option",
            "message": "MCP checkpoint operations are unavailable until their scope is retained.",
        },
        "path": "[refused]",
        "tool": tool,
    })


@_register_legacy_tool  # type: ignore
def tg_checkpoint_create(path: str = ".", label: str | None = None) -> str:
    """MCP checkpoint creation is unavailable until its root stays retained."""
    try:
        return _checkpoint_unavailable("tg_checkpoint_create")
    except Exception as exc:
        _log_tool_exception("tg_checkpoint_create", exc)
        return _sanitized_tool_error_text("tg_checkpoint_create", exc)


@_register_legacy_tool  # type: ignore
def tg_checkpoint_list(path: str = ".") -> str:
    """MCP checkpoint listing is unavailable until its root stays retained."""
    try:
        return _checkpoint_unavailable("tg_checkpoint_list")
    except Exception as exc:
        _log_tool_exception("tg_checkpoint_list", exc)
        return _sanitized_tool_error_text("tg_checkpoint_list", exc)


@_register_legacy_tool  # type: ignore
def tg_checkpoint_undo(checkpoint_id: str, path: str = ".") -> str:
    """MCP checkpoint restore is unavailable until its root stays retained."""
    try:
        return _checkpoint_unavailable("tg_checkpoint_undo")
    except Exception as exc:
        _log_tool_exception("tg_checkpoint_undo", exc)
        return _sanitized_tool_error_text("tg_checkpoint_undo", exc)


def _checkpoint_meta(
    action: str,
    checkpoint_id: str | None,
    path: str,
    label: str | None,
) -> str:
    if action not in {"create", "list", "undo"}:
        return _self._meta_unknown_action_error("tg_checkpoint", action, ("create", "list", "undo"))
    if label is not None and action in {"list", "undo"}:
        return _self._inject_mcp_contract_fields(
            _self._meta_invalid_input_error(
                "tg_checkpoint", action, "label is only accepted when action='create'."
            )
        )
    if action == "undo" and checkpoint_id is None:
        return _self._inject_mcp_contract_fields(
            _self._meta_missing_param_error("tg_checkpoint", action, "checkpoint_id")
        )
    return _self._inject_mcp_contract_fields(
        json.dumps(
            {
                **_self._meta_envelope(tool="tg_checkpoint", action=action),
                "error": {
                    "code": "unsupported_option",
                    "message": "MCP checkpoint operations are unavailable until their scope is retained.",
                },
            },
            indent=2,
        )
    )


@_register_legacy_tool  # type: ignore
def tg_rewrite_diff(pattern: str, replacement: str, lang: str, path: str = ".") -> str:
    """
    Return a unified diff preview for native AST rewrites without modifying files.

    Requires a standalone native tg binary; without one it returns an error envelope
    (routing_reason="native-tg-unavailable") instead of a diff. tg_mcp_capabilities reports
    which tools need the native binary.

    Args:
        pattern: AST pattern to rewrite.
        replacement: Rewrite template.
        lang: Tree-sitter language name.
        path: One regular single-link file to rewrite (MCP directory roots are refused).
    """
    # round-8 security (audit #95 gate): confine the primary path/root param to the MCP root
    # before any scan -- see tg_repo_map for the systemic-finding rationale.
    try:
        try:
            confined_path, confined_identity = _confine_mcp_path(
                path, label="path", return_identity=True
            )
            path = str(confined_path)
            primary_authorization = _primary_path_authorization(
                path, confined_identity=confined_identity
            )
        except PathConfinementError as exc:
            return _rewrite_error(str(exc), code="invalid_input")
        except FileNotFoundError as exc:
            _log_tool_exception("tg_rewrite_diff", exc)
            return _rewrite_error(f"Path not found: {path}", code="invalid_input")
        except OSError as exc:
            _log_tool_exception("tg_rewrite_diff", exc)
            return _rewrite_error("Invalid path", code="invalid_input")
        except ValueError as exc:
            _log_tool_exception("tg_rewrite_diff", exc)
            if _is_missing_path_value_error(exc):
                return _rewrite_error(f"Path not found: {path}", code="invalid_input")
            return _rewrite_error("Invalid path", code="invalid_input")

        validation_error = _self._validate_rewrite_inputs(
            pattern, lang, path, primary_authorized=primary_authorization is not None
        )
        if validation_error:
            return _rewrite_error(validation_error, code="invalid_input")

        try:
            native_tg, _native_error = _self._resolve_native_tg_binary_for_mcp()
            if native_tg is None:
                return _native_unavailable_error(
                    tool="tg_rewrite_diff",
                    payload=_rewrite_envelope(),
                )

            command = _build_rewrite_command(
                pattern=pattern,
                replacement=replacement,
                lang=lang,
                path=path,
                mode="diff",
                native_binary=native_tg,
            )
            return _execute_rewrite_diff_command(command, primary_authorization)
        except Exception as exc:
            _log_tool_exception("tg_rewrite_diff", exc)
            return _rewrite_error(
                f"Rewrite diff failed: {_safe_exception_class_name(exc)}",
                code="internal_error",
            )
    except Exception as exc:
        _log_tool_exception("tg_rewrite_diff", exc)
        return _rewrite_error(
            f"Rewrite diff failed: {_safe_exception_class_name(exc)}",
            code="internal_error",
            retryable=False,
        )


from tensor_grep.cli.mcp_ruleset_tools import (  # noqa: E402, I001
    tg_ruleset_scan as tg_ruleset_scan,
    tg_rulesets as tg_rulesets,
)
