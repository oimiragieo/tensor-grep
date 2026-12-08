"""Zero-latency contextual hints when optional semantic LSP providers are missing."""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tensor_grep.cli.lsp_provider_setup import (
    canonical_language,
    resolved_provider_command,
    supported_lsp_languages,
)

_TOOLCHAIN_OPT_IN_LANGUAGES: frozenset[str] = frozenset({"rust", "go", "csharp"})
_EXTERNAL_SDK_LANGUAGES: frozenset[str] = frozenset({"kotlin", "swift"})


def resolve_lsp_command(language: str, *, managed_root: Path | None = None) -> dict[str, Any]:
    """Check whether an LSP binary is available via filesystem/PATH lookup only.

    Never spawns a subprocess and never mutates disk.
    """
    normalized = canonical_language(language)
    if normalized not in set(supported_lsp_languages()):
        return {"language": normalized, "available": False, "command": None}
    if normalized == "swift":
        # Avoid lsp_provider_setup._swift_command()'s darwin `xcrun` subprocess probe.
        found = shutil.which("sourcekit-lsp")
        command = [found] if found else None
    else:
        command = resolved_provider_command(normalized, managed_root=managed_root)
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


def build_missing_lsp_hint(languages: Iterable[str]) -> str | None:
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
    for lang in normalized_languages:
        resolved = resolve_lsp_command(lang)
        if not resolved.get("available"):
            missing.append(lang)

    if not missing:
        return None

    langs_label = ", ".join(missing)
    missing_set = set(missing)
    if missing_set & _TOOLCHAIN_OPT_IN_LANGUAGES:
        return (
            f"Optional {langs_label} LSP not installed (using tree-sitter fallback). "
            "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp' "
            "to enable semantic LSP."
        )
    if missing_set & _EXTERNAL_SDK_LANGUAGES:
        return (
            f"Optional {langs_label} LSP not installed (using tree-sitter fallback). "
            "Install the language server on PATH and verify with 'tg doctor --with-lsp'."
        )
    return (
        f"Optional {langs_label} LSP not installed (using tree-sitter fallback). "
        "Run 'tg lsp-setup' or 'tg doctor --with-lsp' to enable semantic LSP."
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
    hint = build_missing_lsp_hint(resolved_languages)
    if hint is not None:
        payload["lsp_hint"] = hint
    else:
        payload.pop("lsp_hint", None)
