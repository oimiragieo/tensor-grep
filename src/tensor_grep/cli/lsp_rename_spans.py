"""Parser- and tokenizer-verified symbol identifier spans for native LSP rename.

Replaces raw substring scanning (`_symbol_columns`) so string literals, comments,
and unrelated syntactic positions are never rewritten, and unparsed/syntax-broken
files fail closed (`None`) instead of producing partial or heuristic edits.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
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
    "break_statement continue_statement with_statement".split()
)
_TS_GLOBAL_RECEIVERS = frozenset({"globalThis", "window", "self", "exports", "module"})
_JS_TS_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})
_JS_TS_KEYWORDS = frozenset(
    "await break case catch class const continue debugger default delete do else enum export "
    "extends false finally for function if import in instanceof let new null return static "
    "super switch this throw true try typeof var void while with yield implements interface "
    "package private protected public".split()
)
_TS_DECL_NAME_PARENTS = frozenset(
    "function_declaration function_expression class_declaration type_alias_declaration "
    "interface_declaration function_item struct_item enum_item trait_item const_item "
    "static_item method_declaration formal_parameter".split()
)
_TS_DECL_DECLARATOR_PARENTS = frozenset(
    "function_declarator parameter_declaration init_declarator".split()
)
_TS_PARAM_PAT_PARENTS = frozenset(
    "required_parameter optional_parameter parameter let_declaration".split()
)
_TS_PATTERN_CONTAINERS = frozenset(
    "rest_pattern array_pattern object_pattern tuple_struct_pattern tuple_pattern".split()
)
_TS_USE_NODES = frozenset({"use_list", "scoped_use_list", "use_as_clause"})
_TS_MEMBER_PARENTS = frozenset(
    "method_invocation member_access_expression member_call_expression".split()
)
_TS_NODE_TYPES = _TS_BINDING_NODE_TYPES | _TS_MEMBER_NODE_TYPES | _TS_AMBIGUOUS_SHORTHAND_NODE_TYPES
_JS_TS_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")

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
        if not rel_parts:
            return None
        return root_resolved.joinpath(*rel_parts)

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
            prefix_matches = all(
                os.path.normcase(a) == os.path.normcase(b)
                for a, b in zip(raw_parts[: len(base_parts)], base_parts, strict=True)
            )
        else:
            prefix_matches = raw_parts[: len(base_parts)] == base_parts
        if prefix_matches:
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
    except (OSError, RuntimeError, ValueError):
        return None
    candidate = _rebase_confined_candidate(raw_path, root, workspace_root=workspace_root)
    if candidate is None:
        return None
    try:
        raw_bytes = read_confined(root, candidate, byte_limit)
    except (OSError, ValueError):
        return None
    if len(raw_bytes) > byte_limit:
        return None
    try:
        text = raw_bytes.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError:
        return None
    return (candidate, text, len(raw_bytes))


def read_confined_file_text(
    raw_path: str | Path,
    root_resolved: Path,
    *,
    max_bytes: int | None = None,
) -> tuple[Path, str] | None:
    """Open *raw_path* once without symlink following, enforcing confinement and byte caps."""
    result = _read_confined_file_text_with_raw_size(raw_path, root_resolved, max_bytes=max_bytes)
    if result is None:
        return None
    opened, text, _raw_size = result
    return (opened, text)


def read_confined_document(
    raw_path: str | Path,
    root_resolved: Path,
    *,
    max_bytes: int | None = None,
    workspace_root: Path | None = None,
) -> ConfinedDocument | None:
    """Open *raw_path* once without symlink following, returning a confined document snapshot."""
    result = _read_confined_file_text_with_raw_size(
        raw_path, root_resolved, max_bytes=max_bytes, workspace_root=workspace_root
    )
    if result is None:
        return None
    opened, text, raw_size = result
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
    parent = getattr(node, "parent", None)
    while parent is not None:
        parent_type = str(getattr(parent, "type", ""))
        if parent_type in _TS_INTERPOLATION_ANCESTORS:
            return False
        if parent_type in _TS_NON_CODE_ANCESTORS:
            return True
        parent = getattr(parent, "parent", None)
    return False


@dataclass(frozen=True)
class _TreeSitterClassification:
    binding_spans: dict[int, list[tuple[int, int]]]
    member_spans: dict[int, list[tuple[int, int]]]
    ambiguous: bool


def _ts_is_member_node(node: Any, parent: Any, parent_type: str) -> bool:
    if str(node.type) in _TS_MEMBER_NODE_TYPES:
        return True
    if parent is None:
        return False
    if parent_type == "field_access":
        return bool(parent.child_by_field_name("field") == node)
    if parent_type == "method_invocation" and parent.child_by_field_name("object") is None:
        return False
    return parent_type in _TS_MEMBER_PARENTS and bool(parent.child_by_field_name("name") == node)


def _ts_is_global_member(parent: Any, source_bytes: bytes) -> bool:
    recv = (
        parent.child_by_field_name("object")
        if str(getattr(parent, "type", "")) == "member_expression"
        else None
    )
    while recv is not None and str(getattr(recv, "type", "")) == "member_expression":
        recv = recv.child_by_field_name("object")
    if recv is None or recv.child_count != 0:
        return False
    return (
        source_bytes[recv.start_byte : recv.end_byte].decode("utf-8", "ignore")
        in _TS_GLOBAL_RECEIVERS
    )


def _ts_is_declaration_site(node: Any) -> bool:
    cur, parent = node, getattr(node, "parent", None)
    while parent is not None:
        pt = str(getattr(parent, "type", ""))
        if cur is node and (
            (pt in _TS_DECL_NAME_PARENTS and parent.child_by_field_name("name") == cur)
            or (
                pt in {"arrow_function", "catch_clause"}
                and parent.child_by_field_name("parameter") == cur
            )
            or (
                pt in _TS_DECL_DECLARATOR_PARENTS
                and parent.child_by_field_name("declarator") == cur
            )
        ):
            return True
        if pt == "formal_parameters":
            return True
        if pt in _TS_PARAM_PAT_PARENTS or pt == "variable_declarator":
            fld = "pattern" if pt in _TS_PARAM_PAT_PARENTS else "name"
            return bool(parent.child_by_field_name(fld) == cur)
        if (
            pt in _TS_PATTERN_CONTAINERS
            or (pt == "assignment_pattern" and parent.child_by_field_name("left") == cur)
            or (pt == "pair_pattern" and parent.child_by_field_name("value") == cur)
        ):
            cur, parent = parent, getattr(parent, "parent", None)
            continue
        break
    return False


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
    check_new = new_name is not None and new_name != symbol
    if check_new:
        assert new_name is not None
        if not new_name or any(ch.isspace() for ch in new_name):
            return _TreeSitterClassification({}, {}, True)
        valid_id = (
            bool(_JS_TS_IDENT_RE.fullmatch(new_name) and new_name not in _JS_TS_KEYWORDS)
            if Path(file_path).suffix.lower() in _JS_TS_SUFFIXES
            else new_name.isidentifier()
        )
        if not valid_id:
            return _TreeSitterClassification({}, {}, True)

    lines = source_text.split("\n")
    binding_spans: dict[int, list[tuple[int, int]]] = {}
    member_spans: dict[int, list[tuple[int, int]]] = {}
    declaration_count, ambiguous = 0, False
    stack: list[Any] = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.child_count > 0:
            stack.extend(reversed(node.children))
            continue
        node_type = str(node.type)
        if node_type not in _TS_NODE_TYPES:
            continue
        start_row, start_byte_col = node.start_point
        end_row, end_byte_col = node.end_point
        if start_row != end_row or not (0 <= start_row < len(lines)):
            continue
        try:
            text = source_bytes[node.start_byte : node.end_byte].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if _ts_inside_non_code(node):
            continue
        parent = getattr(node, "parent", None)
        parent_type = str(getattr(parent, "type", "")) if parent is not None else ""
        if _TS_AMBIGUOUS_SHORTHAND_NODE_TYPES & {node_type, parent_type}:
            ambiguous = ambiguous or text == symbol or (check_new and text == new_name)
            continue
        is_member = _ts_is_member_node(node, parent, parent_type)
        if check_new and text == new_name and not is_member and node_type in _TS_BINDING_NODE_TYPES:
            ambiguous = True
            continue
        if text != symbol:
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
            binding_spans.setdefault(start_row, []).append((start_cp, end_cp))
            if _ts_is_declaration_site(node):
                declaration_count += 1
                ambiguous = ambiguous or declaration_count > 1
    return _TreeSitterClassification(binding_spans, member_spans, ambiguous)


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
    return selected_ts or None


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


def _partition_workspace_definitions(
    defs_payload: dict[str, Any],
    root_resolved: Path,
    workspace_root: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    python_defs: list[dict[str, Any]] = []
    non_python_defs: list[dict[str, Any]] = []
    for current in defs_payload.get("definitions", []):
        raw_file = str(current["file"])
        candidate = _rebase_confined_candidate(
            raw_file, root_resolved, workspace_root=workspace_root
        )
        if candidate is None:
            continue
        record = dict(current)
        record["resolved_file"] = str(candidate)
        if candidate.suffix.lower() in _PYTHON_SUFFIXES:
            python_defs.append(record)
        else:
            non_python_defs.append(record)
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
    confined_candidate = _rebase_confined_candidate(
        raw_obj, root_resolved, workspace_root=workspace_root
    )
    if confined_candidate is None:
        # Outside-root entries are ignored; parent-traversal entries resolving inside root fail closed.
        if ".." in raw_obj.parts:
            try:
                lexical = Path(
                    os.path.abspath(
                        raw_obj if raw_obj.is_absolute() else (workspace_root / raw_obj)
                    )
                )
            except (OSError, RuntimeError, ValueError):
                return None, True
            return None, _is_confined_path(lexical, root_resolved)
        return None, False

    key = str(confined_candidate)
    if key in docs_by_resolved:
        return docs_by_resolved[key], False
    if key in open_buffers:
        buf_doc = open_buffers[key]
        if not _consume_doc_budget(
            buf_doc.text,
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
            raw_bytes=buf_doc.raw_bytes,
        ):
            return None, True
        docs_by_resolved[key] = buf_doc
        return buf_doc, False
    if remaining_bytes[0] < 0:
        return None, True
    read_limit = min(file_limit, remaining_bytes[0])
    read_result = _read_confined_file_text_with_raw_size(
        confined_candidate,
        root_resolved,
        max_bytes=read_limit,
        workspace_root=workspace_root,
    )
    if read_result is None:
        return None, True
    opened, text, raw_size = read_result
    if not _consume_doc_budget(
        text, file_limit=file_limit, remaining_bytes=remaining_bytes, raw_bytes=raw_size
    ):
        return None, True
    doc = ConfinedDocument(resolved_path=opened, uri=opened.as_uri(), text=text, raw_bytes=raw_size)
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
        open_buffers[str(candidate)] = ConfinedDocument(
            resolved_path=candidate,
            uri=cached_uri,
            text=cached_text,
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
    return request_span in spans_by_file.get(request_doc_key, {}).get(request_line, ())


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
    file_limit = MAX_RENAME_FILE_BYTES if max_file_bytes is None else max_file_bytes
    total_limit = MAX_RENAME_TOTAL_BYTES if max_total_bytes is None else max_total_bytes
    if file_limit < 0 or total_limit < 0:
        return None
    remaining_bytes = [total_limit]

    root_resolved = workspace_root.resolve()
    python_def_records, non_python_def_records = _partition_workspace_definitions(
        defs_payload, root_resolved, workspace_root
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
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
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
            file_limit=file_limit,
            remaining_bytes=remaining_bytes,
        )
        if failed_target or target_def_doc is None:
            return None

        python_docs: dict[str, ConfinedDocument] = {}
        for key, doc in open_buffers.items():
            if doc.resolved_path.suffix.lower() not in _PYTHON_SUFFIXES:
                continue
            if key not in docs_by_resolved:
                if not _consume_doc_budget(
                    doc.text,
                    file_limit=file_limit,
                    remaining_bytes=remaining_bytes,
                    raw_bytes=doc.raw_bytes,
                ):
                    return None
                docs_by_resolved[key] = doc
            python_docs[key] = docs_by_resolved[key]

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
                file_limit=file_limit,
                remaining_bytes=remaining_bytes,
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
            new_name=new_name,
        )
        if spans_by_file is None:
            return None
        if not _cursor_matches_plan(spans_by_file, request_doc_key, request_line, request_span):
            return None
        return NativeRenamePlan(docs_by_resolved=python_docs, spans_by_file=spans_by_file)

    def_rec = non_python_def_records[0] if len(non_python_def_records) == 1 else None
    if def_rec is None or str(def_rec.get("kind", "")).lower() in {"method", "field", "property"}:
        return None
    if len(entries_by_file) != 1 or next(iter(entries_by_file)) != def_rec["resolved_file"]:
        return None
    non_python_spans: dict[str, dict[int, list[tuple[int, int]]]] = {}
    for key, entries in sorted(entries_by_file.items()):
        doc = docs_by_resolved.get(key)
        if doc is None:
            return None
        file_spans = extract_verified_file_symbol_spans(
            doc.text, str(doc.resolved_path), symbol, entries, new_name=new_name
        )
        if file_spans is None:
            return None
        if file_spans:
            non_python_spans[key] = file_spans
    if not non_python_spans:
        return None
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
    "extract_verified_file_symbol_spans",
    "plan_python_workspace_rename",
    "read_confined_document",
    "read_confined_file_text",
    "verified_symbol_spans_for_entry",
]
