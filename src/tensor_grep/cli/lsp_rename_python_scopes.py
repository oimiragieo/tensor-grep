"""Lexical scope, AST binding, and span-collection helpers for Python workspace rename.

Split from ``lsp_rename_python.py`` to keep both modules concise and strictly
below the repository's file-size budget while preserving a strictly acyclic
import DAG (``lsp_rename_python`` -> ``lsp_rename_python_scopes`` -> ``diff_impact_refs``).
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from tensor_grep.cli.diff_impact_refs import _attribute_path

_TRY_TYPES: tuple[type[Any], ...] = (
    (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
)
_MATCH_TYPE: tuple[type[Any], ...] = (ast.Match,) if hasattr(ast, "Match") else ()
_TYPE_ALIAS_ATTR = getattr(ast, "TypeAlias", None)
_TYPE_ALIAS_TYPE: tuple[type[Any], ...] = (
    (_TYPE_ALIAS_ATTR,) if _TYPE_ALIAS_ATTR is not None else ()
)
_STRING_ANN_COMPLEX_NODES = (
    ast.Lambda,
    ast.ListComp,
    ast.SetComp,
    ast.GeneratorExp,
    ast.DictComp,
    ast.NamedExpr,
)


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


def _is_annotation_head(expr: ast.expr, name: str) -> bool:
    return (isinstance(expr, ast.Name) and expr.id == name) or (
        isinstance(expr, ast.Attribute) and expr.attr == name
    )


def _str_mentions_ident(text: str, ident: str) -> bool:
    norm = unicodedata.normalize("NFKC", ident)
    return bool(re.search(rf"\b{re.escape(norm)}\b", unicodedata.normalize("NFKC", text)))


def _extract_single_line_string_inner(raw_lit: str, expected_value: str) -> int | None:
    idx = 1 if raw_lit[:1] in ("r", "R") else 0
    rest = raw_lit[idx:]
    for quote in ('"""', "'''", '"', "'"):
        q = len(quote)
        if len(rest) >= 2 * q and rest.startswith(quote) and rest.endswith(quote):
            return (idx + q) if rest[q:-q] == expected_value else None
    return None


def _walk_type_container(
    node: ast.AST, walk_type: Callable[[ast.AST], None], walk_expr: Callable[[ast.AST], None]
) -> bool:
    if isinstance(node, ast.Subscript):
        walk_expr(node.value)
        if _is_annotation_head(node.value, "Literal"):
            walk_expr(node.slice)
        elif (
            _is_annotation_head(node.value, "Annotated")
            and isinstance(node.slice, ast.Tuple)
            and node.slice.elts
        ):
            walk_type(node.slice.elts[0])
            for meta in node.slice.elts[1:]:
                walk_expr(meta)
        else:
            walk_type(node.slice)
        return True
    if isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            walk_type(elt)
        return True
    if isinstance(node, ast.BinOp):
        walk_type(node.left)
        walk_type(node.right)
        return True
    return False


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
    if isinstance(node, ast.Lambda):
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                _collect_named_exprs(default, out)
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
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


def _collect_def_or_class_header_named_exprs(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
    out: set[str],
) -> None:
    """Collect walrus targets evaluated in a def/class header (bound in enclosing scope)."""
    for dec in stmt.decorator_list:
        _collect_named_exprs(dec, out)
    if isinstance(stmt, ast.ClassDef):
        for base in stmt.bases:
            _collect_named_exprs(base, out)
        for kw in stmt.keywords:
            _collect_named_exprs(kw.value, out)
        return
    for default in (*stmt.args.defaults, *stmt.args.kw_defaults):
        if default is not None:
            _collect_named_exprs(default, out)
    for arg in (
        *stmt.args.posonlyargs,
        *stmt.args.args,
        *stmt.args.kwonlyargs,
        stmt.args.vararg,
        stmt.args.kwarg,
    ):
        if arg is not None and arg.annotation is not None:
            _collect_named_exprs(arg.annotation, out)
    if stmt.returns is not None:
        _collect_named_exprs(stmt.returns, out)


def _collect_class_stmt_named_exprs(stmt: ast.stmt) -> set[str]:
    """Collect walrus targets evaluated in a class body statement (including def/class headers)."""
    named: set[str] = set()
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        _collect_def_or_class_header_named_exprs(stmt, named)
        return named
    _collect_named_exprs(stmt, named)
    return named


