"""MCP tool capability registries, discovery, and SQL tools."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from mcp import types
from mcp_types.version import SUPPORTED_PROTOCOL_VERSIONS

from tensor_grep.cli import mcp_tool_contract as _tool_contract
from tensor_grep.cli.incompleteness import is_positive_finite_deadline
from tensor_grep.cli.mcp.security import (
    _json_output_version,
    _log_tool_exception,
    _safe_exception_class_name,
    _sanitized_tool_error,
)
from tensor_grep.cli.mcp.server import (
    _DEFAULT_MCP_REPO_SCAN_LIMIT,
    _TG_MCP_SERVER_CONTRACT_VERSION,
    _legacy_tools_enabled,
    _mcp_server_version,
    _register_tool,
)
from tensor_grep.cli.mcp_path_errors import PathConfinementError
from tensor_grep.cli.mcp_snapshot_support import (
    confined_mcp_scan_snapshot,
    remap_mcp_snapshot_payload,
)
from tensor_grep.cli.runtime_paths import batch_override_error
from tensor_grep.core import completeness as _completeness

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

if TYPE_CHECKING:
    from tensor_grep.cli import mcp_server as _self
else:
    from tensor_grep.cli.mcp.security import _self

_PYTHON_LOCAL_MCP_TOOLS = (
    "tg_rulesets",
    "tg_ruleset_scan",
    "tg_repo_map",
    "tg_orient",
    "tg_doctor",
    "tg_context_pack",
    "tg_edit_plan",
    "tg_context_render",
    "tg_agent_capsule",
    "tg_session_edit_plan",
    "tg_session_context_render",
    "tg_session_blast_radius",
    "tg_symbol_blast_radius_plan",
    "tg_session_blast_radius_render",
    "tg_session_blast_radius_plan",
    "tg_symbol_defs",
    "tg_symbol_source",
    "tg_symbol_impact",
    "tg_symbol_refs",
    "tg_symbol_callers",
    "tg_file_imports",
    "tg_file_importers",
    "tg_session_file_importers",
    "tg_symbol_blast_radius",
    "tg_symbol_blast_radius_render",
    "tg_search",
    "tg_ast_search",
    "tg_find",
    "tg_devices",
    "tg_audit_manifest_verify",
    "tg_audit_history",
    "tg_audit_diff",
    "tg_review_bundle_create",
    "tg_review_bundle_verify",
    "tg_checkpoint_create",
    "tg_checkpoint_list",
    "tg_checkpoint_undo",
    "tg_session_open",
    "tg_session_list",
    "tg_session_show",
    "tg_session_refresh",
    "tg_session_context",
    "tg_index_search",
)
_EMBEDDED_SAFE_MCP_TOOLS: tuple[str, ...] = ()
_NATIVE_REQUIRED_MCP_TOOLS = (
    "tg_rewrite_plan",
    "tg_rewrite_apply",
    "tg_rewrite_diff",
)
_UNAVAILABLE_MCP_TOOLS = {
    "tg_coverage": "MCP cache probes do not yet consume a confined workspace snapshot.",
    "tg_doctor": "MCP workspace diagnostics do not yet consume a confined workspace snapshot.",
    "tg_session_open": "MCP session creation does not yet persist a confined source snapshot.",
    "tg_session_list": "MCP session listing does not read session state from a retained confined snapshot.",
    "tg_session_show": "MCP session payload reads do not use a retained confined snapshot.",
    "tg_session_refresh": "MCP session refresh does not yet capture a confined source snapshot.",
    "tg_session_context": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_session_edit_plan": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_session_context_render": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_session_blast_radius": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_session_blast_radius_plan": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_session_blast_radius_render": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_session_file_importers": "MCP session content actions do not yet consume a confined source snapshot.",
    "tg_audit_history": "MCP audit history directory reads are not retained through traversal.",
    "tg_checkpoint_create": "MCP checkpoint roots are not retained through checkpoint traversal.",
    "tg_checkpoint_list": "MCP checkpoint roots are not retained through checkpoint traversal.",
    "tg_checkpoint_undo": "MCP checkpoint roots are not retained through restore.",
    "tg_index_search": "MCP index roots are not retained through index traversal.",
}
_SNAPSHOT_MCP_TOOLS = frozenset({
    "tg_ruleset_scan",
    "tg_repo_map",
    "tg_orient",
    "tg_context_pack",
    "tg_edit_plan",
    "tg_context_render",
    "tg_agent_capsule",
    "tg_symbol_blast_radius_plan",
    "tg_symbol_defs",
    "tg_symbol_source",
    "tg_symbol_impact",
    "tg_symbol_refs",
    "tg_symbol_callers",
    "tg_file_importers",
    "tg_symbol_blast_radius",
    "tg_symbol_blast_radius_render",
    "tg_search",
    "tg_ast_search",
    "tg_find",
})
# The always-on singletons (#98 build-precision must-fix #4): NEVER gated by
# `TG_MCP_LEGACY_TOOLS` -- `tg_mcp_capabilities` is the discovery entrypoint an agent needs
# even when every legacy name is de-advertised, and `tg_classify_logs` is a standalone-family
# tool with no meta-tool home (niche, no sibling family to compose into).
_SINGLETON_MCP_TOOLS = (
    "tg_mcp_capabilities",
    "tg_classify_logs",
    "tg_batch",
    "tg_coverage",
    "tg_discover_tools",
)
# The 9 always-on task-shaped meta-tools (#98, Phase-1; tg_session moved behind
# TG_MCP_LEGACY_TOOLS=1 in contract 1.38.0): ALWAYS registered/advertised regardless
# of `TG_MCP_LEGACY_TOOLS`, since they are the additive surface this flag exists to
# let an operator eventually rely on ALONE. Each composes several of the 46 legacy
# per-function tools by an `action` string param; see `_META_MCP_TOOL_CAPABILITIES`
# below for the full 10-meta composition map.
_META_MCP_TOOLS = (
    "tg_navigate",
    "tg_impact",
    "tg_query",
    "tg_context",
    "tg_explore",
    "tg_scan",
    "tg_audit",
    "tg_checkpoint",
    "tg_rewrite",
)
_LEGACY_META_MCP_TOOLS = ("tg_session",)
# Per-action 3-class signal (native_required / mutation / embedded_fallback) for each meta
# tool's composed actions -- preserves the SAME signal `_MCP_TOOL_CAPABILITIES` already tracks
# per legacy tool, just keyed one level deeper since a single meta tool's actions can span
# more than one class (e.g. tg_query's "index" action is unavailable while its "text"/
# "ast"/"find" siblings are not). `mutation=True` marks an action that can write to disk
# (either always, like tg_checkpoint's create/undo, or opt-in via an optional param the legacy
# tool already gates, like tg_scan's write_baseline/write_suppressions or tg_rewrite's apply).
_META_MCP_TOOL_CAPABILITIES: dict[str, dict[str, object]] = {
    "tg_navigate": {
        "mode": "meta",
        "composes": [
            "tg_symbol_defs",
            "tg_symbol_source",
            "tg_symbol_refs",
            "tg_symbol_callers",
            "tg_file_imports",
            "tg_file_importers",
        ],
        "actions": {
            "defs": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "source": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "refs": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "callers": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "imports": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "importers": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
        },
        "notes": (
            "Task-shaped meta-tool: symbol/file navigation (defs/source/refs/callers/imports/importers). "
            "Root scans use bounded private snapshots; file imports parse bytes from the opened confined leaf."
        ),
    },
    "tg_impact": {
        "mode": "meta",
        "composes": [
            "tg_symbol_impact",
            "tg_symbol_blast_radius",
            "tg_symbol_blast_radius_plan",
            "tg_symbol_blast_radius_render",
        ],
        "actions": {
            "impact": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "blast_radius": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
            "blast_radius_plan": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
            "blast_radius_render": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
        },
        "notes": (
            "Task-shaped meta-tool: symbol change-impact analysis (impact/blast_radius/"
            "blast_radius_plan/blast_radius_render); source scans use bounded private snapshots."
        ),
    },
    "tg_query": {
        "mode": "meta",
        "composes": ["tg_search", "tg_ast_search", "tg_find", "tg_index_search"],
        "actions": {
            "text": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "search": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "ast": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "find": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "index": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
            },
        },
        "notes": (
            "Task-shaped meta-tool: pattern/AST/whole-repo-semantic/trigram-index search "
            "(text/search/ast/find/index). Source search uses bounded private snapshots; search "
            "aliases text; the index action is unavailable on MCP until its root is retained. Accepts "
            "an optional workspace_roots (array of paths, each independently confined) to "
            "run the same action across multiple repo roots in one call, aggregated under "
            "results_by_root."
        ),
    },
    "tg_context": {
        "mode": "meta",
        "composes": ["tg_context_pack", "tg_edit_plan", "tg_context_render", "tg_agent_capsule"],
        "actions": {
            "pack": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "edit_plan": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
            "render": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "capsule": {"native_required": False, "mutation": False, "embedded_fallback": False},
        },
        "notes": (
            "Task-shaped meta-tool: repository context for edit planning "
            "(pack/edit_plan/render/capsule), using bounded private source snapshots. action='capsule' accepts the same optional "
            "deadline (seconds) as `tg codemap --deadline`."
        ),
    },
    "tg_explore": {
        "mode": "meta",
        "composes": ["tg_orient", "tg_repo_map", "tg_doctor", "tg_devices"],
        "actions": {
            "orient": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "repo_map": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
            "doctor": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Workspace diagnostics do not yet consume a confined snapshot.",
            },
            "devices": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "fast_context": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
        },
        "notes": (
            "Task-shaped meta-tool: codebase orientation and parallel FastContext exploration on "
            "bounded private source snapshots. "
            "The doctor action is currently unavailable until workspace probes consume a confined "
            "snapshot. Call action='orient' FIRST on an unfamiliar repo."
        ),
    },
    "tg_session": {
        "mode": "meta",
        "composes": [
            "tg_session_open",
            "tg_session_list",
            "tg_session_show",
            "tg_session_refresh",
            "tg_session_context",
            "tg_session_edit_plan",
            "tg_session_context_render",
            "tg_session_blast_radius",
            "tg_session_blast_radius_plan",
            "tg_session_blast_radius_render",
            "tg_session_file_importers",
        ],
        "actions": {
            "open": {
                "native_required": False,
                "mutation": True,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session creation does not yet persist a confined source snapshot.",
            },
            "list": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session indexes are not read from a retained confined snapshot.",
            },
            "show": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session payloads are not read from a retained confined snapshot.",
            },
            "refresh": {
                "native_required": False,
                "mutation": True,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session refresh does not yet capture a confined source snapshot.",
            },
            "context": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
            "edit_plan": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
            "context_render": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
            "blast_radius": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
            "blast_radius_plan": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
            "blast_radius_render": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
            "file_importers": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Session content actions do not yet consume a confined source snapshot.",
            },
        },
        "notes": (
            "Task-shaped meta-tool: all session actions (including list and show) are currently "
            "unavailable on MCP until sessions retain a confined source snapshot."
        ),
    },
    "tg_scan": {
        "mode": "meta",
        "composes": ["tg_ruleset_scan", "tg_rulesets"],
        "actions": {
            "scan": {"native_required": False, "mutation": True, "embedded_fallback": False},
            "rulesets": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
        },
        "notes": (
            "Task-shaped meta-tool: built-in/inline ast-grep ruleset scanning "
            "(scan/rulesets). action='scan' is read-only by default; supplying "
            "write_baseline/write_suppressions writes a file to disk."
        ),
    },
    "tg_audit": {
        "mode": "meta",
        "composes": [
            "tg_audit_manifest_verify",
            "tg_audit_history",
            "tg_audit_diff",
            "tg_review_bundle_create",
            "tg_review_bundle_verify",
        ],
        "actions": {
            "manifest_verify": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
            "history": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
                "unavailable_reason": "Audit history directory reads are not retained through traversal.",
            },
            "diff": {"native_required": False, "mutation": False, "embedded_fallback": False},
            "bundle_create": {
                "native_required": False,
                "mutation": True,
                "embedded_fallback": False,
            },
            "bundle_verify": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
            },
        },
        "notes": (
            "Task-shaped meta-tool: rewrite audit manifest and review bundle operations "
            "(manifest_verify/diff/bundle_create/bundle_verify); history is unavailable on MCP "
            "until its directory stays retained through traversal. "
            "action='bundle_create' writes a bundle file when output_path is supplied; checkpoint_id "
            "is refused until checkpoint bytes are bound."
        ),
    },
    "tg_checkpoint": {
        "mode": "meta",
        "composes": ["tg_checkpoint_create", "tg_checkpoint_list", "tg_checkpoint_undo"],
        "actions": {
            "create": {
                "native_required": False,
                "mutation": True,
                "embedded_fallback": False,
                "available": False,
            },
            "list": {
                "native_required": False,
                "mutation": False,
                "embedded_fallback": False,
                "available": False,
            },
            "undo": {
                "native_required": False,
                "mutation": True,
                "embedded_fallback": False,
                "available": False,
            },
        },
        "notes": "Checkpoint actions are unavailable until MCP can retain their scope through traversal and restore.",
    },
    "tg_rewrite": {
        "mode": "meta",
        "composes": ["tg_rewrite_plan", "tg_rewrite_apply", "tg_rewrite_diff"],
        "actions": {
            "plan": {"native_required": True, "mutation": False, "embedded_fallback": False},
            "apply": {
                "native_required": True,
                "mutation": True,
                "embedded_fallback": False,
                "unsupported_options": ["checkpoint", "lint_cmd", "test_cmd"],
            },
            "diff": {"native_required": True, "mutation": False, "embedded_fallback": False},
        },
        "notes": (
            "Task-shaped meta-tool: native AST rewrite plan/apply/diff (plan/apply/diff). "
            "All actions require standalone native tg because MCP primary-path capabilities "
            "cannot be carried by the embedded fallback. Rewrite path must name one regular "
            "single-link file; directory scans are refused until descendant identities are "
            "retained through native discovery and rewrite. "
            "action='apply' is the mutation surface (writes files); action='diff' requires "
            "a standalone native tg binary. Checkpoint and external lint/test options are "
            "refused on the MCP file-scoped apply path."
        ),
    },
}


def _build_mcp_tool_capabilities() -> dict[str, dict[str, object]]:
    """Build the live `_MCP_TOOL_CAPABILITIES` registry (#98 build-precision must-fix #4).

    The 47 legacy entries (46 per-function tools plus ``tg_session``) are included ONLY
    when ``_legacy_tools_enabled()`` -- evaluated once here, at IMPORT time, the SAME
    read ``_register_legacy_tool`` uses for actual registration, so the two can never
    disagree within one running process (see that decorator's docstring).
    The 5 always-on singletons and 9 always-on meta tools are ALWAYS included, unconditionally.
    """
    capabilities: dict[str, dict[str, object]] = {}
    if _legacy_tools_enabled():
        capabilities.update({
            name: {
                "mode": "python-local",
                "native_required": False,
                "embedded_fallback": False,
                "native_required_options": [],
                "notes": "Runs without a standalone native tg binary.",
            }
            for name in _PYTHON_LOCAL_MCP_TOOLS
        })
        capabilities.update({
            name: {
                "mode": "embedded-safe",
                "native_required": False,
                "embedded_fallback": True,
                "native_required_options": (
                    [
                        "verify",
                        "audit_manifest",
                        "audit_signing_key",
                    ]
                    if name == "tg_rewrite_apply"
                    else []
                ),
                "notes": (
                    "Uses embedded rewrite fallback for simple requests when standalone "
                    "native tg is unavailable."
                ),
            }
            for name in _EMBEDDED_SAFE_MCP_TOOLS
        })
        capabilities.update({
            name: {
                "mode": "native-required",
                "native_required": True,
                "embedded_fallback": False,
                "native_required_options": [],
                "notes": "Requires a standalone native tg binary.",
            }
            for name in _NATIVE_REQUIRED_MCP_TOOLS
        })
        capabilities.update({
            name: {
                "mode": "unavailable",
                "available": False,
                "native_required": False,
                "embedded_fallback": False,
                "native_required_options": [],
                "notes": reason,
            }
            for name, reason in _UNAVAILABLE_MCP_TOOLS.items()
        })
        capabilities["tg_agent_capsule"]["notes"] = (
            "Runs without a standalone native tg binary for normal capsules; optional "
            "gpu_device_ids run a selected GPU evidence probe and report sidecar-routed "
            "GPU as unsupported."
        )
    capabilities.update({
        name: {
            "mode": "python-local",
            "native_required": False,
            "embedded_fallback": False,
            "native_required_options": [],
            "notes": "Always-on tool: runs without a standalone native tg binary.",
        }
        for name in _SINGLETON_MCP_TOOLS
    })
    capabilities["tg_batch"]["notes"] = (
        "Always-on tool: runs without a standalone native tg binary. Snapshot-backed batch items "
        "share the four-slot, 512 MiB process budget; a saturated slot returns retryable "
        "resource_limit."
    )
    meta_tools = (
        (*_META_MCP_TOOLS, *_LEGACY_META_MCP_TOOLS) if _legacy_tools_enabled() else _META_MCP_TOOLS
    )
    for name in meta_tools:
        entry = dict(_META_MCP_TOOL_CAPABILITIES[name])
        actions = cast(dict[str, dict[str, object]], entry["actions"])
        # Aggregate top-level native_required/embedded_fallback (True if ANY action needs it)
        # so a client reading only the flat fields -- the shape every legacy tool entry
        # already has -- still gets a correct, if coarser, signal; `actions` carries the
        # precise per-action detail for a client that reads deeper.
        entry["native_required"] = any(bool(flags["native_required"]) for flags in actions.values())
        entry["embedded_fallback"] = any(
            bool(flags["embedded_fallback"]) for flags in actions.values()
        )
        entry["native_required_options"] = []
        capabilities[name] = entry
    # Always-on singletons and legacy entries in _PYTHON_LOCAL_MCP_TOOLS must not overwrite
    # a route's explicit fail-closed status.
    for name, reason in _UNAVAILABLE_MCP_TOOLS.items():
        if name in capabilities:
            capabilities[name] = {
                "mode": "unavailable",
                "available": False,
                "native_required": False,
                "embedded_fallback": False,
                "native_required_options": [],
                "notes": reason,
            }
    snapshot_note = (
        "Reads from a bounded private snapshot (64 MiB per file, 128 MiB per scan, 200,000 entries; four concurrent scans share a 512 MiB process budget). "
        "Windows directory scopes require a local fixed NTFS volume; result paths map back to "
        "the caller's source paths."
    )
    for name in _SNAPSHOT_MCP_TOOLS:
        capability = capabilities.get(name)
        if capability is not None and capability.get("mode") != "unavailable":
            capability["notes"] = snapshot_note
    if "tg_file_imports" in capabilities:
        capabilities["tg_file_imports"]["notes"] = (
            "Parses bytes read from the opened confined source file and reports raw imports only; "
            "target resolution is marked incomplete because sibling modules and project config "
            "are not read by caller path."
        )
    return capabilities


_MCP_TOOL_CAPABILITIES: dict[str, dict[str, object]] = _build_mcp_tool_capabilities()


def _mcp_capabilities_payload() -> dict[str, Any]:
    native_tg, native_error = _self._resolve_native_tg_binary_for_mcp()
    native_path: str | None = None
    if native_tg is not None:
        native_path = str(native_tg)
        if native_path.startswith("\\\\?\\UNC\\"):
            native_path = "\\\\" + native_path[len("\\\\?\\UNC\\") :]
        elif native_path.startswith("\\\\?\\"):
            native_path = native_path[len("\\\\?\\") :]
    native_tg_payload: dict[str, Any] = {
        "available": native_tg is not None,
        "path": native_path,
    }
    if native_error is not None:
        native_tg_payload["error"] = native_error
    return {
        "version": _json_output_version(),
        "mcp_contract_version": _TG_MCP_SERVER_CONTRACT_VERSION,
        "schema_version": _json_output_version(),
        "routing_backend": "MCPRuntime",
        "routing_reason": "mcp-capabilities",
        "sidecar_used": False,
        "mcp_protocol_version": types.LATEST_PROTOCOL_VERSION,
        "mcp_supported_protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "cli_version": _mcp_server_version(),
        "native_tg": native_tg_payload,
        "embedded_rewrite": {
            "available": _self._embedded_rewrite_available(),
            "mcp_fallback_available": False,
        },
        "tools": [
            {"name": name, **capability}
            for name, capability in sorted(_MCP_TOOL_CAPABILITIES.items())
        ],
    }


def _inject_mcp_contract_fields(result_json: str) -> str:
    """H9: inject mcp_contract_version and schema_version into every tool JSON envelope.

    Operates on the final serialized string so it works uniformly across all tool
    code-paths regardless of which builder produced the underlying dict.  No-ops for
    non-dict JSON (arrays, primitives) to stay safe.

    M14 (retired behavior): ``mcp_contract_version`` is a HARD assignment -- the
    central const (``_TG_MCP_SERVER_CONTRACT_VERSION``) ALWAYS wins. The retired form
    was ``setdefault``, which let a tool payload's OWN top-level ``mcp_contract_version``
    literal (a stale hardcode, or a forked value copied from an older contract) WIN and
    skirt the central const -- a forked literal defeats the point of a single source of
    truth. ``schema_version`` deliberately stays ``setdefault``: it is the JSON-output
    version only by default, and a tool with a DOMAIN meaning for that exact key keeps
    it (``tg_doctor`` documents top-level ``schema_version: 2`` as the doctor JSON
    schema version, distinct from the MCP output version; clobbering it would break
    consumers -- see harness_api.md).
    """
    try:
        payload = json.loads(result_json)
    except (json.JSONDecodeError, ValueError):
        return result_json
    if not isinstance(payload, dict):
        return result_json
    payload["mcp_contract_version"] = _self._TG_MCP_SERVER_CONTRACT_VERSION
    payload.setdefault("schema_version", _json_output_version())
    # AGT-07 Task 09: construct the typed CompletenessEvidence record internally and project
    # back out via to_legacy_dict() for this tool's existing external `incomplete` shape --
    # behavior-preserving (byte-identical to the prior direct unified_incomplete_envelope call).
    payload.setdefault("incomplete", _completeness.project(payload).to_legacy_dict())
    return json.dumps(payload, indent=2)


# audit A1: plan-bound apply / TOCTOU. tg_rewrite_plan emits a stable plan_digest
# derived from the normalized request plus the sorted pre-image content hashes of
# every site it would touch. tg_rewrite_apply can be passed expected_plan_digest /
# expected_match_count; when supplied they are recomputed against the *current*
# tree before any edit is written and the apply is refused with code="plan_drift"
# if reality diverged from what was previewed. Enforced only when supplied so the
# default plan -> apply flow stays fully back-compatible.
_PLAN_DIGEST_VERSION = "tg-plan-digest-v1"


@_register_tool  # type: ignore
def tg_mcp_capabilities(summary: bool = False) -> str:
    """Report MCP tool availability for the current runtime."""
    try:
        if summary:
            from tensor_grep.cli.mcp_compact import (
                build_capabilities_summary_payload,
                finalize_capabilities_summary,
            )

            native_tg, _native_error = _self._resolve_native_tg_binary_for_mcp()
            summary_payload = build_capabilities_summary_payload(
                version=_json_output_version(),
                mcp_contract_version=_self._TG_MCP_SERVER_CONTRACT_VERSION,
                cli_version=_mcp_server_version(),
                native_available=native_tg is not None,
                embedded_rewrite_available=bool(_self._embedded_rewrite_available()),
                legacy_tools_enabled=bool(_legacy_tools_enabled()),
                total_tools=len(_MCP_TOOL_CAPABILITIES),
                meta_tools=sorted(
                    (*_META_MCP_TOOLS, *_LEGACY_META_MCP_TOOLS)
                    if _legacy_tools_enabled()
                    else _META_MCP_TOOLS
                ),
                singleton_tools=sorted(_SINGLETON_MCP_TOOLS),
            )
            if reason := batch_override_error():
                summary_payload["native_tg_error"] = reason
            injected = _self._inject_mcp_contract_fields(json.dumps(summary_payload, indent=2))
            return finalize_capabilities_summary(injected)
        return _self._inject_mcp_contract_fields(
            json.dumps(_self._mcp_capabilities_payload(), indent=2)
        )
    except Exception as exc:
        _log_tool_exception("tg_mcp_capabilities", exc)
        return _self._inject_mcp_contract_fields(
            json.dumps(
                {
                    "version": _json_output_version(),
                    "error": {
                        "code": "internal_error",
                        "message": f"Capabilities failed: {_safe_exception_class_name(exc)}",
                        "retryable": False,
                    },
                },
                indent=2,
            )
        )


def tg_sql(
    query: str,
    path: str = ".",
    limit: int = 100,
    max_repo_files: int = _DEFAULT_MCP_REPO_SCAN_LIMIT,
    deadline: float = 2.0,
    scan_deadline: float = 30.0,
) -> str:
    """Execute a read-only SQL query over AST symbols and imports (for tg_batch kind='sql')."""
    import contextlib
    import io

    import typer

    from tensor_grep.cli.sql_query import sql_command

    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return _self._inject_mcp_contract_fields(
            json.dumps(
                {
                    "error": {
                        "code": "invalid_input",
                        "message": "limit must be a positive integer.",
                    }
                },
                indent=2,
            )
        )
    if (
        isinstance(max_repo_files, bool)
        or not isinstance(max_repo_files, int)
        or max_repo_files < 1
    ):
        return _self._inject_mcp_contract_fields(
            json.dumps(
                {
                    "error": {
                        "code": "invalid_input",
                        "message": "max_repo_files must be a positive integer.",
                    }
                },
                indent=2,
            )
        )

    if not is_positive_finite_deadline(deadline):
        return _self._inject_mcp_contract_fields(
            json.dumps(
                {
                    "error": {
                        "code": "invalid_input",
                        "message": "deadline must be a positive number of seconds.",
                    }
                },
                indent=2,
            )
        )
    if not is_positive_finite_deadline(scan_deadline):
        return _self._inject_mcp_contract_fields(
            json.dumps(
                {
                    "error": {
                        "code": "invalid_input",
                        "message": "scan_deadline must be a positive number of seconds.",
                    }
                },
                indent=2,
            )
        )

    try:
        with confined_mcp_scan_snapshot(path, label="path") as (_, snapshot):
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    sql_command(
                        arg1=str(snapshot.scan_path),
                        arg2=query,
                        query_file=None,
                        limit=limit,
                        max_repo_files=max_repo_files,
                        deadline=deadline,
                        scan_deadline=scan_deadline,
                        json_output=True,
                    )
            except (typer.Exit, SystemExit):
                # sql_command emits its structured JSON before exiting on invalid SQL.
                pass
            raw = buf.getvalue().strip()
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {
                    "error": {
                        "code": "internal_error",
                        "message": "sql_command returned invalid JSON",
                        "retryable": False,
                    }
                }
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                if (
                    parsed.get("deadline_exceeded") is True
                    or parsed["error"] == "query_deadline_exceeded"
                ):
                    parsed["error"] = {"code": "deadline_exceeded", "message": parsed["error"]}
                    parsed["result_incomplete"] = True
                    parsed.setdefault("incomplete_reason_class", "deadline")
                    parsed.setdefault("incomplete_reason", "deadline")
                else:
                    parsed["error"] = {"code": "invalid_input", "message": parsed["error"]}
            if isinstance(parsed, dict):
                parsed = remap_mcp_snapshot_payload(parsed, snapshot)
    except PathConfinementError as exc:
        parsed = {"error": {"code": "invalid_input", "message": str(exc)}}
    except Exception as exc:
        _log_tool_exception("tg_sql", exc)
        parsed = {"error": _sanitized_tool_error("tg_sql", exc)}
    return _self._inject_mcp_contract_fields(json.dumps(parsed, indent=2))


@_register_tool  # type: ignore
def tg_discover_tools(intent: str, limit: int = 5) -> str:
    """Search the full MCP tool catalog by intent and return top matching tools."""
    try:
        from tensor_grep.cli.mcp_tool_discovery import discover_mcp_tools

        return _self._inject_mcp_contract_fields(discover_mcp_tools(intent, limit=limit))
    except Exception as exc:
        _log_tool_exception("tg_discover_tools", exc)
        return _self._inject_mcp_contract_fields(
            json.dumps({"error": _sanitized_tool_error("tg_discover_tools", exc)}, indent=2)
        )
