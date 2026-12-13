"""Stdlib-only JS/TS global-receiver, strict-mode, and tri-state static-key helpers.

Extracted from ``lsp_rename_spans.py`` to keep both modules concise and acyclic.
"""

from __future__ import annotations

from typing import Any, Literal

KeyState = Literal["decoded", "static_undecodable", "dynamic"]

_TS_GLOBAL_RECEIVERS = frozenset({"globalThis", "window", "self", "global", "exports", "module"})
_JS_TS_KEYWORDS = frozenset(
    "await break case catch class const continue debugger default delete do else enum export "
    "extends false finally for function if import in instanceof let new null return static "
    "super switch this throw true try typeof var void while with yield implements interface "
    "package private protected public".split()
)
_JS_TS_RESTRICTED_BINDING_NAMES = frozenset({"arguments", "eval"})
_JS_STRICT_CLASS_NODES = frozenset("class_declaration class class_body class_static_block".split())
_JS_NON_ARROW_FUNCTION_NODES = frozenset(
    "function_declaration generator_function_declaration function_expression "
    "generator_function method_definition".split()
)
_JS_FUNCTION_BODY_NODES = _JS_NON_ARROW_FUNCTION_NODES | {"arrow_function"}

_JS_SIMPLE_ESCAPE_CODES = dict(zip("nrtbfv'\"\\", (10, 13, 9, 8, 12, 11, 39, 34, 92), strict=True))
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS = frozenset("01234567")
_JS_CONSTANT_IDENTIFIERS = frozenset({"undefined", "NaN", "Infinity"})
_DYNAMIC_JS_EXPR_TYPES = frozenset(
    "call_expression new_expression member_expression subscript_expression "
    "await_expression yield_expression this super assignment_expression "
    "augmented_assignment_expression update_expression".split()
)
_UNWRAP_EXHAUSTED = object()


def _ts_unwrap_expr(node: Any, *, include_member_object: bool = False) -> Any:
    for _ in range(33):
        if node is None:
            return None
        nt = str(getattr(node, "type", ""))
        named = list(getattr(node, "named_children", ()))
        if nt in {"parenthesized_expression", "non_null_expression"}:
            node = named[0] if named else None
        elif nt in {"as_expression", "satisfies_expression"}:
            expr = node.child_by_field_name("expression")
            node = expr if expr is not None else (named[0] if named else None)
        elif nt == "type_assertion":
            val = node.child_by_field_name("value")
            node = val if val is not None else (named[-1] if len(named) >= 2 else None)
        elif include_member_object and nt in {"member_expression", "subscript_expression"}:
            node = node.child_by_field_name("object")
        else:
            return node
    return _UNWRAP_EXHAUSTED


def classify_ts_global_receiver(
    node: Any, source_bytes: bytes
) -> Literal["global", "exhausted", "other"]:
    leaf = _ts_unwrap_expr(node, include_member_object=True)
    if leaf is _UNWRAP_EXHAUSTED:
        return "exhausted"
    if leaf is None or leaf.child_count != 0:
        return "other"
    try:
        name = source_bytes[leaf.start_byte : leaf.end_byte].decode("utf-8")
    except UnicodeDecodeError:
        return "other"
    return "global" if name in _TS_GLOBAL_RECEIVERS else "other"


def _ts_is_global_receiver(node: Any, source_bytes: bytes) -> bool:
    return classify_ts_global_receiver(node, source_bytes) in {"global", "exhausted"}


def _ts_is_global_member(parent: Any, source_bytes: bytes) -> bool:
    return str(getattr(parent, "type", "")) == "member_expression" and classify_ts_global_receiver(
        parent.child_by_field_name("object"), source_bytes
    ) in {"global", "exhausted"}


def _append_cp_utf16(units: list[int], cp: int) -> None:
    if cp <= 0xFFFF:
        units.append(cp)
    else:
        u = cp - 0x10000
        units.extend((0xD800 + (u >> 10), 0xDC00 + (u & 0x3FF)))


def _parse_hex(s: str) -> int | None:
    return int(s, 16) if s and all(c in _HEX_DIGITS for c in s) else None


