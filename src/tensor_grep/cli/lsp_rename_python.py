"""Lexically-scoped, binding-sound Python workspace rename planning.

Split from ``lsp_rename_spans.py`` to keep both modules concise and strictly
below the repository's file-size budget. All syntax-broken, unresolvable, or
ambiguous cases fail closed (``None``).
"""

from __future__ import annotations

import ast
import io
import keyword
import os
import re
import tokenize
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli.diff_impact_refs import (
    _attribute_path,
    _import_module,
    _origin_modules,
)
from tensor_grep.cli.lsp_rename_python_scopes import (
    _collect_direct_body_bindings,
    _collect_module_binding_counts,
    _find_python_attr_name_span,
    _find_python_def_name_span,
    _iter_module_level_stmts,
    _ModuleBindingState,
    _ScopedPythonSpanCollector,
)
from tensor_grep.cli.lsp_rename_python_scopes import (
    _merge_sorted_spans as _merge_sorted_spans,
)
from tensor_grep.cli.lsp_rename_python_scopes import (
    _utf8_byte_col_to_cp as _utf8_byte_col_to_cp,
)

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
_PYTHON_RESERVED_DEST_NAMES = frozenset({"__debug__", "__class__"})


@dataclass(frozen=True)
class ConfinedDocument:
    """Single-open workspace-confined document snapshot with its canonical or client URI."""

    resolved_path: Path
    uri: str
    text: str
    raw_bytes: int | None = None


@dataclass(frozen=True)
class _ParsedPythonDoc:
    key: str
    doc: ConfinedDocument
    tree: ast.Module
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]]
    lines: list[str]
    name_tokens_by_line: dict[int, set[tuple[int, int]]]
    origin_modules: set[str]


def _is_confined_path(candidate: Path, root_resolved: Path) -> bool:
    return candidate == root_resolved or root_resolved in candidate.parents


def _python_token_stream(
    source_text: str,
) -> list[tuple[int, str, tuple[int, int], tuple[int, int]]] | None:
    ignored = {
        tokenize.NL,
        tokenize.COMMENT,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source_text).readline):
            if tok.type in ignored:
                continue
            tokens.append((tok.type, tok.string, tok.start, tok.end))
    except (tokenize.TokenError, SyntaxError, ValueError):
        return None
    return tokens


def _name_token_spans_by_line(
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]],
    symbol: str,
) -> dict[int, set[tuple[int, int]]]:
    spans_by_line: dict[int, set[tuple[int, int]]] = {}
    for tok_type, tok_str, tok_start, tok_end in tokens:
        if tok_type == tokenize.NAME and tok_str == symbol and tok_start[0] == tok_end[0]:
            spans_by_line.setdefault(tok_start[0] - 1, set()).add((tok_start[1], tok_end[1]))
    return spans_by_line


def _collect_python_spans(
    source_text: str,
    symbol: str,
) -> tuple[dict[int, list[tuple[int, int]]], dict[int, list[tuple[int, int]]]] | None:
    try:
        tree = ast.parse(source_text)
    except (SyntaxError, ValueError):
        return None
    tokens = _python_token_stream(source_text)
    if tokens is None:
        return None

    lines = source_text.split("\n")
    name_tokens_by_line = _name_token_spans_by_line(tokens, symbol)
    def_spans: dict[int, list[tuple[int, int]]] = {}
    ref_spans: dict[int, list[tuple[int, int]]] = {}

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == symbol:
                resolved = _find_python_def_name_span(node, lines, tokens, symbol)
                if resolved is not None:
                    line_no, span = resolved
                    def_spans.setdefault(line_no, []).append(span)
        elif isinstance(node, ast.Name) and node.id == symbol:
            line_no = node.lineno - 1
            if (
                not (0 <= line_no < len(lines))
                or node.lineno != node.end_lineno
                or node.end_col_offset is None
            ):
                return None
            start_cp = _utf8_byte_col_to_cp(lines[line_no], node.col_offset)
            end_cp = _utf8_byte_col_to_cp(lines[line_no], node.end_col_offset)
            if start_cp is None or end_cp is None:
                return None
            span = (start_cp, end_cp)
            if span in name_tokens_by_line.get(line_no, ()) or (
                lines[line_no][span[0] : span[1]] == symbol
            ):
                ref_spans.setdefault(line_no, []).append(span)
            else:
                return None
        elif isinstance(node, ast.Attribute) and node.attr == symbol:
            resolved = _find_python_attr_name_span(node, lines, tokens, symbol)
            if resolved is not None:
                line_no, span = resolved
                ref_spans.setdefault(line_no, []).append(span)

    return def_spans, ref_spans


def _normalize_origin_modules(workspace_root: Path, file_path: Path) -> set[str]:
    normalized = file_path.with_suffix(".py") if file_path.suffix.lower() == ".pyi" else file_path
    try:
        return _origin_modules(workspace_root, (str(normalized),))
    except ValueError:
        return set()


def _workspace_module_exists(
    root_resolved: Path,
    module_name: str,
    candidate_modules: set[str],
) -> bool:
    if module_name in candidate_modules:
        return True
    parts = [part for part in module_name.split(".") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return False
    for base in (root_resolved, root_resolved / "src"):
        for suffix in _PYTHON_SUFFIXES:
            for candidate in (
                base.joinpath(*parts).with_suffix(suffix),
                base.joinpath(*parts, f"__init__{suffix}"),
            ):
                if not candidate.is_file():
                    continue
                try:
                    resolved = candidate.resolve()
                except (OSError, ValueError):
                    continue
                if _is_confined_path(resolved, root_resolved):
                    return True
    return False


def _is_ambiguous_module_match(resolved_mod: str, target_modules: set[str]) -> bool:
    return any(
        tm.endswith(f".{resolved_mod}") or resolved_mod.endswith(f".{tm}") for tm in target_modules
    )


def _find_python_import_alias_span(
    alias: ast.alias,
    lines: list[str],
    name_tokens_by_line: dict[int, set[tuple[int, int]]],
    symbol: str,
) -> tuple[int, tuple[int, int]] | None:
    line_no = alias.lineno - 1
    if not (0 <= line_no < len(lines)):
        return None
    start_cp = _utf8_byte_col_to_cp(lines[line_no], alias.col_offset)
    if start_cp is None:
        return None
    span = (start_cp, start_cp + len(symbol))
    if span not in name_tokens_by_line.get(line_no, ()):
        return None
    return (line_no, span)


def _syntax_broken_mentions_symbol(
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]] | None,
    source_text: str,
    symbol: str,
) -> bool:
    norm_symbol = unicodedata.normalize("NFKC", symbol)
    if tokens is not None:
        return any(
            tok_type == tokenize.NAME and unicodedata.normalize("NFKC", tok_str) == norm_symbol
            for tok_type, tok_str, _, _ in tokens
        )
    return bool(
        re.search(rf"\b{re.escape(norm_symbol)}\b", unicodedata.normalize("NFKC", source_text))
    )