def _collect_stmt_own_bindings(
    stmt: ast.stmt,
    *,
    include_imports: bool,
    include_defs: bool = True,
) -> tuple[list[str], set[str], list[ast.stmt]]:
    """Return (bound_names, globals_declared, child_stmts) for one statement."""
    names: list[str] = []
    walrus: set[str] = set()
    globals_declared: set[str] = set()
    children: list[ast.stmt] = []
    if isinstance(stmt, ast.Global):
        globals_declared.update(stmt.names)
    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        _collect_def_or_class_header_named_exprs(stmt, walrus)
        if include_defs:
            names.append(stmt.name)
    elif isinstance(stmt, ast.Assign):
        for target in stmt.targets:
            names.extend(_target_names(target))
        _collect_named_exprs(stmt.value, walrus)
    elif isinstance(stmt, ast.AnnAssign):
        names.extend(_target_names(stmt.target))
        _collect_named_exprs(stmt.annotation, walrus)
        if stmt.value is not None:
            _collect_named_exprs(stmt.value, walrus)
    elif isinstance(stmt, ast.AugAssign):
        names.extend(_target_names(stmt.target))
        _collect_named_exprs(stmt.value, walrus)
    elif isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            names.extend(_target_names(target))
    elif isinstance(stmt, ast.Import):
        if include_imports:
            for alias in stmt.names:
                names.append(alias.asname if alias.asname is not None else alias.name.split(".")[0])
    elif isinstance(stmt, ast.ImportFrom):
        if include_imports:
            for alias in stmt.names:
                if alias.name != "*":
                    names.append(alias.asname if alias.asname is not None else alias.name)
    elif isinstance(stmt, (ast.If, ast.While)):
        _collect_named_exprs(stmt.test, walrus)
        children.extend(stmt.body)
        children.extend(stmt.orelse)
    elif isinstance(stmt, (ast.For, ast.AsyncFor)):
        names.extend(_target_names(stmt.target))
        _collect_named_exprs(stmt.iter, walrus)
        children.extend(stmt.body)
        children.extend(stmt.orelse)
    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            _collect_named_exprs(item.context_expr, walrus)
            if item.optional_vars is not None:
                names.extend(_target_names(item.optional_vars))
        children.extend(stmt.body)
    elif isinstance(stmt, _TRY_TYPES):
        children.extend(stmt.body)
        children.extend(stmt.orelse)
        children.extend(stmt.finalbody)
        for handler in stmt.handlers:
            if handler.name:
                names.append(handler.name)
            if handler.type is not None:
                _collect_named_exprs(handler.type, walrus)
            children.extend(handler.body)
    elif _MATCH_TYPE and isinstance(stmt, _MATCH_TYPE):
        _collect_named_exprs(stmt.subject, walrus)
        for case in stmt.cases:
            names.extend(_pattern_capture_names(case.pattern))
            if case.guard is not None:
                _collect_named_exprs(case.guard, walrus)
            children.extend(case.body)
    elif _TYPE_ALIAS_TYPE and isinstance(stmt, _TYPE_ALIAS_TYPE):
        name_node = getattr(stmt, "name", None)
        if isinstance(name_node, ast.Name):
            names.append(name_node.id)
    else:
        _collect_named_exprs(stmt, walrus)
    names.extend(walrus)
    return names, globals_declared, children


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
        names, stmt_globals, children = _collect_stmt_own_bindings(
            stmt, include_imports=include_imports, include_defs=include_defs
        )
        bound.update(names)
        globals_declared.update(stmt_globals)
        pending.extend(children)
    return bound, globals_declared


def _collect_module_binding_counts(tree: ast.Module) -> tuple[Counter[str], set[str]]:
    """Count module-level binding occurrences per name and collect module-level imports."""
    counts: Counter[str] = Counter()
    imported: set[str] = set()
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        stmt = pending.pop()
        names, _, children = _collect_stmt_own_bindings(
            stmt, include_imports=True, include_defs=True
        )
        counts.update(names)
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            imported.update(names)
        pending.extend(children)
    return counts, imported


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


def _stmt_maybe_class_bindings(stmt: ast.stmt) -> set[str]:
    """Return names conditionally, dynamically, or destructively bound by a class-body stmt."""
    bound = _collect_class_stmt_named_exprs(stmt)
    if isinstance(stmt, ast.Delete):
        for target in stmt.targets:
            bound.update(_target_names(target))
    elif isinstance(stmt, ast.AugAssign):
        bound.update(_target_names(stmt.target))
    elif isinstance(
        stmt,
        (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, *_TRY_TYPES),
    ) or (_MATCH_TYPE and isinstance(stmt, _MATCH_TYPE)):
        branch_bound, _ = _collect_direct_body_bindings([stmt], include_imports=True)
        bound.update(branch_bound)
    return bound


