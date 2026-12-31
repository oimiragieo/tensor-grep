"""Health/proof fields for external-LSP provider status dicts.

Split out of ``lsp_external_provider`` (size limit). Pure functions over a status dict; the
provider module re-imports both names so existing importers keep working.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tensor_grep.cli.lsp_provider_setup import canonical_language
from tensor_grep.cli.lsp_stderr import _doctor_lsp_workspace_error_lines


def _recent_stderr(lines: list[str]) -> list[str]:
    """The last three lines, but a workspace error is never dropped for a harmless line."""
    errors = _doctor_lsp_workspace_error_lines(lines)
    return ([line for line in lines if line not in errors] + errors)[-3:]


def _provider_health_status(status: dict[str, Any]) -> str:
    if not status.get("available"):
        return "missing"
    if status.get("last_error"):
        return "unhealthy"
    if status.get("running") and (status.get("initialized") or status.get("capabilities")):
        return "ready"
    if status.get("running"):
        return "running_unverified"
    return "available_unverified"


def _attach_lsp_proof_fields(status: dict[str, Any]) -> dict[str, Any]:
    health_status = str(status.get("health_status", _provider_health_status(status)))
    health_check = str(status.get("health_check", "not_run"))
    status.setdefault("lsp_provider_response", False)
    lsp_proof = (
        bool(status.get("available"))
        and health_status == "ready"
        and status.get("lsp_provider_response") is True
    )
    status["health_status"] = health_status
    status["health_check"] = health_check
    status["lsp_proof"] = lsp_proof
    if lsp_proof:
        status.pop("not_lsp_proof_reason", None)
        stderr_tail = [str(item) for item in status.get("stderr_tail", []) if str(item)]
        provider_warnings = [
            item
            for item in stderr_tail
            if "sre module mismatch" in item.lower()
            or "_sre" in item.lower()
            or "abi mismatch" in item.lower()
        ]
        other_stderr = [item for item in stderr_tail if item not in provider_warnings]
        if provider_warnings:
            status["provider_warnings"] = provider_warnings[-3:]
            status["provider_warning_status"] = "non_current_diagnostic"
            status["provider_warning_remediation"] = (
                "Managed provider proof succeeded, but provider stderr previously reported a "
                "Python runtime or stdlib mismatch. Re-run `tg lsp-setup` after clearing "
                "inherited PYTHONHOME/PYTHONPATH or inspect `tg doctor --with-lsp --json`."
            )
            status["stderr_tail"] = []
            status["stderr_tail_suppressed"] = True
            if other_stderr:
                status["provider_recent_stderr"] = _recent_stderr(other_stderr)
        elif stderr_tail:
            status["provider_recent_stderr"] = _recent_stderr(stderr_tail)
            status["stderr_tail"] = []
            status["stderr_tail_suppressed"] = True
        return status
    if not status.get("available"):
        if status.get("command_source") == "rustup_proxy_missing_component":
            remediation = str(
                status.get("remediation")
                or "Run 'rustup component add rust-analyzer' or "
                "'tg lsp-setup --include-toolchain-providers'."
            ).strip()
            reason = (
                "Rustup proxy lacks the 'rust-analyzer' component for the active toolchain. "
                f"{remediation}"
            )
            status["lsp_missing_component_remediation"] = remediation
        else:
            reason = "Provider binary is unavailable."
    elif health_status == "available_unverified" and health_check == "not_run":
        reason = "Provider binary is available but health was not verified."
    elif health_status == "unhealthy":
        reason = "Provider semantic health probe failed or timed out."
    elif health_status == "ready" and status.get("lsp_provider_response") is not True:
        reason = "Provider initialized, but semantic health has not been verified in this session."
    else:
        reason = "Provider has not completed a successful initialization probe."
    status["not_lsp_proof_reason"] = reason
    return status


def _build_base_provider_status(
    *,
    language: str,
    workspace_root: str,
    available: bool,
    health_status: str,
    command: list[str],
    command_source: str,
    managed_provider_root: str,
    last_error: str | None,
    request_timeout_seconds: float,
    initialize_timeout_seconds: float,
) -> dict[str, Any]:
    return {
        "language": language.lower(),
        "workspace_root": workspace_root,
        "available": available,
        "health_status": health_status,
        "health_check": "not_run",
        "running": False,
        "command": command,
        "command_source": command_source,
        "managed_provider_root": managed_provider_root,
        "initialized": False,
        "capabilities": {},
        "last_error": last_error,
        "opened_documents": 0,
        "request_timeout_seconds": request_timeout_seconds,
        "initialize_timeout_seconds": initialize_timeout_seconds,
        "cooldown_remaining_s": 0.0,
    }


def build_missing_provider_status(
    *,
    language: str,
    workspace_root: str,
    managed_provider_root: str,
    last_error: str,
    request_timeout_seconds: float,
    initialize_timeout_seconds: float,
    command_source: str = "missing",
    remediation: str | None = None,
) -> dict[str, Any]:
    """Build a missing-provider status dict and attach LSP proof fields."""
    status = _build_base_provider_status(
        language=language,
        workspace_root=workspace_root,
        available=False,
        health_status="missing",
        command=[],
        command_source=command_source,
        managed_provider_root=managed_provider_root,
        last_error=last_error,
        request_timeout_seconds=request_timeout_seconds,
        initialize_timeout_seconds=initialize_timeout_seconds,
    )
    if remediation is not None:
        status["remediation"] = remediation
    return _attach_lsp_proof_fields(status)


def build_available_unverified_provider_status(
    *,
    language: str,
    workspace_root: str,
    command: list[str],
    command_source: str,
    managed_provider_root: str,
    request_timeout_seconds: float,
    initialize_timeout_seconds: float,
) -> dict[str, Any]:
    """Build an unverified available-provider status dict and attach LSP proof fields."""
    return _attach_lsp_proof_fields(
        _build_base_provider_status(
            language=language,
            workspace_root=workspace_root,
            available=True,
            health_status="available_unverified",
            command=command,
            command_source=command_source,
            managed_provider_root=managed_provider_root,
            last_error=None,
            request_timeout_seconds=request_timeout_seconds,
            initialize_timeout_seconds=initialize_timeout_seconds,
        )
    )


_MAX_DOCUMENT_SYMBOL_DEPTH = 64
_MAX_DOCUMENT_SYMBOL_NODES = 10_000


def _document_symbol_names(result: object) -> list[str]:
    if not isinstance(result, list):
        return []
    names: list[str] = []
    # O(depth) cursor stack: (items, next_index, depth)
    stack: list[tuple[list[Any], int, int]] = [(result, 0, 1)]
    visited = 0
    while stack:
        items, index, depth = stack[-1]
        if index >= len(items):
            stack.pop()
            continue
        stack[-1] = (items, index + 1, depth)
        visited += 1
        if visited > _MAX_DOCUMENT_SYMBOL_NODES:
            raise ValueError("documentSymbol response exceeded nesting/node limit")
        if depth > _MAX_DOCUMENT_SYMBOL_DEPTH:
            raise ValueError("documentSymbol response exceeded nesting/node limit")
        item = items[index]
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str):
            names.append(name)
        children = item.get("children")
        if isinstance(children, list) and children:
            if depth + 1 > _MAX_DOCUMENT_SYMBOL_DEPTH:
                raise ValueError("documentSymbol response exceeded nesting/node limit")
            stack.append((children, 0, depth + 1))
    return names


def _document_symbol_result_contains(result: object, expected_symbol: str) -> bool:
    return expected_symbol in _document_symbol_names(result)


def _lookup_configuration_section(settings: dict[str, Any], section: object) -> Any:
    if not isinstance(section, str) or not section:
        return settings
    current: Any = settings
    for part in section.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _health_probe_document(language: str, workspace_root: Path) -> dict[str, str]:
    normalized = canonical_language(language)
    probes = {
        "python": (
            "__tg_lsp_health_probe.py",
            "python",
            "def tg_lsp_health_probe():\n    return 1\n",
            "tg_lsp_health_probe",
        ),
        "javascript": (
            "__tg_lsp_health_probe.js",
            "javascript",
            "function tgLspHealthProbe() { return 1; }\n",
            "tgLspHealthProbe",
        ),
        "typescript": (
            "__tg_lsp_health_probe.ts",
            "typescript",
            "function tgLspHealthProbe(): number { return 1; }\n",
            "tgLspHealthProbe",
        ),
        "go": (
            "__tg_lsp_health_probe.go",
            "go",
            "package main\n\nfunc tgLspHealthProbe() int { return 1 }\n",
            "tgLspHealthProbe",
        ),
        "rust": (
            "__tg_lsp_health_probe.rs",
            "rust",
            "fn tg_lsp_health_probe() -> i32 { 1 }\n",
            "tg_lsp_health_probe",
        ),
        "java": (
            "__TgLspHealthProbe.java",
            "java",
            "class TgLspHealthProbe { int tgLspHealthProbe() { return 1; } }\n",
            "TgLspHealthProbe",
        ),
        "c": (
            "__tg_lsp_health_probe.c",
            "c",
            "int tg_lsp_health_probe(void) { return 1; }\n",
            "tg_lsp_health_probe",
        ),
        "cpp": (
            "__tg_lsp_health_probe.cpp",
            "cpp",
            "int tg_lsp_health_probe() { return 1; }\n",
            "tg_lsp_health_probe",
        ),
        "csharp": (
            "__TgLspHealthProbe.cs",
            "csharp",
            "class TgLspHealthProbe { int Probe() { return 1; } }\n",
            "TgLspHealthProbe",
        ),
        "php": (
            "__tg_lsp_health_probe.php",
            "php",
            "<?php function tg_lsp_health_probe() { return 1; }\n",
            "tg_lsp_health_probe",
        ),
        "kotlin": (
            "__TgLspHealthProbe.kt",
            "kotlin",
            "fun tgLspHealthProbe(): Int = 1\n",
            "tgLspHealthProbe",
        ),
        "swift": (
            "__TgLspHealthProbe.swift",
            "swift",
            "func tgLspHealthProbe() -> Int { return 1 }\n",
            "tgLspHealthProbe",
        ),
        "lua": (
            "__tg_lsp_health_probe.lua",
            "lua",
            "function tg_lsp_health_probe()\n  return 1\nend\n",
            "tg_lsp_health_probe",
        ),
    }
    filename, language_id, text, symbol = probes.get(
        normalized,
        (
            "__tg_lsp_health_probe.txt",
            normalized,
            "tg_lsp_health_probe\n",
            "tg_lsp_health_probe",
        ),
    )
    return {
        "uri": (workspace_root.resolve() / filename).as_uri(),
        "language_id": language_id,
        "text": text,
        "symbol": symbol,
    }
