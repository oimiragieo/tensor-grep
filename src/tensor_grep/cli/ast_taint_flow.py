"""Intraprocedural and 1-hop AST taint flow propagation engine."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from tensor_grep.cli.ast_taint_rules import (
    _RUST_FORMAT_IDENT_RE,
    _call_name_and_args,
    _extract_sink_from_call,
    _is_direct_taint_source_node,
    _is_static_string_literal,
    _line_snippet,
    _match_sanitizer_call,
    _node_text,
)

MAX_AST_DEPTH = 128
_MAX_STATES_PER_EXPR = 32

_NESTED_FUNCTION_TYPES = frozenset({
    "function_definition",
    "decorated_definition",
    "function_declaration",
    "arrow_function",
    "function_item",
})

_UNTRUSTED_PARAM_NAMES = frozenset({
    "req",
    "request",
    "user_input",
    "userinput",
    "raw_input",
    "untrusted",
    "untrusted_input",
    "tainted",
    "tainted_input",
    "payload",
    "user_cmd",
    "user_query",
    "user_data",
})

_HANDLER_NAME_PREFIXES = (
    "handle_",
    "handler",
    "route_",
    "api_",
    "view_",
    "endpoint_",
    "controller_",
    "serve_",
    "do_get",
    "do_post",
)

_ROUTE_DECORATOR_KEYWORDS = (
    "route",
    "get",
    "post",
    "put",
    "delete",
    "patch",
    "api_view",
    "handler",
)


@dataclass(frozen=True)
class DefUseEdge:
    """Single def-use propagation step between a source/def and a consumer variable or sink."""

    var_name: str
    def_line: int
    use_line: int
    source_expr: str
    sanitized_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "var_name": self.var_name,
            "def_line": self.def_line,
            "use_line": self.use_line,
            "source_expr": self.source_expr,
        }
        if self.sanitized_by is not None:
            payload["sanitized_by"] = self.sanitized_by
        return payload


@dataclass(frozen=True)
class TaintFlow:
    """Confirmed unsanitized taint path from an untrusted source to a security sink."""

    rule_id: str
    language: str
    category: str
    severity: str
    file: str
    source_line: int
    sink_line: int
    source_var: str
    sink_name: str
    message: str
    snippet: str
    def_use_edges: tuple[DefUseEdge, ...]
    path_nodes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "language": self.language,
            "category": self.category,
            "severity": self.severity,
            "file": self.file,
            "line": self.sink_line,
            "source_line": self.source_line,
            "sink_line": self.sink_line,
            "source_var": self.source_var,
            "sink_name": self.sink_name,
            "message": self.message,
            "snippet": self.snippet,
            "path_nodes": list(self.path_nodes),
            "def_use_edges": [edge.to_dict() for edge in self.def_use_edges],
        }


@dataclass(frozen=True)
class _TaintState:
    source_line: int
    source_expr: str
    origin_var: str
    def_line: int
    edges: tuple[DefUseEdge, ...]
    path_nodes: tuple[str, ...]
    sanitized_categories: frozenset[str] = frozenset()


@dataclass
class _TaintTracker:
    depth_truncated: bool = False


@dataclass
class _HelperSinkRef:
    param_refs: tuple[tuple[int, frozenset[str]], ...]
    sink: Any
    sink_line: int
    snippet: str


@dataclass
class _HelperSummary:
    name: str
    param_names: tuple[str, ...]
    return_flows: tuple[tuple[int, frozenset[str]], ...]
    sink_refs: tuple[_HelperSinkRef, ...]


def _dedupe_states(states: Iterable[_TaintState]) -> tuple[_TaintState, ...]:
    out: list[_TaintState] = []
    seen: set[tuple[str, int, frozenset[str]]] = set()
    for st in states:
        key = (st.origin_var, st.source_line, st.sanitized_categories)
        if key in seen:
            continue
        seen.add(key)
        out.append(st)
        if len(out) >= _MAX_STATES_PER_EXPR:
            break
    return tuple(out)


def _merge_taint_maps(
    maps: Sequence[dict[str, tuple[_TaintState, ...]]],
) -> dict[str, tuple[_TaintState, ...]]:
    merged: dict[str, list[_TaintState]] = {}
    for mapping in maps:
        for var_name, states in mapping.items():
            merged.setdefault(var_name, []).extend(states)
    return {var_name: _dedupe_states(states) for var_name, states in merged.items() if states}


def _filter_unsanitized(states: Sequence[_TaintState], category: str | None) -> list[_TaintState]:
    if category is None:
        return list(states)
    return [st for st in states if category not in st.sanitized_categories]


def _eval_expr_taint(
    expr_node: Any,
    source_bytes: bytes,
    language: str,
    tainted_vars: dict[str, tuple[_TaintState, ...]],
    helper_summaries: dict[str, _HelperSummary],
    *,
    depth: int = 0,
    tracker: _TaintTracker | None = None,
) -> tuple[_TaintState, ...]:
    """Evaluate all contributing taint states flowing out of ``expr_node``."""
    if expr_node is None:
        return ()
    if depth > MAX_AST_DEPTH:
        if tracker is not None:
            tracker.depth_truncated = True
        return ()
    ntype = expr_node.type
    if ntype in {
        "comment",
        "line_comment",
        "block_comment",
        "string_content",
        "string_fragment",
    } or _is_static_string_literal(expr_node, source_bytes, language):
        return ()
    if ntype in _NESTED_FUNCTION_TYPES:
        return ()

    direct_src = _is_direct_taint_source_node(expr_node, source_bytes, language)
    if direct_src is not None:
        line_no = expr_node.start_point[0] + 1
        expr_text = _node_text(source_bytes, expr_node).strip()[:120]
        return (
            _TaintState(
                source_line=line_no,
                source_expr=expr_text,
                origin_var=direct_src,
                def_line=line_no,
                edges=(),
                path_nodes=(f"{direct_src}@L{line_no}",),
            ),
        )

    if ntype in {"call", "call_expression", "new_expression"}:
        callee, positional, keywords = _call_name_and_args(expr_node, source_bytes, language)
        san = _match_sanitizer_call(callee)
        if san is not None:
            _san_name, cleaned_cats = san
            collected: list[_TaintState] = []
            for arg in [*positional, *keywords.values()]:
                for st in _eval_expr_taint(
                    arg,
                    source_bytes,
                    language,
                    tainted_vars,
                    helper_summaries,
                    depth=depth + 1,
                    tracker=tracker,
                ):
                    collected.append(
                        _TaintState(
                            source_line=st.source_line,
                            source_expr=st.source_expr,
                            origin_var=st.origin_var,
                            def_line=st.def_line,
                            edges=st.edges,
                            path_nodes=st.path_nodes,
                            sanitized_categories=st.sanitized_categories | cleaned_cats,
                        )
                    )
            return _dedupe_states(collected)

        helper = helper_summaries.get(callee.strip())
        if helper is not None and helper.return_flows:
            call_line = expr_node.start_point[0] + 1
            expr_text = _node_text(source_bytes, expr_node).strip()[:120]
            hop_states: list[_TaintState] = []
            for p_idx, helper_san_cats in helper.return_flows:
                arg_node = (
                    positional[p_idx]
                    if p_idx < len(positional)
                    else keywords.get(helper.param_names[p_idx])
                )
                if arg_node is None:
                    continue
                for arg_st in _eval_expr_taint(
                    arg_node,
                    source_bytes,
                    language,
                    tainted_vars,
                    helper_summaries,
                    depth=depth + 1,
                    tracker=tracker,
                ):
                    hop_edge = DefUseEdge(
                        var_name=f"{helper.name}()",
                        def_line=arg_st.def_line,
                        use_line=call_line,
                        source_expr=expr_text,
                    )
                    hop_states.append(
                        _TaintState(
                            source_line=arg_st.source_line,
                            source_expr=arg_st.source_expr,
                            origin_var=arg_st.origin_var,
                            def_line=call_line,
                            edges=(*arg_st.edges, hop_edge),
                            path_nodes=(*arg_st.path_nodes, f"{helper.name}@L{call_line}"),
                            sanitized_categories=arg_st.sanitized_categories | helper_san_cats,
                        )
                    )
            return _dedupe_states(hop_states)

        gen_states: list[_TaintState] = []
        fn_node = expr_node.child_by_field_name("function")
        if fn_node is not None and fn_node.type in {
            "attribute",
            "member_expression",
            "field_expression",
        }:
            recv = fn_node.child_by_field_name("object") or fn_node.child_by_field_name("value")
            if recv is not None:
                gen_states.extend(
                    _eval_expr_taint(
                        recv,
                        source_bytes,
                        language,
                        tainted_vars,
                        helper_summaries,
                        depth=depth + 1,
                        tracker=tracker,
                    )
                )
        for arg in [*positional, *keywords.values()]:
            gen_states.extend(
                _eval_expr_taint(
                    arg,
                    source_bytes,
                    language,
                    tainted_vars,
                    helper_summaries,
                    depth=depth + 1,
                    tracker=tracker,
                )
            )
        return _dedupe_states(gen_states)

    if ntype == "identifier":
        parent = expr_node.parent
        if parent is not None:
            if parent.type == "attribute" and parent.child_by_field_name("attribute") == expr_node:
                return ()
            if (
                parent.type == "member_expression"
                and parent.child_by_field_name("property") == expr_node
            ):
                return ()
            if (
                parent.type == "field_expression"
                and parent.child_by_field_name("field") == expr_node
            ):
                return ()
            if (
                parent.type == "keyword_argument"
                and parent.child_by_field_name("name") == expr_node
            ):
                return ()
        return tainted_vars.get(_node_text(source_bytes, expr_node), ())

    if language == "python" and ntype == "string":
        interp_states: list[_TaintState] = []
        for ch in expr_node.children:
            if ch.type == "interpolation":
                interp_states.extend(
                    _eval_expr_taint(
                        ch,
                        source_bytes,
                        language,
                        tainted_vars,
                        helper_summaries,
                        depth=depth + 1,
                        tracker=tracker,
                    )
                )
        return _dedupe_states(interp_states)

    if language in {"javascript", "typescript"} and ntype == "template_string":
        tpl_states: list[_TaintState] = []
        for ch in expr_node.children:
            if ch.type == "template_substitution":
                tpl_states.extend(
                    _eval_expr_taint(
                        ch,
                        source_bytes,
                        language,
                        tainted_vars,
                        helper_summaries,
                        depth=depth + 1,
                        tracker=tracker,
                    )
                )
        return _dedupe_states(tpl_states)

    if language == "rust" and ntype == "macro_invocation":
        macro_states: list[_TaintState] = []
        raw = _node_text(source_bytes, expr_node)
        if raw.startswith("format!"):
            for ch in expr_node.children:
                if ch.type == "token_tree":
                    first_fmt_seen = False
                    for tok_ch in ch.children:
                        if tok_ch.type in {"(", ")", ","}:
                            continue
                        if not first_fmt_seen and tok_ch.type in {
                            "string_literal",
                            "raw_string_literal",
                        }:
                            first_fmt_seen = True
                            for ident in _RUST_FORMAT_IDENT_RE.findall(
                                _node_text(source_bytes, tok_ch)
                            ):
                                macro_states.extend(tainted_vars.get(ident, ()))
                            continue
                        macro_states.extend(
                            _eval_expr_taint(
                                tok_ch,
                                source_bytes,
                                language,
                                tainted_vars,
                                helper_summaries,
                                depth=depth + 1,
                                tracker=tracker,
                            )
                        )
        return _dedupe_states(macro_states)

    if ntype in {"attribute", "member_expression", "field_expression"}:
        recv = expr_node.child_by_field_name("object") or expr_node.child_by_field_name("value")
        if recv is not None:
            return _eval_expr_taint(
                recv,
                source_bytes,
                language,
                tainted_vars,
                helper_summaries,
                depth=depth + 1,
                tracker=tracker,
            )
        return ()

    if ntype == "keyword_argument":
        val = expr_node.child_by_field_name("value")
        return _eval_expr_taint(
            val,
            source_bytes,
            language,
            tainted_vars,
            helper_summaries,
            depth=depth + 1,
            tracker=tracker,
        )

    child_states: list[_TaintState] = []
    for child in expr_node.children:
        child_states.extend(
            _eval_expr_taint(
                child,
                source_bytes,
                language,
                tainted_vars,
                helper_summaries,
                depth=depth + 1,
                tracker=tracker,
            )
        )
    return _dedupe_states(child_states)


def _expr_sanitizes_all_tainted_uses(
    expr_node: Any,
    source_bytes: bytes,
    language: str,
    tainted_vars: dict[str, tuple[_TaintState, ...]],
    category: str | None,
) -> bool:
    """Bounded helper returning True when ``expr_node`` has tainted origins all sanitized for ``category``."""
    if not tainted_vars:
        return False
    tracker = _TaintTracker()
    states = _eval_expr_taint(
        expr_node,
        source_bytes,
        language,
        tainted_vars,
        {},
        depth=0,
        tracker=tracker,
    )
    if not states:
        return False
    return not _filter_unsanitized(states, category)


def _extract_handler_params(fn_node: Any, source_bytes: bytes, language: str) -> list[str]:
    """Identify initial tainted parameter names for route/handler functions or explicit untrusted params."""
    is_route_handler = False
    fn_name = ""
    if language == "python":
        name_node = fn_node.child_by_field_name("name")
        if name_node is not None:
            fn_name = _node_text(source_bytes, name_node).lower()
        if fn_node.parent is not None and fn_node.parent.type == "decorated_definition":
            deco_text = _node_text(source_bytes, fn_node.parent).splitlines()[0].lower()
            if any(kw in deco_text for kw in _ROUTE_DECORATOR_KEYWORDS):
                is_route_handler = True
        params_node = fn_node.child_by_field_name("parameters")
        raw_params = _collect_param_names(params_node, source_bytes, language)
    elif language in {"javascript", "typescript"}:
        name_node = fn_node.child_by_field_name("name")
        if name_node is not None:
            fn_name = _node_text(source_bytes, name_node).lower()
        parent = fn_node.parent
        if parent is not None and parent.type == "arguments" and parent.parent is not None:
            call_text = _node_text(
                source_bytes, parent.parent.child_by_field_name("function") or parent
            ).lower()
            if any(
                call_text.endswith(f".{m}")
                for m in ("get", "post", "put", "delete", "patch", "use", "all")
            ):
                is_route_handler = True
        params_node = fn_node.child_by_field_name("parameters")
        raw_params = _collect_param_names(params_node, source_bytes, language)
    elif language == "rust":
        name_node = fn_node.child_by_field_name("name")
        if name_node is not None:
            fn_name = _node_text(source_bytes, name_node).lower()
        prev = fn_node.prev_sibling
        while prev is not None and prev.type == "attribute_item":
            attr_text = _node_text(source_bytes, prev).lower()
            if any(kw in attr_text for kw in _ROUTE_DECORATOR_KEYWORDS):
                is_route_handler = True
            prev = prev.prev_sibling
        params_node = fn_node.child_by_field_name("parameters")
        raw_params = _collect_param_names(params_node, source_bytes, language)
    else:
        raw_params = []

    if fn_name.startswith(_HANDLER_NAME_PREFIXES):
        is_route_handler = True

    tainted: list[str] = []
    for idx, pname in enumerate(raw_params):
        plower = pname.lower()
        if plower in {"res", "response", "self", "cls", "next", "ctx"}:
            continue
        if plower in _UNTRUSTED_PARAM_NAMES or plower.startswith("tainted_"):
            tainted.append(pname)
        elif is_route_handler and idx == 0:
            tainted.append(pname)
        elif is_route_handler and language == "python" and plower not in {"db", "session"}:
            tainted.append(pname)
    return tainted


def _collect_param_names(params_node: Any, source_bytes: bytes, language: str) -> list[str]:
    if params_node is None:
        return []
    names: list[str] = []
    if language == "python":
        for child in params_node.children:
            if child.type == "identifier":
                names.append(_node_text(source_bytes, child))
            elif child.type in {"typed_parameter", "default_parameter", "typed_default_parameter"}:
                for sub in child.children:
                    if sub.type == "identifier":
                        names.append(_node_text(source_bytes, sub))
                        break
    elif language in {"javascript", "typescript"}:
        for child in params_node.children:
            if child.type == "identifier":
                names.append(_node_text(source_bytes, child))
            elif child.type in {"required_parameter", "optional_parameter", "assignment_pattern"}:
                pat = child.child_by_field_name("pattern") or child.child_by_field_name("left")
                if pat is not None and pat.type == "identifier":
                    names.append(_node_text(source_bytes, pat))
    elif language == "rust":
        for child in params_node.children:
            if child.type == "parameter":
                pat = child.child_by_field_name("pattern")
                if pat is not None and pat.type == "identifier":
                    names.append(_node_text(source_bytes, pat))
    return names


def _assignment_targets_and_rhs(
    stmt: Any, source_bytes: bytes, language: str
) -> list[tuple[list[str], Any, bool]]:
    """Extract ``(target_var_names, rhs_node, is_augmented)`` triples from an assignment."""
    triples: list[tuple[list[str], Any, bool]] = []
    if language == "python":
        node = stmt.children[0] if stmt.type == "expression_statement" and stmt.children else stmt
        if node.type == "assignment":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and right is not None:
                targets = (
                    [_node_text(source_bytes, left)]
                    if left.type == "identifier"
                    else [
                        _node_text(source_bytes, sub)
                        for sub in left.children
                        if sub.type == "identifier"
                    ]
                )
                if targets:
                    triples.append((targets, right, False))
        elif node.type == "augmented_assignment":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                triples.append(([_node_text(source_bytes, left)], right, True))
    elif language in {"javascript", "typescript"}:
        if stmt.type in {"lexical_declaration", "variable_declaration"}:
            for child in stmt.children:
                if child.type == "variable_declarator":
                    name_node = child.child_by_field_name("name")
                    val_node = child.child_by_field_name("value")
                    if name_node is not None and val_node is not None:
                        if name_node.type == "identifier":
                            triples.append(([_node_text(source_bytes, name_node)], val_node, False))
                        elif name_node.type == "object_pattern":
                            targets = [
                                _node_text(source_bytes, sub)
                                for sub in name_node.children
                                if sub.type
                                in {"shorthand_property_identifier_pattern", "identifier"}
                            ]
                            if targets:
                                triples.append((targets, val_node, False))
        elif stmt.type == "expression_statement" and stmt.children:
            expr = stmt.children[0]
            if expr.type in {"assignment_expression", "augmented_assignment_expression"}:
                left = expr.child_by_field_name("left")
                right = expr.child_by_field_name("right")
                if left is not None and left.type == "identifier" and right is not None:
                    triples.append((
                        [_node_text(source_bytes, left)],
                        right,
                        expr.type == "augmented_assignment_expression",
                    ))
    elif language == "rust":
        if stmt.type == "let_declaration":
            pat = stmt.child_by_field_name("pattern")
            val = stmt.child_by_field_name("value")
            if pat is not None and pat.type == "identifier" and val is not None:
                triples.append(([_node_text(source_bytes, pat)], val, False))
        elif stmt.type == "expression_statement" and stmt.children:
            expr = stmt.children[0]
            if expr.type in {"assignment_expression", "compound_assignment_expr"}:
                left = expr.child_by_field_name("left")
                right = expr.child_by_field_name("right")
                if left is not None and left.type == "identifier" and right is not None:
                    triples.append((
                        [_node_text(source_bytes, left)],
                        right,
                        expr.type == "compound_assignment_expr",
                    ))
    return triples


def _collect_calls_in_subtree(node: Any, tracker: _TaintTracker | None = None) -> list[Any]:
    calls: list[Any] = []
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > MAX_AST_DEPTH:
            if tracker is not None:
                tracker.depth_truncated = True
            continue
        if cur.type in {"call", "call_expression", "new_expression"}:
            calls.append(cur)
        if cur is not node and cur.type in _NESTED_FUNCTION_TYPES:
            continue
        for ch in reversed(cur.children):
            stack.append((ch, depth + 1))
    return calls


def _check_dom_xss_assignment(
    stmt: Any,
    source_bytes: bytes,
    language: str,
    tainted_vars: dict[str, tuple[_TaintState, ...]],
    helper_summaries: dict[str, _HelperSummary],
    lines: Sequence[str],
    file_path: str,
    tracker: _TaintTracker,
) -> TaintFlow | None:
    if language not in {"javascript", "typescript"}:
        return None
    if stmt.type != "expression_statement" or not stmt.children:
        return None
    expr = stmt.children[0]
    if expr.type not in {"assignment_expression", "augmented_assignment_expression"}:
        return None
    left = expr.child_by_field_name("left")
    right = expr.child_by_field_name("right")
    if left is None or right is None or left.type != "member_expression":
        return None
    prop_node = left.child_by_field_name("property")
    if prop_node is None:
        return None
    prop_name = _node_text(source_bytes, prop_node)
    if prop_name not in {"innerHTML", "outerHTML"}:
        return None
    states = _eval_expr_taint(
        right, source_bytes, language, tainted_vars, helper_summaries, tracker=tracker
    )
    unsanitized = _filter_unsanitized(states, "xss")
    if not unsanitized:
        return None
    state = unsanitized[0]
    sink_line = expr.start_point[0] + 1
    sink_edge = DefUseEdge(
        var_name=_node_text(source_bytes, right).strip()[:80],
        def_line=state.def_line,
        use_line=sink_line,
        source_expr=state.source_expr,
    )
    return TaintFlow(
        rule_id=f"{language}-taint-dom-xss",
        language=language,
        category="xss",
        severity="high",
        file=file_path,
        source_line=state.source_line,
        sink_line=sink_line,
        source_var=state.origin_var,
        sink_name=prop_name,
        message=f"Tainted input reaches DOM XSS sink {prop_name}.",
        snippet=_line_snippet(lines, sink_line),
        def_use_edges=(*state.edges, sink_edge),
        path_nodes=(*state.path_nodes, f"{prop_name}@L{sink_line}"),
    )


def _iter_block_statements(
    block_node: Any, *, _depth: int = 0, _tracker: _TaintTracker | None = None
) -> Iterable[Any]:
    if block_node is None:
        return
    if _depth > MAX_AST_DEPTH:
        if _tracker is not None:
            _tracker.depth_truncated = True
        return
    for child in block_node.children:
        if child.type in {"{", "}", ":"} or child.type in _NESTED_FUNCTION_TYPES:
            continue
        if child.type in {
            "if_statement",
            "for_statement",
            "while_statement",
            "try_statement",
            "with_statement",
        }:
            for sub in child.children:
                if sub.type in {
                    "block",
                    "statement_block",
                    "else_clause",
                    "elif_clause",
                    "except_clause",
                }:
                    yield from _iter_block_statements(sub, _depth=_depth + 1, _tracker=_tracker)
                else:
                    yield sub
        else:
            yield child


def _unwrap_if_node(stmt: Any) -> Any | None:
    if stmt.type in {"if_statement", "if_expression"}:
        return stmt
    if (
        stmt.type == "expression_statement"
        and stmt.children
        and stmt.children[0].type == "if_expression"
    ):
        return stmt.children[0]
    return None


def _extract_if_branches(if_node: Any) -> tuple[list[Any], list[list[Any]], bool]:
    """Return ``(header_exprs, branch_stmt_lists, has_else_branch)`` for an if statement."""
    headers: list[Any] = []
    branches: list[list[Any]] = []
    has_else = False

    cond = if_node.child_by_field_name("condition")
    if cond is not None:
        headers.append(cond)
    cons = if_node.child_by_field_name("consequence")
    if cons is not None:
        branches.append(
            list(cons.children) if cons.type in {"block", "statement_block"} else [cons]
        )

    for child in if_node.children:
        ctype = child.type
        if ctype in {"elif_clause"}:
            econd = child.child_by_field_name("condition")
            if econd is not None:
                headers.append(econd)
            eblock = child.child_by_field_name("consequence")
            if eblock is None:
                for sub in child.children:
                    if sub.type in {"block", "statement_block"}:
                        eblock = sub
                        break
            if eblock is not None:
                branches.append(list(eblock.children))
        elif ctype == "else_clause":
            has_else = True
            inner_stmts: list[Any] = []
            for sub in child.children:
                if sub.type in {"else", ":"}:
                    continue
                if sub.type in {"block", "statement_block"}:
                    inner_stmts.extend(sub.children)
                else:
                    inner_stmts.append(sub)
            branches.append(inner_stmts)

    return headers, branches, has_else


def _apply_assignment(
    tainted_vars: dict[str, tuple[_TaintState, ...]],
    targets: Sequence[str],
    rhs: Any,
    is_augmented: bool,
    def_line: int,
    source_bytes: bytes,
    language: str,
    helper_summaries: dict[str, _HelperSummary],
    tracker: _TaintTracker,
) -> None:
    rhs_states = _eval_expr_taint(
        rhs, source_bytes, language, tainted_vars, helper_summaries, tracker=tracker
    )
    rhs_text = _node_text(source_bytes, rhs).strip()[:120]
    for target in targets:
        new_states: list[_TaintState] = []
        if is_augmented and target in tainted_vars:
            new_states.extend(tainted_vars[target])
        for st in rhs_states:
            new_edge = DefUseEdge(
                var_name=target,
                def_line=def_line,
                use_line=def_line,
                source_expr=rhs_text,
            )
            new_states.append(
                _TaintState(
                    source_line=st.source_line,
                    source_expr=st.source_expr,
                    origin_var=st.origin_var,
                    def_line=def_line,
                    edges=(*st.edges, new_edge),
                    path_nodes=(*st.path_nodes, f"{target}@L{def_line}"),
                    sanitized_categories=st.sanitized_categories,
                )
            )
        deduped = _dedupe_states(new_states)
        if deduped:
            tainted_vars[target] = deduped
        else:
            tainted_vars.pop(target, None)


def _build_helper_summary(
    fn_node: Any, source_bytes: bytes, language: str, tracker: _TaintTracker
) -> _HelperSummary | None:
    name_node = fn_node.child_by_field_name("name")
    if name_node is None:
        return None
    fn_name = _node_text(source_bytes, name_node)
    params_node = fn_node.child_by_field_name("parameters")
    param_names = tuple(_collect_param_names(params_node, source_bytes, language))
    if not param_names:
        return None

    body_node = fn_node.child_by_field_name("body")
    if body_node is None:
        return None

    synthetic_tainted: dict[str, tuple[_TaintState, ...]] = {}
    param_idx_map: dict[str, int] = {}
    line_no = fn_node.start_point[0] + 1
    for idx, pname in enumerate(param_names):
        param_idx_map[pname] = idx
        synthetic_tainted[pname] = (
            _TaintState(
                source_line=line_no,
                source_expr=pname,
                origin_var=pname,
                def_line=line_no,
                edges=(),
                path_nodes=(pname,),
            ),
        )

    return_flows: set[tuple[int, frozenset[str]]] = set()
    sink_refs: list[_HelperSinkRef] = []

    def _walk_helper_stmts(
        stmts: Sequence[Any], env: dict[str, tuple[_TaintState, ...]], depth: int
    ) -> dict[str, tuple[_TaintState, ...]]:
        if depth > MAX_AST_DEPTH:
            tracker.depth_truncated = True
            return env
        cur = dict(env)
        for stmt in stmts:
            if stmt.type in {"{", "}", ":"} or stmt.type in _NESTED_FUNCTION_TYPES:
                continue
            if_node = _unwrap_if_node(stmt)
            if if_node is not None:
                _headers, branches, has_else = _extract_if_branches(if_node)
                branch_envs = [
                    _walk_helper_stmts(b_stmts, dict(cur), depth + 1) for b_stmts in branches
                ]
                if not has_else:
                    branch_envs.append(cur)
                cur = _merge_taint_maps(branch_envs)
                continue
            if stmt.type in {
                "for_statement",
                "while_statement",
                "try_statement",
                "with_statement",
            }:
                sub_envs = [dict(cur)]
                for sub in stmt.children:
                    if sub.type in {
                        "block",
                        "statement_block",
                        "else_clause",
                        "except_clause",
                        "finally_clause",
                    }:
                        sub_envs.append(_walk_helper_stmts(sub.children, dict(cur), depth + 1))
                cur = _merge_taint_maps(sub_envs)
                continue

            for targets, rhs, is_aug in _assignment_targets_and_rhs(stmt, source_bytes, language):
                _apply_assignment(
                    cur,
                    targets,
                    rhs,
                    is_aug,
                    stmt.start_point[0] + 1,
                    source_bytes,
                    language,
                    {},
                    tracker,
                )

            if stmt.type in {"return_statement", "expression_statement"}:
                ret_expr = None
                if stmt.type == "return_statement":
                    for ch in stmt.children:
                        if ch.type not in {"return", ";"}:
                            ret_expr = ch
                            break
                elif language == "rust":
                    ret_expr = stmt.children[0] if stmt.children else None
                if ret_expr is not None:
                    for st in _eval_expr_taint(
                        ret_expr, source_bytes, language, cur, {}, tracker=tracker
                    ):
                        if st.origin_var in param_idx_map:
                            return_flows.add((
                                param_idx_map[st.origin_var],
                                st.sanitized_categories,
                            ))

            for call in _collect_calls_in_subtree(stmt, tracker=tracker):
                sink = _extract_sink_from_call(call, source_bytes, language, cur)
                if sink is None:
                    continue
                hit_refs: dict[tuple[int, frozenset[str]], None] = {}
                for arg_node in sink.arg_nodes:
                    states = _eval_expr_taint(
                        arg_node, source_bytes, language, cur, {}, tracker=tracker
                    )
                    for st in _filter_unsanitized(states, sink.category):
                        if st.origin_var in param_idx_map:
                            hit_refs[(param_idx_map[st.origin_var], st.sanitized_categories)] = None
                if hit_refs:
                    sink_line = call.start_point[0] + 1
                    sink_refs.append(
                        _HelperSinkRef(
                            param_refs=tuple(hit_refs.keys()),
                            sink=sink,
                            sink_line=sink_line,
                            snippet=_node_text(source_bytes, call).splitlines()[0].strip(),
                        )
                    )
        return cur

    _walk_helper_stmts(body_node.children, synthetic_tainted, 0)
    return _HelperSummary(
        name=fn_name,
        param_names=param_names,
        return_flows=tuple(sorted(return_flows, key=lambda x: (x[0], sorted(x[1])))),
        sink_refs=tuple(sink_refs),
    )


def _record_call_sinks(
    call: Any,
    tainted_vars: dict[str, tuple[_TaintState, ...]],
    source_bytes: bytes,
    language: str,
    lines: Sequence[str],
    file_path: str,
    helper_summaries: dict[str, _HelperSummary],
    flows: list[TaintFlow],
    seen_flow_keys: set[tuple[str, int, str]],
    tracker: _TaintTracker,
) -> None:
    sink = _extract_sink_from_call(call, source_bytes, language, tainted_vars)
    if sink is not None:
        sink_line = call.start_point[0] + 1
        for arg_node in sink.arg_nodes:
            states = _eval_expr_taint(
                arg_node, source_bytes, language, tainted_vars, helper_summaries, tracker=tracker
            )
            unsanitized = _filter_unsanitized(states, sink.category)
            if not unsanitized:
                continue
            state = unsanitized[0]
            key = (sink.rule_id, sink_line, sink.sink_name)
            if key in seen_flow_keys:
                continue
            seen_flow_keys.add(key)
            sink_edge = DefUseEdge(
                var_name=_node_text(source_bytes, arg_node).strip()[:80],
                def_line=state.def_line,
                use_line=sink_line,
                source_expr=state.source_expr,
            )
            flows.append(
                TaintFlow(
                    rule_id=sink.rule_id,
                    language=language,
                    category=sink.category,
                    severity=sink.severity,
                    file=file_path,
                    source_line=state.source_line,
                    sink_line=sink_line,
                    source_var=state.origin_var,
                    sink_name=sink.sink_name,
                    message=sink.message,
                    snippet=_line_snippet(lines, sink_line),
                    def_use_edges=(*state.edges, sink_edge),
                    path_nodes=(*state.path_nodes, f"{sink.sink_name}@L{sink_line}"),
                )
            )
            break

    callee, positional, keywords = _call_name_and_args(call, source_bytes, language)
    helper = helper_summaries.get(callee.strip())
    if helper is not None and helper.sink_refs:
        call_line = call.start_point[0] + 1
        for ref in helper.sink_refs:
            for p_idx, helper_san in ref.param_refs:
                arg_node = (
                    positional[p_idx]
                    if p_idx < len(positional)
                    else keywords.get(helper.param_names[p_idx])
                )
                if arg_node is None:
                    continue
                states = _eval_expr_taint(
                    arg_node,
                    source_bytes,
                    language,
                    tainted_vars,
                    helper_summaries,
                    tracker=tracker,
                )
                matching = [
                    st
                    for st in states
                    if ref.sink.category not in (st.sanitized_categories | helper_san)
                ]
                if not matching:
                    continue
                state = matching[0]
                key = (ref.sink.rule_id, ref.sink_line, ref.sink.sink_name)
                if key in seen_flow_keys:
                    continue
                seen_flow_keys.add(key)
                hop_edge = DefUseEdge(
                    var_name=helper.param_names[p_idx],
                    def_line=state.def_line,
                    use_line=call_line,
                    source_expr=f"{helper.name}(...)",
                )
                sink_edge = DefUseEdge(
                    var_name=helper.param_names[p_idx],
                    def_line=call_line,
                    use_line=ref.sink_line,
                    source_expr=ref.snippet[:80],
                )
                flows.append(
                    TaintFlow(
                        rule_id=ref.sink.rule_id,
                        language=language,
                        category=ref.sink.category,
                        severity=ref.sink.severity,
                        file=file_path,
                        source_line=state.source_line,
                        sink_line=ref.sink_line,
                        source_var=state.origin_var,
                        sink_name=ref.sink.sink_name,
                        message=ref.sink.message,
                        snippet=_line_snippet(lines, ref.sink_line),
                        def_use_edges=(*state.edges, hop_edge, sink_edge),
                        path_nodes=(
                            *state.path_nodes,
                            f"{helper.name}@L{call_line}",
                            f"{ref.sink.sink_name}@L{ref.sink_line}",
                        ),
                    )
                )
                break


def _analyze_scope_statements(
    statements: Iterable[Any],
    *,
    initial_tainted: dict[str, tuple[_TaintState, ...]],
    source_bytes: bytes,
    language: str,
    lines: Sequence[str],
    file_path: str,
    helper_summaries: dict[str, _HelperSummary],
    tracker: _TaintTracker | None = None,
) -> list[TaintFlow]:
    active_tracker = tracker if tracker is not None else _TaintTracker()
    flows: list[TaintFlow] = []
    seen_flow_keys: set[tuple[str, int, str]] = set()

    def _walk(
        stmts: Iterable[Any], env: dict[str, tuple[_TaintState, ...]], depth: int
    ) -> dict[str, tuple[_TaintState, ...]]:
        if depth > MAX_AST_DEPTH:
            active_tracker.depth_truncated = True
            return env
        tainted_vars = dict(env)
        for stmt in stmts:
            if stmt.type in {"{", "}", ":"} or stmt.type in _NESTED_FUNCTION_TYPES:
                continue
            if_node = _unwrap_if_node(stmt)
            if if_node is not None:
                headers, branches, has_else = _extract_if_branches(if_node)
                for h_node in headers:
                    for call in _collect_calls_in_subtree(h_node, tracker=active_tracker):
                        _record_call_sinks(
                            call,
                            tainted_vars,
                            source_bytes,
                            language,
                            lines,
                            file_path,
                            helper_summaries,
                            flows,
                            seen_flow_keys,
                            active_tracker,
                        )
                branch_envs = [
                    _walk(b_stmts, dict(tainted_vars), depth + 1) for b_stmts in branches
                ]
                if not has_else:
                    branch_envs.append(tainted_vars)
                tainted_vars = _merge_taint_maps(branch_envs)
                continue

            if stmt.type in {
                "for_statement",
                "while_statement",
                "try_statement",
                "with_statement",
            }:
                sub_envs = [dict(tainted_vars)]
                for sub in stmt.children:
                    if sub.type in {
                        "block",
                        "statement_block",
                        "else_clause",
                        "except_clause",
                        "finally_clause",
                    }:
                        sub_envs.append(_walk(sub.children, dict(tainted_vars), depth + 1))
                    elif sub.type not in {"for", "while", "try", "with", "in", "(", ")", ":"}:
                        for call in _collect_calls_in_subtree(sub, tracker=active_tracker):
                            _record_call_sinks(
                                call,
                                tainted_vars,
                                source_bytes,
                                language,
                                lines,
                                file_path,
                                helper_summaries,
                                flows,
                                seen_flow_keys,
                                active_tracker,
                            )
                tainted_vars = _merge_taint_maps(sub_envs)
                continue

            for targets, rhs, is_aug in _assignment_targets_and_rhs(stmt, source_bytes, language):
                _apply_assignment(
                    tainted_vars,
                    targets,
                    rhs,
                    is_aug,
                    stmt.start_point[0] + 1,
                    source_bytes,
                    language,
                    helper_summaries,
                    active_tracker,
                )

            dom_flow = _check_dom_xss_assignment(
                stmt,
                source_bytes,
                language,
                tainted_vars,
                helper_summaries,
                lines,
                file_path,
                active_tracker,
            )
            if dom_flow is not None:
                key = (dom_flow.rule_id, dom_flow.sink_line, dom_flow.sink_name)
                if key not in seen_flow_keys:
                    seen_flow_keys.add(key)
                    flows.append(dom_flow)

            for call in _collect_calls_in_subtree(stmt, tracker=active_tracker):
                _record_call_sinks(
                    call,
                    tainted_vars,
                    source_bytes,
                    language,
                    lines,
                    file_path,
                    helper_summaries,
                    flows,
                    seen_flow_keys,
                    active_tracker,
                )
        return tainted_vars

    _walk(statements, initial_tainted, 0)
    return flows