_DYN_UNCONDITIONAL_NAMES = frozenset({
    "__builtins__",
    "__import__",
    "import_module",
    "eval",
    "exec",
})
_DYN_UNCONDITIONAL_ATTRS = frozenset({"__builtins__", "__import__", "import_module"})
_DYN_BUILTIN_HARD = frozenset({
    "globals",
    "locals",
    "vars",
    "eval",
    "exec",
    "compile",
    "__builtins__",
    "__import__",
})
_DYN_DUNDER_ATTRS = frozenset({"__dict__", "__getattribute__", "__setattr__", "__delattr__"})
_DYN_ATTR_FUNCS = frozenset({"getattr", "hasattr", "setattr", "delattr"})
_DYN_PATCH_FUNCS = frozenset({"patch", "attrgetter", "methodcaller"})
_DYN_HARD_MODULES = frozenset({"builtins", "importlib"})
_DYN_ALL_NAMES = (
    _DYN_BUILTIN_HARD
    | _DYN_DUNDER_ATTRS
    | _DYN_ATTR_FUNCS
    | _DYN_PATCH_FUNCS
    | {"import_module", "modules"}
)


def _is_python_mangled_name(name: str) -> bool:
    return name.startswith("__") and not name.endswith("__")


def _const_str(node: ast.expr, depth: int = 0) -> str | None:
    if depth > 16:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _const_str(node.left, depth + 1)
        right = _const_str(node.right, depth + 1)
        return None if left is None or right is None else (left + right)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif (
                isinstance(val, ast.FormattedValue)
                and val.format_spec is None
                and val.conversion == -1
            ):
                inner = _const_str(val.value, depth + 1)
                if inner is None:
                    return None
                parts.append(inner)
            else:
                return None
        return "".join(parts)
    return None


def _is_safe_attr_builtin_call(call: ast.Call, targets: set[str]) -> bool:
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        kw.arg is None for kw in call.keywords
    ):
        return False
    name_expr: ast.expr | None = call.args[1] if len(call.args) >= 2 else None
    for kw in call.keywords:
        if kw.arg == "name":
            name_expr = kw.value
    if name_expr is None:
        return False
    folded = _const_str(name_expr)
    return folded is not None and folded not in targets and folded not in _DYN_ALL_NAMES


def _is_safe_patch_call(
    node: ast.AST, name: str, parents: dict[int, ast.AST], targets: set[str]
) -> bool:
    node_parent = parents.get(id(node))
    is_patch_object = False
    call = node_parent if (isinstance(node_parent, ast.Call) and node_parent.func is node) else None
    if (
        call is None
        and name == "patch"
        and isinstance(node_parent, ast.Attribute)
        and node_parent.attr == "object"
    ):
        gp = parents.get(id(node_parent))
        if isinstance(gp, ast.Call) and gp.func is node_parent:
            call = gp
            is_patch_object = True
    if call is None:
        return False
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        kw.arg is None for kw in call.keywords
    ):
        return False
    call_args = [*call.args, *(kw.value for kw in call.keywords)]
    if not call_args:
        return False
    for expr in call_args:
        val = _const_str(expr)
        if val is not None and any(
            seg in targets or seg in _DYN_ALL_NAMES for seg in val.split(".")
        ):
            return False
    if name == "attrgetter":
        return bool(call.args) and all(_const_str(a) is not None for a in call.args)
    if name == "methodcaller":
        return bool(call.args) and _const_str(call.args[0]) is not None
    if is_patch_object:
        attr_expr: ast.expr | None = call.args[1] if len(call.args) >= 2 else None
        for kw in call.keywords:
            if kw.arg == "attribute":
                attr_expr = kw.value
        return attr_expr is not None and _const_str(attr_expr) is not None
    target_expr: ast.expr | None = call.args[0] if call.args else None
    for kw in call.keywords:
        if kw.arg == "target":
            target_expr = kw.value
    return target_expr is not None and _const_str(target_expr) is not None