def _analyze_import_from(
    node: ast.ImportFrom,
    *,
    in_module_scope: bool,
    has_bare_symbol_name: bool,
    is_ref_file: bool,
    current_path: Path,
    root_resolved: Path,
    target_modules: set[str],
    candidate_modules: set[str],
    lines: list[str],
    name_tokens_by_line: dict[int, set[tuple[int, int]]],
    symbol: str,
    state: _ModuleBindingState,
    exported_module_aliases: dict[str, set[str]] | None = None,
    conditional_module_aliases: dict[str, set[str]] | None = None,
    modules_with_dunder_all: set[str] | None = None,
) -> bool:
    exp_aliases = exported_module_aliases or {}
    cond_aliases = conditional_module_aliases or {}
    dunder_all_mods = modules_with_dunder_all or set()
    try:
        resolved_mod = _import_module(node, current_path, root_resolved)
    except ValueError:
        return False

    if any(alias.name == "*" for alias in node.names):
        if resolved_mod is None:
            if not in_module_scope or has_bare_symbol_name or is_ref_file:
                return False
        elif resolved_mod in target_modules:
            if not in_module_scope:
                return False
            state.target_bare_bound = True
            state.target_wildcard_bound = True
        else:
            if (
                not _workspace_module_exists(root_resolved, resolved_mod, candidate_modules)
                and _is_ambiguous_module_match(resolved_mod, target_modules)
                and (not in_module_scope or has_bare_symbol_name or is_ref_file)
            ):
                return False
            if in_module_scope:
                state.has_disjoint_wildcard = True
        if resolved_mod is not None and (
            resolved_mod in exp_aliases or resolved_mod in cond_aliases
        ):
            if not in_module_scope:
                return False
            if resolved_mod in dunder_all_mods or any(
                not name.startswith("_") for name in cond_aliases.get(resolved_mod, ())
            ):
                return False
            for exp_name in exp_aliases.get(resolved_mod, ()):
                if not exp_name.startswith("_"):
                    state.target_module_aliases.add(exp_name)

    for alias in node.names:
        if alias.name == "*":
            continue
        bound_name = alias.asname if alias.asname is not None else alias.name
        if alias.name == symbol:
            if resolved_mod is None:
                return False
            if resolved_mod in target_modules:
                if not in_module_scope:
                    return False
                resolved_span = _find_python_import_alias_span(
                    alias, lines, name_tokens_by_line, symbol
                )
                if resolved_span is None:
                    return False
                line_no, span = resolved_span
                state.import_spans.setdefault(line_no, []).append(span)
                if alias.asname is None:
                    state.target_bare_bound = True
            else:
                if alias.name in cond_aliases.get(resolved_mod, ()):
                    return False
                if not _workspace_module_exists(
                    root_resolved, resolved_mod, candidate_modules
                ) and _is_ambiguous_module_match(resolved_mod, target_modules):
                    return False
                if in_module_scope and bound_name == symbol:
                    state.disjoint_bare_bound = True
            continue

        if in_module_scope and alias.asname == symbol:
            state.disjoint_bare_bound = True
        if resolved_mod is None:
            if not in_module_scope and any(
                tm == alias.name or tm.endswith(f".{alias.name}") for tm in target_modules
            ):
                return False
            continue
        imported_mod = f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
        if alias.name in cond_aliases.get(resolved_mod, ()) or cond_aliases.get(imported_mod):
            return False
        is_exported_alias = alias.name in exp_aliases.get(resolved_mod, ())
        is_exported_submod = imported_mod in exp_aliases
        if is_exported_alias or is_exported_submod:
            if not in_module_scope:
                return False
            if is_exported_alias:
                state.target_module_aliases.add(bound_name)
            if is_exported_submod:
                for exp_name in exp_aliases[imported_mod]:
                    state.target_dotted_modules.add((bound_name, exp_name))
        if imported_mod in target_modules:
            if not in_module_scope:
                return False
            state.target_module_aliases.add(bound_name)
        elif not is_exported_alias and not is_exported_submod:
            if not in_module_scope and any(
                tm.startswith(f"{imported_mod}.") for tm in target_modules
            ):
                return False
            is_ambig = (
                not _workspace_module_exists(root_resolved, resolved_mod, candidate_modules)
                and not _workspace_module_exists(root_resolved, imported_mod, candidate_modules)
                and _is_ambiguous_module_match(imported_mod, target_modules)
            )
            if not in_module_scope:
                if is_ambig:
                    return False
            elif is_ambig:
                state.ambiguous_module_aliases.add(bound_name)
            else:
                state.disjoint_module_aliases.add(bound_name)
    return True


def _dotted_module_prefixes(mod_name: str) -> list[tuple[str, tuple[str, ...]]]:
    parts = mod_name.split(".")
    return [(".".join(parts[:k]), tuple(parts[:k])) for k in range(1, len(parts) + 1)]


def _import_prefixes(alias: ast.alias) -> list[tuple[str, tuple[str, ...]]]:
    if alias.asname is not None:
        return [(alias.name, (alias.asname,))]
    return _dotted_module_prefixes(alias.name)


