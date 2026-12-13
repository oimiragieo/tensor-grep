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
) -> bool:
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
        if imported_mod in target_modules:
            if not in_module_scope:
                return False
            state.target_module_aliases.add(bound_name)
        elif not in_module_scope and any(
            tm.startswith(f"{imported_mod}.") for tm in target_modules
        ):
            return False
        else:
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


def _analyze_import_stmt(
    node: ast.Import,
    *,
    in_module_scope: bool,
    root_resolved: Path,
    target_modules: set[str],
    candidate_modules: set[str],
    symbol: str,
    state: _ModuleBindingState,
) -> bool:
    for alias in node.names:
        mod_name = alias.name
        is_ambig = not _workspace_module_exists(
            root_resolved, mod_name, candidate_modules
        ) and _is_ambiguous_module_match(mod_name, target_modules)
        if not in_module_scope:
            if (
                mod_name in target_modules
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
        if mod_name in target_modules:
            if alias.asname is None and "." in mod_name:
                state.target_dotted_modules.add(tuple(mod_name.split(".")))
            else:
                state.target_module_aliases.add(bound_name)
        elif is_ambig:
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
) -> _ModuleBindingState | None:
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
            )
            if not ok:
                return None
        elif isinstance(node, ast.Import):
            ok = _analyze_import_stmt(
                node,
                in_module_scope=in_module_scope,
                root_resolved=root_resolved,
                target_modules=target_modules,
                candidate_modules=candidate_modules,
                symbol=symbol,
                state=state,
            )
            if not ok:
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
                    if a.name in unsafe:
                        if a.asname is None and "." in a.name:
                            dotted.add(tuple(a.name.split(".")))
                        else:
                            aliases.add(a.asname or a.name.split(".")[0])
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
