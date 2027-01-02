"""Rust-specific import, module and symbol resolution extracted from `repo_map`.

Everything here is Rust dialect knowledge -- `use`/`mod` binding resolution, crate and
workspace module trees, `impl` block ownership, and the `#[test]` / `#[tokio::test]`
attribute scan -- plus the private helpers only those paths call. Split out of
`repo_map.py` using late-bound `_self` attribute reads.

`_rust_parser` and `_rust_classify_ref_kind` deliberately stay in `repo_map`: the test
suite monkeypatches both there, so a moved copy would be the unpatched one.
"""

from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.repo_map_cache import _mtime_aware_cache as _mtime_aware_cache
from tensor_grep.cli.repo_map_rust_modules import (
    _RUST_EXPRESSION_ATTRIBUTES,
    _remembered,
    _rust_binds_name,
    _rust_capture_pattern,
    _rust_case_matches_disk,
    _rust_code_only,
    _rust_declared_names,
    _rust_declares_module,
    _rust_inline_at,
    _rust_is_crate_root,
    _rust_is_external_crate,
    _rust_is_file,
    _rust_mark_token_tree,
    _rust_module_files,
    _rust_own_library_entry,
    _rust_path_from_file_module,
    _rust_relative_files,
    _rust_scan_expired,
    _rust_scan_modules,
    _rust_strip_use_visibility,
    _RustModuleScan,
)
from tensor_grep.cli.repo_map_rust_modules import (
    _rust_file_facts as _rust_file_facts,
)
from tensor_grep.cli.repo_map_rust_modules import (
    _rust_module_base_dir as _rust_module_base_dir,
)
from tensor_grep.cli.repo_map_rust_modules import (
    _rust_module_file_for_declaration as _rust_module_file_for_declaration,
)
from tensor_grep.cli.repo_map_rust_modules import (
    _rust_nearest_manifest as _rust_nearest_manifest,
)
from tensor_grep.core.result import split_physical_lines
from tensor_grep.io.project_path import join_project_path

# Late-bound module attributes preserve the original patch targets. `_self` is
# `tensor_grep.cli.repo_map`, NOT this module: the test suite patches names there, and a
# bare call resolved through this file's globals would run the unpatched original while the
# test still passed. A plain import would be circular (repo_map imports this module at its
# top), so the runtime branch resolves through sys.modules on each attribute read. The
# TYPE_CHECKING branch never executes; it is what keeps mypy on the real signatures.
if TYPE_CHECKING:
    from tensor_grep.cli import repo_map as _self
else:

    class _RepoMapProxy:
        """Late-binding view of `tensor_grep.cli.repo_map`."""

        __slots__ = ()

        def __getattr__(self, name: str) -> Any:
            module = sys.modules.get("tensor_grep.cli.repo_map")
            if module is None:
                module = importlib.import_module("tensor_grep.cli.repo_map")
            return getattr(module, name)

    _self = _RepoMapProxy()


def _rust_use_bindings(source: str) -> list[dict[str, Any]]:
    scan: _RustModuleScan | None = None
    bindings: list[dict[str, Any]] = []
    pattern = re.compile(r"(?:pub\s+)?use\s+([^;]+);", re.MULTILINE | re.DOTALL)
    for match in pattern.finditer(source):
        start_line, end_line = _self._line_span_from_offsets(source, match.start(), match.end())
        for item in _self._flatten_rust_use_items(match.group(1)):
            normalized = item.strip()
            if not normalized:
                continue
            spelled: dict[str, str] = {}
            if normalized.startswith(("self::", "super::")):
                scan = scan or _rust_scan_modules(_rust_code_only(source))
                inline = list(_rust_inline_at(scan, match.start()))
                rewritten = _rust_path_from_file_module(normalized, inline)
                if rewritten != normalized:
                    spelled = {"spelled_module": normalized.rsplit("::", 1)[0]}
                    normalized = rewritten
            if normalized.endswith("::*"):
                module_glob = normalized[:-3].strip()
                if not _self._is_valid_rust_use_path(module_glob):
                    continue
                bindings.append({
                    "module": module_glob,
                    "wildcard": True,
                    **spelled,
                    "start_line": start_line,
                    "end_line": end_line,
                })
                continue

            if " as " in normalized:
                imported_path, local_name = (part.strip() for part in normalized.rsplit(" as ", 1))
            else:
                imported_path = normalized
                local_name = normalized.rsplit("::", 1)[-1].strip()

            # Reject false-positive matches (e.g. the word ``use`` inside a doc
            # comment) so downstream path resolution never receives whitespace.
            if not _self._is_valid_rust_use_path(imported_path):
                continue

            if "::" in imported_path:
                module_name, imported_name = imported_path.rsplit("::", 1)
            else:
                module_name = ""
                imported_name = imported_path

            bindings.append({
                "module": module_name.strip(),
                "imported": imported_name.strip(),
                "local": local_name.strip(),
                "path": imported_path.strip(),
                "wildcard": False,
                **spelled,
                "start_line": start_line,
                "end_line": end_line,
            })
    return bindings


def _rust_repo_context(repo_root: Path | str | None) -> dict[str, Any]:
    normalized_root = _self._normalized_repo_root(repo_root)
    if normalized_root is None:
        return {
            "root": None,
            "workspace": {
                "exists": False,
                "members": {},
            },
            "mod_tree_cache": {},
        }
    cached = _self._get_repo_context_cache_entry(_self._RUST_REPO_CONTEXTS, str(normalized_root))
    if cached is not None:
        return cached
    return _self._prime_rust_repo_context(normalized_root)


def _rust_crate_entry_for_path(path: Path) -> Path | None:
    normalized_path = _self._resolved_input_path(path)
    candidates = [normalized_path.parent, *normalized_path.parents]
    src_root = next((parent for parent in candidates if parent.name == "src"), None)
    if src_root is None:
        return None
    lib_path = _self._resolved_input_path(src_root / "lib.rs")
    if _self._is_file_with_receipt(lib_path):
        return lib_path
    main_path = _self._resolved_input_path(src_root / "main.rs")
    if _self._is_file_with_receipt(main_path):
        return main_path
    if normalized_path.name in {"lib.rs", "main.rs"} and normalized_path.parent == src_root:
        return normalized_path
    return None


def _rust_module_tree_for_entry(
    entry_path: Path,
    repo_root: Path | str | None = None,
) -> dict[str, str]:
    normalized_entry = _self._resolved_input_path(entry_path)
    context = _rust_repo_context(repo_root if repo_root is not None else normalized_entry.parent)
    cache_key = str(normalized_entry)
    cached = context["mod_tree_cache"].get(cache_key)
    if cached is not None:
        return dict(cached)
    module_tree = _self._build_rust_module_tree(normalized_entry)
    context["mod_tree_cache"][cache_key] = dict(module_tree)
    return module_tree