def _collect_module_submodule_overwrites(
    tree: ast.Module,
    file_path: Path,
    root_resolved: Path,
) -> tuple[dict[str, dict[str, int]], dict[str, set[str]]] | None:
    direct: dict[str, dict[str, int]] = {}
    conditional: dict[str, set[str]] = {}

    def _record_parts(parts: list[str], stmt_idx: int | None) -> None:
        for k in range(1, len(parts)):
            parent_mod = ".".join(parts[:k])
            attr = parts[k]
            if stmt_idx is not None:
                bucket = direct.setdefault(parent_mod, {})
                if attr not in bucket or stmt_idx < bucket[attr]:
                    bucket[attr] = stmt_idx
            else:
                conditional.setdefault(parent_mod, set()).add(attr)

    for top_idx, top_stmt in enumerate(tree.body):
        for node in ast.walk(top_stmt):
            idx = top_idx if node is top_stmt else None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if len(parts) > 1:
                        _record_parts(parts, idx)
            elif isinstance(node, ast.ImportFrom):
                try:
                    mod = _import_module(node, file_path, root_resolved)
                except ValueError:
                    return None
                if mod and "." in mod:
                    _record_parts(mod.split("."), idx)
    return direct, conditional


def _path_used_before_stmt(
    tree: ast.Module,
    stmt_idx: int,
    attr_path: tuple[str, ...],
) -> bool:
    prefix_len = len(attr_path)
    return any(
        isinstance(node, ast.Attribute)
        and (path := _attribute_path(node)) is not None
        and len(path) >= prefix_len
        and path[:prefix_len] == attr_path
        for stmt in tree.body[:stmt_idx]
        for node in ast.walk(stmt)
    )


def _submodule_overwrite_status(
    tree: ast.Module | None,
    direct_overwrites: dict[str, dict[str, int]],
    cond_overwrites: dict[str, set[str]],
    prefix_mod: str,
    prefix_tuple: tuple[str, ...],
    attr_name: str,
) -> str:
    direct_map = direct_overwrites.get(prefix_mod)
    if direct_map is not None and attr_name in direct_map:
        if tree is None or _path_used_before_stmt(
            tree, direct_map[attr_name], (*prefix_tuple, attr_name)
        ):
            return "fail"
        return "suppress"
    if attr_name in cond_overwrites.get(prefix_mod, ()):
        return "fail"
    return "keep"


def _analyze_import_stmt(
    node: ast.Import,
    *,
    in_module_scope: bool,
    root_resolved: Path,
    target_modules: set[str],
    candidate_modules: set[str],
    symbol: str,
    state: _ModuleBindingState,
    exported_module_aliases: dict[str, set[str]] | None = None,
    conditional_module_aliases: dict[str, set[str]] | None = None,
    tree: ast.Module | None = None,
    direct_overwrites: dict[str, dict[str, int]] | None = None,
    cond_overwrites: dict[str, set[str]] | None = None,
) -> bool:
    exp_aliases = exported_module_aliases or {}
    cond_aliases = conditional_module_aliases or {}
    direct_ow = direct_overwrites or {}
    cond_ow = cond_overwrites or {}
    for alias in node.names:
        mod_name = alias.name
        prefixes = _import_prefixes(alias)
        for prefix_mod, prefix_tuple in prefixes:
            for cond_name in cond_aliases.get(prefix_mod, ()):
                if (
                    _submodule_overwrite_status(
                        tree, direct_ow, cond_ow, prefix_mod, prefix_tuple, cond_name
                    )
                    != "suppress"
                ):
                    return False
        mod_exists = _workspace_module_exists(root_resolved, mod_name, candidate_modules)
        is_ambig = not mod_exists and any(
            not _workspace_module_exists(root_resolved, pm, candidate_modules)
            and _is_ambiguous_module_match(pm, target_modules)
            for pm, _ in prefixes
        )
        has_exported_aliases = False
        kept_exported_paths: list[tuple[str, ...]] = []
        for pm, pt in prefixes:
            for exp_name in exp_aliases.get(pm, ()):
                status = _submodule_overwrite_status(tree, direct_ow, cond_ow, pm, pt, exp_name)
                if status == "fail":
                    return False
                if status == "keep":
                    has_exported_aliases = True
                    kept_exported_paths.append((*pt, exp_name))
        has_target_mod = any(pm in target_modules for pm, _ in prefixes)
        if not in_module_scope:
            if (
                has_target_mod
                or has_exported_aliases
                or any(tm == mod_name or tm.startswith(f"{mod_name}.") for tm in target_modules)
                or (
                    alias.asname is None
                    and any(mod_name.startswith(f"{tm}.") for tm in target_modules)
                )
                or is_ambig
            ):
                return False
            continue

        bound_name = mod_name.split(".")[0] if alias.asname is None else alias.asname
        if bound_name == symbol:
            state.disjoint_bare_bound = True
        state.target_dotted_modules.update(kept_exported_paths)
        for prefix_mod, prefix_tuple in prefixes:
            if prefix_mod in target_modules:
                if len(prefix_tuple) == 1:
                    state.target_module_aliases.add(bound_name)
                else:
                    state.target_dotted_modules.add(prefix_tuple)
        if not has_target_mod and not has_exported_aliases:
            if is_ambig:
                state.ambiguous_module_aliases.add(bound_name)
            else:
                state.disjoint_module_aliases.add(bound_name)
    return True


def _propagate_module_alias_copies(
    tree: ast.Module,
    state: _ModuleBindingState,
    symbol: str,
) -> set[str]:
    if not (state.target_module_aliases or state.target_dotted_modules):
        return set()
    binding_counts, imported_names = _collect_module_binding_counts(tree)
    all_imported = (
        imported_names
        | state.target_module_aliases
        | state.disjoint_module_aliases
        | state.ambiguous_module_aliases
    )
    eligible: list[tuple[list[str], ast.expr]] = []
    for stmt in tree.body:
        names: list[str] | None = None
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and all(isinstance(t, ast.Name) for t in stmt.targets):
            names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
            value = stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            names = [stmt.target.id]
            value = stmt.value
        if (
            names
            and value is not None
            and all(n != symbol and n not in all_imported and binding_counts[n] == 1 for n in names)
        ):
            eligible.append((names, value))

    alias_copy_target_names: set[str] = set()
    while True:
        changed = False
        for names, value in eligible:
            if all(n in state.target_module_aliases for n in names):
                continue
            is_alias_rhs = isinstance(value, ast.Name) and value.id in state.target_module_aliases
            is_dotted_rhs = (
                isinstance(value, ast.Attribute)
                and (attr_path := _attribute_path(value)) is not None
                and attr_path in state.target_dotted_modules
            )
            if is_alias_rhs or is_dotted_rhs:
                state.target_module_aliases.update(names)
                alias_copy_target_names.update(names)
                state.tracked_alias_copy_rhs_ids.add(id(value))
                changed = True
        if not changed:
            break
    return alias_copy_target_names


