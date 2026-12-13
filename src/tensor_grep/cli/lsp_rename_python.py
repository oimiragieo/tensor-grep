"""Lexically-scoped, binding-sound Python workspace rename planning.

Split from ``lsp_rename_spans.py`` to keep both modules concise and strictly
below the repository's file-size budget. All syntax-broken, unresolvable, or
ambiguous cases fail closed (``None``).
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli.diff_impact_refs import (
    _attribute_path,
    _import_module,
    _origin_modules,
)

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
_TRY_TYPES: tuple[type[Any], ...] = (
    (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
)
_MATCH_TYPE: tuple[type[Any], ...] = (ast.Match,) if hasattr(ast, "Match") else ()
_TYPE_ALIAS_ATTR = getattr(ast, "TypeAlias", None)
_TYPE_ALIAS_TYPE: tuple[type[Any], ...] = (
    (_TYPE_ALIAS_ATTR,) if _TYPE_ALIAS_ATTR is not None else ()
)


@dataclass(frozen=True)
class ConfinedDocument:
    """Single-open workspace-confined document snapshot with its canonical or client URI."""

    resolved_path: Path
    uri: str
    text: str


def _is_confined_path(candidate: Path, root_resolved: Path) -> bool:
    return candidate == root_resolved or root_resolved in candidate.parents


def _utf8_byte_col_to_cp(line_text: str, byte_col: int) -> int | None:
    try:
        line_bytes = line_text.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if byte_col < 0 or byte_col > len(line_bytes):
        return None
    try:
        return len(line_bytes[:byte_col].decode("utf-8"))
    except UnicodeDecodeError:
        return None


def _merge_sorted_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return sorted(set(spans))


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


def _find_python_def_name_span(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    lines: list[str],
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]],
    symbol: str,
) -> tuple[int, tuple[int, int]] | None:
    line_no = node.lineno - 1
    if not (0 <= line_no < len(lines)):
        return None
    start_cp = _utf8_byte_col_to_cp(lines[line_no], node.col_offset)
    if start_cp is None:
        return None
    anchor = (node.lineno, start_cp)
    keyword = "class" if isinstance(node, ast.ClassDef) else "def"
    for idx, (tok_type, tok_str, tok_start, _tok_end) in enumerate(tokens):
        if tok_start < anchor:
            continue
        if tok_type == tokenize.NAME and tok_str == keyword:
            if idx + 1 >= len(tokens):
                return None
            next_type, next_str, next_start, next_end = tokens[idx + 1]
            if next_type == tokenize.NAME and next_str == symbol and next_start[0] == next_end[0]:
                return (next_start[0] - 1, (next_start[1], next_end[1]))
            return None
    return None


def _find_python_attr_name_span(
    node: ast.Attribute,
    lines: list[str],
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]],
    symbol: str,
) -> tuple[int, tuple[int, int]] | None:
    if (
        node.end_lineno is None
        or node.end_col_offset is None
        or node.value.end_lineno is None
        or node.value.end_col_offset is None
    ):
        return None
    val_end_line_no = node.value.end_lineno - 1
    end_line_no = node.end_lineno - 1
    if not (0 <= val_end_line_no < len(lines) and 0 <= end_line_no < len(lines)):
        return None
    val_end_cp = _utf8_byte_col_to_cp(lines[val_end_line_no], node.value.end_col_offset)
    end_cp = _utf8_byte_col_to_cp(lines[end_line_no], node.end_col_offset)
    if val_end_cp is None or end_cp is None:
        return None
    val_end = (node.value.end_lineno, val_end_cp)
    node_end = (node.end_lineno, end_cp)

    for idx in range(len(tokens) - 1, 0, -1):
        tok_type, tok_str, tok_start, tok_end = tokens[idx]
        if tok_end > node_end:
            continue
        if tok_start < val_end:
            break
        if tok_type == tokenize.NAME and tok_str == symbol and tok_start[0] == tok_end[0]:
            prev_type, prev_str, prev_start, _prev_end = tokens[idx - 1]
            if prev_type == tokenize.OP and prev_str == "." and prev_start >= val_end:
                return (tok_start[0] - 1, (tok_start[1], tok_end[1]))
    return None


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
            if 0 <= line_no < len(lines):
                start_cp = _utf8_byte_col_to_cp(lines[line_no], node.col_offset)
                if start_cp is not None:
                    end_cp = start_cp + len(symbol)
                    if (start_cp, end_cp) in name_tokens_by_line.get(line_no, ()) or lines[line_no][
                        start_cp:end_cp
                    ] == symbol:
                        ref_spans.setdefault(line_no, []).append((start_cp, end_cp))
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


def _target_names(target: ast.expr) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_target_names(elt))
        return names
    return []


def _collect_named_exprs(node: ast.AST, out: set[str]) -> None:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
        return
    if isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
        out.add(node.target.id)
    for child in ast.iter_child_nodes(node):
        _collect_named_exprs(child, out)


def _collect_lambda_walrus_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    stack: list[ast.AST] = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.Lambda):
            continue
        if isinstance(current, ast.NamedExpr) and isinstance(current.target, ast.Name):
            names.add(current.target.id)
        stack.extend(ast.iter_child_nodes(current))
    return names


def _pattern_capture_names(pattern: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(pattern, ast.MatchAs):
        if pattern.name:
            names.add(pattern.name)
        if pattern.pattern is not None:
            names.update(_pattern_capture_names(pattern.pattern))
    elif isinstance(pattern, ast.MatchStar):
        if pattern.name:
            names.add(pattern.name)
    elif isinstance(pattern, ast.MatchSequence):
        for sub in pattern.patterns:
            names.update(_pattern_capture_names(sub))
    elif isinstance(pattern, ast.MatchMapping):
        if pattern.rest:
            names.add(pattern.rest)
        for sub in pattern.patterns:
            names.update(_pattern_capture_names(sub))
    elif isinstance(pattern, ast.MatchClass):
        for sub in (*pattern.patterns, *pattern.kwd_patterns):
            names.update(_pattern_capture_names(sub))
    elif isinstance(pattern, ast.MatchOr):
        for sub in pattern.patterns:
            names.update(_pattern_capture_names(sub))
    return names


def _arg_names(args: ast.arguments) -> set[str]:
    names = {arg.arg for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _type_param_names(node: ast.AST) -> frozenset[str]:
    """Return PEP 695 type parameter names declared on a def/class/type-alias node."""
    params = getattr(node, "type_params", None)
    if not params:
        return frozenset()
    return frozenset(name for tp in params if isinstance(name := getattr(tp, "name", None), str))


def _direct_unconditional_class_bindings(stmt: ast.stmt) -> set[str]:
    """Return names unconditionally bound into the class namespace by *stmt*."""
    bound: set[str] = set()
    if isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            bound.update(_target_names(target))
    elif isinstance(stmt, ast.AnnAssign):
        if stmt.value is not None:
            bound.update(_target_names(stmt.target))
    elif isinstance(stmt, ast.AugAssign):
        bound.update(_target_names(stmt.target))
    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        bound.add(stmt.name)
    elif isinstance(stmt, ast.Import):
        for alias in stmt.names:
            bound.add(alias.asname if alias.asname is not None else alias.name.split(".")[0])
    elif isinstance(stmt, ast.ImportFrom):
        for alias in stmt.names:
            if alias.name != "*":
                bound.add(alias.asname if alias.asname is not None else alias.name)
    elif _TYPE_ALIAS_TYPE and isinstance(stmt, _TYPE_ALIAS_TYPE):
        name_node = getattr(stmt, "name", None)
        if isinstance(name_node, ast.Name):
            bound.add(name_node.id)
    return bound


def _collect_class_stmt_named_exprs(stmt: ast.stmt) -> set[str]:
    """Collect walrus targets evaluated in a class body statement (including def/class headers)."""
    named: set[str] = set()
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in stmt.decorator_list:
            _collect_named_exprs(dec, named)
        for default in (*stmt.args.defaults, *stmt.args.kw_defaults):
            if default is not None:
                _collect_named_exprs(default, named)
        for arg in (
            *stmt.args.posonlyargs,
            *stmt.args.args,
            *stmt.args.kwonlyargs,
            stmt.args.vararg,
            stmt.args.kwarg,
        ):
            if arg is not None and arg.annotation is not None:
                _collect_named_exprs(arg.annotation, named)
        if stmt.returns is not None:
            _collect_named_exprs(stmt.returns, named)
        return named
    if isinstance(stmt, ast.ClassDef):
        for dec in stmt.decorator_list:
            _collect_named_exprs(dec, named)
        for base in stmt.bases:
            _collect_named_exprs(base, named)
        for kw in stmt.keywords:
            _collect_named_exprs(kw.value, named)
        return named
    _collect_named_exprs(stmt, named)
    return named


def _collect_direct_body_bindings(
    stmts: list[ast.stmt],
    *,
    include_imports: bool,
    include_defs: bool = True,
) -> tuple[set[str], set[str]]:
    """Collect names bound directly in *stmts* (without descending into nested scopes)."""
    bound: set[str] = set()
    globals_declared: set[str] = set()
    pending: list[ast.stmt] = list(stmts)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, ast.Global):
            globals_declared.update(stmt.names)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if include_defs:
                bound.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                bound.update(_target_names(target))
            _collect_named_exprs(stmt.value, bound)
        elif isinstance(stmt, ast.AnnAssign):
            bound.update(_target_names(stmt.target))
            if stmt.value is not None:
                _collect_named_exprs(stmt.value, bound)
        elif isinstance(stmt, ast.AugAssign):
            bound.update(_target_names(stmt.target))
            _collect_named_exprs(stmt.value, bound)
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                bound.update(_target_names(target))
        elif isinstance(stmt, ast.Import):
            if include_imports:
                for alias in stmt.names:
                    bound.add(
                        alias.asname if alias.asname is not None else alias.name.split(".")[0]
                    )
        elif isinstance(stmt, ast.ImportFrom):
            if include_imports:
                for alias in stmt.names:
                    if alias.name != "*":
                        bound.add(alias.asname if alias.asname is not None else alias.name)
        elif isinstance(stmt, (ast.If, ast.While)):
            _collect_named_exprs(stmt.test, bound)
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            bound.update(_target_names(stmt.target))
            _collect_named_exprs(stmt.iter, bound)
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                _collect_named_exprs(item.context_expr, bound)
                if item.optional_vars is not None:
                    bound.update(_target_names(item.optional_vars))
            pending.extend(stmt.body)
        elif isinstance(stmt, _TRY_TYPES):
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
            pending.extend(stmt.finalbody)
            for handler in stmt.handlers:
                if handler.name:
                    bound.add(handler.name)
                if handler.type is not None:
                    _collect_named_exprs(handler.type, bound)
                pending.extend(handler.body)
        elif _MATCH_TYPE and isinstance(stmt, _MATCH_TYPE):
            _collect_named_exprs(stmt.subject, bound)
            for case in stmt.cases:
                bound.update(_pattern_capture_names(case.pattern))
                if case.guard is not None:
                    _collect_named_exprs(case.guard, bound)
                pending.extend(case.body)
        elif _TYPE_ALIAS_TYPE and isinstance(stmt, _TYPE_ALIAS_TYPE):
            name_node = getattr(stmt, "name", None)
            if isinstance(name_node, ast.Name):
                bound.add(name_node.id)
        else:
            _collect_named_exprs(stmt, bound)
    return bound, globals_declared


def _iter_module_level_stmts(tree: ast.Module) -> list[ast.stmt]:
    """Return every statement executing at module scope (excluding def/class bodies)."""
    collected: list[ast.stmt] = []
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        stmt = pending.pop()
        collected.append(stmt)
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
            pending.extend(stmt.body)
            pending.extend(getattr(stmt, "orelse", []))
        elif isinstance(stmt, _TRY_TYPES):
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
            pending.extend(stmt.finalbody)
            for handler in stmt.handlers:
                pending.extend(handler.body)
        elif _MATCH_TYPE and isinstance(stmt, _MATCH_TYPE):
            for case in stmt.cases:
                pending.extend(case.body)
    return collected


def _syntax_broken_mentions_symbol(
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]] | None,
    source_text: str,
    symbol: str,
) -> bool:
    if tokens is not None:
        return any(
            tok_type == tokenize.NAME and tok_str == symbol for tok_type, tok_str, _, _ in tokens
        )
    return bool(re.search(rf"\b{re.escape(symbol)}\b", source_text))


@dataclass
class _ModuleBindingState:
    import_spans: dict[int, list[tuple[int, int]]]
    target_bare_bound: bool
    disjoint_bare_bound: bool
    has_disjoint_wildcard: bool
    target_module_aliases: set[str]
    target_dotted_modules: set[tuple[str, ...]]
    disjoint_module_aliases: set[str]
    ambiguous_module_aliases: set[str]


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

    if state.target_bare_bound and (state.disjoint_bare_bound or state.has_disjoint_wildcard):
        return None
    if state.target_module_aliases & state.disjoint_module_aliases:
        return None
    if state.target_module_aliases & module_bound_names:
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


class _ScopedPythonSpanCollector:
    """Lexically-scoped AST walker collecting only verified, non-shadowed symbol spans."""

    def __init__(
        self,
        *,
        lines: list[str],
        tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]],
        name_tokens_by_line: dict[int, set[tuple[int, int]]],
        symbol: str,
        is_target_file: bool,
        binding: _ModuleBindingState,
    ) -> None:
        self.lines = lines
        self.tokens = tokens
        self.name_tokens_by_line = name_tokens_by_line
        self.symbol = symbol
        self.is_target_file = is_target_file
        self.binding = binding
        self.spans: dict[int, list[tuple[int, int]]] = {
            line_no: list(cols) for line_no, cols in binding.import_spans.items()
        }
        self.def_count = 0
        self.failed = False

    def collect(self, tree: ast.Module) -> dict[int, list[tuple[int, int]]] | None:
        self._walk_stmt_list(
            tree.body,
            expr_shadowed=frozenset(),
            def_enclosing_shadowed=frozenset(),
            at_module_level=True,
            in_class_body=False,
        )
        if self.failed:
            return None
        if self.is_target_file and self.def_count != 1:
            return None
        return {line_no: _merge_sorted_spans(cols) for line_no, cols in self.spans.items() if cols}

    def _add_span(self, line_no: int, span: tuple[int, int]) -> None:
        self.spans.setdefault(line_no, []).append(span)

    def _walk_stmt_list(
        self,
        stmts: list[ast.stmt],
        *,
        expr_shadowed: frozenset[str],
        def_enclosing_shadowed: frozenset[str],
        at_module_level: bool,
        in_class_body: bool,
    ) -> None:
        for stmt in stmts:
            if self.failed:
                return
            self._walk_stmt(
                stmt,
                expr_shadowed=expr_shadowed,
                def_enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
                in_class_body=in_class_body,
            )

    def _walk_stmt(
        self,
        stmt: ast.stmt,
        *,
        expr_shadowed: frozenset[str],
        def_enclosing_shadowed: frozenset[str],
        at_module_level: bool,
        in_class_body: bool,
    ) -> None:
        def walk_body(stmts: list[ast.stmt]) -> None:
            self._walk_stmt_list(
                stmts,
                expr_shadowed=expr_shadowed,
                def_enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
                in_class_body=in_class_body,
            )

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._walk_function_def(
                stmt,
                eval_shadowed=expr_shadowed,
                enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
            )
            return
        if isinstance(stmt, ast.ClassDef):
            self._walk_class_def(
                stmt,
                eval_shadowed=expr_shadowed,
                enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
            )
            return
        if isinstance(stmt, ast.Global):
            tracked_globals = set(self.binding.target_module_aliases) | {
                parts[0] for parts in self.binding.target_dotted_modules if parts
            }
            if self.binding.target_bare_bound:
                tracked_globals.add(self.symbol)
            if any(name in tracked_globals for name in stmt.names):
                self.failed = True
            return
        if isinstance(
            stmt, (ast.Import, ast.ImportFrom, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)
        ):
            return
        if isinstance(stmt, (ast.If, ast.While)):
            self._walk_expr(stmt.test, expr_shadowed, def_enclosing_shadowed)
            walk_body(stmt.body)
            walk_body(stmt.orelse)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._walk_expr(stmt.target, expr_shadowed, def_enclosing_shadowed)
            self._walk_expr(stmt.iter, expr_shadowed, def_enclosing_shadowed)
            walk_body(stmt.body)
            walk_body(stmt.orelse)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._walk_expr(item.context_expr, expr_shadowed, def_enclosing_shadowed)
                if item.optional_vars is not None:
                    self._walk_expr(item.optional_vars, expr_shadowed, def_enclosing_shadowed)
            walk_body(stmt.body)
            return
        if isinstance(stmt, _TRY_TYPES):
            walk_body(stmt.body)
            for handler in stmt.handlers:
                if handler.type is not None:
                    self._walk_expr(handler.type, expr_shadowed, def_enclosing_shadowed)
                walk_body(handler.body)
            walk_body(stmt.orelse)
            walk_body(stmt.finalbody)
            return
        if _MATCH_TYPE and isinstance(stmt, _MATCH_TYPE):
            self._walk_expr(stmt.subject, expr_shadowed, def_enclosing_shadowed)
            for case in stmt.cases:
                self._walk_pattern_exprs(case.pattern, expr_shadowed, def_enclosing_shadowed)
                captures = frozenset(_pattern_capture_names(case.pattern))
                case_expr_shadowed = expr_shadowed | captures
                case_def_shadowed = (
                    def_enclosing_shadowed if in_class_body else (def_enclosing_shadowed | captures)
                )
                if case.guard is not None:
                    self._walk_expr(case.guard, case_expr_shadowed, case_def_shadowed)
                self._walk_stmt_list(
                    case.body,
                    expr_shadowed=case_expr_shadowed,
                    def_enclosing_shadowed=case_def_shadowed,
                    at_module_level=at_module_level,
                    in_class_body=in_class_body,
                )
            return
        if _TYPE_ALIAS_TYPE and isinstance(stmt, _TYPE_ALIAS_TYPE):
            tp_names = _type_param_names(stmt)
            alias_shadowed = def_enclosing_shadowed | tp_names
            for tp in getattr(stmt, "type_params", ()):
                for child in ast.iter_child_nodes(tp):
                    if isinstance(child, ast.expr):
                        self._walk_expr(child, alias_shadowed, alias_shadowed)
            alias_value = getattr(stmt, "value", None)
            if isinstance(alias_value, ast.expr):
                self._walk_expr(alias_value, alias_shadowed, alias_shadowed)
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.expr):
                self._walk_expr(child, expr_shadowed, def_enclosing_shadowed)

    def _walk_pattern_exprs(
        self,
        pattern: Any,
        shadowed: frozenset[str],
        enclosing_shadowed: frozenset[str],
    ) -> None:
        if isinstance(pattern, ast.MatchValue):
            self._walk_expr(pattern.value, shadowed, enclosing_shadowed)
        elif isinstance(pattern, ast.MatchAs):
            if pattern.pattern is not None:
                self._walk_pattern_exprs(pattern.pattern, shadowed, enclosing_shadowed)
        elif isinstance(pattern, ast.MatchSequence):
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, shadowed, enclosing_shadowed)
        elif isinstance(pattern, ast.MatchMapping):
            for key in pattern.keys:
                self._walk_expr(key, shadowed, enclosing_shadowed)
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, shadowed, enclosing_shadowed)
        elif isinstance(pattern, ast.MatchClass):
            self._walk_expr(pattern.cls, shadowed, enclosing_shadowed)
            for sub in (*pattern.patterns, *pattern.kwd_patterns):
                self._walk_pattern_exprs(sub, shadowed, enclosing_shadowed)
        elif isinstance(pattern, ast.MatchOr):
            for sub in pattern.patterns:
                self._walk_pattern_exprs(sub, shadowed, enclosing_shadowed)

    def _walk_function_def(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        eval_shadowed: frozenset[str],
        enclosing_shadowed: frozenset[str],
        at_module_level: bool,
    ) -> None:
        if node.name == self.symbol and self.is_target_file:
            if not at_module_level:
                self.failed = True
                return
            resolved = _find_python_def_name_span(node, self.lines, self.tokens, self.symbol)
            if resolved is None:
                self.failed = True
                return
            self._add_span(*resolved)
            self.def_count += 1

        tp_names = _type_param_names(node)
        tp_enclosing = enclosing_shadowed | tp_names
        for dec in node.decorator_list:
            self._walk_expr(dec, eval_shadowed, enclosing_shadowed)
        for tp in getattr(node, "type_params", ()):
            for child in ast.iter_child_nodes(tp):
                if isinstance(child, ast.expr):
                    self._walk_expr(child, tp_enclosing, tp_enclosing)
        self._walk_arguments_outside(
            node.args,
            eval_shadowed,
            enclosing_shadowed,
            annotation_shadowed=tp_enclosing if tp_names else eval_shadowed,
            annotation_enclosing=tp_enclosing if tp_names else enclosing_shadowed,
        )
        if node.returns is not None:
            ret_shadowed = tp_enclosing if tp_names else eval_shadowed
            self._walk_expr(node.returns, ret_shadowed, tp_enclosing)

        local_bindings, global_names = _collect_direct_body_bindings(
            node.body, include_imports=True
        )
        local_bindings |= _arg_names(node.args)
        body_shadowed = (tp_enclosing | local_bindings) - global_names
        self._walk_stmt_list(
            node.body,
            expr_shadowed=body_shadowed,
            def_enclosing_shadowed=body_shadowed,
            at_module_level=False,
            in_class_body=False,
        )

    def _tracked_names(self) -> set[str]:
        tracked = set(self.binding.target_module_aliases) | {
            parts[0] for parts in self.binding.target_dotted_modules if parts
        }
        if self.binding.target_bare_bound:
            tracked.add(self.symbol)
        return tracked

    def _walk_class_def(
        self,
        node: ast.ClassDef,
        *,
        eval_shadowed: frozenset[str],
        enclosing_shadowed: frozenset[str],
        at_module_level: bool,
    ) -> None:
        if node.name == self.symbol and self.is_target_file:
            if not at_module_level:
                self.failed = True
                return
            resolved = _find_python_def_name_span(node, self.lines, self.tokens, self.symbol)
            if resolved is None:
                self.failed = True
                return
            self._add_span(*resolved)
            self.def_count += 1

        tp_names = _type_param_names(node)
        class_enclosing = enclosing_shadowed | tp_names
        for dec in node.decorator_list:
            self._walk_expr(dec, eval_shadowed, enclosing_shadowed)
        for tp in getattr(node, "type_params", ()):
            for child in ast.iter_child_nodes(tp):
                if isinstance(child, ast.expr):
                    self._walk_expr(child, class_enclosing, class_enclosing)
        base_shadowed = (eval_shadowed | tp_names) if tp_names else eval_shadowed
        for base in node.bases:
            self._walk_expr(base, base_shadowed, class_enclosing)
        for kw in node.keywords:
            self._walk_expr(kw.value, base_shadowed, class_enclosing)

        # Python class bodies execute sequentially (names shadow only AFTER binding) and do NOT
        # enclose methods, lambdas, or comprehension bodies.
        tracked = self._tracked_names()
        current_class_bindings: set[str] = set()
        for stmt in node.body:
            if self.failed:
                return
            if _collect_class_stmt_named_exprs(stmt) & tracked:
                self.failed = True
                return
            if isinstance(stmt, ast.Delete):
                deleted: set[str] = set()
                for target in stmt.targets:
                    deleted.update(_target_names(target))
                if deleted & tracked:
                    self.failed = True
                    return
            elif isinstance(stmt, ast.AugAssign):
                if set(_target_names(stmt.target)) & tracked:
                    self.failed = True
                    return
            elif isinstance(stmt, ast.ImportFrom) and any(
                alias.name == "*" for alias in stmt.names
            ):
                self.failed = True
                return
            elif isinstance(
                stmt,
                (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, *_TRY_TYPES),
            ) or (_MATCH_TYPE and isinstance(stmt, _MATCH_TYPE)):
                branch_bound, _ = _collect_direct_body_bindings([stmt], include_imports=True)
                if branch_bound & tracked:
                    self.failed = True
                    return

            self._walk_stmt(
                stmt,
                expr_shadowed=class_enclosing | current_class_bindings,
                def_enclosing_shadowed=class_enclosing,
                at_module_level=False,
                in_class_body=True,
            )
            if self.failed:
                return
            current_class_bindings.update(_direct_unconditional_class_bindings(stmt))

    def _walk_arguments_outside(
        self,
        args: ast.arguments,
        shadowed: frozenset[str],
        enclosing_shadowed: frozenset[str] | None = None,
        *,
        annotation_shadowed: frozenset[str] | None = None,
        annotation_enclosing: frozenset[str] | None = None,
    ) -> None:
        ann_shadowed = shadowed if annotation_shadowed is None else annotation_shadowed
        ann_enclosing = enclosing_shadowed if annotation_enclosing is None else annotation_enclosing
        for default in (*args.defaults, *args.kw_defaults):
            if default is not None:
                self._walk_expr(default, shadowed, enclosing_shadowed)
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg is not None and arg.annotation is not None:
                self._walk_expr(arg.annotation, ann_shadowed, ann_enclosing)

    def _walk_comprehension(
        self,
        node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp,
        shadowed: frozenset[str],
        base_enclosing: frozenset[str],
    ) -> None:
        comp_shadowed = set(base_enclosing)
        if node.generators:
            first_gen = node.generators[0]
            self._walk_expr(first_gen.iter, shadowed, base_enclosing)
            comp_shadowed.update(_target_names(first_gen.target))
            for if_expr in first_gen.ifs:
                frozen = frozenset(comp_shadowed)
                self._walk_expr(if_expr, frozen, frozen)
            for gen in node.generators[1:]:
                frozen = frozenset(comp_shadowed)
                self._walk_expr(gen.iter, frozen, frozen)
                comp_shadowed.update(_target_names(gen.target))
                for if_expr in gen.ifs:
                    frozen = frozenset(comp_shadowed)
                    self._walk_expr(if_expr, frozen, frozen)
        body_shadowed = frozenset(comp_shadowed)
        if isinstance(node, ast.DictComp):
            self._walk_expr(node.key, body_shadowed, body_shadowed)
            self._walk_expr(node.value, body_shadowed, body_shadowed)
        else:
            self._walk_expr(node.elt, body_shadowed, body_shadowed)

    def _walk_expr(
        self,
        node: ast.AST,
        shadowed: frozenset[str],
        enclosing_shadowed: frozenset[str] | None = None,
    ) -> None:
        if self.failed:
            return
        # Explicit `is None` check: an empty `frozenset()` enclosing scope is falsy.
        base_enclosing = shadowed if enclosing_shadowed is None else enclosing_shadowed
        if isinstance(node, ast.Lambda):
            self._walk_arguments_outside(node.args, shadowed, base_enclosing)
            body_shadowed = (
                base_enclosing | _arg_names(node.args) | _collect_lambda_walrus_names(node.body)
            )
            self._walk_expr(node.body, body_shadowed, body_shadowed)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._walk_comprehension(node, shadowed, base_enclosing)
            return
        if isinstance(node, ast.Name):
            if (
                isinstance(node.ctx, ast.Load)
                and node.id == self.symbol
                and self.binding.target_bare_bound
                and self.symbol not in shadowed
            ):
                line_no = node.lineno - 1
                if not (0 <= line_no < len(self.lines)):
                    self.failed = True
                    return
                start_cp = _utf8_byte_col_to_cp(self.lines[line_no], node.col_offset)
                if start_cp is None:
                    self.failed = True
                    return
                span = (start_cp, start_cp + len(self.symbol))
                if span in self.name_tokens_by_line.get(line_no, ()) or (
                    self.lines[line_no][span[0] : span[1]] == self.symbol
                ):
                    self._add_span(line_no, span)
            return
        if isinstance(node, ast.Attribute):
            if node.attr == self.symbol and self._is_verified_target_attr(node.value, shadowed):
                resolved = _find_python_attr_name_span(node, self.lines, self.tokens, self.symbol)
                if resolved is None:
                    self.failed = True
                    return
                self._add_span(*resolved)
            self._walk_expr(node.value, shadowed, base_enclosing)
            return
        for child in ast.iter_child_nodes(node):
            self._walk_expr(child, shadowed, base_enclosing)

    def _is_verified_target_attr(self, value: ast.expr, shadowed: frozenset[str]) -> bool:
        if isinstance(value, ast.Name):
            return value.id in self.binding.target_module_aliases and value.id not in shadowed
        attr_path = _attribute_path(value)
        if attr_path is not None and attr_path in self.binding.target_dotted_modules:
            return attr_path[0] not in shadowed
        return False


def plan_python_workspace_rename(
    *,
    workspace_root: Path,
    target_def_doc: ConfinedDocument,
    symbol: str,
    candidate_docs: dict[str, ConfinedDocument],
    ref_entries_by_file: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[int, list[tuple[int, int]]]] | None:
    """Plan binding-sound, lexically-scoped Python rename spans across *candidate_docs*.

    Returns ``resolved_path_str -> {line_no: [(start_cp, end_cp), ...]}`` or ``None``
    fail-closed on ambiguity, multiple definitions, or syntax-broken symbol files.
    """
    if not symbol:
        return None
    root_resolved = workspace_root.resolve()
    target_key = str(target_def_doc.resolved_path)
    target_modules = _normalize_origin_modules(root_resolved, target_def_doc.resolved_path)
    if not target_modules:
        return None

    candidate_modules: set[str] = set()
    for doc in candidate_docs.values():
        candidate_modules.update(_normalize_origin_modules(root_resolved, doc.resolved_path))

    spans_by_file: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for current_key, doc in sorted(candidate_docs.items()):
        tokens = _python_token_stream(doc.text)
        try:
            tree = ast.parse(doc.text)
        except (SyntaxError, ValueError):
            tree = None
        if tree is None or tokens is None:
            if (
                _syntax_broken_mentions_symbol(tokens, doc.text, symbol)
                or current_key in ref_entries_by_file
                or current_key == target_key
            ):
                return None
            continue

        lines = doc.text.split("\n")
        name_tokens_by_line = _name_token_spans_by_line(tokens, symbol)
        is_target_file = current_key == target_key
        binding = _analyze_module_bindings(
            tree,
            current_path=doc.resolved_path,
            root_resolved=root_resolved,
            target_modules=target_modules,
            candidate_modules=candidate_modules,
            lines=lines,
            name_tokens_by_line=name_tokens_by_line,
            symbol=symbol,
            is_target_file=is_target_file,
            is_ref_file=current_key in ref_entries_by_file,
        )
        if binding is None:
            return None

        collector = _ScopedPythonSpanCollector(
            lines=lines,
            tokens=tokens,
            name_tokens_by_line=name_tokens_by_line,
            symbol=symbol,
            is_target_file=is_target_file,
            binding=binding,
        )
        file_spans = collector.collect(tree)
        if file_spans is None or (is_target_file and not file_spans):
            return None
        if file_spans:
            spans_by_file[current_key] = file_spans

    if target_key not in spans_by_file or not spans_by_file[target_key]:
        return None
    return spans_by_file