def _rust_workspace_entry_for_crate(
    crate_name: str,
    repo_root: Path | str | None = None,
) -> Path | None:
    context = _rust_repo_context(repo_root)
    members = context.get("workspace", {}).get("members", {})
    member_path = members.get(_self._normalize_rust_crate_name(crate_name))
    return _self._resolved_input_path(str(member_path)) if member_path else None


def _rust_module_tree_lookup(
    entry_path: Path,
    module_parts: list[str],
    repo_root: Path | str | None = None,
) -> Path | None:
    if not module_parts:
        return _self._resolved_input_path(entry_path)
    module_tree = _rust_module_tree_for_entry(entry_path, repo_root)
    resolved = module_tree.get("::".join(module_parts))
    return _self._resolved_input_path(resolved) if resolved else None


def _rust_partial_candidate_paths(
    module_name: str,
    definition_path: str,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    normalized_root = _self._normalized_repo_root(repo_root)
    if normalized_root is None:
        return []

    normalized_definition = _self._resolved_input_path(definition_path)
    inferred_candidates: list[dict[str, Any]] = []
    module_parts = [part.strip() for part in module_name.split("::") if part.strip()]
    if not module_parts or module_parts[0] in {"crate", "self", "super"}:
        return inferred_candidates

    external_entry = _self._resolved_input_path(
        normalized_root / module_parts[0] / "src" / "lib.rs"
    )
    if not _self._is_file_with_receipt(external_entry):
        fallback_entry = _self._resolved_input_path(
            normalized_root / module_parts[0] / "src" / "main.rs"
        )
        if _self._is_file_with_receipt(fallback_entry):
            external_entry = fallback_entry
        else:
            return inferred_candidates

    candidate_path = _rust_module_tree_lookup(external_entry, module_parts[1:], normalized_root)
    if candidate_path is None and not module_parts[1:]:
        candidate_path = external_entry
    if candidate_path is not None and candidate_path == normalized_definition:
        provenance = ["partial-resolution"]
        if module_parts[1:]:
            provenance.append("mod-declaration")
        inferred_candidates.append({
            "path": str(candidate_path),
            "provenance": provenance,
            "confidence": 0.2,
        })
    return inferred_candidates


# A `use` path starting with one of these cannot name an external crate.
_RUST_LOCAL_HEADS = frozenset({"crate", "self", "super"})


def _rust_module_candidates(
    importer_path: Path,
    module_name: str,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    """`_rust_build_module_candidates`, built once per graph request."""
    return _remembered(
        ("candidates", str(importer_path), module_name, str(repo_root)),
        lambda: _rust_build_module_candidates(importer_path, module_name, repo_root),
    )


def _rust_build_module_candidates(
    importer_path: Path,
    module_name: str,
    repo_root: Path | str | None = None,
) -> list[dict[str, Any]]:
    parts = [part.strip() for part in module_name.split("::") if part.strip()]
    if not parts or join_project_path(Path(importer_path).parent, *parts) is None:
        return []

    normalized_root = _self._normalized_repo_root(repo_root)
    normalized_importer = _self._resolved_input_path(importer_path)
    candidates: list[dict[str, Any]] = []

    def _add_candidate(path: Path | None, provenance: list[str], confidence: float) -> None:
        if path is None or not _rust_is_file(path) or not _rust_case_matches_disk(path):
            return
        resolved_path = str(_self._resolved_input_path(path))
        if "partial-resolution" in provenance and resolved_path == str(normalized_importer):
            return
        if any(str(current["path"]) == resolved_path for current in candidates):
            return
        candidates.append({
            "path": resolved_path,
            "provenance": list(provenance),
            "confidence": float(confidence),
        })

    crate_roots = _remembered(
        ("crate_roots", str(normalized_importer), str(normalized_root)),
        lambda: _rust_crate_roots_for(normalized_importer, normalized_root),
    )
    crate_entry = crate_roots[0] if crate_roots else None
    if parts[0] == "crate" and crate_roots:
        for crate_root_file in crate_roots:
            tree = _rust_module_tree_for_entry(crate_root_file, normalized_root)
            if parts[1:]:
                target = _rust_module_tree_lookup(crate_root_file, parts[1:], normalized_root)
                _add_candidate(target, ["mod-declaration"], 0.95)
            elif (
                crate_root_file == normalized_importer or str(normalized_importer) in tree.values()
            ):
                _add_candidate(crate_root_file, [], 0.95)
            else:  # no known root declares this file: it may belong to a custom target
                _add_candidate(crate_root_file, ["partial-resolution"], 0.2)
    elif normalized_root is not None:
        workspace_entry = _rust_workspace_entry_for_crate(parts[0], normalized_root)
        if workspace_entry is not None:
            _add_candidate(
                _rust_module_tree_lookup(workspace_entry, parts[1:], normalized_root),
                ["workspace-crate", *(["mod-declaration"] if parts[1:] else [])],
                0.92,
            )

    if not candidates:
        library = _rust_own_library_entry(normalized_importer, parts[0], normalized_root)
        if library is not None:
            _add_candidate(
                _rust_module_tree_lookup(library, parts[1:], normalized_root),
                ["workspace-crate", *(["mod-declaration"] if parts[1:] else [])],
                0.92,
            )

    start = normalized_importer.parent
    while start.name == "" and start.parent != start:
        start = start.parent

    def _add_relative(origin: Path, limit: Path | None, guessed: bool = False) -> None:
        files, guesses = _rust_relative_files(normalized_importer, origin, parts, limit)
        for path in [] if guessed else files:
            _add_candidate(path, [], 1.0)
        for path in [*files, *guesses] if guessed else guesses:
            _add_candidate(path, ["partial-resolution"], 0.2)

    if parts[0] == "crate":
        crate_root = next(
            (
                parent
                for parent in [normalized_importer.parent, *normalized_importer.parents]
                if parent.name == "src"
            ),
            None,
        )
        if crate_root is not None:
            start = _self._resolved_input_path(crate_root)
        # A `src/bin` target does not own the files under `src/`.
        if parts[1:] and (crate_entry is None or crate_entry.parent == start):
            for path in _rust_module_files(start.joinpath(*parts[1:])):
                _add_candidate(path, [], 1.0)
    elif not _rust_is_external_crate(normalized_importer, parts[0], crate_entry):
        limit = crate_entry.parent if crate_entry is not None else None
        # `foo.rs` keeps its children in `foo/`; a 2015-style name sits under the crate root.
        if parts[0] in {"self", "super"} or _rust_declares_module(normalized_importer, parts):
            if "super" not in parts or not _rust_is_crate_root(normalized_importer):
                _add_relative(_rust_module_base_dir(normalized_importer), limit)
        elif crate_entry is not None and _rust_declares_module(crate_entry, parts):
            _add_relative(crate_entry.parent, limit)
        # Unproven (custom target, macro or `#[path]` module, glob): look beside the importer.
        if not candidates:
            _add_relative(start, None, guessed=True)

    return candidates


def _rust_is_bin_root(path: Path) -> bool:
    parent = path.parent
    if path.name == "main.rs":
        folder = (parent.parent.name, parent.parent.parent.name)
        if parent.name == "src" or folder == ("bin", "src"):
            return True
    return (parent.name, parent.parent.name) == ("bin", "src") and _rust_is_crate_root(path)


def _rust_inline_modules_at(importer: Path, line: int) -> list[str]:
    """Inline modules open at the start of ``line`` (1-based; 0 means the top level)."""
    code, scan = _rust_file_facts(importer)
    if not line:
        return []
    offset = sum(len(text) + 1 for text in code.split("\n")[: line - 1])
    return list(_rust_inline_at(scan, offset))


def _rust_own_module_path(importer_path: Path, module_name: str, line: int = 0) -> str:
    """``self::`` before a path that starts at a `mod` declared beside the `use`.

    rustc prefers that module to a crate of the same name; other files see the crate.
    """
    importer = _self._resolved_input_path(importer_path)
    head = module_name.split("::")[0].split(" as ")[0].strip().removeprefix("r#")
    declared = _rust_file_facts(importer)[1][0]
    if head in _RUST_LOCAL_HEADS or all(name.split("::")[-1] != head for name in declared):
        return module_name
    if "::".join([*_rust_inline_modules_at(importer, line), head]) not in declared:
        return module_name
    return f"self::{module_name.strip()}"


def _rust_is_local_use(
    importer_path: Path, module_name: str, repo_root: Path | str | None = None, line: int = 0
) -> bool:
    """Whether a `use` path is proven to stay in local code: it cannot be a registry crate."""
    importer = _self._resolved_input_path(importer_path)
    head = _rust_own_module_path(importer, module_name, line).split("::")[0].strip()
    if head in _RUST_LOCAL_HEADS:
        return True
    root = _self._normalized_repo_root(repo_root)
    if _rust_own_library_entry(importer, head, root) is not None:
        return True
    return root is not None and _rust_workspace_entry_for_crate(head, root) is not None


def _rust_join_use_lines(lines: list[str]) -> list[str]:
    """``lines``, with a multi-line brace `use` joined onto its first line."""
    joined = list(lines)
    index = 0
    while index < len(lines):
        code = lines[index].split("//")[0]
        if ";" not in code and re.match(r"\s*use\s.*\{", code):
            for end in range(index + 1, len(lines)):
                if ";" in lines[end].split("//")[0]:
                    parts = lines[index : end + 1]
                    joined[index] = " ".join(part.split("//")[0].rstrip() for part in parts)
                    index = end
                    break
            else:
                break  # no `;` left, so no later group can close either
        index += 1
    return joined


def _rust_expand_local_uses(
    path: Path, entries: list[dict[str, Any]], repo_root: Path | str | None = None
) -> list[dict[str, Any]]:
    """Split a group of proven-local names; drop any other multi-line group."""
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return entries
    expanded: list[dict[str, Any]] = []
    for entry in entries:
        module = str(entry.get("module", ""))
        items = _self._flatten_rust_use_items(module)
        if items != [module] and all(
            _rust_is_local_use(path, item, repo_root, entry["line"]) for item in items
        ):
            expanded.extend({"module": item, "line": entry["line"]} for item in items)
        elif not entry.get("joined"):
            expanded.append(entry)
    return expanded


def _rust_names_library(
    module_name: str, library: Path, repo_root: Path | str | None, importer: Path
) -> bool:
    """Whether a `use` path in ``importer`` names the library rooted at ``library``."""
    head = module_name.split("::")[0].strip()
    return (
        # The same for every importer, so it is asked once per name.
        _remembered(
            ("rust_names_library", head, str(library), str(repo_root)),
            lambda: (
                _rust_own_library_entry(library, head, repo_root) == library
                or _rust_workspace_entry_for_crate(head, repo_root) == library
            ),
        )
        or _rust_own_library_entry(importer, head, repo_root) == library
    )


def _rust_crate_roots_for(importer: Path, repo_root: Path | None) -> list[Path]:
    """What `crate` names in ``importer``: every root whose modules include it, library first."""
    if _rust_is_bin_root(importer):
        return [importer]
    entry = _rust_crate_entry_for_path(importer)
    if entry is None or importer == entry:
        return [] if entry is None else [entry]
    roots = [entry, entry.with_name("main.rs")]
    bin_dir = entry.parent / "bin"
    if importer.is_relative_to(bin_dir):
        name = Path(importer.relative_to(bin_dir).parts[0]).stem
        roots.append(bin_dir / name / "main.rs")
        roots += [bin_dir / file for file in sorted(_rust_declared_names(bin_dir).get(name, ()))]
    owners = [
        root
        for root in dict.fromkeys(roots)
        if _rust_is_file(root)
        and str(importer) in _rust_module_tree_for_entry(root, repo_root).values()
    ]
    return owners or [entry]


def _rust_use_candidates(
    importer_path: Path,
    module_name: str,
    repo_root: Path | str | None = None,
    line: int = 0,
) -> list[dict[str, Any]]:
    """Files a `use` item names: the module itself, else the module declaring the item."""
    importer = _self._resolved_input_path(importer_path)
    module_name = _rust_own_module_path(importer, module_name, line)
    if not _rust_is_local_use(importer, module_name, repo_root, line):
        return _rust_module_candidates(importer, module_name, repo_root)
    path = module_name.split(" as ")[0].strip().removesuffix("::*").removesuffix("::self")
    path = re.sub(r"\br#", "", path)
    if line and path.split("::")[0] in {"self", "super"}:
        path = _rust_path_from_file_module(path, _rust_inline_modules_at(importer, line))
    for current in (path, path.rpartition("::")[0]):
        if current == "self":
            return [{"path": str(importer), "provenance": [], "confidence": 1.0}]
        found = _rust_module_candidates(importer, current, repo_root)
        if path.split("::")[0] not in _RUST_LOCAL_HEADS:
            # A crate of that name wins over a local module of the same name.
            crates = [c for c in found if "workspace-crate" in c["provenance"]]
            if crates and _rust_binds_name(importer, path.split("::")[0]):
                # An inline module or a local import has that name too, and rustc prefers it.
                guess = {"provenance": ["workspace-crate", "partial-resolution"], "confidence": 0.2}
                crates = [{**c, **guess} for c in crates]
            found = crates if crates or current != path else found
        if found:
            return found
    return []


def _rust_has_unresolved_local_use(path: Path, repo_root: Path | str | None = None) -> bool:
    return any(
        _rust_is_local_use(path, entry["module"], repo_root, entry["line"])
        and not _rust_use_candidates(path, entry["module"], repo_root, entry["line"])
        for entry in _rust_expand_local_uses(path, _rust_imports_with_lines(path), repo_root)
    )


def _rust_module_match_details(
    importer_path: Path,
    module_name: str,
    definition_path: str,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    resolved_definition = str(_self._resolved_input_path(definition_path))
    module_parts = [part.strip() for part in module_name.split("::") if part.strip()]
    for candidate in _rust_module_candidates(importer_path, module_name, repo_root):
        if str(candidate.get("path")) == resolved_definition:
            return {
                "matched": True,
                "provenance": list(candidate.get("provenance", [])),
                "confidence": float(candidate.get("confidence", 1.0)),
            }

    importer = _self._resolved_input_path(importer_path)
    if module_parts and _rust_is_external_crate(
        importer, module_parts[0], _rust_crate_entry_for_path(importer)
    ):
        return {"matched": False, "provenance": [], "confidence": 0.0}
    for candidate in _rust_partial_candidate_paths(module_name, definition_path, repo_root):
        if str(candidate.get("path")) == resolved_definition:
            return {
                "matched": True,
                "provenance": list(candidate.get("provenance", [])),
                "confidence": float(candidate.get("confidence", 0.2)),
            }

    if module_parts and module_parts[0] in {"crate", "self", "super"}:
        return {"matched": False, "provenance": [], "confidence": 0.0}
    if module_parts and _rust_workspace_entry_for_crate(module_parts[0], repo_root) is not None:
        return {"matched": False, "provenance": [], "confidence": 0.0}
    if _self._module_path_matches_definition(module_name, definition_path):
        return {
            "matched": True,
            "provenance": ["partial-resolution"],
            "confidence": 0.2,
        }
    return {"matched": False, "provenance": [], "confidence": 0.0}


def _rust_use_binding_match_details(
    importer_path: Path,
    binding: dict[str, Any],
    symbol: str,
    definition_path: str,
    repo_root: Path | str | None = None,
) -> dict[str, Any] | None:
    imported_name = str(binding.get("imported", ""))
    local_name = str(binding.get("local", ""))
    definition_stem = Path(definition_path).with_suffix("").name.lower()
    if not (
        bool(binding.get("wildcard"))
        or imported_name.lower() == symbol.lower()
        or local_name.lower() == symbol.lower()
        or imported_name.lower() == definition_stem
    ):
        return None

    for module_name in [str(binding.get("module", "")), str(binding.get("path", ""))]:
        if not module_name:
            continue
        details = _rust_module_match_details(
            importer_path,
            module_name,
            definition_path,
            repo_root,
        )
        if details["matched"]:
            return {
                "provenance": list(details.get("provenance", [])),
                "confidence": float(details.get("confidence", 1.0)),
            }
    return None


@_mtime_aware_cache(maxsize=256)  # B7: mtime+size in key; replaces plain @lru_cache
def _rust_impl_method_candidates(definition_path: str, symbol: str) -> tuple[str, ...]:
    path = Path(definition_path)
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return ()
    try:
        source = _self._read_text_with_receipt(path)
    except (OSError, UnicodeDecodeError):
        return ()

    impl_pattern = re.compile(
        rf"\bimpl(?:\s*<[^{{>]*>)?\s+{re.escape(symbol)}(?:\s*<[^{{>]*>)?\s*\{{",
        re.MULTILINE,
    )
    method_pattern = re.compile(r"(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)")
    candidates: list[str] = []
    for match in impl_pattern.finditer(source):
        block = _self._extract_rust_impl_block(source, match.end() - 1)
        if not block:
            continue
        candidates.extend(method_match.group(1) for method_match in method_pattern.finditer(block))
    return tuple(dict.fromkeys(candidates))


@_mtime_aware_cache(maxsize=256)  # B7: mtime+size in key; replaces plain @lru_cache
def _rust_impl_owner_type(definition_path: str, line_number: int) -> str | None:
    path = Path(definition_path)
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return None
    try:
        source = _self._read_text_with_receipt(path)
    except (OSError, UnicodeDecodeError):
        return None

    impl_pattern = re.compile(
        r"\bimpl(?:\s*<[^{}>]*>)?\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s*<[^{}>]*>)?\s*\{",
        re.MULTILINE,
    )
    for match in impl_pattern.finditer(source):
        start_line = source.count("\n", 0, match.start()) + 1
        block = _self._extract_rust_impl_block(source, match.end() - 1)
        if not block:
            continue
        end_index = match.end() - 1 + len(block) + 1
        end_line = source.count("\n", 0, end_index) + 1
        if start_line <= line_number <= end_line:
            return match.group(1)
    return None


@_mtime_aware_cache(maxsize=512)  # B7: mtime+size in key; replaces plain @lru_cache
def _rust_symbol_reference_candidates(definition_path: str, symbol: str) -> tuple[str, ...]:
    candidates = [symbol]
    candidates.extend(_rust_impl_method_candidates(definition_path, symbol))
    return tuple(dict.fromkeys(candidate for candidate in candidates if candidate))


def _rust_file_references_symbol_from_definition(
    file_path: Path,
    symbol: str,
    definition_path: str,
) -> bool:
    try:
        source = _self._read_text_with_receipt(file_path)
    except (OSError, UnicodeDecodeError):
        return False

    reference_candidates = _rust_symbol_reference_candidates(definition_path, symbol)
    if not reference_candidates:
        return False

    for candidate in reference_candidates:
        if re.search(rf"\b{re.escape(candidate)}\b", source):
            return True
        if re.search(rf"(?:\.|::){re.escape(candidate)}\s*\(", source):
            return True
    return False


def _rust_resolve_use_binding(
    importer_path: Path,
    binding: dict[str, Any],
    symbol: str,
    repo_root: Path | str | None = None,
    _seen: frozenset[tuple[str, str]] | None = None,
) -> dict[str, Any] | None:
    # Cycle guard. This function follows `use` re-export chains by recursing on
    # the nested binding, and Rust re-exports are a GRAPH, not a tree: a crate
    # root that does `pub use rules::x::{...}` while a submodule re-exports back
    # toward the root closes a loop, and the recursion never terminates.
    #
    # Receipt: `tg refs . <symbol> --json` on a 594-file Rust workspace
    # (claude-code-hydron) died with `RecursionError: maximum recursion depth
    # exceeded`, ~1000 frames of this function, rc=1 and no stdout -- so it took
    # out EVERY refs query on that repo, not just the cyclic symbol.
    #
    # It DOES reproduce on a two-module fixture, but only when the searched
    # symbol differs from the re-exported name: a matching name hits the early
    # return above the recursive call. See
    # test_cyclic_rust_pub_use_reexport_terminates.
    #
    # The key is (resolved importer path, imported name): the same file reached
    # again for the same name is a cycle, while the same file for a DIFFERENT
    # name is legitimate work and must not be pruned.
    key = (str(importer_path).casefold(), str(binding.get("imported", "")).casefold())
    seen = _seen or frozenset()
    if key in seen:
        return None
    seen = seen | {key}
    imported_name = str(binding.get("imported", ""))
    local_name = str(binding.get("local", ""))
    wildcard = bool(binding.get("wildcard"))

    module_names = [str(binding.get("module", "")), str(binding.get("path", ""))]
    for module_name in module_names:
        if not module_name:
            continue
        for candidate in _rust_module_candidates(importer_path, module_name, repo_root):
            if not str(candidate.get("path")):
                continue
            candidate_path = Path(str(candidate["path"]))
            # `use super::*` in an inline test module globs this very file: nothing new.
            if wildcard and candidate_path == _self._resolved_input_path(importer_path):
                continue
            if (
                wildcard
                or imported_name.lower() == symbol.lower()
                or local_name.lower() == symbol.lower()
            ):
                return {
                    "symbol": symbol,
                    "definition_file": str(candidate_path),
                    "provenance": list(candidate.get("provenance", [])),
                    "confidence": float(candidate.get("confidence", 1.0)),
                }
            try:
                candidate_source = _self._read_text_with_receipt(candidate_path)
            except (OSError, UnicodeDecodeError):
                continue
            for nested_binding in _rust_use_bindings(candidate_source):
                nested_imported = str(nested_binding.get("imported", ""))
                nested_local = str(nested_binding.get("local", ""))
                if imported_name.lower() not in {nested_imported.lower(), nested_local.lower()}:
                    continue
                nested_resolved = _rust_resolve_use_binding(
                    candidate_path, nested_binding, symbol, repo_root, seen
                )
                if nested_resolved is None:
                    continue
                return {
                    "symbol": symbol,
                    "definition_file": str(nested_resolved.get("definition_file", candidate_path)),
                    "provenance": list(candidate.get("provenance", []))
                    + list(nested_resolved.get("provenance", [])),
                    "confidence": min(
                        float(candidate.get("confidence", 1.0)),
                        float(nested_resolved.get("confidence", 1.0)),
                    ),
                }
    # No file found. Unless the crate is the sysroot, keep the row rather than lose a caller
    # (inline re-exports, `#[path]` and macro modules, redirected dependencies all land here).
    first = str(binding.get("path", "")).split("::", 1)[0].strip()
    importer = _self._resolved_input_path(importer_path)
    if (
        not wildcard
        and symbol.lower() in {imported_name.lower(), local_name.lower()}
        and not _rust_is_external_crate(importer, first, _rust_crate_entry_for_path(importer))
    ):
        return {"symbol": symbol, "provenance": ["partial-resolution"], "confidence": 0.2}
    return None


def _rust_module_matches_definition(
    importer_path: Path,
    module_name: str,
    definition_path: str,
    repo_root: Path | str | None = None,
) -> bool:
    return bool(
        _rust_module_match_details(
            importer_path,
            module_name,
            definition_path,
            repo_root,
        )["matched"]
    )


def _rust_file_imports_symbol_from_definition(
    file_path: Path,
    source: str,
    symbol: str,
    definition_path: str,
    repo_root: Path | str | None = None,
) -> bool:
    bindings = _rust_use_bindings(source)
    if any(
        _rust_use_binding_match_details(
            file_path,
            binding,
            symbol,
            definition_path,
            repo_root,
        )
        is not None
        for binding in bindings
    ):
        return True
    if _self._is_test_file(file_path):
        return _rust_file_references_symbol_from_definition(file_path, symbol, definition_path)
    return False


def _rust_import_update_target(
    file_path: Path,
    symbol: str,
    definition_path: str,
    repo_root: Path | str | None = None,
) -> dict[str, Any] | None:
    try:
        source = _self._read_text_with_receipt(file_path)
    except (OSError, UnicodeDecodeError):
        return None

    for binding in _rust_use_bindings(source):
        if (
            _rust_use_binding_match_details(
                file_path,
                binding,
                symbol,
                definition_path,
                repo_root,
            )
            is None
        ):
            continue
        return {
            "start_line": int(binding.get("start_line", 0)),
            "end_line": int(binding.get("end_line", binding.get("start_line", 0))),
            "module": str(
                binding.get("spelled_module") or binding.get("module") or binding.get("path", "")
            ),
            "provenance": "heuristic",
        }
    return None


_RUST_SYMBOL_KINDS = {
    "function_item": "function",
    "struct_item": "struct",
    "enum_item": "enum",
    "trait_item": "trait",
    "const_item": "constant",
    "static_item": "constant",
    "type_item": "type",
    "macro_definition": "macro",
    "mod_item": "module",
    "union_item": "union",
}
_RUST_MACRO_TOKEN_NODES = frozenset({"token_tree", "token_repetition"})


def _rust_symbol_kind(node: Any) -> str | None:
    # A `const` inside a function body is a local, not a module-level constant.
    if node.type in {"const_item", "static_item"} and _self._node_has_ancestor_type(
        node, {"block"}
    ):
        return None
    return _RUST_SYMBOL_KINDS.get(node.type)


def _rust_parser_symbols(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return []

    parsed = _self._parsed_source_and_tree(str(path))
    if parsed is None:
        return []
    _source, source_bytes, tree = parsed
    symbols: list[dict[str, Any]] = []

    def _node_text(node: Any) -> str:
        return _self._tree_sitter_node_text(source_bytes, node)

    def _walk(node: Any) -> None:
        kind = _rust_symbol_kind(node)
        if kind is not None:
            name_node = node.child_by_field_name("name")
            if name_node is None:
                for child in node.children:
                    if child.type == "identifier":
                        name_node = child
                        break
            if name_node is not None:
                name = _node_text(name_node)
                if _self._is_clean_symbol_name(name):
                    record = _self._symbol_record(
                        name=name,
                        kind=kind,
                        file=path,
                        start_line=node.start_point[0] + 1,
                        end_line=node.end_point[0] + 1,
                    )
                    if node.type == "mod_item" and node.child_by_field_name("body") is None:
                        record["bodyless"] = True  # `mod x;` is never an edit target
                    symbols.append(record)

    pending = [tree.root_node]
    while pending:
        node = pending.pop()
        _walk(node)
        pending.extend(reversed(node.children))
    symbols.sort(key=lambda item: (item["file"], item["line"], item["kind"], item["name"]))
    return symbols


def _rust_resolution_fields(resolution: dict[str, Any] | None) -> dict[str, Any]:
    if not resolution:
        return {}
    return {
        "resolution_provenance": list(resolution.get("provenance", [])),
        "resolution_confidence": float(resolution.get("confidence", 0.95)),
    }


def _rust_references_and_calls(
    path: Path,
    symbol: str,
    repo_root: Path | str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return [], []

    try:
        source = _self._read_source_text_cached(str(path))
    except (OSError, UnicodeDecodeError):
        return [], []

    # PERF increment 1 / Section B mirror : same alias-aware early exit as
    # _js_ts_references_and_calls above -- bindings only need the source TEXT, so they're
    # resolved before the parse, and a symbol-absent file with no matching `use` binding skips
    # tree-sitter parsing entirely.
    bindings = _rust_use_bindings(source)
    local_name_resolution_by_name: dict[str, dict[str, Any]] = {}
    for binding in bindings:
        resolved_import = _rust_resolve_use_binding(path, binding, symbol, repo_root)
        if resolved_import is None:
            continue
        local_name = str(binding.get("local", "") or binding.get("imported", "") or symbol)
        local_name_resolution_by_name[local_name] = dict(resolved_import)
        if bool(binding.get("wildcard")):
            local_name_resolution_by_name.setdefault(symbol, dict(resolved_import))
    local_names = {name for name in local_name_resolution_by_name if name}

    if symbol not in source and not local_names:
        return [], []

    parsed = _self._parsed_source_and_tree(str(path))
    if parsed is None:
        return [], []
    parsed_source, source_bytes, tree = parsed
    # `lines` MUST come from the SAME read as `source_bytes`/`tree` (all three from the single
    # `_parsed_source_and_tree` product), NOT from the earlier `source` text read above: the two are
    # independent (path, mtime, size)-keyed cache lookups, so a file edited between them would leave
    # tree node line-indices (from the parse) indexing into stale `lines` -> wrong reported line
    # content / IndexError. The pre-parse text read keeps using `source` (a cheap heuristic gate).
    lines = lang_registry.split_source_lines(parsed_source)
    references: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []

    def _node_text(node: Any) -> str:
        return _self._tree_sitter_node_text(source_bytes, node)

    def _line_text(node: Any) -> str:
        line_index = node.start_point[0]
        return lines[line_index] if 0 <= line_index < len(lines) else ""

    def _is_definition_identifier(node: Any) -> bool:
        parent = node.parent
        if parent is None:
            return False
        # Only the name: `const A: B = C;` and `fn f() -> B` also mention other symbols.
        return bool(
            (parent.type in _RUST_SYMBOL_KINDS or parent.type == "associated_type")
            and parent.child_by_field_name("name") == node
        )

    call_ids: set[int] = set()
    macro_name_ids: set[int] = set()

    def _walk(node: Any) -> None:
        node_type = node.type
        # `default()`/`union()` inside a macro lex as keywords, not identifiers.
        if node_type in {"identifier", "type_identifier"} or (
            node_type in {"default", "union"} and node.id in call_ids
        ):
            node_text = _node_text(node)
            alias_resolution = local_name_resolution_by_name.get(node_text)
            if (
                (node_text == symbol or node_text in local_names)
                and not _is_definition_identifier(node)
                and not _self._node_has_ancestor_type(node, {"use_declaration"})
            ):
                try:
                    ref_kind = _self._rust_classify_ref_kind(node)
                except Exception:
                    # F20: a classifier bug must only default THIS row to "value", never drop
                    # every reference in the file.
                    ref_kind = "value"
                if node_type == "type_identifier":
                    ref_kind = "type"
                is_macro_name = node.id in macro_name_ids
                token_call = node.id in call_ids
                if token_call:
                    ref_kind = "call"
                # A macro row counts as a caller only for a macro_rules! symbol; the caller
                # scan drops it otherwise (`matches!` does not call `fn matches`).
                macro_flag = {"macro_invocation": True} if is_macro_name else {}
                if is_macro_name or token_call:
                    calls.append({
                        "name": symbol,
                        "kind": "call",
                        "ref_kind": "call",
                        **macro_flag,
                        "file": str(path),
                        "line": node.start_point[0] + 1,
                        "text": _line_text(node),
                        **_rust_resolution_fields(alias_resolution),
                    })
                references.append({
                    "name": symbol,
                    "kind": "reference",
                    "ref_kind": ref_kind,
                    **macro_flag,
                    "file": str(path),
                    "line": node.start_point[0] + 1,
                    "text": _line_text(node),
                    **_rust_resolution_fields(alias_resolution),
                })
        elif node_type == "call_expression":
            function_node = node.child_by_field_name("function")
            matched = False
            call_resolution: dict[str, Any] | None = None
            # `x\n.parse::<T>()` is reported on the line of the name, not where the chain starts.
            at = node
            if function_node is not None and function_node.type == "generic_function":
                function_node = function_node.child_by_field_name("function")
                if function_node is not None and function_node.type == "field_expression":
                    at = function_node.child_by_field_name("field") or node
            if function_node is not None:
                if function_node.type == "identifier":
                    function_name = _node_text(function_node)
                    matched = function_name == symbol or function_name in local_names
                    call_resolution = local_name_resolution_by_name.get(function_name)
                elif function_node.type == "field_expression":
                    field_node = function_node.child_by_field_name("field")
                    matched = bool(field_node is not None and _node_text(field_node) == symbol)
                elif function_node.type == "scoped_identifier":
                    name_node = function_node.child_by_field_name("name")
                    matched = bool(name_node is not None and _node_text(name_node) == symbol)
            if matched:
                row = {
                    "name": symbol,
                    "kind": "reference",
                    "ref_kind": "call",
                    "file": str(path),
                    "line": at.start_point[0] + 1,
                    "text": _line_text(at),
                    **_rust_resolution_fields(call_resolution),
                }
                references.append(row)
                calls.append({**row, "kind": "call"})

    # `live`: tokens are code here (a macro, or an attribute's value after `=`).
    capture = _rust_capture_pattern(symbol, *local_names)
    pending = [(tree.root_node, False, False)]
    visited = 0
    while pending:
        node, live, in_attribute = pending.pop()
        visited += 1
        if not visited % 64 and _rust_scan_expired():
            return [], []
        _walk(node)
        if (live or in_attribute) and node.type in {"string_literal", "raw_string_literal"}:
            text = _node_text(node)
            for found in capture.finditer(text):  # `{MAX}` names a constant
                row_index = node.start_point[0] + text[: found.start()].count("\n")
                references.append({
                    "name": symbol,
                    "kind": "reference",
                    "ref_kind": "value",
                    "format_capture": True,
                    "file": str(path),
                    "line": row_index + 1,
                    "text": lines[row_index] if row_index < len(lines) else "",
                })
        children = node.children
        if node.type == "macro_invocation":
            name = node.child_by_field_name("macro")
            if name is not None and name.type == "scoped_identifier":
                name = name.child_by_field_name("name")
            if name is not None:
                macro_name_ids.add(name.id)
        if node.type in _RUST_MACRO_TOKEN_NODES:
            lives = _rust_mark_token_tree(children, live, in_attribute, call_ids, macro_name_ids)
        elif node.type == "attribute" and children:
            # `#[test_case(f(1) => 2)]` and rstest's `#[case(f(1))]` take expressions.
            segments = _node_text(children[0]).split("::")
            expression = segments[-1] in _RUST_EXPRESSION_ATTRIBUTES | {"test_case"}
            lives = [expression or segments[0] == "case"] * len(children)
            in_attribute = True
        else:
            live = node.type in {"macro_invocation", "macro_rule"}
            in_attribute = in_attribute and not live
            lives = [live] * len(children)
        pending.extend(
            (child, child_live, in_attribute)
            for child, child_live in zip(reversed(children), reversed(lives), strict=True)
        )
    references.sort(key=lambda item: (item["file"], item["line"], item["text"]))
    calls.sort(key=lambda item: (item["file"], item["line"], item["text"]))
    return references, calls


def _rust_provider_alias_calls(
    path: Path,
    symbol: str,
    repo_root: Path | str | None = None,
    *,
    include_assignment_wrappers: bool = False,
) -> list[dict[str, Any]]:
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return []

    try:
        source = _self._read_text_with_receipt(path)
    except (OSError, UnicodeDecodeError):
        return []

    lines = lang_registry.split_source_lines(source)
    bindings = _rust_use_bindings(source)
    alias_resolution_by_name: dict[str, dict[str, Any]] = {}
    for binding in bindings:
        resolved_import = _rust_resolve_use_binding(path, binding, symbol, repo_root)
        if resolved_import is None:
            continue
        local_name = str(binding.get("local", "") or binding.get("imported", "") or symbol)
        alias_resolution_by_name[local_name] = dict(resolved_import)
        if bool(binding.get("wildcard")):
            alias_resolution_by_name.setdefault(symbol, dict(resolved_import))
    alias_names = {name for name in alias_resolution_by_name if name}

    def _strip_rust_string_and_comment_noise(line: str) -> str:
        cleaned: list[str] = []
        in_single = False
        in_double = False
        escaped = False

        for index, char in enumerate(line):
            next_char = line[index + 1] if index + 1 < len(line) else ""
            if in_single:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == "'":
                    in_single = False
                cleaned.append(" ")
                continue
            if in_double:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_double = False
                cleaned.append(" ")
                continue
            if char == "/" and next_char == "/":
                break
            if char == "'" and lang_registry.rust_apostrophe_opens_char_literal(line, index):
                in_single = True
                cleaned.append(" ")
                continue
            if char == '"':
                in_double = True
                cleaned.append(" ")
                continue
            cleaned.append(char)
        return "".join(cleaned)

    if include_assignment_wrappers:
        assignment_pattern = re.compile(
            r"\blet\s+(?:mut\s+)?(?P<local>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>[A-Za-z_][A-Za-z0-9_:]*)\b"
        )
        changed = True
        while changed:
            changed = False
            for line in lines:
                match = assignment_pattern.search(line)
                if match is None:
                    continue
                value_name = match.group("value").split("::")[-1]
                local_name = match.group("local")
                if value_name not in alias_names or local_name in alias_names:
                    continue
                alias_names.add(local_name)
                alias_resolution_by_name[local_name] = dict(
                    alias_resolution_by_name.get(value_name, {})
                )
                changed = True

    calls: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines, start=1):
        sanitized_line = _strip_rust_string_and_comment_noise(line)
        for alias_name in sorted(alias_names):
            alias_match = re.search(rf"\b{re.escape(alias_name)}\s*\(", sanitized_line)
            if alias_match is None:
                continue
            # Task 326 (REOPENED): `\bNAME\s*\(` also matches `fn NAME(` / `function NAME(` -- a
            # DECLARATION, not a call site. The first fix for this put the guard in
            # `_regex_references_and_calls`, which sits LATER in the fallback chain and is never
            # reached on a wheel install (no tree-sitter grammar -> the AST arm returns nothing ->
            # THIS arm answers and stops the chain), so the defect shipped in v1.99.1 with green
            # unit tests. Reuses the one shared `_DEFINITION_KEYWORD_BEFORE_SYMBOL` constant
            # rather than a second regex, so the arms cannot drift apart again.
            if _self._DEFINITION_KEYWORD_BEFORE_SYMBOL.search(
                sanitized_line[: alias_match.start()]
            ):
                continue
            alias_resolution = alias_resolution_by_name.get(alias_name, {})
            calls.append({
                "name": symbol,
                "kind": "call",
                "file": str(path),
                "line": line_number,
                "end_line": line_number,
                "text": line,
                "alias": alias_name,
                "resolution_provenance": list(alias_resolution.get("provenance", [])),
                "resolution_confidence": float(alias_resolution.get("confidence", 0.95)),
            })
    calls.sort(
        key=lambda item: (item["file"], item["line"], str(item.get("alias", "")), item["text"])
    )
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, int, int, str]] = set()
    for call_entry in calls:
        key = (
            str(call_entry["file"]),
            int(call_entry["line"]),
            int(call_entry.get("end_line", call_entry["line"])),
            str(call_entry.get("alias", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(call_entry)
    return deduped


def _rust_parser_symbol_sources(path: Path, symbol: str) -> list[dict[str, Any]]:
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return []

    parser = _self._rust_parser()
    if parser is None:
        return []

    try:
        source = lang_registry.read_source_text(path)
    except OSError:
        return []

    source_bytes = source.encode("utf-8")
    tree = parser.parse(source_bytes)
    sources: list[dict[str, Any]] = []

    def _node_text(node: Any) -> str:
        return _self._tree_sitter_node_text(source_bytes, node)

    def _walk(node: Any) -> None:
        kind = _rust_symbol_kind(node)
        if kind is not None:
            name_node = node.child_by_field_name("name")
            if name_node is None:
                for child in node.children:
                    if child.type == "identifier":
                        name_node = child
                        break
            if name_node is not None and _node_text(name_node) == symbol:
                block = _node_text(node)
                if block and not block.endswith("\n"):
                    block = f"{block}\n"
                sources.append({
                    "name": symbol,
                    "kind": kind,
                    "file": str(path),
                    "start_line": node.start_point[0] + 1,
                    "end_line": node.end_point[0] + 1,
                    "source": block,
                })

    pending = [tree.root_node]
    while pending:
        node = pending.pop()
        _walk(node)
        pending.extend(reversed(node.children))
    sources.sort(key=lambda item: (item["file"], item["start_line"], item["kind"], item["name"]))
    return sources


def _rust_references_and_calls_for_registry(
    path: Path,
    symbol: str,
    repo_root: Path | str | None = None,
    *,
    definition_dirs: frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # definition_dirs is part of the uniform registry adapter signature (Go F25); rust
    # ignores it.
    return _rust_references_and_calls(path, symbol, repo_root)


def _rust_imports_with_lines(path: Path) -> list[dict[str, Any]]:
    if path.suffix.lower() not in _self._RUST_SUFFIXES:
        return []
    try:
        file_size = _self._file_size_with_receipt(path)
    except OSError:
        file_size = 0
    if file_size > _self._max_parse_bytes():
        return []
    try:
        lines = lang_registry.split_source_lines(_self._read_source_text_cached(str(path)))
    except (OSError, UnicodeDecodeError):
        return []

    entries: list[dict[str, Any]] = []
    lines = _rust_strip_use_visibility(lines)
    # Same regex and line joining as `_regex_imports_and_symbols`.
    for line_number, line in enumerate(_rust_join_use_lines(lines), start=1):
        use_match = re.match(r"^\s*use\s+([^;]+);", line)
        if use_match:
            # One entry per brace item: each may live in a different module.
            expression = use_match.group(1).strip()
            items = _self._flatten_rust_use_items(expression)
            if all(item.split("::")[0].strip() in _RUST_LOCAL_HEADS for item in items):
                entries.extend({"module": item, "line": line_number} for item in items)
                continue
            entry: dict[str, Any] = {"module": expression, "line": line_number}
            if line != lines[line_number - 1]:
                entry["joined"] = True
            entries.append(entry)
    return entries


def _rust_ast_omitted_relative_lines(block: str) -> tuple[set[int], set[int]]:
    doc_comment_lines: set[int] = set()
    attribute_lines: set[int] = set()
    in_attribute = False
    attribute_bracket_balance = 0

    for line_number, line in enumerate(split_physical_lines(block), start=1):
        stripped = line.strip()
        if stripped.startswith("///") or stripped.startswith("//!"):
            doc_comment_lines.add(line_number)

        if not in_attribute and re.match(r"^#\[\s*(derive|cfg|allow)\b", stripped):
            in_attribute = True
            attribute_bracket_balance = 0

        if in_attribute:
            attribute_lines.add(line_number)
            attribute_bracket_balance += line.count("[") - line.count("]")
            if attribute_bracket_balance <= 0:
                in_attribute = False

    return doc_comment_lines, attribute_lines


def _rust_test_attribute_kind(line: str) -> str | None:
    stripped = line.strip()
    if not stripped.startswith("#"):
        return None
    after_hash = stripped[1:].lstrip()
    if not after_hash.startswith("[") or not after_hash.endswith("]"):
        return None
    inner = after_hash[1:-1].strip()
    attribute_name = inner.split("(", 1)[0].strip()
    if attribute_name in {"test", "tokio::test"}:
        return attribute_name
    return None


def _rust_test_function_candidates_from_source(
    source: str,
    *,
    tokio_only: bool,
) -> tuple[str, ...]:
    candidates: list[str] = []
    pending_test_attribute = False
    for line in split_physical_lines(source):
        attribute_kind = _rust_test_attribute_kind(line)
        if not pending_test_attribute:
            if attribute_kind == "tokio::test" or (not tokio_only and attribute_kind == "test"):
                pending_test_attribute = True
            continue

        stripped = line.strip()
        if not stripped:
            continue
        if attribute_kind is not None:
            pending_test_attribute = attribute_kind == "tokio::test" or (
                not tokio_only and attribute_kind == "test"
            )
            continue
        if stripped.startswith("#") or stripped.startswith("//"):
            continue

        match = _self._RUST_TEST_FN_PATTERN.match(line)
        if match:
            candidates.append(match.group(1))
        pending_test_attribute = False

    return tuple(dict.fromkeys(candidates))


@_mtime_aware_cache(maxsize=256)  # B7: mtime+size in key; replaces plain @lru_cache
def _rust_test_function_candidates(test_path: str) -> tuple[str, ...]:
    path = Path(test_path)
    try:
        source = _self._read_text_with_receipt(path)
    except (OSError, UnicodeDecodeError):
        return ()
    return _rust_test_function_candidates_from_source(source, tokio_only=False)


@_mtime_aware_cache(maxsize=256)  # B7: mtime+size in key; replaces plain @lru_cache
def _rust_tokio_test_function_candidates(test_path: str) -> tuple[str, ...]:
    path = Path(test_path)
    try:
        source = _self._read_text_with_receipt(path)
    except (OSError, UnicodeDecodeError):
        return ()
    return _rust_test_function_candidates_from_source(source, tokio_only=True)


def _rust_test_target(test_path: Path, repo_root: Path) -> str | None:
    """The ``cargo test --test <target>`` integration-test target for a ``tests/`` file. The
    caller renders it through ``render_command`` as a ``Derived`` token -- never formats it."""
    try:
        relative = _self._resolved_input_path(test_path).relative_to(repo_root)
    except ValueError:
        return None
    if relative.suffix != ".rs" or "tests" not in relative.parts:
        return None
    parts = list(relative.parts)
    target_parts = parts[parts.index("tests") + 1 :]
    if not target_parts:
        return None
    return Path(target_parts[0]).stem or None


def _rust_uses_nested_test_target(test_path: Path, repo_root: Path) -> bool:
    try:
        relative = _self._resolved_input_path(test_path).relative_to(repo_root)
    except ValueError:
        return False
    if relative.suffix.lower() != ".rs" or "tests" not in relative.parts:
        return False
    parts = list(relative.parts)
    tests_index = parts.index("tests")
    return len(parts[tests_index + 1 :]) > 1