def _decode_js_raw_to_utf16_units(raw: str, *, strict: bool) -> list[int] | None:
    units: list[int] = []
    i, n = 0, len(raw)
    while i < n:
        bs_idx = raw.find("\\", i)
        plain_end = n if bs_idx == -1 else bs_idx
        if plain_end > i:
            enc = raw[i:plain_end].encode("utf-16-le")
            units.extend(int.from_bytes(enc[k : k + 2], "little") for k in range(0, len(enc), 2))
            i = plain_end
            continue
        if i + 1 >= n:
            return None
        nxt = raw[i + 1]
        if nxt in "\r\n\u2028\u2029":
            i += 3 if raw[i + 1 : i + 3] == "\r\n" else 2
        elif nxt in _JS_SIMPLE_ESCAPE_CODES:
            units.append(_JS_SIMPLE_ESCAPE_CODES[nxt])
            i += 2
        elif nxt == "x":
            if i + 4 > n or (cp := _parse_hex(raw[i + 2 : i + 4])) is None:
                return None
            units.append(cp)
            i += 4
        elif nxt == "u":
            if i + 2 < n and raw[i + 2] == "{":
                close = raw.find("}", i + 3)
                if close == -1 or (cp := _parse_hex(raw[i + 3 : close])) is None or cp > 0x10FFFF:
                    return None
                _append_cp_utf16(units, cp)
                i = close + 1
            elif i + 6 <= n and (cp := _parse_hex(raw[i + 2 : i + 6])) is not None:
                units.append(cp)
                i += 6
            else:
                return None
        elif "0" <= nxt <= "9":
            if strict:
                if nxt != "0" or (i + 2 < n and "0" <= raw[i + 2] <= "9"):
                    return None
                units.append(0)
                i += 2
            elif nxt in "89":
                units.append(ord(nxt))
                i += 2
            else:
                max_end, j = min(n, i + (4 if nxt <= "3" else 3)), i + 2
                while j < max_end and raw[j] in _OCT_DIGITS:
                    j += 1
                units.append(int(raw[i + 1 : j], 8))
                i = j
        else:
            _append_cp_utf16(units, ord(nxt))
            i += 2
    return units


def _decode_js_slice_utf16(
    source_bytes: bytes, start_byte: int, end_byte: int, *, strict: bool
) -> list[int] | None:
    try:
        return _decode_js_raw_to_utf16_units(
            source_bytes[start_byte:end_byte].decode("utf-8"), strict=strict
        )
    except UnicodeDecodeError:
        return None


def _compose_utf16_code_units(units: list[int]) -> str | None:
    chars: list[str] = []
    i, n = 0, len(units)
    while i < n:
        u = units[i]
        if not (0xD800 <= u <= 0xDFFF):
            chars.append(chr(u))
            i += 1
        elif u <= 0xDBFF and i + 1 < n and 0xDC00 <= units[i + 1] <= 0xDFFF:
            chars.append(chr(0x10000 + ((u - 0xD800) << 10) + (units[i + 1] - 0xDC00)))
            i += 2
        else:
            return None
    return "".join(chars)


def _ts_eval_js_key_units(
    node: Any, source_bytes: bytes, *, strict: bool, depth: int = 0
) -> tuple[KeyState, list[int] | None]:
    if node is None or depth > 16:
        return ("static_undecodable", None)
    unwrapped = _ts_unwrap_expr(node)
    if (
        unwrapped is _UNWRAP_EXHAUSTED
        or unwrapped is None
        or getattr(unwrapped, "has_error", False)
    ):
        return ("static_undecodable", None)

    nt = str(getattr(unwrapped, "type", ""))
    children = list(getattr(unwrapped, "children", ()))

    if nt == "string":
        if len(children) < 2 or children[0].type != children[-1].type:
            return ("static_undecodable", None)
        if str(children[0].type) not in {'"', "'"}:
            return ("static_undecodable", None)
        units = _decode_js_slice_utf16(
            source_bytes, children[0].end_byte, children[-1].start_byte, strict=strict
        )
        return ("static_undecodable", None) if units is None else ("decoded", units)

    if nt == "template_string":
        if len(children) < 2 or str(children[0].type) != "`" or str(children[-1].type) != "`":
            return ("static_undecodable", None)
        units = []
        seg_start = children[0].end_byte
        saw_dynamic = False
        saw_static_undecodable = False
        for child in children[1:-1]:
            if getattr(child, "has_error", False):
                return ("static_undecodable", None)
            ct = str(getattr(child, "type", ""))
            if ct == "template_substitution":
                seg = _decode_js_slice_utf16(source_bytes, seg_start, child.start_byte, strict=True)
                named = list(getattr(child, "named_children", ()))
                if seg is None or len(named) != 1:
                    return ("static_undecodable", None)
                sub_state, sub_units = _ts_eval_js_key_units(
                    named[0], source_bytes, strict=strict, depth=depth + 1
                )
                if sub_state == "dynamic":
                    saw_dynamic = True
                elif sub_state == "static_undecodable" or sub_units is None:
                    saw_static_undecodable = True
                elif not saw_dynamic and not saw_static_undecodable:
                    units.extend((*seg, *sub_units))
                seg_start = child.end_byte
            elif ct not in {"string_fragment", "escape_sequence"}:
                return ("static_undecodable", None)
        tail = _decode_js_slice_utf16(source_bytes, seg_start, children[-1].start_byte, strict=True)
        if tail is None:
            return ("static_undecodable", None)
        if saw_dynamic:
            return ("dynamic", None)
        if saw_static_undecodable:
            return ("static_undecodable", None)
        return ("decoded", [*units, *tail])

    if nt == "binary_expression":
        left_state, left_units = _ts_eval_js_key_units(
            unwrapped.child_by_field_name("left"), source_bytes, strict=strict, depth=depth + 1
        )
        right_state, right_units = _ts_eval_js_key_units(
            unwrapped.child_by_field_name("right"), source_bytes, strict=strict, depth=depth + 1
        )
        if left_state == "dynamic" or right_state == "dynamic":
            return ("dynamic", None)
        op = unwrapped.child_by_field_name("operator")
        if (
            op is not None
            and source_bytes[op.start_byte : op.end_byte] == b"+"
            and left_state == "decoded"
            and right_state == "decoded"
            and left_units is not None
            and right_units is not None
        ):
            return ("decoded", [*left_units, *right_units])
        return ("static_undecodable", None)

    if nt == "unary_expression":
        arg = unwrapped.child_by_field_name("argument")
        if arg is None:
            named = list(getattr(unwrapped, "named_children", ()))
            arg = named[0] if named else None
        arg_state, _ = _ts_eval_js_key_units(arg, source_bytes, strict=strict, depth=depth + 1)
        return ("dynamic", None) if arg_state == "dynamic" else ("static_undecodable", None)

    if nt in {"ternary_expression", "conditional_expression"}:
        for fld in ("condition", "consequence", "alternative"):
            sub_state, _ = _ts_eval_js_key_units(
                unwrapped.child_by_field_name(fld), source_bytes, strict=strict, depth=depth + 1
            )
            if sub_state == "dynamic":
                return ("dynamic", None)
        return ("static_undecodable", None)

    if nt == "identifier":
        try:
            ident = source_bytes[unwrapped.start_byte : unwrapped.end_byte].decode("utf-8")
        except UnicodeDecodeError:
            return ("static_undecodable", None)
        return (
            ("static_undecodable", None) if ident in _JS_CONSTANT_IDENTIFIERS else ("dynamic", None)
        )

    if nt in _DYNAMIC_JS_EXPR_TYPES:
        return ("dynamic", None)

    return ("static_undecodable", None)


