"""Parser- and tokenizer-verified symbol identifier spans for native LSP rename.

Replaces raw substring scanning (`_symbol_columns`) so string literals, comments,
and unrelated syntactic positions are never rewritten, and unparsed/syntax-broken
files fail closed (`None`) instead of producing partial or heuristic edits.
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli.lsp_rename_python import (
    _PYTHON_SUFFIXES,
    ConfinedDocument,
    _collect_python_spans,
    _is_confined_path,
    _merge_sorted_spans,
    _utf8_byte_col_to_cp,
    plan_python_workspace_rename,
)
from tensor_grep.io.confined import read_confined, validate_confined_path

MAX_RENAME_FILE_BYTES = 2 * 1024 * 1024
MAX_RENAME_TOTAL_BYTES = 32 * 1024 * 1024

_TS_BINDING_NODE_TYPES = frozenset({"identifier", "type_identifier", "constant", "name"})
_TS_MEMBER_NODE_TYPES = frozenset({"property_identifier", "field_identifier"})
_TS_AMBIGUOUS_SHORTHAND_NODE_TYPES = frozenset(
    "shorthand_property_identifier shorthand_property_identifier_pattern "
    "shorthand_field_initializer shorthand_field_identifier".split()
)
_TS_AMBIGUOUS_PARENT_TYPES = frozenset(
    "import_specifier export_specifier namespace_import scoped_identifier "
    "qualified_identifier use_declaration labeled_statement goto_statement "
    "break_statement continue_statement with_statement qualified_name "
    "namespace_use_clause namespace_use_declaration namespace_aliasing_clause "
    "scoped_call_expression class_constant_access_expression import_clause".split()
)
_TS_GLOBAL_RECEIVERS = frozenset({"globalThis", "window", "self", "global", "exports", "module"})
_JS_TS_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
_JS_TS_KEYWORDS = frozenset(
    "await break case catch class const continue debugger default delete do else enum export "
    "extends false finally for function if import in instanceof let new null return static "
    "super switch this throw true try typeof var void while with yield implements interface "
    "package private protected public".split()
)
_JS_TS_RESTRICTED_BINDING_NAMES = frozenset({"arguments", "eval"})
_JS_TS_ALWAYS_STRICT_SUFFIXES = frozenset({".mjs", ".ts", ".tsx", ".mts", ".cts"})
_JS_STRICT_CLASS_NODES = frozenset("class_declaration class class_body class_static_block".split())
_JS_NON_ARROW_FUNCTION_NODES = frozenset(
    "function_declaration generator_function_declaration function_expression "
    "generator_function method_definition".split()
)
_JS_FUNCTION_BODY_NODES = _JS_NON_ARROW_FUNCTION_NODES | {"arrow_function"}
_TS_KW_RAW = """
.rs: as async await break const continue crate dyn else enum extern false fn for gen if impl in let loop
match mod move mut pub ref return self Self static struct super trait true type unsafe use where
while abstract become box do final macro override priv try typeof unsized virtual yield
.go: break case chan const continue default defer else fallthrough for func go goto if import
interface map package range return select struct switch type var
.php .phtml: abstract and array as break callable case catch class clone const continue declare
default do echo else elseif empty enddeclare endfor endforeach endif endswitch endwhile enum eval
exit extends final finally fn for foreach function global goto if implements include include_once
instanceof insteadof interface isset list match namespace new or print private protected public
readonly require require_once return static switch throw trait try unset use var while xor yield
.java: abstract assert boolean break byte case catch char class const continue default do double
else enum extends final finally float for goto if implements import instanceof int interface long
native new package private protected public return short static strictfp super switch synchronized
this throw throws transient try void volatile while true false null
.c .h .cpp .cc .cxx .hpp .hh .hxx: alignas alignof and and_eq asm auto bitand bitor bool break case
catch char char8_t char16_t char32_t class compl concept const consteval constexpr constinit
const_cast continue co_await co_return co_yield decltype default delete do double dynamic_cast else
enum explicit export extern false float for friend goto if inline int long mutable namespace new
noexcept not not_eq nullptr operator or or_eq private protected public register reinterpret_cast
requires return short signed sizeof static static_assert static_cast struct switch template this
thread_local throw true try typedef typeid typename union unsigned using virtual void volatile
wchar_t while xor xor_eq
.cs: abstract as base bool break byte case catch char checked class const continue decimal default
delegate do double else enum event explicit extern false finally fixed float for foreach goto if
implicit in int interface internal is lock long namespace new null object operator out override params
private protected public readonly ref return sbyte sealed short sizeof stackalloc static string
struct switch this throw true try typeof uint ulong unchecked unsafe ushort using virtual void
volatile while
.rb: BEGIN END __ENCODING__ __END__ __FILE__ __LINE__ alias and begin break case class def defined?
do else elsif end ensure false for if in module next nil not or redo rescue retry return self super
then true undef unless until when while yield
.kt .kts: as break class continue do else false for fun if in interface is null object package return
super this throw true try typealias typeof val var when while
.swift: associatedtype class deinit enum extension fileprivate func import init inout internal let
open operator private precedencegroup protocol public rethrows static struct subscript typealias var
break case continue default defer do else fallthrough for guard if in repeat return switch where
while as Any catch false is nil self Self super throw throws true try
"""


def _build_ts_keywords_by_suffix() -> dict[str, frozenset[str]]:
    buckets, cur = {}, set()
    for line in _TS_KW_RAW.strip().splitlines():
        if ":" in line:
            exts, words = line.split(":", 1)
            cur = set(words.split())
            for ext in exts.split():
                buckets[ext] = cur
        else:
            cur.update(line.split())
    return {ext: frozenset(words) for ext, words in buckets.items()}


_TS_KEYWORDS_BY_SUFFIX = _build_ts_keywords_by_suffix()
_TS_DECL_NAME_PARENTS = frozenset(
    "function_declaration generator_function_declaration function_expression class_declaration "
    "type_alias_declaration interface_declaration enum_declaration function_item struct_item "
    "enum_item trait_item type_item const_item static_item var_spec const_spec type_spec "
    "parameter_declaration variadic_parameter_declaration method_declaration function_definition "
    "const_element simple_parameter variadic_parameter local_function_statement "
    "formal_parameter spread_parameter catch_formal_parameter enhanced_for_statement "
    "for_each_statement struct_specifier enum_specifier union_specifier class_specifier "
    "namespace_definition enumerator preproc_def preproc_function_def alias_declaration "
    "optional_type_parameter_declaration const_parameter".split()
)
_TS_DECL_DECLARATOR_PARENTS = frozenset(
    "function_declarator parameter_declaration optional_parameter_declaration "
    "variadic_parameter_declaration init_declarator declaration field_declaration "
    "type_definition for_range_loop".split()
)
_TS_DECLARATOR_WRAPPERS = frozenset(
    "pointer_declarator reference_declarator array_declarator parenthesized_declarator "
    "attributed_declarator structured_binding_declarator".split()
)
_TS_PARAM_PAT_PARENTS = frozenset(
    "required_parameter optional_parameter parameter let_declaration for_expression "
    "let_condition match_arm".split()
)
_TS_PATTERN_CONTAINERS = frozenset(
    "rest_pattern array_pattern object_pattern tuple_struct_pattern tuple_pattern "
    "match_pattern".split()
)
_TS_USE_NODES = frozenset({"use_list", "scoped_use_list", "use_as_clause"})
_TS_MEMBER_PARENTS = frozenset(
    "method_invocation member_access_expression member_call_expression "
    "nullsafe_member_call_expression nullsafe_member_access_expression argument".split()
)
_TS_JSX_TAG_PARENTS = frozenset(
    "jsx_opening_element jsx_closing_element jsx_self_closing_element".split()
)
_TS_SAFE_REF_PARENTS = frozenset(
    "arguments argument_list expression_statement return_statement yield_expression "
    "await_expression throw_statement parenthesized_expression unary_expression "
    "binary_expression logical_expression conditional_expression ternary_expression "
    "array array_initializer tuple_expression sequence_expression spread_element "
    "template_substitution interpolation embedded_expression subscript_expression "
    "index_expression type_annotation type_arguments extends_clause implements_clause "
    "superclass super_interfaces type_bound constraint default_type type_constraint "
    "trait_bounds block".split()
)
_TS_SAFE_REF_BY_FIELD: dict[str, str] = {
    "call_expression": "function",
    "function_call_expression": "function",
    "invocation_expression": "function",
    "new_expression": "constructor",
    "object_creation_expression": "type",
    "variable_declarator": "value",
    "init_declarator": "value",
    "let_declaration": "value",
    "pair": "value",
    "field_initializer": "value",
    "assignment_expression": "right",
    "augmented_assignment_expression": "right",
    "assignment_pattern": "right",
    "member_expression": "object",
    "field_expression": "value",
    "selector_expression": "operand",
    "field_access": "object",
    "member_access_expression": "expression",
    "arrow_function": "body",
    "closure_expression": "body",
    "if_statement": "condition",
    "while_statement": "condition",
    "for_in_statement": "right",
    "for_expression": "value",
    "for_range_loop": "right",
    "cast_expression": "value",
    "generic_type": "type",
    "pointer_expression": "argument",
    "reference_expression": "value",
}
_TS_NODE_TYPES = _TS_BINDING_NODE_TYPES | _TS_MEMBER_NODE_TYPES | _TS_AMBIGUOUS_SHORTHAND_NODE_TYPES
_TS_UNICODE_ESC_RE = re.compile(r"\\u\{([0-9A-Fa-f]+)\}|\\u+([0-9A-Fa-f]{4})|\\U([0-9A-Fa-f]{8})")
_TS_INTERPOLATION_ANCESTORS = frozenset(
    "template_substitution interpolation embedded_expression".split()
)
_TS_NON_CODE_ANCESTORS = frozenset(
    "comment line_comment block_comment string string_literal raw_string_literal "
    "template_string interpreted_string_literal char_literal".split()
)


def doc_key(path: Path | str) -> str:
    """Return a canonical lookup key for *path* (case-normalized on Windows)."""
    return os.path.normcase(str(path))


@dataclass(frozen=True)
class NativeRenamePlan:
    """Verified native rename documents and per-file ``line -> [(start_cp, end_cp)]`` spans."""

    docs_by_resolved: dict[str, ConfinedDocument]
    spans_by_file: dict[str, dict[int, list[tuple[int, int]]]]


def _rebase_confined_candidate(
    raw_path: str | Path,
    root_resolved: Path,
    workspace_root: Path | None = None,
) -> Path | None:
    """Rebase *raw_path* lexically beneath *root_resolved* without resolving links/junctions."""
    raw = Path(raw_path)
    if ".." in raw.parts:
        return None
    if not raw.is_absolute():
        rel_parts = tuple(part for part in raw.parts if part not in ("", "."))
        return root_resolved.joinpath(*rel_parts) if rel_parts else None

    abs_raw = Path(os.path.normpath(str(raw)))
    if ".." in abs_raw.parts:
        return None
    bases: list[Path] = [root_resolved]
    if workspace_root is not None:
        ws_abs = Path(os.path.normpath(os.path.abspath(workspace_root)))
        if ws_abs != root_resolved:
            bases.append(ws_abs)
    raw_parts = abs_raw.parts
    for base in bases:
        base_parts = base.parts
        if len(raw_parts) <= len(base_parts):
            continue
        if os.name == "nt":
            prefix = all(
                os.path.normcase(a) == os.path.normcase(b)
                for a, b in zip(raw_parts[: len(base_parts)], base_parts, strict=True)
            )
        else:
            prefix = raw_parts[: len(base_parts)] == base_parts
        if prefix:
            return root_resolved.joinpath(*raw_parts[len(base_parts) :])
    return None


def _read_confined_file_text_with_raw_size(
    raw_path: str | Path,
    root_resolved: Path,
    *,
    max_bytes: int | None = None,
    workspace_root: Path | None = None,
) -> tuple[Path, str, int] | None:
    """Read *raw_path* via canonical no-follow confinement, returning ``(path, text, raw_bytes)``."""
    byte_limit = MAX_RENAME_FILE_BYTES if max_bytes is None else max_bytes
    if byte_limit < 0:
        return None
    try:
        root = root_resolved.resolve()
        candidate = _rebase_confined_candidate(raw_path, root, workspace_root=workspace_root)
        if candidate is None:
            return None
        raw_bytes = read_confined(root, candidate, byte_limit)
        if len(raw_bytes) > byte_limit:
            return None
        text = raw_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, RuntimeError, UnicodeDecodeError, ValueError):
        return None
    return (candidate, text, len(raw_bytes))


def read_confined_file_text(
    raw_path: str | Path, root_resolved: Path, *, max_bytes: int | None = None
) -> tuple[Path, str] | None:
    """Open *raw_path* once without symlink following, enforcing confinement and byte caps."""
    res = _read_confined_file_text_with_raw_size(raw_path, root_resolved, max_bytes=max_bytes)
    return None if res is None else (res[0], res[1])


def read_confined_document(
    raw_path: str | Path,
    root_resolved: Path,
    *,
    max_bytes: int | None = None,
    workspace_root: Path | None = None,
) -> ConfinedDocument | None:
    """Open *raw_path* once without symlink following, returning a confined document snapshot."""
    res = _read_confined_file_text_with_raw_size(
        raw_path, root_resolved, max_bytes=max_bytes, workspace_root=workspace_root
    )
    if res is None:
        return None
    opened, text, raw_size = res
    return ConfinedDocument(
        resolved_path=opened, uri=opened.as_uri(), text=text, raw_bytes=raw_size
    )


def _is_definition_entry(entry: dict[str, Any]) -> bool:
    kind = str(entry.get("kind", "")).lower()
    return kind not in {"reference", "call", "string-reference"}


def _spec_for_path_ensured(file_path: str) -> lang_registry.LanguageSpec | None:
    if not lang_registry.LANGUAGE_REGISTRY:
        from tensor_grep.cli import repo_map as _repo_map  # noqa: F401
    return lang_registry.spec_for_path(file_path)


def _ts_inside_non_code(node: Any) -> bool:
    cur: Any = node
    while cur is not None:
        cur_type = str(getattr(cur, "type", ""))
        if cur_type in _TS_INTERPOLATION_ANCESTORS:
            return False
        if cur_type in _TS_NON_CODE_ANCESTORS:
            return True
        cur = getattr(cur, "parent", None)
    return False


@dataclass(frozen=True)
class _TreeSitterClassification:
    binding_spans: dict[int, list[tuple[int, int]]]
    member_spans: dict[int, list[tuple[int, int]]]
    ambiguous: bool
    declaration_count: int = 0


def _ts_is_member_node(node: Any, parent: Any, parent_type: str) -> bool:
    if str(node.type) in _TS_MEMBER_NODE_TYPES:
        return True
    if parent is None:
        return False
    if parent_type in {"variable_name", "jsx_namespace_name"}:
        return True
    if parent_type == "field_access":
        return bool(parent.child_by_field_name("field") == node)
    if parent_type == "method_invocation" and parent.child_by_field_name("object") is None:
        return False
    return parent_type in _TS_MEMBER_PARENTS and bool(parent.child_by_field_name("name") == node)


_JS_SIMPLE_ESCAPE_CODES = dict(zip("nrtbfv'\"\\", (10, 13, 9, 8, 12, 11, 39, 34, 92), strict=True))
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_OCT_DIGITS = frozenset("01234567")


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
    return None


def _ts_is_global_receiver(node: Any, source_bytes: bytes) -> bool:
    leaf = _ts_unwrap_expr(node, include_member_object=True)
    if leaf is None or leaf.child_count != 0:
        return False
    try:
        name = source_bytes[leaf.start_byte : leaf.end_byte].decode("utf-8")
    except UnicodeDecodeError:
        return False
    return name in _TS_GLOBAL_RECEIVERS


def _ts_is_global_member(parent: Any, source_bytes: bytes) -> bool:
    return str(getattr(parent, "type", "")) == "member_expression" and _ts_is_global_receiver(
        parent.child_by_field_name("object"), source_bytes
    )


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


def _ts_plus_operands(node: Any, source_bytes: bytes) -> tuple[Any, Any] | None:
    op = node.child_by_field_name("operator")
    if op is None or source_bytes[op.start_byte : op.end_byte] != b"+":
        return None
    return (node.child_by_field_name("left"), node.child_by_field_name("right"))


def _ts_static_js_code_units(
    node: Any, source_bytes: bytes, *, strict: bool, depth: int = 0
) -> list[int] | None:
    if depth > 16 or (node := _ts_unwrap_expr(node)) is None or getattr(node, "has_error", False):
        return None
    nt, children = str(getattr(node, "type", "")), list(getattr(node, "children", ()))
    if nt == "string":
        if len(children) < 2 or children[0].type != children[-1].type:
            return None
        q = str(children[0].type)
        if q not in {'"', "'"}:
            return None
        return _decode_js_slice_utf16(
            source_bytes, children[0].end_byte, children[-1].start_byte, strict=strict
        )
    if nt == "template_string":
        if len(children) < 2 or str(children[0].type) != "`" or str(children[-1].type) != "`":
            return None
        units: list[int] = []
        seg_start = children[0].end_byte
        for child in children[1:-1]:
            ct = str(child.type)
            if ct == "template_substitution":
                seg = _decode_js_slice_utf16(source_bytes, seg_start, child.start_byte, strict=True)
                named = list(getattr(child, "named_children", ()))
                sub = (
                    _ts_static_js_code_units(named[0], source_bytes, strict=strict, depth=depth + 1)
                    if seg is not None and len(named) == 1
                    else None
                )
                if seg is None or sub is None:
                    return None
                units.extend((*seg, *sub))
                seg_start = child.end_byte
            elif ct not in {"string_fragment", "escape_sequence"}:
                return None
        tail = _decode_js_slice_utf16(source_bytes, seg_start, children[-1].start_byte, strict=True)
        return None if tail is None else [*units, *tail]
    if nt == "binary_expression" and (ops := _ts_plus_operands(node, source_bytes)) is not None:
        left = _ts_static_js_code_units(ops[0], source_bytes, strict=strict, depth=depth + 1)
        if left is None:
            return None
        right = _ts_static_js_code_units(ops[1], source_bytes, strict=strict, depth=depth + 1)
        return None if right is None else [*left, *right]
    return None


def _ts_static_js_string(
    node: Any, source_bytes: bytes, *, strict: bool = False, depth: int = 0
) -> str | None:
    units = _ts_static_js_code_units(node, source_bytes, strict=strict, depth=depth)
    return None if units is None else _compose_utf16_code_units(units)


def _ts_is_static_like_js_key(node: Any, source_bytes: bytes, depth: int = 0) -> bool:
    if depth > 16 or (node := _ts_unwrap_expr(node)) is None:
        return False
    nt = str(getattr(node, "type", ""))
    if nt == "string":
        return True
    if nt == "template_string":
        if getattr(node, "has_error", False) or any(
            getattr(ch, "has_error", False) for ch in getattr(node, "children", ())
        ):
            return True
        return all(
            len(named := list(getattr(ch, "named_children", ()))) == 1
            and _ts_is_static_like_js_key(named[0], source_bytes, depth + 1)
            for ch in getattr(node, "children", ())
            if str(getattr(ch, "type", "")) == "template_substitution"
        )
    if nt == "binary_expression" and (ops := _ts_plus_operands(node, source_bytes)) is not None:
        return all(_ts_is_static_like_js_key(op, source_bytes, depth + 1) for op in ops)
    return False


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


def _ts_js_node_is_strict(node: Any, root_node: Any, suffix: str, source_bytes: bytes) -> bool:
    if (
        suffix in _JS_TS_ALWAYS_STRICT_SUFFIXES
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


def _ts_is_declaration_site(node: Any) -> bool:
    cur, parent = node, getattr(node, "parent", None)
    while parent is not None:
        pt = str(getattr(parent, "type", ""))
        if cur is node and (
            (pt in _TS_DECL_NAME_PARENTS and cur in parent.children_by_field_name("name"))
            or (
                pt in {"arrow_function", "catch_clause"}
                and parent.child_by_field_name("parameter") == cur
            )
        ):
            return True
        if pt in _TS_DECL_DECLARATOR_PARENTS and cur in parent.children_by_field_name("declarator"):
            return True
        if pt in {
            "formal_parameters",
            "closure_parameters",
            "inferred_parameters",
            "type_parameter_declaration",
            "type_parameter",
        }:
            return True
        if pt == "expression_list":
            gp = getattr(parent, "parent", None)
            gp_type = str(getattr(gp, "type", "")) if gp is not None else ""
            if gp is not None and gp_type in {"short_var_declaration", "range_clause"}:
                return bool(gp.child_by_field_name("left") == parent)
        if pt in {"for_in_statement", "lambda_capture_initializer"}:
            return bool(parent.child_by_field_name("left") == cur)
        if pt in _TS_PARAM_PAT_PARENTS or pt == "variable_declarator":
            fld = "pattern" if pt in _TS_PARAM_PAT_PARENTS else "name"
            return bool(parent.child_by_field_name(fld) == cur)
        if (
            pt in _TS_PATTERN_CONTAINERS
            or pt in _TS_DECLARATOR_WRAPPERS
            or (pt == "assignment_pattern" and parent.child_by_field_name("left") == cur)
            or (pt == "pair_pattern" and parent.child_by_field_name("value") == cur)
        ):
            cur, parent = parent, getattr(parent, "parent", None)
            continue
        break
    return False


def _ts_is_safe_ref_site(node: Any, parent: Any, parent_type: str) -> bool:
    """Closed-world allowlist of unambiguous value/type reference positions (fail closed otherwise)."""
    if parent is None:
        return False
    if parent_type in _TS_SAFE_REF_PARENTS:
        return True
    if parent_type == "argument":
        return bool(parent.child_by_field_name("name") != node)
    if parent_type == "method_invocation":
        return bool(
            parent.child_by_field_name("object") is None
            and parent.child_by_field_name("name") == node
        )
    if parent_type in _TS_JSX_TAG_PARENTS:
        return bool(parent.child_by_field_name("name") == node)
    if parent_type == "expression_list":
        gp = getattr(parent, "parent", None)
        gp_type = str(getattr(gp, "type", "")) if gp is not None else ""
        if gp is None:
            return False
        if gp_type == "return_statement":
            return True
        if gp_type in {"assignment_statement", "short_var_declaration"}:
            return bool(gp.child_by_field_name("right") == parent)
        if gp_type in {"var_spec", "const_spec"}:
            return bool(gp.child_by_field_name("value") == parent)
        return False
    req_field = _TS_SAFE_REF_BY_FIELD.get(parent_type)
    return req_field is not None and node in parent.children_by_field_name(req_field)


def _decode_ts_unicode_escape(match: re.Match[str]) -> str:
    hex_digits = match.group(1) or match.group(2) or match.group(3)
    cp = int(hex_digits, 16)
    if 0 <= cp <= 0x10FFFF and not (0xD800 <= cp <= 0xDFFF):
        return chr(cp)
    return match.group(0)


def _canonical_ts_ident(text: str, suffix: str) -> str:
    decoded = text
    if suffix == ".rs" and decoded.startswith("r#"):
        decoded = decoded[2:]
    elif suffix == ".cs" and decoded.startswith("@"):
        decoded = decoded[1:]
    elif (
        suffix in {".kt", ".kts", ".swift"}
        and len(decoded) >= 2
        and decoded[0] == "`" == decoded[-1]
    ):
        decoded = decoded[1:-1]
    if "\\" in decoded:
        decoded = _TS_UNICODE_ESC_RE.sub(_decode_ts_unicode_escape, decoded)
    decoded = unicodedata.normalize("NFC", decoded)
    return decoded.lower() if suffix in {".php", ".phtml"} else decoded


def _text_may_mention_ts_symbol(text: str, symbol: str, def_suffix: str, other_suffix: str) -> bool:
    is_php = def_suffix in {".php", ".phtml"} or other_suffix in {".php", ".phtml"}
    flags = re.IGNORECASE if is_php else 0
    variants = {
        symbol,
        unicodedata.normalize("NFC", symbol),
        _canonical_ts_ident(symbol, def_suffix),
    }
    sym_re = re.compile(
        r"(?<![\w$])(?:" + "|".join(re.escape(v) for v in sorted(variants) if v) + r")(?![\w$])",
        flags,
    )
    if sym_re.search(text):
        return True
    decoded = _TS_UNICODE_ESC_RE.sub(_decode_ts_unicode_escape, text) if "\\" in text else text
    normalized = unicodedata.normalize("NFC", decoded)
    if other_suffix == ".rs":
        normalized = normalized.replace("r#", "")
    elif other_suffix == ".cs":
        normalized = normalized.replace("@", "")
    elif other_suffix in {".kt", ".kts", ".swift"}:
        normalized = normalized.replace("`", "")
    return bool(sym_re.search(normalized))


def _is_valid_ts_target_name(file_path: str, new_name: str) -> bool:
    if not new_name or any(ch.isspace() for ch in new_name):
        return False
    suffix = Path(file_path).suffix.lower()
    if suffix in _JS_TS_SUFFIXES:
        return bool(
            new_name.replace("$", "_").isidentifier()
            and new_name not in _JS_TS_KEYWORDS
            and (
                suffix not in _JS_TS_ALWAYS_STRICT_SUFFIXES
                or new_name not in _JS_TS_RESTRICTED_BINDING_NAMES
            )
        )
    if not new_name.isidentifier():
        return False
    kw_set = _TS_KEYWORDS_BY_SUFFIX.get(suffix)
    if kw_set is None:
        return True
    token = new_name.lower() if suffix in {".php", ".phtml"} else new_name
    return token not in kw_set


def _iter_ts_code_leaves(
    root: Any,
    source_bytes: bytes,
    lines: list[str],
    node_types: frozenset[str] | None = None,
) -> list[tuple[Any, str, str, int, int, int]] | None:
    leaves: list[tuple[Any, str, str, int, int, int]] = []
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if node.child_count > 0:
            stack.extend(reversed(node.children))
            continue
        node_type = str(node.type)
        if node_types is not None and node_type not in node_types:
            continue
        start_row, start_byte_col = node.start_point
        end_row, end_byte_col = node.end_point
        if start_row != end_row or not (0 <= start_row < len(lines)) or _ts_inside_non_code(node):
            continue
        try:
            text = source_bytes[node.start_byte : node.end_byte].decode("utf-8")
        except UnicodeDecodeError:
            return None
        leaves.append((node, node_type, text, start_row, start_byte_col, end_byte_col))
    return leaves


def _verify_ts_substitution_parses_cleanly(
    parser: Any,
    source_text: str,
    binding_spans: dict[int, list[tuple[int, int]]],
    new_name: str,
) -> bool:
    expected: set[tuple[int, int, int]] = set()
    new_lines: list[str] = []
    new_len = len(new_name)
    for row, line in enumerate(source_text.split("\n")):
        spans = sorted(binding_spans.get(row, ()))
        if not spans:
            new_lines.append(line)
            continue
        parts: list[str] = []
        cursor = delta = 0
        for start_cp, end_cp in spans:
            parts.extend((line[cursor:start_cp], new_name))
            expected.add((row, start_cp + delta, start_cp + delta + new_len))
            delta += new_len - (end_cp - start_cp)
            cursor = end_cp
        new_lines.append("".join((*parts, line[cursor:])))
    if not expected:
        return True
    rewritten = "\n".join(new_lines)
    try:
        rewritten_bytes = rewritten.encode("utf-8")
    except UnicodeEncodeError:
        return False
    rewritten_tree = parser.parse(rewritten_bytes)
    if not rewritten_tree or not rewritten_tree.root_node or rewritten_tree.root_node.has_error:
        return False
    rewritten_lines = rewritten.split("\n")
    leaves = _iter_ts_code_leaves(
        rewritten_tree.root_node, rewritten_bytes, rewritten_lines, _TS_BINDING_NODE_TYPES
    )
    if leaves is None:
        return False
    return expected <= {
        (row, scp, ecp)
        for _n, _nt, text, row, sb, eb in leaves
        if text == new_name
        and (scp := _utf8_byte_col_to_cp(rewritten_lines[row], sb)) is not None
        and (ecp := _utf8_byte_col_to_cp(rewritten_lines[row], eb)) is not None
    }


def _classify_tree_sitter_symbol(
    source_text: str,
    file_path: str,
    symbol: str,
    *,
    new_name: str | None = None,
) -> _TreeSitterClassification | None:
    try:
        spec = _spec_for_path_ensured(file_path)
        parser = spec.parser_for_path(Path(file_path)) if spec and spec.parser_for_path else None
        source_bytes = source_text.encode("utf-8")
    except (ImportError, OSError, UnicodeEncodeError, ValueError):
        return None
    if parser is None:
        return None
    tree = parser.parse(source_bytes)
    if tree is None or tree.root_node is None or tree.root_node.has_error:
        return None
    suffix = Path(file_path).suffix.lower()
    case_insensitive = suffix in {".php", ".phtml"}
    sym_key = _canonical_ts_ident(symbol, suffix)
    new_key = _canonical_ts_ident(new_name, suffix) if new_name is not None else None
    if new_name is not None and not _is_valid_ts_target_name(file_path, new_name):
        return _TreeSitterClassification({}, {}, True)
    check_new = new_name is not None and new_key != sym_key

    lines = source_text.split("\n")
    leaves = _iter_ts_code_leaves(tree.root_node, source_bytes, lines, None)
    if leaves is None:
        return None
    binding_spans: dict[int, list[tuple[int, int]]] = {}
    member_spans: dict[int, list[tuple[int, int]]] = {}
    declaration_count, ambiguous = 0, False
    for node, node_type, text, start_row, start_byte_col, end_byte_col in leaves:
        leaf_key = _canonical_ts_ident(text, suffix)
        if leaf_key != sym_key and not (check_new and leaf_key == new_key):
            continue
        parent = getattr(node, "parent", None)
        parent_type = str(getattr(parent, "type", "")) if parent is not None else ""
        if _TS_AMBIGUOUS_SHORTHAND_NODE_TYPES & {node_type, parent_type}:
            ambiguous = True
            continue
        is_jsx = (
            parent is not None
            and parent_type in _TS_JSX_TAG_PARENTS
            and parent.child_by_field_name("name") == node
        )
        is_member = _ts_is_member_node(node, parent, parent_type) or (is_jsx and text[:1].islower())
        if check_new and new_name is not None:
            if is_jsx and leaf_key == sym_key and text[:1].isupper() and not new_name[:1].isupper():
                ambiguous = True
                continue
            if leaf_key == new_key and (
                not is_member or _ts_is_global_member(parent, source_bytes)
            ):
                ambiguous = True
                continue
        if leaf_key != sym_key:
            continue
        if not is_member and (
            text.startswith(("r#", "@"))
            or "\\" in text
            or (not case_insensitive and text != symbol)
        ):
            ambiguous = True
            continue
        start_cp = _utf8_byte_col_to_cp(lines[start_row], start_byte_col)
        end_cp = _utf8_byte_col_to_cp(lines[start_row], end_byte_col)
        if start_cp is None or end_cp is None or end_cp <= start_cp:
            return None
        if is_member:
            if _ts_is_global_member(parent, source_bytes):
                ambiguous = True
            else:
                member_spans.setdefault(start_row, []).append((start_cp, end_cp))
        elif parent_type in _TS_AMBIGUOUS_PARENT_TYPES or parent_type in _TS_USE_NODES:
            ambiguous = True
        elif node_type in _TS_BINDING_NODE_TYPES:
            is_decl = _ts_is_declaration_site(node)
            if is_decl:
                declaration_count += 1
                ambiguous = ambiguous or declaration_count > 1
                binding_spans.setdefault(start_row, []).append((start_cp, end_cp))
            elif _ts_is_safe_ref_site(node, parent, parent_type):
                binding_spans.setdefault(start_row, []).append((start_cp, end_cp))
            else:
                ambiguous = True
            if (
                not ambiguous
                and suffix in _JS_TS_SUFFIXES
                and new_name in _JS_TS_RESTRICTED_BINDING_NAMES
            ):
                ambiguous = _ts_js_node_is_strict(node, tree.root_node, suffix, source_bytes) or (
                    new_name == "arguments"
                    and not is_decl
                    and _ts_js_node_in_non_arrow_function(node)
                )
        else:
            ambiguous = True
    if suffix in _JS_TS_SUFFIXES and not ambiguous:
        stack: list[Any] = [tree.root_node]
        while stack:
            sub_node = stack.pop()
            if str(getattr(sub_node, "type", "")) == "subscript_expression":
                obj = sub_node.child_by_field_name("object")
                idx = sub_node.child_by_field_name("index")
                if _ts_is_global_receiver(obj, source_bytes):
                    sub_strict = _ts_js_node_is_strict(
                        sub_node, tree.root_node, suffix, source_bytes
                    )
                    static_key = _ts_static_js_string(idx, source_bytes, strict=sub_strict)
                    if static_key is None:
                        ambiguous = _ts_is_static_like_js_key(idx, source_bytes)
                    else:
                        norm_key = unicodedata.normalize("NFC", static_key)
                        ambiguous = norm_key == sym_key or (check_new and norm_key == new_key)
                    if ambiguous:
                        break
            if sub_node.child_count > 0:
                stack.extend(reversed(sub_node.children))
    if (
        new_name is not None
        and new_name != symbol
        and not ambiguous
        and binding_spans
        and not _verify_ts_substitution_parses_cleanly(parser, source_text, binding_spans, new_name)
    ):
        ambiguous = True
    return _TreeSitterClassification(binding_spans, member_spans, ambiguous, declaration_count)


def extract_verified_file_symbol_spans(
    source_text: str,
    file_path: str,
    symbol: str,
    entries: list[dict[str, Any]],
    *,
    new_name: str | None = None,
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

    classification = _classify_tree_sitter_symbol(source_text, file_path, symbol, new_name=new_name)
    if classification is None or classification.ambiguous:
        return None
    selected_ts: dict[int, list[tuple[int, int]]] = {}
    for entry in entries:
        line_no = int(entry.get("line", 1)) - 1
        if not (0 <= line_no < len(lines)):
            return None
        if ts_line_spans := classification.binding_spans.get(line_no):
            selected_ts[line_no] = _merge_sorted_spans([
                *selected_ts.get(line_no, []),
                *ts_line_spans,
            ])
        elif classification.member_spans.get(line_no) and not _is_definition_entry(entry):
            continue
        else:
            return None
    if suffix in {".php", ".phtml"}:
        for row, cols in classification.binding_spans.items():
            selected_ts[row] = _merge_sorted_spans([*selected_ts.get(row, []), *cols])
    return selected_ts or None


def verified_symbol_spans_for_entry(
    source_text: str, file_path: str, symbol: str, entry: dict[str, Any]
) -> list[tuple[int, int]] | None:
    """Return verified ``[(start_cp, end_cp), ...]`` spans for a single entry, or ``None``."""
    spans_by_line = extract_verified_file_symbol_spans(source_text, file_path, symbol, [entry])
    if spans_by_line is None:
        return None
    spans = spans_by_line.get(int(entry.get("line", 1)) - 1)
    return spans or None


def _partition_workspace_definitions(
    defs_payload: dict[str, Any], root_resolved: Path, workspace_root: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    python_defs: list[dict[str, Any]] = []
    non_python_defs: list[dict[str, Any]] = []
    for current in defs_payload.get("definitions", []):
        candidate = _rebase_confined_candidate(
            str(current["file"]), root_resolved, workspace_root=workspace_root
        )
        if candidate is None:
            continue
        record = {**current, "resolved_file": doc_key(candidate)}
        (python_defs if candidate.suffix.lower() in _PYTHON_SUFFIXES else non_python_defs).append(
            record
        )
    return python_defs, non_python_defs


def _consume_doc_budget(
    text: str,
    *,
    file_limit: int,
    remaining_bytes: list[int],
    raw_bytes: int | None = None,
) -> bool:
    try:
        encoded_bytes = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return False
    doc_bytes = max(raw_bytes, encoded_bytes) if raw_bytes is not None else encoded_bytes
    if doc_bytes > file_limit or doc_bytes > remaining_bytes[0]:
        return False
    remaining_bytes[0] -= doc_bytes
    return True


def _load_confined_doc(
    raw_path: str | Path,
    *,
    workspace_root: Path,
    root_resolved: Path,
    open_buffers: dict[str, ConfinedDocument],
    docs_by_resolved: dict[str, ConfinedDocument],
    file_limit: int,
    remaining_bytes: list[int],
) -> tuple[ConfinedDocument | None, bool]:
    """Load a confined document snapshot once. Returns ``(doc, failed_in_root)``."""
    raw_obj = Path(raw_path)
    candidate = _rebase_confined_candidate(raw_obj, root_resolved, workspace_root=workspace_root)
    if candidate is None:
        # Outside-root entries are ignored; parent-traversal entries resolving inside root fail closed.
        if ".." not in raw_obj.parts:
            return None, False
        try:
            lexical = Path(
                os.path.abspath(raw_obj if raw_obj.is_absolute() else (workspace_root / raw_obj))
            )
        except (OSError, RuntimeError, ValueError):
            return None, True
        return None, _is_confined_path(lexical, root_resolved)

    key = doc_key(candidate)
    if key in docs_by_resolved:
        return docs_by_resolved[key], False
    if key in open_buffers:
        buf = open_buffers[key]
        if not _consume_doc_budget(
            buf.text,
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
            raw_bytes=buf.raw_bytes,
        ):
            return None, True
        docs_by_resolved[key] = buf
        return buf, False
    if remaining_bytes[0] < 0:
        return None, True
    res = _read_confined_file_text_with_raw_size(
        candidate,
        root_resolved,
        max_bytes=min(file_limit, remaining_bytes[0]),
        workspace_root=workspace_root,
    )
    if res is None:
        return None, True
    opened, text, raw_size = res
    if not _consume_doc_budget(
        text, file_limit=file_limit, remaining_bytes=remaining_bytes, raw_bytes=raw_size
    ):
        return None, True
    doc = ConfinedDocument(resolved_path=opened, uri=opened.as_uri(), text=text, raw_bytes=raw_size)
    docs_by_resolved[doc_key(opened)] = doc
    return doc, False


def collect_open_buffers(
    cached_items: list[tuple[str, str]], uri_to_path: Callable[[str], Path], workspace_root: Path
) -> dict[str, ConfinedDocument]:
    """Build confined ``resolved_path_str -> ConfinedDocument`` preserving exact client URIs."""
    root_resolved = workspace_root.resolve()
    open_buffers: dict[str, ConfinedDocument] = {}
    for cached_uri, cached_text in cached_items:
        try:
            raw_path = uri_to_path(cached_uri)
        except (OSError, RuntimeError, ValueError):
            continue
        candidate = _rebase_confined_candidate(
            raw_path, root_resolved, workspace_root=workspace_root
        )
        if candidate is None:
            continue
        try:
            validate_confined_path(root_resolved, candidate, allow_missing=True)
        except (OSError, ValueError):
            continue
        try:
            raw_bytes: int | None = len(cached_text.encode("utf-8"))
        except UnicodeEncodeError:
            raw_bytes = None
        open_buffers[doc_key(candidate)] = ConfinedDocument(
            resolved_path=candidate,
            uri=cached_uri,
            text=cached_text.replace("\r\n", "\n").replace("\r", "\n"),
            raw_bytes=raw_bytes,
        )
    return open_buffers


def _cursor_matches_plan(
    spans_by_file: dict[str, dict[int, list[tuple[int, int]]]],
    request_doc_key: str | None,
    request_line: int | None,
    request_span: tuple[int, int] | None,
) -> bool:
    if request_doc_key is None and request_line is None and request_span is None:
        return True
    if request_doc_key is None or request_line is None or request_span is None:
        return False
    return request_span in spans_by_file.get(doc_key(request_doc_key), {}).get(request_line, ())


_INCOMPLETE_LIMIT_FLAGS: dict[str, str] = {
    "scan_limit": "possibly_truncated",
    "caller_scan_limit": "possibly_truncated",
    "deadline_limit": "deadline_exceeded",
}


def merge_rename_payload(
    base: dict[str, Any], alt: Mapping[str, Any], list_key: str
) -> dict[str, Any]:
    """Merge *alt* symbol-lookup entries and completeness metadata into *base*."""
    merged = dict(base)
    merged[list_key] = [*base.get(list_key, []), *alt.get(list_key, [])]
    for flag_key in ("result_incomplete", "partial"):
        if base.get(flag_key) or alt.get(flag_key):
            merged[flag_key] = True
    for limit_key, limit_flag in _INCOMPLETE_LIMIT_FLAGS.items():
        alt_limit = alt.get(limit_key)
        if isinstance(alt_limit, Mapping):
            base_limit = merged.get(limit_key)
            if isinstance(base_limit, Mapping):
                combined = {**base_limit, **alt_limit}
                if base_limit.get(limit_flag) or alt_limit.get(limit_flag):
                    combined[limit_flag] = True
                merged[limit_key] = combined
            else:
                merged[limit_key] = dict(alt_limit)
    alt_unreadable = alt.get("unreadable_paths")
    if alt_unreadable:
        base_unreadable = merged.get("unreadable_paths")
        if not base_unreadable:
            merged["unreadable_paths"] = (
                dict(alt_unreadable)
                if isinstance(alt_unreadable, Mapping)
                else list(alt_unreadable)
                if isinstance(alt_unreadable, list)
                else alt_unreadable
            )
        elif isinstance(base_unreadable, list) and isinstance(alt_unreadable, list):
            merged["unreadable_paths"] = [*base_unreadable, *alt_unreadable]
        elif isinstance(base_unreadable, Mapping) and isinstance(alt_unreadable, Mapping):
            combined_up = {**base_unreadable, **alt_unreadable}
            if "count" in base_unreadable or "count" in alt_unreadable:
                combined_up["count"] = int(base_unreadable.get("count") or 0) + int(
                    alt_unreadable.get("count") or 0
                )
            if "sample" in base_unreadable or "sample" in alt_unreadable:
                combined_up["sample"] = [
                    *(base_unreadable.get("sample") or []),
                    *(alt_unreadable.get("sample") or []),
                ]
            merged["unreadable_paths"] = combined_up
        elif isinstance(base_unreadable, Mapping):
            sample = list(base_unreadable.get("sample") or [])
            extra = (
                list(alt_unreadable) if isinstance(alt_unreadable, list) else [str(alt_unreadable)]
            )
            merged["unreadable_paths"] = {
                **base_unreadable,
                "count": max(int(base_unreadable.get("count") or 0), len(sample) + len(extra)),
                "sample": [*sample, *extra],
            }
        elif isinstance(base_unreadable, list) and isinstance(alt_unreadable, Mapping):
            merged["unreadable_paths"] = [*base_unreadable, *(alt_unreadable.get("sample") or [])]
    alt_uc = alt.get("unreadable_path_count")
    if isinstance(alt_uc, int) and not isinstance(alt_uc, bool):
        base_uc = merged.get("unreadable_path_count")
        base_int = base_uc if isinstance(base_uc, int) and not isinstance(base_uc, bool) else 0
        merged["unreadable_path_count"] = max(base_int, alt_uc)
    for gap_key in ("resolution_gaps", "coverage_gaps"):
        alt_gaps = alt.get(gap_key)
        if isinstance(alt_gaps, list) and alt_gaps:
            base_gaps = merged.get(gap_key)
            merged[gap_key] = [*(base_gaps if isinstance(base_gaps, list) else []), *alt_gaps]
    return merged


def _payload_has_hard_incompleteness(payload: Mapping[str, Any]) -> bool:
    if payload.get("result_incomplete") or payload.get("partial"):
        return True
    for limit_key, limit_flag in _INCOMPLETE_LIMIT_FLAGS.items():
        limit_val = payload.get(limit_key)
        if isinstance(limit_val, Mapping) and limit_val.get(limit_flag):
            return True
    unreadable = payload.get("unreadable_paths")
    if isinstance(unreadable, Mapping):
        if "count" in unreadable or "sample" in unreadable:
            count = unreadable.get("count")
            if (isinstance(count, int) and not isinstance(count, bool) and count > 0) or bool(
                unreadable.get("sample")
            ):
                return True
        elif unreadable:
            return True
    elif unreadable:
        return True
    uc = payload.get("unreadable_path_count")
    return isinstance(uc, int) and not isinstance(uc, bool) and uc > 0


def _relevant_languages_for_path(file_path: str) -> set[str]:
    spec = _spec_for_path_ensured(file_path)
    if spec is None:
        suffix = Path(file_path).suffix.lstrip(".").lower()
        return {suffix} if suffix else set()
    lang_id = spec.language_id.lower()
    if lang_id in {"javascript", "typescript", "tsx"}:
        return {"javascript", "typescript", "tsx"}
    if lang_id in {"c", "cpp"}:
        return {"c", "cpp"}
    return {lang_id}


def _payload_has_blocking_coverage_gap(
    payload: Mapping[str, Any], relevant_languages: set[str]
) -> bool:
    for gap_key in ("resolution_gaps", "coverage_gaps"):
        gaps = payload.get(gap_key)
        if not isinstance(gaps, list):
            continue
        for gap in gaps:
            if not isinstance(gap, Mapping):
                continue
            if str(gap.get("affects_completeness") or "never") == "never":
                continue
            gap_lang = str(gap.get("language", "")).lower()
            if not gap_lang or gap_lang in relevant_languages:
                return True
    return False


def build_native_rename_plan(
    *,
    workspace_root: Path,
    current_repo_map: dict[str, Any],
    defs_payload: dict[str, Any],
    refs_payload: dict[str, Any],
    symbol: str,
    open_buffers: dict[str, ConfinedDocument],
    new_name: str | None = None,
    max_file_bytes: int | None = None,
    max_total_bytes: int | None = None,
    request_doc_key: str | None = None,
    request_line: int | None = None,
    request_span: tuple[int, int] | None = None,
) -> NativeRenamePlan | None:
    """Construct a single-open, TOCTOU-free, binding-sound, byte-bounded native rename plan."""
    if not symbol:
        return None
    if any(
        _payload_has_hard_incompleteness(payload)
        for payload in (current_repo_map, defs_payload, refs_payload)
    ):
        return None
    file_limit = MAX_RENAME_FILE_BYTES if max_file_bytes is None else max_file_bytes
    total_limit = MAX_RENAME_TOTAL_BYTES if max_total_bytes is None else max_total_bytes
    if file_limit < 0 or total_limit < 0:
        return None
    remaining_bytes = [total_limit]

    norm_open_buffers = {doc_key(key): doc for key, doc in open_buffers.items()}
    root_resolved = workspace_root.resolve()
    python_def_records, non_python_def_records = _partition_workspace_definitions(
        defs_payload, root_resolved, workspace_root
    )
    if python_def_records and (non_python_def_records or len(python_def_records) != 1):
        return None

    docs_by_resolved: dict[str, ConfinedDocument] = {}

    def _load(path: str | Path) -> tuple[ConfinedDocument | None, bool]:
        return _load_confined_doc(
            path,
            workspace_root=workspace_root,
            root_resolved=root_resolved,
            open_buffers=norm_open_buffers,
            docs_by_resolved=docs_by_resolved,
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
        )

    entries_by_file: dict[str, list[dict[str, Any]]] = {}
    for current in [*defs_payload.get("definitions", []), *refs_payload.get("references", [])]:
        doc, failed_in_root = _load(str(current["file"]))
        if failed_in_root:
            return None
        if doc is not None:
            entries_by_file.setdefault(doc_key(doc.resolved_path), []).append(dict(current))

    if python_def_records:
        target_def_doc, failed_target = _load(str(python_def_records[0]["file"]))
        if failed_target or target_def_doc is None:
            return None

        python_docs: dict[str, ConfinedDocument] = {}
        repo_paths = [*current_repo_map.get("files", []), *current_repo_map.get("tests", [])]
        for candidate in [
            *(d.resolved_path for d in norm_open_buffers.values()),
            *(Path(str(raw_file)) for raw_file in repo_paths),
        ]:
            if candidate.suffix.lower() not in _PYTHON_SUFFIXES:
                continue
            doc, failed_in_root = _load(candidate)
            if failed_in_root:
                return None
            if doc is not None:
                python_docs.setdefault(doc_key(doc.resolved_path), doc)
        for key, doc in docs_by_resolved.items():
            if doc.resolved_path.suffix.lower() in _PYTHON_SUFFIXES:
                python_docs.setdefault(key, doc)

        spans_by_file = plan_python_workspace_rename(
            workspace_root=root_resolved,
            target_def_doc=target_def_doc,
            symbol=symbol,
            candidate_docs=python_docs,
            ref_entries_by_file=entries_by_file,
            new_name=new_name,
        )
        if spans_by_file is None or not _cursor_matches_plan(
            spans_by_file, request_doc_key, request_line, request_span
        ):
            return None
        return NativeRenamePlan(docs_by_resolved=python_docs, spans_by_file=spans_by_file)

    def_rec = non_python_def_records[0] if len(non_python_def_records) == 1 else None
    if def_rec is None or str(def_rec.get("kind", "")).lower() in {"method", "field", "property"}:
        return None
    def_key = def_rec["resolved_file"]
    if len(entries_by_file) != 1 or next(iter(entries_by_file)) != def_key:
        return None
    doc = docs_by_resolved.get(def_key)
    if doc is None:
        return None
    relevant_languages = _relevant_languages_for_path(str(doc.resolved_path))
    if any(
        _payload_has_blocking_coverage_gap(payload, relevant_languages)
        for payload in (current_repo_map, defs_payload, refs_payload)
    ):
        return None
    def_suffix = doc.resolved_path.suffix.lower()
    for k, d in sorted(norm_open_buffers.items()):
        if k == def_key:
            continue
        if k not in docs_by_resolved:
            if not _consume_doc_budget(
                d.text,
                file_limit=file_limit,
                remaining_bytes=remaining_bytes,
                raw_bytes=d.raw_bytes,
            ):
                return None
            docs_by_resolved[k] = d
        if _text_may_mention_ts_symbol(d.text, symbol, def_suffix, d.resolved_path.suffix.lower()):
            return None
    classification = _classify_tree_sitter_symbol(
        doc.text, str(doc.resolved_path), symbol, new_name=new_name
    )
    if (
        classification is None
        or classification.ambiguous
        or classification.declaration_count != 1
        or not classification.binding_spans
    ):
        return None
    if def_key not in norm_open_buffers:
        doc_lines = doc.text.split("\n")
        for entry in entries_by_file[def_key]:
            line_no = int(entry.get("line", 1)) - 1
            if not (0 <= line_no < len(doc_lines)) or not (
                classification.binding_spans.get(line_no)
                or (classification.member_spans.get(line_no) and not _is_definition_entry(entry))
            ):
                return None
    non_python_spans: dict[str, dict[int, list[tuple[int, int]]]] = {
        def_key: {
            row: _merge_sorted_spans(cols) for row, cols in classification.binding_spans.items()
        }
    }
    if not _cursor_matches_plan(non_python_spans, request_doc_key, request_line, request_span):
        return None
    return NativeRenamePlan(docs_by_resolved=docs_by_resolved, spans_by_file=non_python_spans)


__all__ = [
    "MAX_RENAME_FILE_BYTES",
    "MAX_RENAME_TOTAL_BYTES",
    "ConfinedDocument",
    "NativeRenamePlan",
    "build_native_rename_plan",
    "collect_open_buffers",
    "doc_key",
    "extract_verified_file_symbol_spans",
    "merge_rename_payload",
    "plan_python_workspace_rename",
    "read_confined_document",
    "read_confined_file_text",
    "verified_symbol_spans_for_entry",
]