def _attr_root_name(expr: ast.expr) -> str | None:
    cur = expr
    while isinstance(cur, ast.Attribute):
        cur = cur.value
    return cur.id if isinstance(cur, ast.Name) else None


def _attr_matches_prefix(expr: ast.expr, prefixes: set[tuple[str, ...]]) -> bool:
    path = _attribute_path(expr)
    return path is not None and any(
        len(path) >= len(prefix) and path[: len(prefix)] == prefix for prefix in prefixes
    )


def _uses_attr_on_names_or_chain(tree: ast.Module, names: set[str], targets: set[str]) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and node.attr in targets
        and _attr_root_name(node.value) in names
        for node in ast.walk(tree)
    )


def _collect_tainted_import_from(
    node: ast.ImportFrom,
    *,
    current_path: Path,
    root_resolved: Path,
    tainted_modules: set[str],
    tainted_exports: dict[str, set[str]],
    tainted_names: set[str],
    tainted_prefixes: set[tuple[str, ...]],
) -> bool:
    if not (tainted_modules or tainted_exports):
        return False
    resolved_mod = _import_module(node, current_path, root_resolved)
    if resolved_mod is None:
        return False
    wildcard = any(a.name == "*" for a in node.names) and (
        resolved_mod in tainted_modules or bool(tainted_exports.get(resolved_mod))
    )
    for alias in node.names:
        if alias.name == "*":
            continue
        bound = alias.asname if alias.asname is not None else alias.name
        submod = f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
        if (
            resolved_mod in tainted_modules
            or alias.name in tainted_exports.get(resolved_mod, ())
            or submod in tainted_modules
        ):
            tainted_names.add(bound)
            tainted_prefixes.add((bound,))
        if submod in tainted_exports:
            for t_name in tainted_exports[submod]:
                tainted_prefixes.add((bound, t_name))
    return wildcard


def _analyze_module_bindings(
    tree: ast.Module,
    *,
    current_path: Path,
    root_resolved: Path,
    target_modules: set[str],
    candidate_modules: set[str],
    lines: list[str],
    name_tokens_by_line: dict[int, set[tuple[int, int]]],
    symbol: str,
    is_target_file: bool,
    is_ref_file: bool,
    exported_module_aliases: dict[str, set[str]] | None = None,
    conditional_module_aliases: dict[str, set[str]] | None = None,
    modules_with_dunder_all: set[str] | None = None,
    tainted_modules: set[str] | None = None,
    tainted_exports: dict[str, set[str]] | None = None,
    check_new_name: str | None = None,
) -> _ModuleBindingState | None:
    overwrites = _collect_module_submodule_overwrites(tree, current_path, root_resolved)
    if overwrites is None:
        return None
    direct_overwrites, cond_overwrites = overwrites
    has_bare_symbol_name = any(
        isinstance(node, ast.Name) and node.id == symbol for node in ast.walk(tree)
    )
    module_stmt_ids = {id(stmt) for stmt in _iter_module_level_stmts(tree)}
    state = _ModuleBindingState(
        import_spans={},
        target_bare_bound=is_target_file,
        disjoint_bare_bound=False,
        has_disjoint_wildcard=False,
        target_module_aliases=set(),
        target_dotted_modules=set(),
        disjoint_module_aliases=set(),
        ambiguous_module_aliases=set(),
    )
    t_mods = tainted_modules or set()
    t_exps = tainted_exports or {}
    tainted_names: set[str] = set()
    tainted_prefixes: set[tuple[str, ...]] = set()
    has_tainted_wildcard = False

    for node in ast.walk(tree):
        in_module_scope = id(node) in module_stmt_ids
        if isinstance(node, ast.ImportFrom):
            ok = _analyze_import_from(
                node,
                in_module_scope=in_module_scope,
                has_bare_symbol_name=has_bare_symbol_name,
                is_ref_file=is_ref_file,
                current_path=current_path,
                root_resolved=root_resolved,
                target_modules=target_modules,
                candidate_modules=candidate_modules,
                lines=lines,
                name_tokens_by_line=name_tokens_by_line,
                symbol=symbol,
                state=state,
                exported_module_aliases=exported_module_aliases,
                conditional_module_aliases=conditional_module_aliases,
                modules_with_dunder_all=modules_with_dunder_all,
            )
            if not ok:
                return None
            has_tainted_wildcard |= _collect_tainted_import_from(
                node,
                current_path=current_path,
                root_resolved=root_resolved,
                tainted_modules=t_mods,
                tainted_exports=t_exps,
                tainted_names=tainted_names,
                tainted_prefixes=tainted_prefixes,
            )
        elif isinstance(node, ast.Import):
            ok = _analyze_import_stmt(
                node,
                in_module_scope=in_module_scope,
                root_resolved=root_resolved,
                target_modules=target_modules,
                candidate_modules=candidate_modules,
                symbol=symbol,
                state=state,
                exported_module_aliases=exported_module_aliases,
                conditional_module_aliases=conditional_module_aliases,
                tree=tree,
                direct_overwrites=direct_overwrites,
                cond_overwrites=cond_overwrites,
            )
            if not ok:
                return None
            if t_mods or t_exps:
                for alias in node.names:
                    for prefix_mod, prefix_tuple in _import_prefixes(alias):
                        if prefix_mod in t_mods:
                            tainted_prefixes.add(prefix_tuple)
                            if len(prefix_tuple) == 1:
                                tainted_names.add(prefix_tuple[0])
                        if prefix_mod in t_exps:
                            for t_name in t_exps[prefix_mod]:
                                status = _submodule_overwrite_status(
                                    tree,
                                    direct_overwrites,
                                    cond_overwrites,
                                    prefix_mod,
                                    prefix_tuple,
                                    t_name,
                                )
                                if status == "fail":
                                    return None
                                if status == "keep":
                                    tainted_prefixes.add((*prefix_tuple, t_name))

    if tainted_names or tainted_prefixes:
        simple_assigns: list[tuple[list[str], ast.expr]] = []
        for sub in ast.walk(tree):
            if isinstance(sub, ast.Assign) and all(isinstance(t, ast.Name) for t in sub.targets):
                simple_assigns.append((
                    [t.id for t in sub.targets if isinstance(t, ast.Name)],
                    sub.value,
                ))
            elif (
                isinstance(sub, ast.AnnAssign)
                and isinstance(sub.target, ast.Name)
                and sub.value is not None
            ):
                simple_assigns.append(([sub.target.id], sub.value))
        while True:
            taint_changed = False
            for names, value in simple_assigns:
                if all(n in tainted_names for n in names):
                    continue
                rhs_tainted = (isinstance(value, ast.Name) and value.id in tainted_names) or (
                    isinstance(value, ast.Attribute)
                    and (
                        _attr_root_name(value.value) in tainted_names
                        or _attr_matches_prefix(value, tainted_prefixes)
                    )
                )
                if rhs_tainted:
                    tainted_names.update(names)
                    taint_changed = True
            if not taint_changed:
                break

    targets = {symbol} | ({check_new_name} if check_new_name else set())
    if tainted_names and _uses_attr_on_names_or_chain(tree, tainted_names, targets):
        return None
    if tainted_prefixes and any(
        isinstance(n, ast.Attribute)
        and n.attr in targets
        and _attr_matches_prefix(n.value, tainted_prefixes)
        for n in ast.walk(tree)
    ):
        return None
    if has_tainted_wildcard and any(
        isinstance(n, ast.Attribute) and n.attr in targets for n in ast.walk(tree)
    ):
        return None

    module_bound_names, _ = _collect_direct_body_bindings(tree.body, include_imports=False)
    if not is_target_file and symbol in module_bound_names:
        state.disjoint_bare_bound = True
    if is_target_file:
        non_def_bound, _ = _collect_direct_body_bindings(
            tree.body, include_imports=False, include_defs=False
        )
        if symbol in non_def_bound:
            return None

    alias_copy_target_names = _propagate_module_alias_copies(tree, state, symbol)

    if state.target_bare_bound and (state.disjoint_bare_bound or state.has_disjoint_wildcard):
        return None
    if state.target_module_aliases & state.disjoint_module_aliases:
        return None
    if (state.target_module_aliases - alias_copy_target_names) & module_bound_names:
        return None
    if alias_copy_target_names & (state.disjoint_module_aliases | state.ambiguous_module_aliases):
        return None
    if {parts[0] for parts in state.target_dotted_modules if parts} & module_bound_names:
        return None
    if state.ambiguous_module_aliases and _uses_attr_on_names(
        tree, state.ambiguous_module_aliases, symbol
    ):
        return None
    if symbol in state.ambiguous_module_aliases:
        return None
    return state