def _has_unsafe_dynamic_reflection(
    tree: ast.Module,
    targets: set[str],
    export_modules: frozenset[str],
    *,
    touches_target: bool,
) -> bool:
    """Closed-world check rejecting unanalyzable dynamic reflection or metaprogramming."""
    parents: dict[int, ast.AST] = {}
    rel_tokens = targets | export_modules
    file_relevant = touches_target
    has_sys_modules = False
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
        if isinstance(parent, ast.Attribute) and parent.attr in targets:
            file_relevant = True
        elif (
            isinstance(parent, ast.expr)
            and (folded := _const_str(parent)) is not None
            and any(t in folded for t in rel_tokens)
        ):
            file_relevant = True
        if isinstance(parent, ast.Import):
            for alias in parent.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in _DYN_HARD_MODULES:
                    return True
        elif isinstance(parent, ast.ImportFrom):
            mod = parent.module or ""
            root_mod = mod.split(".")[0]
            if root_mod in _DYN_HARD_MODULES:
                return True
            for alias in parent.names:
                if alias.name == "*" and mod in {"operator", "unittest.mock", "unittest", "sys"}:
                    return True
                if alias.name in (
                    _DYN_BUILTIN_HARD | _DYN_DUNDER_ATTRS | _DYN_ATTR_FUNCS | {"import_module"}
                ) and not (alias.name == "compile" and mod == "re" and parent.level == 0):
                    return True
                if alias.name == "modules":
                    has_sys_modules = True
                if alias.name in _DYN_PATCH_FUNCS and alias.asname is not None:
                    return True
    if has_sys_modules and file_relevant:
        return True

    for node in ast.walk(tree):
        node_parent = parents.get(id(node))
        if isinstance(node, ast.Call):
            all_args = [*node.args, *(kw.value for kw in node.keywords)]
            folded_strs = [s for expr in all_args if (s := _const_str(expr)) is not None]
            if export_modules and any(
                s == f"{mod}.{t}" or s.endswith(f".{mod}.{t}")
                for s in folded_strs
                for mod in export_modules
                for t in targets
            ):
                return True
        if isinstance(node, ast.Name):
            if node.id in _DYN_UNCONDITIONAL_NAMES:
                return True
            if node.id in _DYN_BUILTIN_HARD and file_relevant:
                return True
            if node.id in _DYN_ATTR_FUNCS:
                safe_call = (
                    isinstance(node_parent, ast.Call)
                    and node_parent.func is node
                    and _is_safe_attr_builtin_call(node_parent, targets)
                )
                if not safe_call and (
                    file_relevant
                    or (
                        isinstance(node_parent, ast.Call)
                        and node_parent.func is node
                        and any(
                            (s := _const_str(e)) in _DYN_ALL_NAMES
                            for e in (*node_parent.args, *(kw.value for kw in node_parent.keywords))
                        )
                    )
                ):
                    return True
            if node.id in _DYN_PATCH_FUNCS and not _is_safe_patch_call(
                node, node.id, parents, targets
            ):
                return True
        elif isinstance(node, ast.Attribute):
            if node.attr in _DYN_UNCONDITIONAL_ATTRS:
                return True
            if node.attr == "modules" and file_relevant:
                return True
            if node.attr in _DYN_DUNDER_ATTRS and file_relevant:
                return True
            if node.attr in _DYN_PATCH_FUNCS and not _is_safe_patch_call(
                node, node.attr, parents, targets
            ):
                return True
            if node.attr in {"setattr", "delattr"} and file_relevant:
                if not (
                    isinstance(node_parent, ast.Call)
                    and node_parent.func is node
                    and _is_safe_attr_builtin_call(node_parent, targets)
                ):
                    return True
    return False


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
    tracked_alias_copy_rhs_ids: set[int] = field(default_factory=set)
    target_wildcard_bound: bool = False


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
        new_name: str | None = None,
        export_modules: frozenset[str] = frozenset(),
    ) -> None:
        self.lines = lines
        self.tokens = tokens
        self.name_tokens_by_line = name_tokens_by_line
        self.symbol = symbol
        self.is_target_file = is_target_file
        self.binding = binding
        self._check_new_name = new_name if (new_name is not None and new_name != symbol) else None
        self._export_modules = export_modules
        self._class_depth = 0
        self._class_capture_hazard: frozenset[str] = frozenset()
        self._class_ann_capture_hazard: frozenset[str] = frozenset()
        self.spans: dict[int, list[tuple[int, int]]] = {
            line_no: list(cols) for line_no, cols in binding.import_spans.items()
        }
        self.def_count = 0
        self.failed = False

    def collect(self, tree: ast.Module) -> dict[int, list[tuple[int, int]]] | None:
        targets = {self.symbol}
        if self._check_new_name is not None:
            targets.add(self._check_new_name)
        touches_target = bool(
            self.is_target_file
            or self.binding.target_bare_bound
            or self.binding.target_module_aliases
            or self.binding.target_dotted_modules
        )
        if _has_unsafe_dynamic_reflection(
            tree, targets, self._export_modules, touches_target=touches_target
        ):
            return None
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
        if self._class_depth > 0 and (
            _is_python_mangled_name(self.symbol)
            or (self._check_new_name is not None and _is_python_mangled_name(self._check_new_name))
        ):
            self.failed = True
            return
        self.spans.setdefault(line_no, []).append(span)

    def _walk_stmt_list(
        self,
        stmts: list[ast.stmt],
        *,
        expr_shadowed: frozenset[str],
        def_enclosing_shadowed: frozenset[str],
        at_module_level: bool,
        in_class_body: bool,
        class_annotation_shadowed: frozenset[str] | None = None,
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
                class_annotation_shadowed=class_annotation_shadowed,
            )

    def _walk_stmt(
        self,
        stmt: ast.stmt,
        *,
        expr_shadowed: frozenset[str],
        def_enclosing_shadowed: frozenset[str],
        at_module_level: bool,
        in_class_body: bool,
        class_annotation_shadowed: frozenset[str] | None = None,
    ) -> None:
        def walk_body(stmts: list[ast.stmt]) -> None:
            self._walk_stmt_list(
                stmts,
                expr_shadowed=expr_shadowed,
                def_enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
                in_class_body=in_class_body,
                class_annotation_shadowed=class_annotation_shadowed,
            )

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._walk_function_def(
                stmt,
                eval_shadowed=expr_shadowed,
                enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
                class_annotation_shadowed=class_annotation_shadowed,
            )
            return
        if isinstance(stmt, ast.ClassDef):
            self._walk_class_def(
                stmt,
                eval_shadowed=expr_shadowed,
                enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
                class_annotation_shadowed=class_annotation_shadowed,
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
                    class_annotation_shadowed=class_annotation_shadowed,
                )
            return
        if isinstance(stmt, ast.AnnAssign):
            self._walk_expr(stmt.target, expr_shadowed, def_enclosing_shadowed)
            self._walk_annotation_expr(stmt.annotation, expr_shadowed, def_enclosing_shadowed)
            if stmt.value is not None:
                self._walk_expr(stmt.value, expr_shadowed, def_enclosing_shadowed)
            return
        if _TYPE_ALIAS_TYPE and isinstance(stmt, _TYPE_ALIAS_TYPE):
            prev_cap = self._class_capture_hazard
            if self._class_ann_capture_hazard:
                self._class_capture_hazard = self._class_ann_capture_hazard
            _, direct, nested = self._walk_type_params(
                stmt, def_enclosing_shadowed, class_annotation_shadowed
            )
            alias_value = getattr(stmt, "value", None)
            if isinstance(alias_value, ast.expr):
                self._walk_annotation_expr(alias_value, direct, nested)
            self._class_capture_hazard = prev_cap
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.expr):
                self._walk_expr(child, expr_shadowed, def_enclosing_shadowed)

    def _walk_type_params(
        self, node: ast.AST, enclosing: frozenset[str], class_ann: frozenset[str] | None
    ) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
        tp_names = _type_param_names(node)
        tp_enclosing = enclosing | tp_names
        tp_direct = (enclosing if class_ann is None else class_ann) | tp_names
        prev_cap = self._class_capture_hazard
        if class_ann is not None and self._class_ann_capture_hazard:
            self._class_capture_hazard = self._class_ann_capture_hazard
        for tp in getattr(node, "type_params", ()):
            for child in ast.iter_child_nodes(tp):
                if isinstance(child, ast.expr):
                    self._walk_annotation_expr(child, tp_direct, tp_enclosing)
        self._class_capture_hazard = prev_cap
        return tp_names, tp_direct, tp_enclosing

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
        class_annotation_shadowed: frozenset[str] | None = None,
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

        for dec in node.decorator_list:
            self._walk_expr(dec, eval_shadowed, enclosing_shadowed)
        tp_names, _, tp_enclosing = self._walk_type_params(
            node, enclosing_shadowed, class_annotation_shadowed
        )
        ann_shadowed = (eval_shadowed | tp_names) if tp_names else eval_shadowed
        self._walk_arguments_outside(
            node.args,
            eval_shadowed,
            enclosing_shadowed,
            annotation_shadowed=ann_shadowed,
            annotation_enclosing=tp_enclosing if tp_names else enclosing_shadowed,
        )
        if node.returns is not None:
            self._walk_annotation_expr(node.returns, ann_shadowed, tp_enclosing)

        local_bindings, global_names = _collect_direct_body_bindings(
            node.body, include_imports=True
        )
        local_bindings |= _arg_names(node.args)
        body_shadowed = (tp_enclosing | local_bindings) - global_names
        prev_hazards = (self._class_capture_hazard, self._class_ann_capture_hazard)
        self._class_capture_hazard = self._class_ann_capture_hazard = frozenset()
        self._walk_stmt_list(
            node.body,
            expr_shadowed=body_shadowed,
            def_enclosing_shadowed=body_shadowed,
            at_module_level=False,
            in_class_body=False,
        )
        self._class_capture_hazard, self._class_ann_capture_hazard = prev_hazards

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
        class_annotation_shadowed: frozenset[str] | None = None,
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

        for dec in node.decorator_list:
            self._walk_expr(dec, eval_shadowed, enclosing_shadowed)
        self._class_depth += 1
        tp_names, _, class_enclosing = self._walk_type_params(
            node, enclosing_shadowed, class_annotation_shadowed
        )
        self._class_depth -= 1
        base_shadowed = (eval_shadowed | tp_names) if tp_names else eval_shadowed
        for base in node.bases:
            self._walk_expr(base, base_shadowed, class_enclosing)
        for kw in node.keywords:
            self._walk_expr(kw.value, base_shadowed, class_enclosing)

        # Python class bodies execute sequentially (names shadow only AFTER binding) and do NOT
        # enclose methods, lambdas, or comprehension bodies.
        tracked = self._tracked_names()
        all_class_bindings: frozenset[str] = frozenset[str]().union(
            *(_direct_unconditional_class_bindings(s) for s in node.body)
        )
        inner_annotation_shadowed = class_enclosing | all_class_bindings
        current_class_bindings: set[str] = set()
        maybe_class_bindings: set[str] = set()
        prev_hazards = (self._class_capture_hazard, self._class_ann_capture_hazard)
        self._class_ann_capture_hazard = (
            frozenset[str]().union(*(_stmt_maybe_class_bindings(s) for s in node.body))
            if self.binding.target_bare_bound
            else frozenset()
        )
        self._class_capture_hazard = frozenset()
        self._class_depth += 1
        try:
            for stmt in node.body:
                if self.failed:
                    break
                if isinstance(stmt, ast.ImportFrom) and any(
                    alias.name == "*" for alias in stmt.names
                ):
                    self.failed = True
                    break
                stmt_maybe = _stmt_maybe_class_bindings(stmt)
                if stmt_maybe & tracked:
                    self.failed = True
                    break
                if self.binding.target_bare_bound and stmt_maybe:
                    maybe_class_bindings.update(stmt_maybe)
                    self._class_capture_hazard = frozenset(maybe_class_bindings)

                self._walk_stmt(
                    stmt,
                    expr_shadowed=class_enclosing | current_class_bindings,
                    def_enclosing_shadowed=class_enclosing,
                    at_module_level=False,
                    in_class_body=True,
                    class_annotation_shadowed=inner_annotation_shadowed,
                )
                if self.failed:
                    break
                current_class_bindings.update(_direct_unconditional_class_bindings(stmt))
        finally:
            self._class_depth -= 1
            self._class_capture_hazard, self._class_ann_capture_hazard = prev_hazards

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
                self._walk_annotation_expr(arg.annotation, ann_shadowed, ann_enclosing)

    def _walk_annotation_expr(
        self,
        node: ast.AST,
        shadowed: frozenset[str],
        enclosing_shadowed: frozenset[str] | None = None,
    ) -> None:
        if self.failed:
            return
        base_enclosing = shadowed if enclosing_shadowed is None else enclosing_shadowed
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            self._walk_string_annotation(node, shadowed, base_enclosing)
            return
        if _walk_type_container(
            node,
            lambda c: self._walk_annotation_expr(c, shadowed, base_enclosing),
            lambda c: self._walk_expr(c, shadowed, base_enclosing),
        ):
            return
        self._walk_expr(node, shadowed, base_enclosing)

    def _single_line_str_literal_offset(
        self, node: ast.Constant, line_text: str, expected_lineno: int
    ) -> tuple[int, int] | None:
        if (
            not isinstance(node.value, str)
            or "\n" in node.value
            or "\r" in node.value
            or node.lineno != expected_lineno
            or node.end_lineno != expected_lineno
            or node.end_col_offset is None
        ):
            return None
        s_cp = _utf8_byte_col_to_cp(line_text, node.col_offset)
        e_cp = _utf8_byte_col_to_cp(line_text, node.end_col_offset)
        if s_cp is None or e_cp is None:
            return None
        qlen = _extract_single_line_string_inner(line_text[s_cp:e_cp], node.value)
        return None if qlen is None else (s_cp, qlen)

    def _walk_string_annotation(
        self, node: ast.Constant, shadowed: frozenset[str], base_enclosing: frozenset[str]
    ) -> None:
        assert isinstance(node.value, str)
        sub_spans: list[tuple[int, int]] = []
        self._inspect_string_annotation_value(node.value, 0, shadowed, base_enclosing, sub_spans)
        if self.failed or not sub_spans:
            return
        line_no = node.lineno - 1
        mapped = (
            self._single_line_str_literal_offset(node, self.lines[line_no], node.lineno)
            if 0 <= line_no < len(self.lines)
            else None
        )
        if mapped is None:
            self.failed = True
            return
        lit_start, qlen = mapped
        for s, e in sub_spans:
            doc_span = (lit_start + qlen + s, lit_start + qlen + e)
            if (
                not (0 <= doc_span[0] < doc_span[1] <= len(self.lines[line_no]))
                or self.lines[line_no][doc_span[0] : doc_span[1]] != self.symbol
            ):
                self.failed = True
                return
            self._add_span(line_no, doc_span)

    def _inspect_string_annotation_value(
        self,
        src_text: str,
        base_offset: int,
        shadowed: frozenset[str],
        base_enclosing: frozenset[str],
        out_spans: list[tuple[int, int]],
    ) -> None:
        try:
            parsed = ast.parse(src_text, mode="eval")
        except (SyntaxError, ValueError):
            if _str_mentions_ident(src_text, self.symbol) or (
                self._check_new_name is not None
                and _str_mentions_ident(src_text, self._check_new_name)
            ):
                self.failed = True
            return
        sub_tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]] | None = None
        has_nl = "\n" in src_text or "\r" in src_text
        tracked = self._tracked_names()
        if self._check_new_name is not None:
            tracked.add(self._check_new_name)

        def walk(node: ast.AST, is_type_pos: bool) -> None:
            nonlocal sub_tokens
            if self.failed:
                return
            if is_type_pos and isinstance(node, ast.Constant) and isinstance(node.value, str):
                mapped = self._single_line_str_literal_offset(node, src_text, 1)
                if mapped is None or has_nl:
                    if any(_str_mentions_ident(node.value, t) for t in tracked):
                        self.failed = True
                    return
                self._inspect_string_annotation_value(
                    node.value,
                    base_offset + mapped[0] + mapped[1],
                    shadowed,
                    base_enclosing,
                    out_spans,
                )
                return
            if is_type_pos and _walk_type_container(
                node, lambda c: walk(c, True), lambda c: walk(c, False)
            ):
                return
            if isinstance(node, _STRING_ANN_COMPLEX_NODES):
                if any(
                    (isinstance(c, ast.Name) and c.id in tracked)
                    or (isinstance(c, ast.Attribute) and c.attr == self.symbol)
                    for c in ast.walk(node)
                ):
                    self.failed = True
                return
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load) and self.binding.target_bare_bound:
                    if (
                        self._check_new_name is not None
                        and node.id == self._check_new_name
                        and self._check_new_name not in shadowed
                    ):
                        self.failed = True
                        return
                    if node.id == self.symbol:
                        if self.symbol in shadowed:
                            if self.symbol not in base_enclosing:
                                self.failed = True
                            return
                        if self._check_new_name is not None and self._check_new_name in (
                            shadowed | self._class_capture_hazard
                        ):
                            self.failed = True
                            return
                        if (
                            has_nl
                            or node.lineno != 1
                            or node.end_lineno != 1
                            or node.end_col_offset is None
                        ):
                            self.failed = True
                            return
                        s_cp = _utf8_byte_col_to_cp(src_text, node.col_offset)
                        e_cp = _utf8_byte_col_to_cp(src_text, node.end_col_offset)
                        if s_cp is None or e_cp is None or src_text[s_cp:e_cp] != self.symbol:
                            self.failed = True
                            return
                        out_spans.append((base_offset + s_cp, base_offset + e_cp))
                if (
                    isinstance(node.ctx, ast.Load)
                    and node.id in self.binding.target_module_aliases
                    and node.id not in shadowed
                ):
                    self.failed = True
                return
            if isinstance(node, ast.Attribute):
                if (
                    (ap := _attribute_path(node)) is not None
                    and ap in self.binding.target_dotted_modules
                    and ap[0] not in shadowed
                ):
                    self.failed = True
                    return
                if self._is_verified_target_attr(node.value, shadowed):
                    if node.attr == self.symbol:
                        if has_nl:
                            self.failed = True
                            return
                        if sub_tokens is None:
                            try:
                                sub_tokens = [
                                    (t.type, t.string, t.start, t.end)
                                    for t in tokenize.generate_tokens(
                                        io.StringIO(src_text).readline
                                    )
                                    if t.type
                                    not in {
                                        tokenize.NL,
                                        tokenize.COMMENT,
                                        tokenize.INDENT,
                                        tokenize.DEDENT,
                                        tokenize.ENCODING,
                                        tokenize.ENDMARKER,
                                    }
                                ]
                            except (tokenize.TokenError, SyntaxError, ValueError):
                                sub_tokens = None
                        res = (
                            None
                            if sub_tokens is None
                            else _find_python_attr_name_span(
                                node, [src_text], sub_tokens, self.symbol
                            )
                        )
                        if res is None or src_text[res[1][0] : res[1][1]] != self.symbol:
                            self.failed = True
                            return
                        out_spans.append((base_offset + res[1][0], base_offset + res[1][1]))
                    return
                walk(node.value, False)
                return
            for child in ast.iter_child_nodes(node):
                walk(child, False)

        walk(parsed.body, True)

    def _walk_comprehension(
        self,
        node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp,
        shadowed: frozenset[str],
        base_enclosing: frozenset[str],
    ) -> None:
        comp_shadowed = set(base_enclosing)
        prev_hazards = (self._class_capture_hazard, self._class_ann_capture_hazard)
        if node.generators:
            first_gen = node.generators[0]
            self._walk_expr(first_gen.iter, shadowed, base_enclosing)
            self._class_capture_hazard = self._class_ann_capture_hazard = frozenset()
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
        else:
            self._class_capture_hazard = self._class_ann_capture_hazard = frozenset()
        body_shadowed = frozenset(comp_shadowed)
        if isinstance(node, ast.DictComp):
            self._walk_expr(node.key, body_shadowed, body_shadowed)
            self._walk_expr(node.value, body_shadowed, body_shadowed)
        else:
            self._walk_expr(node.elt, body_shadowed, body_shadowed)
        self._class_capture_hazard, self._class_ann_capture_hazard = prev_hazards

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
            prev_hazards = (self._class_capture_hazard, self._class_ann_capture_hazard)
            self._class_capture_hazard = self._class_ann_capture_hazard = frozenset()
            self._walk_expr(node.body, body_shadowed, body_shadowed)
            self._class_capture_hazard, self._class_ann_capture_hazard = prev_hazards
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            self._walk_comprehension(node, shadowed, base_enclosing)
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and self.binding.target_bare_bound:
                if (
                    self._check_new_name is not None
                    and node.id == self._check_new_name
                    and self._check_new_name not in shadowed
                ):
                    self.failed = True
                    return
                if node.id == self.symbol and self.symbol not in shadowed:
                    if self._check_new_name is not None and self._check_new_name in (
                        shadowed | self._class_capture_hazard
                    ):
                        self.failed = True
                        return
                    line_no = node.lineno - 1
                    if (
                        not (0 <= line_no < len(self.lines))
                        or node.lineno != node.end_lineno
                        or node.end_col_offset is None
                    ):
                        self.failed = True
                        return
                    start_cp = _utf8_byte_col_to_cp(self.lines[line_no], node.col_offset)
                    end_cp = _utf8_byte_col_to_cp(self.lines[line_no], node.end_col_offset)
                    if start_cp is None or end_cp is None:
                        self.failed = True
                        return
                    span = (start_cp, end_cp)
                    if span in self.name_tokens_by_line.get(line_no, ()) or (
                        self.lines[line_no][span[0] : span[1]] == self.symbol
                    ):
                        self._add_span(line_no, span)
                    else:
                        self.failed = True
                        return
            if (
                isinstance(node.ctx, ast.Load)
                and node.id in self.binding.target_module_aliases
                and node.id not in shadowed
                and id(node) not in self.binding.tracked_alias_copy_rhs_ids
            ):
                self.failed = True
            return
        if isinstance(node, ast.Attribute):
            if (
                (attr_path := _attribute_path(node)) is not None
                and attr_path in self.binding.target_dotted_modules
                and attr_path[0] not in shadowed
            ):
                if id(node) not in self.binding.tracked_alias_copy_rhs_ids:
                    self.failed = True
                return
            if self._is_verified_target_attr(node.value, shadowed):
                if node.attr == self.symbol:
                    resolved = _find_python_attr_name_span(
                        node, self.lines, self.tokens, self.symbol
                    )
                    if resolved is None:
                        self.failed = True
                        return
                    self._add_span(*resolved)
                return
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
