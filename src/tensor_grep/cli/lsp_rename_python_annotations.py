"""Annotation and string-forward-reference helpers for Python workspace rename.

Leaf helper module in the acyclic Python rename DAG
(``lsp_rename_python`` -> ``lsp_rename_python_scopes`` -> ``lsp_rename_python_annotations``).
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
import unicodedata
from collections.abc import Callable

from tensor_grep.cli.diff_impact_refs import _attribute_path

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


def _has_future_annotations(tree: ast.Module) -> bool:
    """Return True when module enables ``from __future__ import annotations``."""
    return any(
        isinstance(stmt, ast.ImportFrom)
        and stmt.level == 0
        and stmt.module == "__future__"
        and any(alias.name == "annotations" for alias in stmt.names)
        for stmt in tree.body
    )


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


def _single_line_str_literal_offset(
    node: ast.Constant, line_text: str, expected_lineno: int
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


def _inspect_string_annotation_value(
    *,
    src_text: str,
    base_offset: int,
    symbol: str,
    check_new_name: str | None,
    target_bare_bound: bool,
    target_module_aliases: set[str],
    target_dotted_modules: set[tuple[str, ...]],
    tracked_names: set[str],
    shadowed: frozenset[str],
    base_enclosing: frozenset[str],
    class_capture_hazard: frozenset[str],
    deferred_class_bindings: frozenset[str],
    is_verified_target_attr: Callable[[ast.expr, frozenset[str]], bool],
    out_spans: list[tuple[int, int]],
) -> bool:
    try:
        parsed = ast.parse(src_text, mode="eval")
    except (SyntaxError, ValueError):
        return not (
            _str_mentions_ident(src_text, symbol)
            or (check_new_name is not None and _str_mentions_ident(src_text, check_new_name))
        )

    sub_tokens: list[tuple[int, str, tuple[int, int], tuple[int, int]]] | None = None
    has_nl = "\n" in src_text or "\r" in src_text
    tracked = set(tracked_names)
    if check_new_name is not None:
        tracked.add(check_new_name)
    failed = False

    def walk(node: ast.AST, is_type_pos: bool) -> None:
        nonlocal sub_tokens, failed
        if failed:
            return
        if is_type_pos and isinstance(node, ast.Constant) and isinstance(node.value, str):
            mapped = _single_line_str_literal_offset(node, src_text, 1)
            if mapped is None or has_nl:
                if any(_str_mentions_ident(node.value, t) for t in tracked):
                    failed = True
                return
            ok = _inspect_string_annotation_value(
                src_text=node.value,
                base_offset=base_offset + mapped[0] + mapped[1],
                symbol=symbol,
                check_new_name=check_new_name,
                target_bare_bound=target_bare_bound,
                target_module_aliases=target_module_aliases,
                target_dotted_modules=target_dotted_modules,
                tracked_names=tracked_names,
                shadowed=shadowed,
                base_enclosing=base_enclosing,
                class_capture_hazard=class_capture_hazard,
                deferred_class_bindings=deferred_class_bindings,
                is_verified_target_attr=is_verified_target_attr,
                out_spans=out_spans,
            )
            if not ok:
                failed = True
            return
        if is_type_pos and _walk_type_container(
            node, lambda c: walk(c, True), lambda c: walk(c, False)
        ):
            return
        if isinstance(node, _STRING_ANN_COMPLEX_NODES):
            if any(
                (isinstance(c, ast.Name) and c.id in tracked)
                or (isinstance(c, ast.Attribute) and c.attr == symbol)
                for c in ast.walk(node)
            ):
                failed = True
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and target_bare_bound:
                if (
                    check_new_name is not None
                    and node.id == check_new_name
                    and (
                        check_new_name not in shadowed or check_new_name in deferred_class_bindings
                    )
                ):
                    failed = True
                    return
                if node.id == symbol:
                    if symbol not in base_enclosing and (
                        symbol in deferred_class_bindings
                        or (
                            check_new_name is not None and check_new_name in deferred_class_bindings
                        )
                    ):
                        failed = True
                        return
                    if symbol in shadowed:
                        if symbol not in base_enclosing:
                            failed = True
                        return
                    if check_new_name is not None and check_new_name in (
                        shadowed | class_capture_hazard
                    ):
                        failed = True
                        return
                    if (
                        has_nl
                        or node.lineno != 1
                        or node.end_lineno != 1
                        or node.end_col_offset is None
                    ):
                        failed = True
                        return
                    s_cp = _utf8_byte_col_to_cp(src_text, node.col_offset)
                    e_cp = _utf8_byte_col_to_cp(src_text, node.end_col_offset)
                    if s_cp is None or e_cp is None or src_text[s_cp:e_cp] != symbol:
                        failed = True
                        return
                    out_spans.append((base_offset + s_cp, base_offset + e_cp))
            if (
                isinstance(node.ctx, ast.Load)
                and node.id in target_module_aliases
                and (
                    node.id not in shadowed
                    or (node.id in deferred_class_bindings and node.id not in base_enclosing)
                )
            ):
                failed = True
            return
        if isinstance(node, ast.Attribute):
            if (ap := _attribute_path(node)) is not None and ap in target_dotted_modules:
                if ap[0] not in shadowed or (
                    ap[0] in deferred_class_bindings and ap[0] not in base_enclosing
                ):
                    failed = True
                return
            if node.attr == symbol and deferred_class_bindings:
                if (
                    isinstance(node.value, ast.Name)
                    and node.value.id in target_module_aliases
                    and node.value.id in deferred_class_bindings
                    and node.value.id not in base_enclosing
                ):
                    failed = True
                    return
                if (
                    (val_ap := _attribute_path(node.value)) is not None
                    and val_ap in target_dotted_modules
                    and val_ap[0] in deferred_class_bindings
                    and val_ap[0] not in base_enclosing
                ):
                    failed = True
                    return
            if is_verified_target_attr(node.value, shadowed):
                if node.attr == symbol:
                    if has_nl:
                        failed = True
                        return
                    if sub_tokens is None:
                        try:
                            sub_tokens = [
                                (t.type, t.string, t.start, t.end)
                                for t in tokenize.generate_tokens(io.StringIO(src_text).readline)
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
                        else _find_python_attr_name_span(node, [src_text], sub_tokens, symbol)
                    )
                    if res is None or src_text[res[1][0] : res[1][1]] != symbol:
                        failed = True
                        return
                    out_spans.append((base_offset + res[1][0], base_offset + res[1][1]))
                return
            walk(node.value, False)
            return
        for child in ast.iter_child_nodes(node):
            walk(child, False)

    walk(parsed.body, True)
    return not failed


def _collect_string_annotation_spans(
    *,
    node: ast.Constant,
    lines: list[str],
    symbol: str,
    check_new_name: str | None,
    target_bare_bound: bool,
    target_module_aliases: set[str],
    target_dotted_modules: set[tuple[str, ...]],
    tracked_names: set[str],
    shadowed: frozenset[str],
    base_enclosing: frozenset[str],
    class_capture_hazard: frozenset[str],
    deferred_class_bindings: frozenset[str],
    is_verified_target_attr: Callable[[ast.expr, frozenset[str]], bool],
) -> list[tuple[int, tuple[int, int]]] | None:
    """Inspect a quoted string annotation and return mapped ``(line_no, span)`` pairs or None."""
    assert isinstance(node.value, str)
    sub_spans: list[tuple[int, int]] = []
    ok = _inspect_string_annotation_value(
        src_text=node.value,
        base_offset=0,
        symbol=symbol,
        check_new_name=check_new_name,
        target_bare_bound=target_bare_bound,
        target_module_aliases=target_module_aliases,
        target_dotted_modules=target_dotted_modules,
        tracked_names=tracked_names,
        shadowed=shadowed,
        base_enclosing=base_enclosing,
        class_capture_hazard=class_capture_hazard,
        deferred_class_bindings=deferred_class_bindings,
        is_verified_target_attr=is_verified_target_attr,
        out_spans=sub_spans,
    )
    if not ok:
        return None
    if not sub_spans:
        return []
    line_no = node.lineno - 1
    mapped = (
        _single_line_str_literal_offset(node, lines[line_no], node.lineno)
        if 0 <= line_no < len(lines)
        else None
    )
    if mapped is None:
        return None
    lit_start, qlen = mapped
    results: list[tuple[int, tuple[int, int]]] = []
    for s, e in sub_spans:
        doc_span = (lit_start + qlen + s, lit_start + qlen + e)
        if (
            not (0 <= doc_span[0] < doc_span[1] <= len(lines[line_no]))
            or lines[line_no][doc_span[0] : doc_span[1]] != symbol
        ):
            return None
        results.append((line_no, doc_span))
    return results