def _uses_attr_on_names(tree: ast.Module, names: set[str], symbol: str) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == symbol
        and isinstance(node.value, ast.Name)
        and node.value.id in names
        for node in ast.walk(tree)
    )


def _has_unsafe_dunder_all(tree: ast.Module, symbol: str) -> bool:
    stack: list[ast.AST] = list(tree.body)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "__all__":
                return True
            stack.extend(node.decorator_list)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if any((a.asname or a.name.split(".")[0]) == "__all__" for a in node.names):
                return True
            continue
        tgt = (
            node.targets[0]
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            else (node.target if isinstance(node, ast.AnnAssign) else None)
        )
        if getattr(tgt, "id", None) == "__all__":
            val = getattr(node, "value", None)
            if val is not None and (
                not isinstance(val, (ast.List, ast.Tuple))
                or any(
                    not isinstance(e, ast.Constant)
                    or not isinstance(e.value, str)
                    or e.value == symbol
                    for e in val.elts
                )
            ):
                return True
            continue
        if isinstance(node, ast.Name):
            if node.id == "__all__" and isinstance(node.ctx, (ast.Store, ast.Del)):
                return True
        elif isinstance(node, ast.Attribute):
            if node.attr == "__all__" or getattr(node.value, "id", None) == "__all__":
                return True
        elif isinstance(node, ast.Subscript):
            if getattr(node.value, "id", None) == "__all__" and isinstance(
                node.ctx, (ast.Store, ast.Del)
            ):
                return True
        elif getattr(node, "name", None) == "__all__" or getattr(node, "rest", None) == "__all__":
            return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _expand_reexport_modules(
    parsed_docs: list[_ParsedPythonDoc],
    target_key: str,
    target_modules: set[str],
    broken_modules: set[str],
    root_resolved: Path,
    symbol: str,
) -> tuple[set[str], set[str]] | None:
    export_modules = set(target_modules)
    explicit_export_modules = set(target_modules)
    conditional: set[str] = set()
    for _ in range(len(parsed_docs) + 1):
        changed = False
        for pdoc in parsed_docs:
            if pdoc.key == target_key or not pdoc.origin_modules:
                continue
            direct_ids = {id(stmt) for stmt in pdoc.tree.body}
            for stmt in _iter_module_level_stmts(pdoc.tree):
                if not isinstance(stmt, ast.ImportFrom):
                    continue
                try:
                    mod = _import_module(stmt, pdoc.doc.resolved_path, root_resolved)
                except ValueError:
                    return None
                has_explicit = any(a.name == symbol and a.asname is None for a in stmt.names)
                has_wildcard = any(a.name == "*" for a in stmt.names)
                if mod is None or not (has_explicit or has_wildcard):
                    continue
                is_direct = id(stmt) in direct_ids
                if mod in export_modules:
                    dest = export_modules if is_direct else conditional
                    if not pdoc.origin_modules <= dest:
                        dest.update(pdoc.origin_modules)
                        changed = True
                    if (
                        is_direct
                        and has_explicit
                        and mod in explicit_export_modules
                        and not pdoc.origin_modules <= explicit_export_modules
                    ):
                        explicit_export_modules.update(pdoc.origin_modules)
                        changed = True
                elif (
                    mod in conditional or mod in broken_modules
                ) and not pdoc.origin_modules <= conditional:
                    conditional.update(pdoc.origin_modules)
                    changed = True
        if not changed:
            break

    unsafe = conditional | broken_modules
    for pdoc in parsed_docs:
        if (pdoc.origin_modules & export_modules) and _has_unsafe_dunder_all(pdoc.tree, symbol):
            return None
        if not unsafe:
            continue
        aliases: set[str] = set()
        dotted: set[tuple[str, ...]] = set()
        for node in ast.walk(pdoc.tree):
            if isinstance(node, ast.ImportFrom):
                try:
                    mod = _import_module(node, pdoc.doc.resolved_path, root_resolved)
                except ValueError:
                    return None
                if mod in unsafe and any(
                    a.name == symbol or (a.name == "*" and pdoc.name_tokens_by_line)
                    for a in node.names
                ):
                    return None
                if mod is not None:
                    aliases.update(
                        a.asname or a.name
                        for a in node.names
                        if a.name != "*" and (f"{mod}.{a.name}" if mod else a.name) in unsafe
                    )
            elif isinstance(node, ast.Import):
                for a in node.names:
                    for prefix_mod, prefix_tuple in _import_prefixes(a):
                        if prefix_mod in unsafe:
                            if len(prefix_tuple) == 1:
                                aliases.add(prefix_tuple[0])
                            else:
                                dotted.add(prefix_tuple)
        if (aliases and _uses_attr_on_names(pdoc.tree, aliases, symbol)) or (
            dotted
            and any(
                isinstance(n, ast.Attribute)
                and n.attr == symbol
                and _attribute_path(n.value) in dotted
                for n in ast.walk(pdoc.tree)
            )
        ):
            return None
    return export_modules, export_modules - explicit_export_modules


