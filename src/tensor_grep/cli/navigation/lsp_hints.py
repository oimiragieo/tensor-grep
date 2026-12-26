"""Zero-latency contextual hints when optional semantic LSP providers are missing."""

from __future__ import annotations

import inspect
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tensor_grep.cli.lsp_provider_setup import (
    _find_on_path,
    canonical_language,
    fallback_mode_label,
    ignored_provider_notices,
    inspect_provider_command,
    resolved_provider_command,
    supported_lsp_languages,
)
from tensor_grep.core.lang_suffixes import TS_SUFFIXES

_NODE_MANAGED_LANGUAGES: frozenset[str] = frozenset({"python", "javascript", "typescript", "php"})
_SYSTEM_PATH_LANGUAGES: frozenset[str] = frozenset({"c", "cpp", "java", "lua"})
_TOOLCHAIN_OPT_IN_LANGUAGES: frozenset[str] = frozenset({"rust", "go", "csharp"})
_EXTERNAL_SDK_LANGUAGES: frozenset[str] = frozenset({"kotlin", "swift"})
_DARWIN_SWIFT_PATHS: tuple[str, ...] = (
    "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/sourcekit-lsp",
    "/Library/Developer/CommandLineTools/usr/bin/sourcekit-lsp",
)
_DEFAULT_RESOLVED_PROVIDER_COMMAND = resolved_provider_command
_MAX_MATCHED_RESULT_DEPTH = 32
_MAX_MATCHED_RESULT_NODES = 10_000
_PROVIDER_LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    **dict.fromkeys(TS_SUFFIXES, "typescript"),
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    ".cs": "csharp",
    ".php": "php",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".swift": "swift",
    ".lua": "lua",
}


