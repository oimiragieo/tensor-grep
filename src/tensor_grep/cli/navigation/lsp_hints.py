"""Zero-latency contextual hints when optional semantic LSP providers are missing."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tensor_grep.cli.lsp_provider_setup import (
    canonical_language,
    inspect_provider_command,
    resolved_provider_command,
    supported_lsp_languages,
)

_DEFAULT_RESOLVED_PROVIDER_COMMAND = resolved_provider_command

_NODE_MANAGED_LANGUAGES: frozenset[str] = frozenset({"python", "javascript", "typescript", "php"})
_SYSTEM_PATH_LANGUAGES: frozenset[str] = frozenset({"c", "cpp", "java", "lua"})
_TOOLCHAIN_OPT_IN_LANGUAGES: frozenset[str] = frozenset({"rust", "go", "csharp"})
_EXTERNAL_SDK_LANGUAGES: frozenset[str] = frozenset({"kotlin", "swift"})
_PARSER_BACKED_LANGUAGES: frozenset[str] = frozenset({
    "python",
    "javascript",
    "typescript",
    "rust",
    "go",
    "java",
    "php",
    "csharp",
    "c",
    "cpp",
})
_DARWIN_SWIFT_PATHS: tuple[str, ...] = (
    "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/sourcekit-lsp",
    "/Library/Developer/CommandLineTools/usr/bin/sourcekit-lsp",
)


def resolve_lsp_command(language: str, *, managed_root: Path | None = None) -> dict[str, Any]:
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
            found = shutil.which("sourcekit-lsp")
            if not found and sys.platform == "darwin":
                for candidate in _DARWIN_SWIFT_PATHS:
                    if Path(candidate).is_file():
                        found = candidate
                        break
            if not found and sys.platform == "darwin" and shutil.which("xcrun"):
                return {
                    "language": normalized,
                    "available": False,
                    "command": None,
                    "indeterminate": True,
                }
            command = [found] if found else None
        elif (
            normalized == "rust" and resolved_provider_command is _DEFAULT_RESOLVED_PROVIDER_COMMAND
        ):
            inspection = inspect_provider_command("rust", managed_root=managed_root)
            return {
                "language": normalized,
                "available": bool(inspection["available"]),
                "command": inspection["command"],
                "command_source": inspection["command_source"],
                "remediation": inspection["remediation"],
            }
        else:
            command = resolved_provider_command(normalized, managed_root=managed_root)
    except (OSError, RuntimeError, ValueError):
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
    from tensor_grep.cli.navigation.lsp_provider import _provider_language_for_path

    detected: set[str] = set()
    for current in paths:
        language = _provider_language_for_path(current)
        if language:
            detected.add(language)
    return sorted(detected)


def _fallback_mode_label(
    missing_languages: Iterable[str],
    *,
    resolution_gaps: Iterable[dict[str, Any]] | None = None,
) -> str:
    """Return an honest fallback label for *missing_languages*."""
    non_parser_from_gaps: set[str] = set()
    if resolution_gaps is not None:
        for gap in resolution_gaps:
            if not isinstance(gap, dict):
                continue
            reason = str(gap.get("reason") or "")
            if "no registered language extractor" in reason.lower():
                gap_lang = gap.get("language")
                if gap_lang:
                    non_parser_from_gaps.add(canonical_language(str(gap_lang)))

    langs = [canonical_language(str(lang)) for lang in missing_languages]
    if not langs:
        return "text/regex fallback"
    parser_backed_count = sum(
        1 for lang in langs if lang in _PARSER_BACKED_LANGUAGES and lang not in non_parser_from_gaps
    )
    if parser_backed_count == len(langs):
        return "tree-sitter fallback"
    if parser_backed_count == 0:
        return "text/regex fallback"
    return "tree-sitter/text fallback"


def build_missing_lsp_hint(
    languages: Iterable[str],
    *,
    resolution_gaps: Iterable[dict[str, Any]] | None = None,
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
    for lang in normalized_languages:
        resolved = resolve_lsp_command(lang)
        if resolved.get("indeterminate") is True:
            continue
        if not resolved.get("available"):
            missing.append(lang)
            missing_details[lang] = resolved

    if not missing:
        return None

    if (
        missing == ["rust"]
        and missing_details["rust"].get("command_source") == "rustup_proxy_missing_component"
    ):
        return (
            "Optional rust LSP not installed (rustup proxy lacks 'rust-analyzer' component; "
            "using tree-sitter fallback). Run 'rustup component add rust-analyzer' or "
            "'tg lsp-setup --include-toolchain-providers' to enable semantic LSP."
        )

    langs_label = ", ".join(missing)
    fallback_label = _fallback_mode_label(missing, resolution_gaps=resolution_gaps)
    node_missing = [lang for lang in missing if lang in _NODE_MANAGED_LANGUAGES]
    system_missing = [lang for lang in missing if lang in _SYSTEM_PATH_LANGUAGES]
    toolchain_missing = [lang for lang in missing if lang in _TOOLCHAIN_OPT_IN_LANGUAGES]
    external_missing = [lang for lang in missing if lang in _EXTERNAL_SDK_LANGUAGES]
    categories_present = sum(
        bool(group) for group in (node_missing, system_missing, toolchain_missing, external_missing)
    )
    if categories_present == 1:
        if toolchain_missing:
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
        if (
            toolchain_missing == ["rust"]
            and missing_details.get("rust", {}).get("command_source")
            == "rustup_proxy_missing_component"
        ):
            steps.append(
                "run 'rustup component add rust-analyzer' or "
                "'tg lsp-setup --include-toolchain-providers' for rust"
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


def attach_missing_lsp_hint(
    payload: dict[str, Any],
    *,
    languages: Iterable[str] | None = None,
    paths: Iterable[str | Path] | None = None,
) -> None:
    """Attach ``lsp_hint`` to *payload* only when LSP is not proven and a provider is missing."""
    if payload.get("lsp_proof") is True:
        payload.pop("lsp_hint", None)
        return
    resolved_languages = (
        list(languages) if languages is not None else detect_languages_from_paths(paths or ())
    )
    raw_gaps = payload.get("resolution_gaps")
    resolution_gaps = raw_gaps if isinstance(raw_gaps, list) else None
    hint = build_missing_lsp_hint(resolved_languages, resolution_gaps=resolution_gaps)
    if hint is not None:
        payload["lsp_hint"] = hint
    else:
        payload.pop("lsp_hint", None)