def _defines_dunder_all(tree: ast.Module) -> bool:
    bound, _ = _collect_direct_body_bindings(tree.body, include_imports=True)
    if "__all__" in bound:
        return True
    return any(
        (isinstance(n, ast.Name) and n.id == "__all__" and isinstance(n.ctx, (ast.Store, ast.Del)))
        or (isinstance(n, ast.Attribute) and n.attr == "__all__")
        or (
            isinstance(n, ast.Subscript)
            and getattr(n.value, "id", None) == "__all__"
            and isinstance(n.ctx, (ast.Store, ast.Del))
        )
        for n in ast.walk(tree)
    )


def _expand_exported_module_aliases(
    parsed_docs: list[_ParsedPythonDoc],
    export_modules: set[str],
    broken_modules: set[str],
    root_resolved: Path,
    symbol: str,
) -> (
    tuple[dict[str, set[str]], dict[str, set[str]], set[str], set[str], dict[str, set[str]]] | None
):
    """Compute fixed-point exported, conditional, ``__all__``-gated, and tainted alias maps."""
    exported: dict[str, set[str]] = {}
    conditional: dict[str, set[str]] = {}
    modules_with_dunder_all: set[str] = set()
    dotted_clean: dict[str, set[tuple[str, ...]]] = {}
    dotted_cond: dict[str, set[tuple[str, ...]]] = {}
    tainted_modules: set[str] = set(broken_modules)
    tainted_exports: dict[str, set[str]] = {}
    tainted_dotted_by_doc: dict[str, set[tuple[str, ...]]] = {}
    doc_meta: list[
        tuple[
            _ParsedPythonDoc,
            set[int],
            Any,
            set[str],
            list[ast.stmt],
            dict[str, dict[str, int]],
            dict[str, set[str]],
        ]
    ] = []

    for pdoc in parsed_docs:
        if not pdoc.origin_modules:
            continue
        overwrites = _collect_module_submodule_overwrites(
            pdoc.tree, pdoc.doc.resolved_path, root_resolved
        )
        if overwrites is None:
            return None
        direct_ow, cond_ow = overwrites
        if _defines_dunder_all(pdoc.tree):
            modules_with_dunder_all.update(pdoc.origin_modules)
        direct_ids = {id(stmt) for stmt in pdoc.tree.body}
        counts, _ = _collect_module_binding_counts(pdoc.tree)
        globals_mutated = {
            name
            for node in ast.walk(pdoc.tree)
            if isinstance(node, ast.Global)
            for name in node.names
        }
        doc_meta.append((
            pdoc,
            direct_ids,
            counts,
            globals_mutated,
            _iter_module_level_stmts(pdoc.tree),
            direct_ow,
            cond_ow,
        ))

    def mark_alias(origins: set[str], name: str, is_clean: bool) -> bool:
        did_change = False
        for mod in origins:
            if is_clean and name not in conditional.get(mod, ()):
                bucket = exported.setdefault(mod, set())
                if name not in bucket:
                    bucket.add(name)
                    did_change = True
            else:
                if mod in exported and name in exported[mod]:
                    exported[mod].discard(name)
                    did_change = True
                bucket = conditional.setdefault(mod, set())
                if name not in bucket:
                    bucket.add(name)
                    did_change = True
        return did_change

    def mark_dotted(doc_key: str, path: tuple[str, ...], is_clean: bool) -> bool:
        if is_clean and path not in dotted_cond.get(doc_key, ()):
            bucket = dotted_clean.setdefault(doc_key, set())
            if path not in bucket:
                bucket.add(path)
                return True
            return False
        did_change = False
        if doc_key in dotted_clean and path in dotted_clean[doc_key]:
            dotted_clean[doc_key].discard(path)
            did_change = True
        bucket = dotted_cond.setdefault(doc_key, set())
        if path not in bucket:
            bucket.add(path)
            did_change = True
        return did_change

    def mark_tainted_module(origins: set[str]) -> bool:
        before = len(tainted_modules)
        tainted_modules.update(origins)
        return len(tainted_modules) != before

    def mark_tainted_export(origins: set[str], name: str) -> bool:
        did_change = False
        for mod in origins:
            bucket = tainted_exports.setdefault(mod, set())
            if name not in bucket:
                bucket.add(name)
                did_change = True
        return did_change

    def mark_tainted_dotted(doc_key: str, path: tuple[str, ...]) -> bool:
        bucket = tainted_dotted_by_doc.setdefault(doc_key, set())
        if path not in bucket:
            bucket.add(path)
            return True
        return False

    while True:
        changed = False
        for pdoc, direct_ids, counts, globals_mutated, stmts, direct_ow, cond_ow in doc_meta:
            any_origin = next(iter(pdoc.origin_modules))
            for stmt in stmts:
                is_direct = id(stmt) in direct_ids

                def clean_name(
                    n: str,
                    *,
                    _direct: bool = is_direct,
                    _c: Any = counts,
                    _g: set[str] = globals_mutated,
                ) -> bool:
                    return _direct and n != symbol and _c[n] == 1 and n not in _g

                if isinstance(stmt, ast.ImportFrom):
                    try:
                        resolved_mod = _import_module(stmt, pdoc.doc.resolved_path, root_resolved)
                    except ValueError:
                        return None
                    if resolved_mod is None:
                        continue
                    for alias in stmt.names:
                        if alias.name == "*":
                            if resolved_mod in exported or resolved_mod in conditional:
                                star_clean = (
                                    is_direct
                                    and resolved_mod not in modules_with_dunder_all
                                    and not any(
                                        not c.startswith("_")
                                        for c in conditional.get(resolved_mod, ())
                                    )
                                )
                                for exp_name in list(exported.get(resolved_mod, ())):
                                    if not exp_name.startswith("_"):
                                        changed |= mark_alias(
                                            pdoc.origin_modules,
                                            exp_name,
                                            star_clean
                                            and exp_name != symbol
                                            and counts[exp_name] == 0
                                            and exp_name not in globals_mutated,
                                        )
                                for cond_name in list(conditional.get(resolved_mod, ())):
                                    if not cond_name.startswith("_"):
                                        changed |= mark_alias(pdoc.origin_modules, cond_name, False)
                            if resolved_mod in tainted_modules:
                                changed |= mark_tainted_module(pdoc.origin_modules)
                            if resolved_mod in tainted_exports:
                                for t_name in list(tainted_exports[resolved_mod]):
                                    if not t_name.startswith("_"):
                                        changed |= mark_tainted_export(pdoc.origin_modules, t_name)
                            continue
                        bound = alias.asname if alias.asname is not None else alias.name
                        submod = f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
                        if alias.name in exported.get(resolved_mod, ()):
                            changed |= mark_alias(pdoc.origin_modules, bound, clean_name(bound))
                        if alias.name in conditional.get(resolved_mod, ()):
                            changed |= mark_alias(pdoc.origin_modules, bound, False)
                        if submod in export_modules:
                            changed |= mark_alias(pdoc.origin_modules, bound, clean_name(bound))
                        if submod in exported:
                            for exp_name in list(exported[submod]):
                                changed |= mark_dotted(
                                    pdoc.key, (bound, exp_name), clean_name(bound)
                                )
                        if submod in conditional:
                            for exp_name in list(conditional[submod]):
                                changed |= mark_dotted(pdoc.key, (bound, exp_name), False)
                        if (
                            resolved_mod in tainted_modules
                            or alias.name in tainted_exports.get(resolved_mod, ())
                            or submod in tainted_modules
                        ):
                            changed |= mark_tainted_export(pdoc.origin_modules, bound)
                        if submod in tainted_exports:
                            for t_name in list(tainted_exports[submod]):
                                changed |= mark_tainted_dotted(pdoc.key, (bound, t_name))
                elif isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        mod_name = alias.name
                        bound = mod_name.split(".")[0] if alias.asname is None else alias.asname
                        for prefix_mod, prefix_tuple in _import_prefixes(alias):

                            def _ow_status(
                                name: str,
                                _tree: ast.Module = pdoc.tree,
                                _direct: dict[str, dict[str, int]] = direct_ow,
                                _cond: dict[str, set[str]] = cond_ow,
                                _pm: str = prefix_mod,
                                _pt: tuple[str, ...] = prefix_tuple,
                            ) -> str:
                                return _submodule_overwrite_status(
                                    _tree, _direct, _cond, _pm, _pt, name
                                )

                            if prefix_mod in export_modules:
                                if len(prefix_tuple) == 1:
                                    changed |= mark_alias(
                                        pdoc.origin_modules, bound, clean_name(bound)
                                    )
                                else:
                                    changed |= mark_dotted(
                                        pdoc.key, prefix_tuple, clean_name(bound)
                                    )
                            for exp_name in list(exported.get(prefix_mod, ())):
                                status = _ow_status(exp_name)
                                if status != "suppress":
                                    changed |= mark_dotted(
                                        pdoc.key,
                                        (*prefix_tuple, exp_name),
                                        clean_name(prefix_tuple[0]) and status == "keep",
                                    )
                            for exp_name in list(conditional.get(prefix_mod, ())):
                                if _ow_status(exp_name) != "suppress":
                                    changed |= mark_dotted(
                                        pdoc.key, (*prefix_tuple, exp_name), False
                                    )
                            if prefix_mod in tainted_modules:
                                if len(prefix_tuple) == 1:
                                    changed |= mark_tainted_export(
                                        pdoc.origin_modules, prefix_tuple[0]
                                    )
                                changed |= mark_tainted_dotted(pdoc.key, prefix_tuple)
                            for t_name in list(tainted_exports.get(prefix_mod, ())):
                                if _ow_status(t_name) != "suppress":
                                    changed |= mark_tainted_dotted(
                                        pdoc.key, (*prefix_tuple, t_name)
                                    )
                else:
                    names: list[str] | None = None
                    value: ast.expr | None = None
                    if isinstance(stmt, ast.Assign) and all(
                        isinstance(t, ast.Name) for t in stmt.targets
                    ):
                        names = [t.id for t in stmt.targets if isinstance(t, ast.Name)]
                        value = stmt.value
                    elif (
                        isinstance(stmt, ast.AnnAssign)
                        and isinstance(stmt.target, ast.Name)
                        and stmt.value is not None
                    ):
                        names = [stmt.target.id]
                        value = stmt.value
                    if not names or value is None:
                        continue
                    if isinstance(value, ast.Name):
                        if value.id in exported.get(any_origin, ()):
                            for n in names:
                                changed |= mark_alias(pdoc.origin_modules, n, clean_name(n))
                        elif value.id in conditional.get(any_origin, ()):
                            for n in names:
                                changed |= mark_alias(pdoc.origin_modules, n, False)
                        if value.id in tainted_exports.get(any_origin, ()):
                            for n in names:
                                changed |= mark_tainted_export(pdoc.origin_modules, n)
                    elif (
                        isinstance(value, ast.Attribute)
                        and (attr_path := _attribute_path(value)) is not None
                    ):
                        if attr_path in dotted_clean.get(pdoc.key, ()):
                            for n in names:
                                changed |= mark_alias(pdoc.origin_modules, n, clean_name(n))
                        elif attr_path in dotted_cond.get(pdoc.key, ()):
                            for n in names:
                                changed |= mark_alias(pdoc.origin_modules, n, False)
                        if any(
                            len(attr_path) >= len(prefix) and attr_path[: len(prefix)] == prefix
                            for prefix in tainted_dotted_by_doc.get(pdoc.key, ())
                        ) or attr_path[0] in tainted_exports.get(any_origin, ()):
                            for n in names:
                                changed |= mark_tainted_export(pdoc.origin_modules, n)
        if not changed:
            break

    return (
        {k: v for k, v in exported.items() if v},
        {k: v for k, v in conditional.items() if v},
        modules_with_dunder_all,
        tainted_modules,
        {k: v for k, v in tainted_exports.items() if v},
    )


