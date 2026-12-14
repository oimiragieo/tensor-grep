"""Submodule-overwrite, receiver-alias pre-use/escape, and alias-copy helpers for Python rename."""

from __future__ import annotations

import ast
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tensor_grep.cli.diff_impact_refs import _attribute_path, _import_module
from tensor_grep.cli.lsp_rename_python_scopes import (
    _collect_module_binding_counts,
    _ModuleBindingState,
)


def _simple_direct_assign(stmt: ast.stmt) -> tuple[list[str] | None, ast.expr | None]:
    if isinstance(stmt, ast.Assign) and all(isinstance(t, ast.Name) for t in stmt.targets):
        return [t.id for t in stmt.targets if isinstance(t, ast.Name)], stmt.value
    if (
        isinstance(stmt, ast.AnnAssign)
        and isinstance(stmt.target, ast.Name)
        and stmt.value is not None
    ):
        return [stmt.target.id], stmt.value
    return None, None


def _expr_path(node: ast.expr) -> tuple[str, ...] | None:
    if isinstance(node, ast.Name):
        return (node.id,)
    if isinstance(node, ast.Attribute):
        return _attribute_path(node)
    return None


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
    candidate_modules: set[str] | None = None,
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
                if mod and candidate_modules:
                    for alias in node.names:
                        if alias.name != "*" and f"{mod}.{alias.name}" in candidate_modules:
                            conditional.setdefault(mod, set()).add(alias.name)
    return direct, conditional


def _merge_cond_overwrites(
    local_cond_ow: dict[str, set[str]],
    workspace_overwrites: dict[str, set[str]],
) -> dict[str, set[str]]:
    return {
        mod: set(local_cond_ow.get(mod, ())) | set(workspace_overwrites.get(mod, ()))
        for mod in (set(local_cond_ow) | set(workspace_overwrites))
    }


def _collect_workspace_submodule_overwrites(
    parsed_docs: Sequence[Any],
    root_resolved: Path,
    candidate_modules: set[str],
    broken_modules: set[str],
) -> (
    tuple[
        dict[str, tuple[dict[str, dict[str, int]], dict[str, set[str]]]],
        dict[str, set[str]],
    ]
    | None
):
    overwrites_by_doc: dict[str, tuple[dict[str, dict[str, int]], dict[str, set[str]]]] = {}
    workspace_overwrites: dict[str, set[str]] = {}
    for pdoc in parsed_docs:
        overwrites = _collect_module_submodule_overwrites(
            pdoc.tree,
            pdoc.doc.resolved_path,
            root_resolved,
            candidate_modules=candidate_modules,
        )
        if overwrites is None:
            return None
        direct_ow, cond_ow = overwrites
        overwrites_by_doc[pdoc.key] = (direct_ow, cond_ow)
        for parent_mod, direct_attrs in direct_ow.items():
            workspace_overwrites.setdefault(parent_mod, set()).update(direct_attrs)
        for parent_mod, cond_attrs in cond_ow.items():
            workspace_overwrites.setdefault(parent_mod, set()).update(cond_attrs)
    if broken_modules:
        for mod in candidate_modules:
            parts = mod.split(".")
            for k in range(1, len(parts)):
                workspace_overwrites.setdefault(".".join(parts[:k]), set()).add(parts[k])
    return overwrites_by_doc, workspace_overwrites


def _add_tracked_target(
    target_path: tuple[str, ...],
    tracked_targets: set[tuple[str, ...]],
    tracked_prefixes: set[tuple[str, ...]],
) -> None:
    tracked_targets.add(target_path)
    for k in range(1, len(target_path)):
        tracked_prefixes.add(target_path[:k])


def _is_allowlisted_pre_overwrite_stmt(
    idx: int,
    stmt: ast.stmt,
    tracked_targets: set[tuple[str, ...]],
    tracked_prefixes: set[tuple[str, ...]],
) -> bool:
    if (
        idx == 0
        and isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    ):
        return True
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        return True
    names, value = _simple_direct_assign(stmt)
    if not names or value is None:
        return False
    if isinstance(stmt, ast.AnnAssign) and not (
        isinstance(stmt.annotation, ast.Constant)
        or (isinstance(stmt.annotation, ast.Name) and (stmt.annotation.id,) not in tracked_prefixes)
    ):
        return False
    rhs_path = _expr_path(value)
    if rhs_path is None or rhs_path not in tracked_prefixes:
        return False
    matched = [
        tp for tp in tracked_targets if len(tp) > len(rhs_path) and tp[: len(rhs_path)] == rhs_path
    ]
    for t_name in names:
        for tp in matched:
            _add_tracked_target(
                (t_name, *tp[len(rhs_path) :]),
                tracked_targets,
                tracked_prefixes,
            )
    return True


def _path_used_before_stmt(
    tree: ast.Module,
    stmt_idx: int,
    attr_path: tuple[str, ...],
) -> bool:
    if len(attr_path) < 2:
        return True
    tracked_targets: set[tuple[str, ...]] = set()
    tracked_prefixes: set[tuple[str, ...]] = set()
    _add_tracked_target(attr_path, tracked_targets, tracked_prefixes)
    return any(
        not _is_allowlisted_pre_overwrite_stmt(idx, stmt, tracked_targets, tracked_prefixes)
        for idx, stmt in enumerate(tree.body[:stmt_idx])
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
        names, value = _simple_direct_assign(stmt)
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
            rhs_path = _expr_path(value)
            if rhs_path is None:
                continue
            is_alias_rhs = isinstance(value, ast.Name) and value.id in state.target_module_aliases
            is_dotted_rhs = (
                isinstance(value, ast.Attribute) and rhs_path in state.target_dotted_modules
            )
            if (is_alias_rhs or is_dotted_rhs) and not all(
                n in state.target_module_aliases for n in names
            ):
                state.target_module_aliases.update(names)
                alias_copy_target_names.update(names)
                state.tracked_alias_copy_rhs_ids.add(id(value))
                changed = True

            matched_suffixes = [
                dpath[len(rhs_path) :]
                for dpath in state.target_dotted_modules
                if len(dpath) > len(rhs_path) and dpath[: len(rhs_path)] == rhs_path
            ]
            if matched_suffixes:
                for name in names:
                    for suffix_parts in matched_suffixes:
                        new_path = (name, *suffix_parts)
                        if new_path not in state.target_dotted_modules:
                            state.target_dotted_modules.add(new_path)
                            changed = True
                alias_copy_target_names.update(names)
                state.tracked_alias_copy_rhs_ids.add(id(value))
        if not changed:
            break

    state.target_dotted_prefixes.clear()
    for dpath in state.target_dotted_modules:
        for k in range(1, len(dpath)):
            state.target_dotted_prefixes.add(dpath[:k])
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


def _uses_attr_on_names(tree: ast.Module, names: set[str], symbol: str) -> bool:
    return any(
        isinstance(node, ast.Attribute)
        and node.attr == symbol
        and isinstance(node.value, ast.Name)
        and node.value.id in names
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