def eval_ts_js_global_key(
    node: Any, source_bytes: bytes, *, strict: bool = False
) -> tuple[KeyState, str | None]:
    """Evaluate a JS/TS computed global subscript key into a tri-state classification."""
    state, units = _ts_eval_js_key_units(node, source_bytes, strict=strict, depth=0)
    if state == "decoded" and units is not None:
        composed = _compose_utf16_code_units(units)
        if composed is None:
            return ("static_undecodable", None)
        return ("decoded", composed)
    return (state, None)


def _ts_js_body_has_use_strict(stmts: Any, source_bytes: bytes) -> bool:
    for stmt in stmts:
        st = str(getattr(stmt, "type", ""))
        if st in {"comment", "hash_bang_line"}:
            continue
        if st != "expression_statement":
            break
        named = list(getattr(stmt, "named_children", ()))
        if len(named) != 1 or str(getattr(named[0], "type", "")) != "string":
            break
        raw = source_bytes[named[0].start_byte : named[0].end_byte]
        if raw in (b'"use strict"', b"'use strict'"):
            return True
    return False


def _ts_js_file_is_es_module(root_node: Any) -> bool:
    return any(
        str(getattr(ch, "type", "")) in {"import_statement", "export_statement"}
        for ch in getattr(root_node, "children", ())
    )


def _ts_js_node_is_strict(
    node: Any, root_node: Any, source_bytes: bytes, *, always_strict: bool = False
) -> bool:
    if (
        always_strict
        or _ts_js_file_is_es_module(root_node)
        or _ts_js_body_has_use_strict(getattr(root_node, "named_children", ()), source_bytes)
    ):
        return True
    cur = node
    while cur is not None and cur != root_node:
        ct = str(getattr(cur, "type", ""))
        if ct in _JS_STRICT_CLASS_NODES:
            return True
        if ct in _JS_FUNCTION_BODY_NODES:
            body = cur.child_by_field_name("body")
            if getattr(body, "type", "") == "statement_block" and _ts_js_body_has_use_strict(
                body.named_children, source_bytes
            ):
                return True
        cur = getattr(cur, "parent", None)
    return False


def _ts_js_node_in_non_arrow_function(node: Any) -> bool:
    cur = getattr(node, "parent", None)
    while cur is not None:
        if str(getattr(cur, "type", "")) in _JS_NON_ARROW_FUNCTION_NODES:
            return True
        cur = getattr(cur, "parent", None)
    return False
