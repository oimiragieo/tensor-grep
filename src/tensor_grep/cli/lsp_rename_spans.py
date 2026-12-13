"""Parser- and tokenizer-verified symbol identifier spans for native LSP rename.

Replaces raw substring scanning (`_symbol_columns`) so string literals, comments,
and unrelated syntactic positions are never rewritten, and unparsed/syntax-broken
files fail closed (`None`) instead of producing partial or heuristic edits.
"""

from __future__ import annotations

import ast
import io
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.diff_impact_refs import _import_module, _origin_modules

_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})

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
    name_tokens_by_line: dict[int, set[tuple[int, int]]] = {}
    for tok_type, tok_str, tok_start, tok_end in tokens:
        if tok_type == tokenize.NAME and tok_str == symbol and tok_start[0] == tok_end[0]:
            name_tokens_by_line.setdefault(tok_start[0] - 1, set()).add((tok_start[1], tok_end[1]))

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
            if text != symbol:
                continue
            if _ts_inside_non_code(node):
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


@dataclass(frozen=True)
class PythonImportRenamePlan:
    """Verified Python cross-file ``from ... import ...`` spans and ref-excluded files."""

    import_spans_by_file: dict[str, dict[int, list[tuple[int, int]]]]
    excluded_ref_files: frozenset[str]


def _normalize_origin_modules(workspace_root: Path, file_path: Path) -> set[str]:
    normalized = file_path.with_suffix(".py") if file_path.suffix.lower() == ".pyi" else file_path
    try:
        return _origin_modules(workspace_root, (str(normalized),))
    except ValueError:
        return set()


def _workspace_module_exists(
    workspace_root: Path,
    module_name: str,
    candidate_modules: set[str],
) -> bool:
    if module_name in candidate_modules:
        return True
    parts = [part for part in module_name.split(".") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return False
    root_resolved = workspace_root.resolve()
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
                    resolved.relative_to(root_resolved)
                except (OSError, ValueError):
                    continue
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
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_target_names(elt))
        return names
    return []


def _has_module_level_binding(tree: ast.Module, symbol: str) -> bool:
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if stmt.name == symbol:
                return True
            continue
        if isinstance(stmt, ast.Assign):
            if any(symbol in _target_names(target) for target in stmt.targets):
                return True
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            if symbol in _target_names(stmt.target):
                return True
        elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            pending.extend(stmt.body)
        elif isinstance(stmt, ast.Try):
            pending.extend(stmt.body)
            pending.extend(stmt.orelse)
            pending.extend(stmt.finalbody)
            for handler in stmt.handlers:
                pending.extend(handler.body)
    return False


def _tokens_mention_import_and_symbol(
    tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]] | None,
    source_text: str,
    symbol: str,
) -> bool:
    if tokens is None:
        return "import" in source_text and symbol in source_text
    has_import = any(
        tok_type == tokenize.NAME and tok_str == "import" for tok_type, tok_str, _, _ in tokens
    )
    has_symbol = any(
        tok_type == tokenize.NAME and tok_str == symbol for tok_type, tok_str, _, _ in tokens
    )
    return has_import and has_symbol


def collect_python_import_rename_plan(
    *,
    workspace_root: Path,
    target_def_file: Path,
    symbol: str,
    candidate_sources: dict[str, str],
    ref_files: set[str],
) -> PythonImportRenamePlan | None:
    """Collect verified Python ``from ... import ...`` rename spans across *candidate_sources*.

    Returns ``None`` fail-closed on unresolvable relative imports, ambiguous suffix/PYTHONPATH
    module matches, mixed matching/disjoint bare bindings in one file, or syntax errors in files
    that reference or import *symbol*.
    """
    if not symbol:
        return None
    root_resolved = workspace_root.resolve()
    target_resolved = target_def_file.resolve()
    target_modules = _normalize_origin_modules(root_resolved, target_resolved)
    if not target_modules:
        return None

    candidate_modules: set[str] = set()
    for raw_path in candidate_sources:
        candidate_modules.update(_normalize_origin_modules(root_resolved, Path(raw_path).resolve()))

    import_spans_by_file: dict[str, dict[int, list[tuple[int, int]]]] = {}
    excluded_ref_files: set[str] = set()

    for current_file, source_text in sorted(candidate_sources.items()):
        current_resolved = str(Path(current_file).resolve())
        current_path = Path(current_resolved)
        tokens = _python_token_stream(source_text)
        try:
            tree = ast.parse(source_text)
        except (SyntaxError, ValueError):
            if current_resolved in ref_files or _tokens_mention_import_and_symbol(
                tokens, source_text, symbol
            ):
                return None
            continue
        if tokens is None:
            if current_resolved in ref_files or _tokens_mention_import_and_symbol(
                None, source_text, symbol
            ):
                return None
            continue

        lines = source_text.split("\n")
        name_tokens_by_line: dict[int, set[tuple[int, int]]] = {}
        for tok_type, tok_str, tok_start, tok_end in tokens:
            if tok_type == tokenize.NAME and tok_str == symbol and tok_start[0] == tok_end[0]:
                name_tokens_by_line.setdefault(tok_start[0] - 1, set()).add((
                    tok_start[1],
                    tok_end[1],
                ))

        has_bare_symbol_name = any(
            isinstance(node, ast.Name) and node.id == symbol for node in ast.walk(tree)
        )
        matched_bare_import = False
        matched_aliased_import = False
        disjoint_import = False
        file_import_spans: dict[int, list[tuple[int, int]]] = {}

        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            try:
                resolved_mod = _import_module(node, current_path, root_resolved)
            except ValueError:
                return None
            if any(alias.name == "*" for alias in node.names):
                if resolved_mod is None:
                    if has_bare_symbol_name or current_resolved in ref_files:
                        return None
                elif resolved_mod in target_modules:
                    matched_bare_import = True
                elif (
                    not _workspace_module_exists(root_resolved, resolved_mod, candidate_modules)
                    and _is_ambiguous_module_match(resolved_mod, target_modules)
                    and (has_bare_symbol_name or current_resolved in ref_files)
                ):
                    return None

            for alias in node.names:
                if alias.name != symbol:
                    continue
                if resolved_mod is None:
                    return None
                if resolved_mod in target_modules:
                    resolved_span = _find_python_import_alias_span(
                        alias, lines, name_tokens_by_line, symbol
                    )
                    if resolved_span is None:
                        return None
                    line_no, span = resolved_span
                    file_import_spans.setdefault(line_no, []).append(span)
                    if alias.asname is None:
                        matched_bare_import = True
                    else:
                        matched_aliased_import = True
                elif _workspace_module_exists(root_resolved, resolved_mod, candidate_modules):
                    if alias.asname is None or alias.asname == symbol:
                        disjoint_import = True
                elif _is_ambiguous_module_match(resolved_mod, target_modules):
                    return None
                else:
                    if alias.asname is None or alias.asname == symbol:
                        disjoint_import = True

        if matched_bare_import and disjoint_import:
            return None
        if file_import_spans:
            import_spans_by_file[current_resolved] = {
                line_no: _merge_sorted_spans(spans) for line_no, spans in file_import_spans.items()
            }
        if (
            not matched_bare_import
            and current_resolved != str(target_resolved)
            and (
                disjoint_import or matched_aliased_import or _has_module_level_binding(tree, symbol)
            )
        ):
            excluded_ref_files.add(current_resolved)

    return PythonImportRenamePlan(
        import_spans_by_file=import_spans_by_file,
        excluded_ref_files=frozenset(excluded_ref_files),
    )
