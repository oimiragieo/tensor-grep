"""Parser- and tokenizer-verified symbol identifier spans for native LSP rename.

Replaces raw substring scanning (`_symbol_columns`) so string literals, comments,
and unrelated syntactic positions are never rewritten, and unparsed/syntax-broken
files fail closed (`None`) instead of producing partial or heuristic edits.
"""

from __future__ import annotations

import ast
import io
import os
import re
import stat
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.diff_impact_refs import (
    _attribute_path,
    _import_module,
    _opened_file_path,
    _origin_modules,
)

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
_TRY_TYPES: tuple[type[Any], ...] = (
    (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
)
_MATCH_TYPE: tuple[type[Any], ...] = (ast.Match,) if hasattr(ast, "Match") else ()

_TS_IDENTIFIER_NODE_TYPES = frozenset({
    "identifier",
    "property_identifier",
    "field_identifier",
    "type_identifier",
    "shorthand_property_identifier",
    "shorthand_property_identifier_pattern",
    "constant",
    "name",
})

_TS_INTERPOLATION_ANCESTORS = frozenset({
    "template_substitution",
    "interpolation",
    "embedded_expression",
})

_TS_NON_CODE_ANCESTORS = frozenset({
    "comment",
    "line_comment",
    "block_comment",
    "string",
    "string_literal",
    "raw_string_literal",
    "template_string",
    "interpreted_string_literal",
    "char_literal",
})


@dataclass(frozen=True)
class ConfinedDocument:
    """Single-open workspace-confined document snapshot with its canonical or client URI."""

    resolved_path: Path
    uri: str
    text: str


@dataclass(frozen=True)
class NativeRenamePlan:
    """Verified native rename documents and per-file ``line -> [(start_cp, end_cp)]`` spans."""

    docs_by_resolved: dict[str, ConfinedDocument]
    spans_by_file: dict[str, dict[int, list[tuple[int, int]]]]


def _is_confined_path(candidate: Path, root_resolved: Path) -> bool:
    return candidate == root_resolved or root_resolved in candidate.parents


def read_confined_file_text(raw_path: str | Path, root_resolved: Path) -> tuple[Path, str] | None:
    """Open *raw_path* once without symlink following and verify opened handle stays confined."""
    try:
        root = root_resolved.resolve()
        candidate = Path(raw_path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not _is_confined_path(candidate, root):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(candidate, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        opened = _opened_file_path(fd, candidate).resolve()
        if not _is_confined_path(opened, root):
            return None
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as handle:
            text = handle.read()
        return (opened, text)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    finally:
        os.close(fd)


def _utf8_byte_col_to_cp(line_text: str, byte_col: int) -> int | None:
    line_bytes = line_text.encode("utf-8")
    if byte_col < 0 or byte_col > len(line_bytes):
        return None
    try:
        return len(line_bytes[:byte_col].decode("utf-8"))
    except UnicodeDecodeError:
        return None


def _is_definition_entry(entry: dict[str, Any]) -> bool:
    kind = str(entry.get("kind", "")).lower()
    return kind not in {"reference", "call", "string-reference"}


def _merge_sorted_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    return sorted(set(spans))


def _spec_for_path_ensured(file_path: str) -> lang_registry.LanguageSpec | None:
    if not lang_registry.LANGUAGE_REGISTRY:
        from tensor_grep.cli import repo_map as _repo_map  # noqa: F401
    return lang_registry.spec_for_path(file_path)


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
    if node.end_lineno is None or node.end_col_offset is None:
        return None
    if node.value.end_lineno is None or node.value.end_col_offset is None:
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
        elif isinstance(node, ast.Name):
            if node.id == symbol:
                line_no = node.lineno - 1
                if 0 <= line_no < len(lines):
                    start_cp = _utf8_byte_col_to_cp(lines[line_no], node.col_offset)
                    if start_cp is not None:
                        end_cp = start_cp + len(symbol)
                        if (start_cp, end_cp) in name_tokens_by_line.get(line_no, ()) or lines[
                            line_no
                        ][start_cp:end_cp] == symbol:
                            ref_spans.setdefault(line_no, []).append((start_cp, end_cp))
        elif isinstance(node, ast.Attribute) and node.attr == symbol:
            resolved = _find_python_attr_name_span(node, lines, tokens, symbol)
            if resolved is not None:
                line_no, span = resolved
                ref_spans.setdefault(line_no, []).append(span)

    return def_spans, ref_spans


def _ts_inside_non_code(node: Any) -> bool:
    parent = getattr(node, "parent", None)
    while parent is not None:
        parent_type = str(getattr(parent, "type", ""))
        if parent_type in _TS_INTERPOLATION_ANCESTORS:
            return False
        if parent_type in _TS_NON_CODE_ANCESTORS:
            return True
        parent = getattr(parent, "parent", None)
    return False


def _collect_tree_sitter_spans(
    source_text: str,
    file_path: str,
    symbol: str,
) -> dict[int, list[tuple[int, int]]] | None:
    spec = _spec_for_path_ensured(file_path)
    if spec is None or spec.parser_for_path is None:
        return None
    try:
        parser = spec.parser_for_path(Path(file_path))
    except (ImportError, OSError, ValueError):
        return None
    if parser is None:
        return None

    source_bytes = source_text.encode("utf-8")
    tree = parser.parse(source_bytes)
    if tree is None or tree.root_node is None or tree.root_node.has_error:
        return None

    lines = source_text.split("\n")
    spans_by_line: dict[int, list[tuple[int, int]]] = {}
    stack: list[Any] = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.child_count == 0:
            if str(node.type) not in _TS_IDENTIFIER_NODE_TYPES:
                continue
            start_row, start_byte_col = node.start_point
            end_row, end_byte_col = node.end_point
            if start_row != end_row or not (0 <= start_row < len(lines)):
                continue
            try:
                text = source_bytes[node.start_byte : node.end_byte].decode("utf-8")
            except UnicodeDecodeError:
                return None
            if text != symbol or _ts_inside_non_code(node):
                continue
            start_cp = _utf8_byte_col_to_cp(lines[start_row], start_byte_col)
            end_cp = _utf8_byte_col_to_cp(lines[start_row], end_byte_col)
            if start_cp is None or end_cp is None or end_cp <= start_cp:
                return None
            spans_by_line.setdefault(start_row, []).append((start_cp, end_cp))
        else:
            stack.extend(reversed(node.children))

    return spans_by_line


def extract_verified_file_symbol_spans(
    source_text: str,
    file_path: str,
    symbol: str,
    entries: list[dict[str, Any]],
) -> dict[int, list[tuple[int, int]]] | None:
    """Return verified ``line_no -> [(start_cp, end_cp), ...]`` spans for all *entries*.

    Parses *source_text* once using Python's ``ast``+``tokenize`` or the language's
    tree-sitter grammar from ``lang_registry``. Fails closed (``None``) on syntax
    errors, unsupported languages, missing parsers, or any entry whose line has zero
    verified identifier occurrences for *symbol*.
    """
    if not symbol or not entries:
        return None

    lines = source_text.split("\n")
    suffix = Path(file_path).suffix.lower()

    if suffix in _PYTHON_SUFFIXES:
        collected = _collect_python_spans(source_text, symbol)
        if collected is None:
            return None
        def_spans, ref_spans = collected
        selected_by_line: dict[int, list[tuple[int, int]]] = {}
        for entry in entries:
            line_no = int(entry.get("line", 1)) - 1
            if not (0 <= line_no < len(lines)):
                return None
            if _is_definition_entry(entry):
                line_spans = [*def_spans.get(line_no, []), *ref_spans.get(line_no, [])]
            else:
                line_spans = list(ref_spans.get(line_no, []))
            if not line_spans:
                return None
            selected_by_line[line_no] = _merge_sorted_spans([
                *selected_by_line.get(line_no, []),
                *line_spans,
            ])
        return selected_by_line

    ts_spans = _collect_tree_sitter_spans(source_text, file_path, symbol)
    if ts_spans is None:
        return None
    selected_ts: dict[int, list[tuple[int, int]]] = {}
    for entry in entries:
        line_no = int(entry.get("line", 1)) - 1
        if not (0 <= line_no < len(lines)):
            return None
        line_spans = ts_spans.get(line_no, [])
        if not line_spans:
            return None
        selected_ts[line_no] = _merge_sorted_spans([
            *selected_ts.get(line_no, []),
            *line_spans,
        ])
    return selected_ts


def verified_symbol_spans_for_entry(
    source_text: str,
    file_path: str,
    symbol: str,
    entry: dict[str, Any],
) -> list[tuple[int, int]] | None:
    """Return verified ``[(start_cp, end_cp), ...]`` spans for a single entry, or ``None``."""
    spans_by_line = extract_verified_file_symbol_spans(source_text, file_path, symbol, [entry])
    if spans_by_line is None:
        return None
    line_no = int(entry.get("line", 1)) - 1
    spans = spans_by_line.get(line_no)
    return spans if spans else None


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


def _collect_pattern_names(pattern: Any, out: set[str]) -> None:
    name = getattr(pattern, "name", None)
    if isinstance(name, str) and name:
        out.add(name)
    rest = getattr(pattern, "rest", None)
    if isinstance(rest, str) and rest:
        out.add(rest)
    for child in ast.iter_child_nodes(pattern):
        _collect_pattern_names(child, out)


def _arg_names(args: ast.arguments) -> set[str]:
    names: set[str] = set()
    for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
        names.add(arg.arg)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _collect_direct_body_bindings(
    stmts: list[ast.stmt],
    *,
    include_imports: bool,
) -> tuple[set[str], set[str]]:
    """Collect names bound directly in *stmts* (without descending into nested scopes)."""
    bound: set[str] = set()
    globals_declared: set[str] = set()
    pending: list[ast.stmt] = list(stmts)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, ast.Global):
            globals_declared.update(stmt.names)
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(stmt.name)
            continue
        if isinstance(stmt, ast.Assign):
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
        elif isinstance(stmt, ast.Import) and include_imports:
            for alias in stmt.names:
                bound.add(alias.asname if alias.asname is not None else alias.name.split(".")[0])
        elif isinstance(stmt, ast.ImportFrom) and include_imports:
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
                _collect_pattern_names(case.pattern, bound)
                if case.guard is not None:
                    _collect_named_exprs(case.guard, bound)
                pending.extend(case.body)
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
    module_stmts = _iter_module_level_stmts(tree)
    module_stmt_ids = {id(stmt) for stmt in module_stmts}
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
        if isinstance(node, ast.ImportFrom):
            in_module_scope = id(node) in module_stmt_ids
            try:
                resolved_mod = _import_module(node, current_path, root_resolved)
            except ValueError:
                return None
            if any(alias.name == "*" for alias in node.names):
                if resolved_mod is None:
                    if has_bare_symbol_name or is_ref_file:
                        return None
                elif resolved_mod in target_modules:
                    if not in_module_scope:
                        return None
                    state.target_bare_bound = True
                else:
                    if (
                        not _workspace_module_exists(root_resolved, resolved_mod, candidate_modules)
                        and _is_ambiguous_module_match(resolved_mod, target_modules)
                        and (has_bare_symbol_name or is_ref_file)
                    ):
                        return None
                    if in_module_scope:
                        state.has_disjoint_wildcard = True

            for alias in node.names:
                if alias.name == "*":
                    continue
                bound_name = alias.asname if alias.asname is not None else alias.name
                if alias.name == symbol:
                    if resolved_mod is None:
                        return None
                    if resolved_mod in target_modules:
                        if not in_module_scope:
                            return None
                        resolved_span = _find_python_import_alias_span(
                            alias, lines, name_tokens_by_line, symbol
                        )
                        if resolved_span is None:
                            return None
                        line_no, span = resolved_span
                        state.import_spans.setdefault(line_no, []).append(span)
                        if alias.asname is None or alias.asname == symbol:
                            state.target_bare_bound = True
                    else:
                        if not _workspace_module_exists(
                            root_resolved, resolved_mod, candidate_modules
                        ) and _is_ambiguous_module_match(resolved_mod, target_modules):
                            return None
                        if in_module_scope and bound_name == symbol:
                            state.disjoint_bare_bound = True
                else:
                    if in_module_scope and alias.asname == symbol:
                        state.disjoint_bare_bound = True
                    if resolved_mod is not None:
                        imported_mod = (
                            f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
                        )
                        if imported_mod in target_modules:
                            if not in_module_scope:
                                return None
                            state.target_module_aliases.add(bound_name)
                        elif in_module_scope:
                            if (
                                not _workspace_module_exists(
                                    root_resolved, resolved_mod, candidate_modules
                                )
                                and not _workspace_module_exists(
                                    root_resolved, imported_mod, candidate_modules
                                )
                                and _is_ambiguous_module_match(imported_mod, target_modules)
                            ):
                                state.ambiguous_module_aliases.add(bound_name)
                            else:
                                state.disjoint_module_aliases.add(bound_name)
        elif isinstance(node, ast.Import) and id(node) in module_stmt_ids:
            for alias in node.names:
                mod_name = alias.name
                if alias.asname is None:
                    bound_name = mod_name.split(".")[0]
                    if bound_name == symbol:
                        state.disjoint_bare_bound = True
                    if mod_name in target_modules:
                        if "." in mod_name:
                            state.target_dotted_modules.add(tuple(mod_name.split(".")))
                        else:
                            state.target_module_aliases.add(bound_name)
                    elif not _workspace_module_exists(
                        root_resolved, mod_name, candidate_modules
                    ) and _is_ambiguous_module_match(mod_name, target_modules):
                        state.ambiguous_module_aliases.add(bound_name)
                    else:
                        state.disjoint_module_aliases.add(bound_name)
                else:
                    bound_name = alias.asname
                    if bound_name == symbol:
                        state.disjoint_bare_bound = True
                    if mod_name in target_modules:
                        state.target_module_aliases.add(bound_name)
                    elif not _workspace_module_exists(
                        root_resolved, mod_name, candidate_modules
                    ) and _is_ambiguous_module_match(mod_name, target_modules):
                        state.ambiguous_module_aliases.add(bound_name)
                    else:
                        state.disjoint_module_aliases.add(bound_name)

    module_bound_names, _ = _collect_direct_body_bindings(tree.body, include_imports=False)
    if not is_target_file and symbol in module_bound_names:
        state.disjoint_bare_bound = True
    if is_target_file:
        non_def_bound = _collect_non_def_bindings(tree.body)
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


def _collect_non_def_bindings(stmts: list[ast.stmt]) -> set[str]:
    """Collect module-level bindings excluding ``def``/``async def``/``class`` declarations."""
    bound: set[str] = set()
    pending: list[ast.stmt] = list(stmts)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                bound.update(_target_names(target))
            _collect_named_exprs(stmt.value, bound)
        elif isinstance(stmt, ast.AnnAssign):
            bound.update(_target_names(stmt.target))
            if stmt.value is not None:
                _collect_named_exprs(stmt.value, bound)
        elif isinstance(stmt, ast.AugAssign):
            bound.update(_target_names(stmt.target))
        elif isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                bound.update(_target_names(target))
        elif isinstance(stmt, (ast.If, ast.While)):
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            bound.update(_target_names(stmt.target))
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    bound.update(_target_names(item.optional_vars))
            pending.extend(stmt.body)
        elif isinstance(stmt, _TRY_TYPES):
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
            pending.extend(stmt.finalbody)
            for handler in stmt.handlers:
                pending.extend(handler.body)
    return bound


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
    ) -> None:
        for stmt in stmts:
            if self.failed:
                return
            self._walk_stmt(
                stmt,
                expr_shadowed=expr_shadowed,
                def_enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
            )

    def _walk_stmt(
        self,
        stmt: ast.stmt,
        *,
        expr_shadowed: frozenset[str],
        def_enclosing_shadowed: frozenset[str],
        at_module_level: bool,
    ) -> None:
        def walk_body(stmts: list[ast.stmt]) -> None:
            self._walk_stmt_list(
                stmts,
                expr_shadowed=expr_shadowed,
                def_enclosing_shadowed=def_enclosing_shadowed,
                at_module_level=at_module_level,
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
            if self.binding.target_bare_bound and self.symbol in stmt.names:
                self._collect_global_name_spans(stmt)
            return
        if isinstance(
            stmt, (ast.Import, ast.ImportFrom, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)
        ):
            return
        if isinstance(stmt, (ast.If, ast.While)):
            self._walk_expr(stmt.test, expr_shadowed)
            walk_body(stmt.body)
            walk_body(stmt.orelse)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            self._walk_expr(stmt.target, expr_shadowed)
            self._walk_expr(stmt.iter, expr_shadowed)
            walk_body(stmt.body)
            walk_body(stmt.orelse)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                self._walk_expr(item.context_expr, expr_shadowed)
                if item.optional_vars is not None:
                    self._walk_expr(item.optional_vars, expr_shadowed)
            walk_body(stmt.body)
            return
        if isinstance(stmt, _TRY_TYPES):
            walk_body(stmt.body)
            for handler in stmt.handlers:
                if handler.type is not None:
                    self._walk_expr(handler.type, expr_shadowed)
                walk_body(handler.body)
            walk_body(stmt.orelse)
            walk_body(stmt.finalbody)
            return
        if _MATCH_TYPE and isinstance(stmt, _MATCH_TYPE):
            self._walk_expr(stmt.subject, expr_shadowed)
            for case in stmt.cases:
                if case.guard is not None:
                    self._walk_expr(case.guard, expr_shadowed)
                walk_body(case.body)
            return
        for child in ast.iter_child_nodes(stmt):
            if isinstance(child, ast.expr):
                self._walk_expr(child, expr_shadowed)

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

        for dec in node.decorator_list:
            self._walk_expr(dec, eval_shadowed)
        self._walk_arguments_outside(node.args, eval_shadowed)
        if node.returns is not None:
            self._walk_expr(node.returns, eval_shadowed)

        local_bindings, global_names = _collect_direct_body_bindings(
            node.body, include_imports=True
        )
        local_bindings |= _arg_names(node.args)
        body_shadowed = (enclosing_shadowed | local_bindings) - global_names
        self._walk_stmt_list(
            node.body,
            expr_shadowed=body_shadowed,
            def_enclosing_shadowed=body_shadowed,
            at_module_level=False,
        )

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

        for dec in node.decorator_list:
            self._walk_expr(dec, eval_shadowed)
        for base in node.bases:
            self._walk_expr(base, eval_shadowed)
        for kw in node.keywords:
            self._walk_expr(kw.value, eval_shadowed)

        class_bindings, class_globals = _collect_direct_body_bindings(
            node.body, include_imports=True
        )
        # Python class scopes do NOT enclose methods defined inside the class body.
        class_body_shadowed = (enclosing_shadowed | class_bindings) - class_globals
        self._walk_stmt_list(
            node.body,
            expr_shadowed=class_body_shadowed,
            def_enclosing_shadowed=enclosing_shadowed,
            at_module_level=False,
        )

    def _walk_arguments_outside(self, args: ast.arguments, shadowed: frozenset[str]) -> None:
        for default in [*args.defaults, *args.kw_defaults]:
            if default is not None:
                self._walk_expr(default, shadowed)
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.annotation is not None:
                self._walk_expr(arg.annotation, shadowed)
        if args.vararg is not None and args.vararg.annotation is not None:
            self._walk_expr(args.vararg.annotation, shadowed)
        if args.kwarg is not None and args.kwarg.annotation is not None:
            self._walk_expr(args.kwarg.annotation, shadowed)

    def _walk_expr(self, node: ast.AST, shadowed: frozenset[str]) -> None:
        if self.failed:
            return
        if isinstance(node, ast.Lambda):
            self._walk_arguments_outside(node.args, shadowed)
            body_shadowed = shadowed | _arg_names(node.args)
            self._walk_expr(node.body, body_shadowed)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            comp_shadowed = set(shadowed)
            for gen in node.generators:
                self._walk_expr(gen.iter, frozenset(comp_shadowed))
                comp_shadowed.update(_target_names(gen.target))
                for if_expr in gen.ifs:
                    self._walk_expr(if_expr, frozenset(comp_shadowed))
            self._walk_expr(node.elt, frozenset(comp_shadowed))
            return
        if isinstance(node, ast.DictComp):
            comp_shadowed = set(shadowed)
            for gen in node.generators:
                self._walk_expr(gen.iter, frozenset(comp_shadowed))
                comp_shadowed.update(_target_names(gen.target))
                for if_expr in gen.ifs:
                    self._walk_expr(if_expr, frozenset(comp_shadowed))
            self._walk_expr(node.key, frozenset(comp_shadowed))
            self._walk_expr(node.value, frozenset(comp_shadowed))
            return
        if isinstance(node, ast.Name):
            if (
                node.id == self.symbol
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
            self._walk_expr(node.value, shadowed)
            return
        for child in ast.iter_child_nodes(node):
            self._walk_expr(child, shadowed)

    def _is_verified_target_attr(self, value: ast.expr, shadowed: frozenset[str]) -> bool:
        if isinstance(value, ast.Name):
            return value.id in self.binding.target_module_aliases and value.id not in shadowed
        attr_path = _attribute_path(value)
        if attr_path is not None and attr_path in self.binding.target_dotted_modules:
            return attr_path[0] not in shadowed
        return False

    def _collect_global_name_spans(self, stmt: ast.Global) -> None:
        if stmt.end_lineno is None or stmt.end_col_offset is None:
            self.failed = True
            return
        start_line = stmt.lineno - 1
        end_line = stmt.end_lineno - 1
        if not (0 <= start_line < len(self.lines) and 0 <= end_line < len(self.lines)):
            self.failed = True
            return
        start_cp = _utf8_byte_col_to_cp(self.lines[start_line], stmt.col_offset)
        end_cp = _utf8_byte_col_to_cp(self.lines[end_line], stmt.end_col_offset)
        if start_cp is None or end_cp is None:
            self.failed = True
            return
        stmt_start = (stmt.lineno, start_cp)
        stmt_end = (stmt.end_lineno, end_cp)
        matched = False
        for tok_type, tok_str, tok_start, tok_end in self.tokens:
            if tok_start < stmt_start:
                continue
            if tok_end > stmt_end:
                break
            if tok_type == tokenize.NAME and tok_str == self.symbol and tok_start[0] == tok_end[0]:
                self._add_span(tok_start[0] - 1, (tok_start[1], tok_end[1]))
                matched = True
        if not matched:
            self.failed = True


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
        if file_spans is None:
            return None
        if is_target_file and not file_spans:
            return None
        if file_spans:
            spans_by_file[current_key] = file_spans

    if target_key not in spans_by_file or not spans_by_file[target_key]:
        return None
    return spans_by_file


def _partition_workspace_definitions(
    defs_payload: dict[str, Any],
    root_resolved: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    python_defs: list[dict[str, Any]] = []
    non_python_defs: list[dict[str, Any]] = []
    for current in defs_payload.get("definitions", []):
        raw_file = str(current["file"])
        try:
            resolved = Path(raw_file).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if not _is_confined_path(resolved, root_resolved):
            continue
        record = dict(current)
        record["resolved_file"] = str(resolved)
        if resolved.suffix.lower() in _PYTHON_SUFFIXES:
            python_defs.append(record)
        else:
            non_python_defs.append(record)
    return python_defs, non_python_defs


def _load_confined_doc(
    raw_path: str | Path,
    *,
    workspace_root: Path,
    root_resolved: Path,
    open_buffers: dict[str, ConfinedDocument],
    docs_by_resolved: dict[str, ConfinedDocument],
) -> tuple[ConfinedDocument | None, bool]:
    """Load a confined document snapshot once. Returns ``(doc, failed_in_root)``."""
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = workspace_root / candidate
    try:
        pre_resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        # If the unresolved path sits inside root_resolved, missing/broken target must fail closed.
        try:
            abs_candidate = candidate.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return None, True
        return None, _is_confined_path(abs_candidate, root_resolved)
    if not _is_confined_path(pre_resolved, root_resolved):
        return None, False
    key = str(pre_resolved)
    if key in docs_by_resolved:
        return docs_by_resolved[key], False
    if key in open_buffers:
        docs_by_resolved[key] = open_buffers[key]
        return open_buffers[key], False
    read_result = read_confined_file_text(pre_resolved, root_resolved)
    if read_result is None:
        return None, True
    opened, text = read_result
    doc = ConfinedDocument(resolved_path=opened, uri=opened.as_uri(), text=text)
    docs_by_resolved[str(opened)] = doc
    return doc, False


def collect_open_buffers(
    cached_items: list[tuple[str, str]],
    uri_to_path: Callable[[str], Path],
    workspace_root: Path,
) -> dict[str, ConfinedDocument]:
    """Build confined ``resolved_path_str -> ConfinedDocument`` preserving exact client URIs."""
    root_resolved = workspace_root.resolve()
    open_buffers: dict[str, ConfinedDocument] = {}
    for cached_uri, cached_text in cached_items:
        try:
            cached_path = uri_to_path(cached_uri).resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        if _is_confined_path(cached_path, root_resolved):
            open_buffers[str(cached_path)] = ConfinedDocument(
                resolved_path=cached_path,
                uri=cached_uri,
                text=cached_text,
            )
    return open_buffers


def build_native_rename_plan(
    *,
    workspace_root: Path,
    current_repo_map: dict[str, Any],
    defs_payload: dict[str, Any],
    refs_payload: dict[str, Any],
    symbol: str,
    open_buffers: dict[str, ConfinedDocument],
) -> NativeRenamePlan | None:
    """Construct a single-open, TOCTOU-free, binding-sound native rename plan."""
    if not symbol:
        return None
    root_resolved = workspace_root.resolve()
    python_def_records, non_python_def_records = _partition_workspace_definitions(
        defs_payload, root_resolved
    )
    if python_def_records and (non_python_def_records or len(python_def_records) != 1):
        return None

    docs_by_resolved: dict[str, ConfinedDocument] = {}
    entries_by_file: dict[str, list[dict[str, Any]]] = {}
    for current in [*defs_payload.get("definitions", []), *refs_payload.get("references", [])]:
        raw_file = str(current["file"])
        doc, failed_in_root = _load_confined_doc(
            raw_file,
            workspace_root=workspace_root,
            root_resolved=root_resolved,
            open_buffers=open_buffers,
            docs_by_resolved=docs_by_resolved,
        )
        if failed_in_root:
            return None
        if doc is None:
            continue
        entries_by_file.setdefault(str(doc.resolved_path), []).append(dict(current))

    if python_def_records:
        target_def_doc, failed_target = _load_confined_doc(
            str(python_def_records[0]["file"]),
            workspace_root=workspace_root,
            root_resolved=root_resolved,
            open_buffers=open_buffers,
            docs_by_resolved=docs_by_resolved,
        )
        if failed_target or target_def_doc is None:
            return None

        python_docs: dict[str, ConfinedDocument] = {
            key: doc
            for key, doc in open_buffers.items()
            if doc.resolved_path.suffix.lower() in _PYTHON_SUFFIXES
        }
        for key, doc in docs_by_resolved.items():
            if doc.resolved_path.suffix.lower() in _PYTHON_SUFFIXES:
                python_docs.setdefault(key, doc)

        for raw_file in [
            *current_repo_map.get("files", []),
            *current_repo_map.get("tests", []),
        ]:
            candidate = Path(str(raw_file))
            if candidate.suffix.lower() not in _PYTHON_SUFFIXES:
                continue
            doc, failed_in_root = _load_confined_doc(
                candidate,
                workspace_root=workspace_root,
                root_resolved=root_resolved,
                open_buffers=open_buffers,
                docs_by_resolved=docs_by_resolved,
            )
            if failed_in_root:
                return None
            if doc is not None:
                python_docs.setdefault(str(doc.resolved_path), doc)

        spans_by_file = plan_python_workspace_rename(
            workspace_root=root_resolved,
            target_def_doc=target_def_doc,
            symbol=symbol,
            candidate_docs=python_docs,
            ref_entries_by_file=entries_by_file,
        )
        if spans_by_file is None:
            return None
        return NativeRenamePlan(docs_by_resolved=python_docs, spans_by_file=spans_by_file)

    non_python_spans: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for key, entries in sorted(entries_by_file.items()):
        doc = docs_by_resolved.get(key)
        if doc is None:
            return None
        file_spans = extract_verified_file_symbol_spans(
            doc.text, str(doc.resolved_path), symbol, entries
        )
        if file_spans is None:
            return None
        if file_spans:
            non_python_spans[key] = file_spans
    if not non_python_spans:
        return None
    return NativeRenamePlan(docs_by_resolved=docs_by_resolved, spans_by_file=non_python_spans)