def plan_python_workspace_rename(
    *,
    workspace_root: Path,
    target_def_doc: ConfinedDocument,
    symbol: str,
    candidate_docs: dict[str, ConfinedDocument],
    ref_entries_by_file: dict[str, list[dict[str, Any]]],
    new_name: str | None = None,
) -> dict[str, dict[int, list[tuple[int, int]]]] | None:
    """Plan binding-sound, lexically-scoped Python rename spans across *candidate_docs*.

    Returns ``resolved_path_str -> {line_no: [(start_cp, end_cp), ...]}`` or ``None``
    fail-closed on ambiguity, multiple definitions, or syntax-broken symbol files.
    """
    if not symbol:
        return None
    norm_symbol = unicodedata.normalize("NFKC", symbol)
    if norm_symbol != symbol:
        return None
    check_new_name: str | None = None
    if new_name is not None:
        norm_new = unicodedata.normalize("NFKC", new_name)
        if (
            not new_name.isidentifier()
            or keyword.iskeyword(new_name)
            or not norm_new.isidentifier()
            or keyword.iskeyword(norm_new)
            or norm_new in _PYTHON_RESERVED_DEST_NAMES
        ):
            return None
        if norm_new != norm_symbol:
            check_new_name = norm_new
    root_resolved = workspace_root.resolve()
    target_key = os.path.normcase(str(target_def_doc.resolved_path))
    target_modules = _normalize_origin_modules(root_resolved, target_def_doc.resolved_path)
    if not target_modules:
        return None

    norm_ref_keys = {os.path.normcase(k) for k in ref_entries_by_file}
    orig_key_by_norm: dict[str, str] = {}
    candidate_modules: set[str] = set()
    parsed_docs: list[_ParsedPythonDoc] = []
    broken_modules: set[str] = set()
    for orig_key, doc in sorted(candidate_docs.items()):
        current_key = os.path.normcase(orig_key)
        orig_key_by_norm.setdefault(current_key, orig_key)
        origin_modules = _normalize_origin_modules(root_resolved, doc.resolved_path)
        candidate_modules.update(origin_modules)
        tokens = _python_token_stream(doc.text)
        try:
            tree = ast.parse(doc.text)
        except (SyntaxError, ValueError):
            tree = None
        if tree is None or tokens is None:
            if (
                _syntax_broken_mentions_symbol(tokens, doc.text, symbol)
                or current_key in norm_ref_keys
                or current_key == target_key
            ):
                return None
            broken_modules.update(origin_modules)
            continue
        lines = doc.text.split("\n")
        if any(
            tok_type == tokenize.NAME
            and tok_str != symbol
            and unicodedata.normalize("NFKC", tok_str) == norm_symbol
            for tok_type, tok_str, _, _ in tokens
        ):
            return None
        ntbl = _name_token_spans_by_line(tokens, symbol)
        parsed_docs.append(
            _ParsedPythonDoc(current_key, doc, tree, tokens, lines, ntbl, origin_modules)
        )

    expanded = _expand_reexport_modules(
        parsed_docs, target_key, target_modules, broken_modules, root_resolved, symbol
    )
    if expanded is None:
        return None
    export_modules, wildcard_export_modules = expanded
    alias_info = _expand_exported_module_aliases(
        parsed_docs, export_modules, broken_modules, root_resolved, symbol
    )
    if alias_info is None:
        return None
    (
        exported_module_aliases,
        conditional_module_aliases,
        modules_with_dunder_all,
        tainted_modules,
        tainted_exports,
    ) = alias_info
    visibility_change = check_new_name is not None and (
        symbol.startswith("_") != check_new_name.startswith("_")
    )
    if visibility_change and wildcard_export_modules:
        return None

    spans_by_file: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for pdoc in parsed_docs:
        current_key, doc, tree = pdoc.key, pdoc.doc, pdoc.tree
        tokens, lines, name_tokens_by_line = pdoc.tokens, pdoc.lines, pdoc.name_tokens_by_line
        is_target_file = current_key == target_key
        binding = _analyze_module_bindings(
            tree,
            current_path=doc.resolved_path,
            root_resolved=root_resolved,
            target_modules=export_modules,
            candidate_modules=candidate_modules,
            lines=lines,
            name_tokens_by_line=name_tokens_by_line,
            symbol=symbol,
            is_target_file=is_target_file,
            is_ref_file=current_key in norm_ref_keys,
            exported_module_aliases=exported_module_aliases,
            conditional_module_aliases=conditional_module_aliases,
            modules_with_dunder_all=modules_with_dunder_all,
            tainted_modules=tainted_modules,
            tainted_exports=tainted_exports,
            check_new_name=check_new_name,
        )
        if binding is None:
            return None
        if visibility_change and binding.target_wildcard_bound:
            return None
        if check_new_name is not None and binding.target_bare_bound:
            all_module_bound, _ = _collect_direct_body_bindings(tree.body, include_imports=True)
            if check_new_name in all_module_bound or any(
                isinstance(node, ast.Global) and check_new_name in node.names
                for node in ast.walk(tree)
            ):
                return None

        collector = _ScopedPythonSpanCollector(
            lines=lines,
            tokens=tokens,
            name_tokens_by_line=name_tokens_by_line,
            symbol=symbol,
            is_target_file=is_target_file,
            binding=binding,
            new_name=check_new_name,
            export_modules=frozenset(export_modules),
        )
        file_spans = collector.collect(tree)
        if file_spans is None or (is_target_file and not file_spans):
            return None
        if file_spans:
            spans_by_file[current_key] = file_spans

    if target_key not in spans_by_file or not spans_by_file[target_key]:
        return None
    return {orig_key_by_norm.get(key, key): spans for key, spans in spans_by_file.items()}