def _accepts_kwarg(func: Any, name: str) -> bool:
    params = inspect.signature(func).parameters.values()
    return any(p.name == name or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


def resolve_lsp_command(
    language: str,
    *,
    managed_root: Path | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Check whether an LSP binary is available via filesystem/PATH lookup only.

    Never spawns a subprocess and never mutates disk. Fails soft (marks
    ``indeterminate=True``) when filesystem or environment lookup errors occur.
    """
    normalized = canonical_language(language)
    if normalized not in set(supported_lsp_languages()):
        return {"language": normalized, "available": False, "command": None}
    try:
        if normalized == "swift":
            # Avoid lsp_provider_setup._swift_command()'s darwin `xcrun` subprocess probe.
            found = _find_on_path(["sourcekit-lsp"], workspace_root)
            if not found and sys.platform == "darwin":
                for candidate in _DARWIN_SWIFT_PATHS:
                    if Path(candidate).is_file():
                        found = candidate
                        break
            if not found and sys.platform == "darwin" and _find_on_path(["xcrun"], workspace_root):
                return {
                    "language": normalized,
                    "available": False,
                    "command": None,
                    "indeterminate": True,
                }
            command = [found] if found else None
        else:
            if resolved_provider_command is not _DEFAULT_RESOLVED_PROVIDER_COMMAND:
                if _accepts_kwarg(resolved_provider_command, "workspace_root"):
                    command = resolved_provider_command(
                        normalized, managed_root=managed_root, workspace_root=workspace_root
                    )
                else:
                    command = resolved_provider_command(normalized, managed_root=managed_root)
                if command is None and normalized == "rust":
                    inspection = (
                        inspect_provider_command(
                            "rust", managed_root=managed_root, workspace_root=workspace_root
                        )
                        if _accepts_kwarg(inspect_provider_command, "workspace_root")
                        else inspect_provider_command("rust", managed_root=managed_root)
                    )
                    if inspection["command_source"] == "rustup_proxy_missing_component":
                        return {
                            "language": normalized,
                            "available": False,
                            "command": None,
                            "command_source": inspection["command_source"],
                            "remediation": inspection["remediation"],
                        }
            else:
                inspection = (
                    inspect_provider_command(
                        normalized, managed_root=managed_root, workspace_root=workspace_root
                    )
                    if _accepts_kwarg(inspect_provider_command, "workspace_root")
                    else inspect_provider_command(normalized, managed_root=managed_root)
                )
                command = inspection["command"]
                if (
                    not inspection["available"]
                    and inspection["command_source"] == "rustup_proxy_missing_component"
                ):
                    return {
                        "language": normalized,
                        "available": False,
                        "command": None,
                        "command_source": inspection["command_source"],
                        "remediation": inspection["remediation"],
                    }
    except (OSError, RuntimeError, ValueError, RecursionError):
        return {
            "language": normalized,
            "available": False,
            "command": None,
            "indeterminate": True,
        }
    return {
        "language": normalized,
        "available": bool(command),
        "command": command,
    }


def detect_languages_from_paths(paths: Iterable[str | Path]) -> list[str]:
    """Return sorted unique supported LSP language names inferred from *paths*."""
    detected: set[str] = set()
    for current in paths:
        language = _PROVIDER_LANGUAGE_BY_SUFFIX.get(Path(current).suffix.lower())
        if language:
            detected.add(language)
    return sorted(detected)


def build_missing_lsp_hint(
    languages: Iterable[str],
    *,
    resolution_gaps: Iterable[dict[str, Any]] | None = None,
    workspace_root: Path | None = None,
) -> str | None:
    """Return a concise single-line hint if any supported language lacks an LSP binary.

    Returns ``None`` when all normalized supported languages have an available LSP binary
    or when no supported languages are provided.
    """
    supported = set(supported_lsp_languages())
    normalized_languages: list[str] = []
    seen: set[str] = set()
    for raw in languages:
        lang = canonical_language(str(raw))
        if lang in supported and lang not in seen:
            seen.add(lang)
            normalized_languages.append(lang)

    missing: list[str] = []
    missing_details: dict[str, dict[str, Any]] = {}
    pass_workspace_root = _accepts_kwarg(resolve_lsp_command, "workspace_root")
    for lang in normalized_languages:
        resolved = (
            resolve_lsp_command(lang, workspace_root=workspace_root)
            if pass_workspace_root
            else resolve_lsp_command(lang)
        )
        if resolved.get("indeterminate") is True:
            continue
        if not resolved.get("available"):
            missing.append(lang)
            missing_details[lang] = resolved

    if not missing:
        return None

    hint = _missing_hint_text(missing, missing_details, resolution_gaps)
    try:
        notices = [n for lang in missing for n in ignored_provider_notices(lang, workspace_root)]
    except (OSError, RuntimeError, ValueError):
        notices = []
    if not notices:
        return hint
    # Something was found and passed over, so "not installed" would be wrong.
    hint = hint.replace("LSP not installed", "LSP not available", 1)
    return f"{hint} Note: {'; '.join(dict.fromkeys(notices))}."


def _missing_hint_text(
    missing: list[str],
    missing_details: dict[str, dict[str, Any]],
    resolution_gaps: Iterable[dict[str, Any]] | None,
) -> str:
    fallback_label = fallback_mode_label(missing, resolution_gaps=resolution_gaps)
    rust_broken_proxy = (
        missing_details.get("rust", {}).get("command_source") == "rustup_proxy_missing_component"
    )
    if missing == ["rust"] and rust_broken_proxy:
        return (
            "Optional rust LSP not installed (rustup proxy lacks 'rust-analyzer' component; "
            f"using {fallback_label}). Run 'rustup component add rust-analyzer' or "
            "'tg lsp-setup --include-toolchain-providers', or verify with 'tg doctor --with-lsp'."
        )

    langs_label = ", ".join(missing)
    node_missing = [lang for lang in missing if lang in _NODE_MANAGED_LANGUAGES]
    system_missing = [lang for lang in missing if lang in _SYSTEM_PATH_LANGUAGES]
    toolchain_missing = [lang for lang in missing if lang in _TOOLCHAIN_OPT_IN_LANGUAGES]
    external_missing = [lang for lang in missing if lang in _EXTERNAL_SDK_LANGUAGES]
    categories_present = sum(
        bool(group) for group in (node_missing, system_missing, toolchain_missing, external_missing)
    )
    if categories_present == 1:
        if toolchain_missing:
            if rust_broken_proxy:
                return (
                    f"Optional {langs_label} LSP not installed (rustup proxy lacks "
                    f"'rust-analyzer' component; using {fallback_label}). "
                    "Run 'rustup component add rust-analyzer' for rust or "
                    "'tg lsp-setup --include-toolchain-providers' "
                    f"for {'/'.join(toolchain_missing)}, or verify with 'tg doctor --with-lsp'."
                )
            return (
                f"Optional {langs_label} LSP not installed (using {fallback_label}). "
                "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp' "
                "to enable semantic LSP."
            )
        if external_missing or system_missing:
            return (
                f"Optional {langs_label} LSP not installed (using {fallback_label}). "
                "Install the language server on PATH and verify with 'tg doctor --with-lsp'."
            )
        return (
            f"Optional {langs_label} LSP not installed (using {fallback_label}). "
            "Run 'tg lsp-setup' or 'tg doctor --with-lsp' to enable semantic LSP."
        )

    steps: list[str] = []
    if node_missing:
        steps.append(f"run 'tg lsp-setup' for {'/'.join(node_missing)}")
    if toolchain_missing:
        if rust_broken_proxy:
            if toolchain_missing == ["rust"]:
                steps.append(
                    "run 'rustup component add rust-analyzer' or "
                    "'tg lsp-setup --include-toolchain-providers' for rust"
                )
            else:
                steps.append(
                    "run 'rustup component add rust-analyzer' for rust or "
                    f"'tg lsp-setup --include-toolchain-providers' for {'/'.join(toolchain_missing)}"
                )
        else:
            steps.append(
                f"run 'tg lsp-setup --include-toolchain-providers' for {'/'.join(toolchain_missing)}"
            )
    path_missing = [*system_missing, *external_missing]
    if path_missing:
        steps.append(f"install the language server on PATH for {'/'.join(path_missing)}")
    actions = "; ".join(steps)
    return (
        f"Optional {langs_label} LSP not installed (using {fallback_label}). "
        f"To enable semantic LSP, {actions}, then verify with 'tg doctor --with-lsp'."
    )


def _extract_matched_result_paths(payload: dict[str, Any]) -> list[str]:
    """Return deduplicated file paths from matched definitions, references, and callers."""
    paths: list[str] = []
    seen: set[str] = set()
    seen_depth: dict[int, int] = {}
    # O(depth) cursor stack: (items, next_index, depth)
    stack: list[tuple[list[Any], int, int]] = []
    for key in ("callers", "references", "definitions"):
        items = payload.get(key)
        if isinstance(items, list) and items:
            stack.append((items, 0, 0))

    nodes_visited = 0
    while stack:
        items, index, depth = stack[-1]
        if index == 0:
            list_id = id(items)
            prev_list_depth = seen_depth.get(list_id)
            if depth > _MAX_MATCHED_RESULT_DEPTH or (
                prev_list_depth is not None and prev_list_depth <= depth
            ):
                stack.pop()
                continue
            seen_depth[list_id] = depth
        if index >= len(items):
            stack.pop()
            continue
        stack[-1] = (items, index + 1, depth)
        nodes_visited += 1
        if nodes_visited > _MAX_MATCHED_RESULT_NODES:
            break
        current = items[index]
        if not isinstance(current, dict):
            continue
        current_id = id(current)
        prev_depth = seen_depth.get(current_id)
        if prev_depth is not None and prev_depth <= depth:
            continue
        seen_depth[current_id] = depth
        file_path = current.get("file")
        if isinstance(file_path, str) and file_path and file_path not in seen:
            seen.add(file_path)
            paths.append(file_path)
        if depth >= _MAX_MATCHED_RESULT_DEPTH:
            continue
        for nested_key in ("callers", "references"):
            nested = current.get(nested_key)
            if isinstance(nested, list) and nested:
                stack.append((nested, 0, depth + 1))
    return paths


def _resolution_gap_languages(payload: dict[str, Any]) -> list[str]:
    """Return supported LSP languages with missing extractor or parser resolution gaps."""
    raw_gaps = payload.get("resolution_gaps")
    if not isinstance(raw_gaps, list):
        return []
    supported = set(supported_lsp_languages())
    languages: list[str] = []
    seen: set[str] = set()
    for gap in raw_gaps:
        if not isinstance(gap, dict):
            continue
        raw_lang = gap.get("language")
        if not isinstance(raw_lang, str) or not raw_lang.strip():
            continue
        lang = canonical_language(raw_lang.strip())
        if lang not in supported or lang in seen:
            continue
        reason = str(gap.get("reason") or "").lower()
        if (
            "no registered language extractor" in reason
            or "required parser/grammar is not installed" in reason
        ):
            seen.add(lang)
            languages.append(lang)
    return languages


def attach_missing_lsp_hint(
    payload: dict[str, Any],
    *,
    languages: Iterable[str] | None = None,
    paths: Iterable[str | Path] | None = None,
    workspace_root: Path | None = None,
) -> None:
    """Attach ``lsp_hint`` to *payload* only when LSP is not proven and a provider is missing."""
    if payload.get("lsp_proof") is True:
        payload.pop("lsp_hint", None)
        return
    base_languages = (
        list(languages) if languages is not None else detect_languages_from_paths(paths or ())
    )
    matched_paths = _extract_matched_result_paths(payload)
    merged_languages = [*base_languages, *detect_languages_from_paths(matched_paths)]
    if not matched_paths:
        merged_languages.extend(_resolution_gap_languages(payload))

    resolved_languages: list[str] = []
    seen_languages: set[str] = set()
    for raw_lang in merged_languages:
        lang = canonical_language(str(raw_lang))
        if lang and lang not in seen_languages:
            seen_languages.add(lang)
            resolved_languages.append(lang)

    effective_workspace_root = workspace_root
    if effective_workspace_root is None:
        raw_path = payload.get("path")
        if isinstance(raw_path, (str, Path)) and str(raw_path):
            effective_workspace_root = Path(str(raw_path))
    raw_gaps = payload.get("resolution_gaps")
    resolution_gaps = raw_gaps if isinstance(raw_gaps, list) else None
    hint = build_missing_lsp_hint(
        resolved_languages,
        resolution_gaps=resolution_gaps,
        workspace_root=effective_workspace_root,
    )
    if hint is not None:
        payload["lsp_hint"] = hint
    else:
        payload.pop("lsp_hint", None)
