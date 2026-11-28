"""Language source, sanitizer, and sink extractors for lightweight UAST taint analysis."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

MAX_RULES_AST_DEPTH = 128

_IDENTIFIER_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
_PYTHON_FORMAT_IDENT_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?:[^}]*)\}")
_RUST_FORMAT_IDENT_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}")

_NUMERIC_OR_BOOL_CATEGORIES = frozenset({
    "command_injection",
    "sql_injection",
    "xss",
    "code_execution",
})

# Explicit, known, category-specific sanitizers only (no prefix wildcards or "*" catch-alls).
_EXACT_SANITIZERS: dict[str, frozenset[str]] = {
    "shlex.quote": frozenset({"command_injection"}),
    "pipes.quote": frozenset({"command_injection"}),
    "shell_escape::escape": frozenset({"command_injection"}),
    "html.escape": frozenset({"xss"}),
    "cgi.escape": frozenset({"xss"}),
    "markupsafe.escape": frozenset({"xss"}),
    "bleach.clean": frozenset({"xss"}),
    "dompurify.sanitize": frozenset({"xss"}),
    "purify.sanitize": frozenset({"xss"}),
    "html_escape::encode_text": frozenset({"xss"}),
    "ammonia::clean": frozenset({"xss"}),
    "validator.escape": frozenset({"xss"}),
    "escapehtml": frozenset({"xss"}),
    "escape_html": frozenset({"xss"}),
    "sanitizehtml": frozenset({"xss"}),
    "sanitize_html": frozenset({"xss"}),
    "shell_escape": frozenset({"command_injection"}),
    "shellescape": frozenset({"command_injection"}),
    "uuid.uuid": _NUMERIC_OR_BOOL_CATEGORIES,
    "builtins.int": _NUMERIC_OR_BOOL_CATEGORIES,
    "builtins.float": _NUMERIC_OR_BOOL_CATEGORIES,
    "builtins.bool": _NUMERIC_OR_BOOL_CATEGORIES,
    "int": _NUMERIC_OR_BOOL_CATEGORIES,
    "float": _NUMERIC_OR_BOOL_CATEGORIES,
    "bool": _NUMERIC_OR_BOOL_CATEGORIES,
    "number": _NUMERIC_OR_BOOL_CATEGORIES,
    "boolean": _NUMERIC_OR_BOOL_CATEGORIES,
    "parseint": _NUMERIC_OR_BOOL_CATEGORIES,
    "parsefloat": _NUMERIC_OR_BOOL_CATEGORIES,
    "number.parseint": _NUMERIC_OR_BOOL_CATEGORIES,
    "number.parsefloat": _NUMERIC_OR_BOOL_CATEGORIES,
    "encodeuricomponent": frozenset({"xss"}),
}

_SHELL_BINARIES = frozenset({"sh", "bash", "zsh", "dash", "cmd", "cmd.exe", "powershell", "pwsh"})
_SHELL_TRUE_RE = re.compile(r"\bshell\s*:\s*true\b")
_PYTHON_REQ_RE = re.compile(
    r"^(?:req|request|flask\.request)\.(?:args|form|json|data|values|query_params|body|headers|cookies|get_json|get)\b"
)
_JS_SOURCE_RE = re.compile(
    r"^(?:(?:req|request)\.(?:query|body|params|headers|cookies)|process\.(?:argv|env)|window\.location|location\.(?:search|hash)|document\.url|urlsearchparams)\b"
)
_RUST_SOURCE_RE = re.compile(r"^(?:(?:std::)?env::(?:args|var)|req\.(?:query|param|body))\b")


@dataclass(frozen=True)
class _SinkSpec:
    rule_id: str
    category: str
    severity: str
    sink_name: str
    message: str
    arg_texts: tuple[str, ...]
    arg_nodes: tuple[Any, ...]


def _node_text(source_bytes: bytes, node: Any) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _line_snippet(lines: Sequence[str], line_no: int) -> str:
    if 1 <= line_no <= len(lines):
        return lines[line_no - 1].strip()
    return ""


def _is_static_string_literal(node: Any, source_bytes: bytes, language: str) -> bool:
    if node is None:
        return False
    ntype = node.type
    if language == "python":
        if ntype == "string":
            raw = _node_text(source_bytes, node)
            if raw.lstrip("rRuUbB").startswith(("f", "F")):
                return not any(c.type == "interpolation" for c in node.children)
            return True
        return False
    if language in {"javascript", "typescript"}:
        if ntype == "string":
            return True
        if ntype == "template_string":
            return not any(c.type == "template_substitution" for c in node.children)
        return False
    if language == "rust":
        return ntype in {"string_literal", "raw_string_literal"}
    return False


def _is_direct_taint_source_node(node: Any, source_bytes: bytes, language: str) -> str | None:
    """Match direct untrusted sources strictly on AST call/member/attribute nodes, never strings/comments."""
    if node is None:
        return None
    ntype = node.type
    if ntype in {
        "string",
        "string_content",
        "string_literal",
        "raw_string_literal",
        "template_string",
        "comment",
        "line_comment",
        "block_comment",
    }:
        return None

    if language == "python":
        if ntype == "call":
            fn_node = node.child_by_field_name("function")
            if fn_node is None:
                return None
            fn_lower = _node_text(source_bytes, fn_node).strip().lower()
            if fn_lower in {"input", "os.getenv", "os.environ.get"}:
                return fn_lower
            if fn_lower.startswith(("request.", "flask.request.")) or _PYTHON_REQ_RE.match(
                fn_lower
            ):
                return "request"
            return None
        if ntype == "attribute":
            attr_lower = _node_text(source_bytes, node).strip().lower()
            if attr_lower.startswith(("sys.argv", "os.environ")):
                return attr_lower.split("[", 1)[0]
            if attr_lower.startswith(("request.", "flask.request.")) or _PYTHON_REQ_RE.match(
                attr_lower
            ):
                return "request"
            return None
        return None

    if language in {"javascript", "typescript"}:
        if ntype == "call_expression":
            fn_node = node.child_by_field_name("function")
            if fn_node is None:
                return None
            fn_lower = _node_text(source_bytes, fn_node).strip().lower()
            m = _JS_SOURCE_RE.match(fn_lower)
            return m.group(0) if m is not None else None
        if ntype == "new_expression":
            ctor = node.child_by_field_name("constructor")
            if (
                ctor is not None
                and _node_text(source_bytes, ctor).strip().lower() == "urlsearchparams"
            ):
                return "urlsearchparams"
            return None
        if ntype == "member_expression":
            mem_lower = _node_text(source_bytes, node).strip().lower()
            m = _JS_SOURCE_RE.match(mem_lower)
            return m.group(0) if m is not None else None
        return None

    if language == "rust":
        if ntype == "call_expression":
            fn_node = node.child_by_field_name("function")
            if fn_node is None:
                return None
            fn_lower = _node_text(source_bytes, fn_node).strip().lower()
            m = _RUST_SOURCE_RE.match(fn_lower)
            if m is not None:
                return m.group(0)
            if fn_lower.endswith(".read_line"):
                return "read_line"
            return None
        if ntype in {"scoped_identifier", "field_expression"}:
            txt_lower = _node_text(source_bytes, node).strip().lower()
            m = _RUST_SOURCE_RE.match(txt_lower)
            return m.group(0) if m is not None else None
        return None

    return None


def _match_sanitizer_call(callee_text: str) -> tuple[str, frozenset[str]] | None:
    stripped = callee_text.strip()
    norm = stripped.lower()
    if norm in _EXACT_SANITIZERS:
        return stripped, _EXACT_SANITIZERS[norm]
    return None


def _extract_identifiers_from_expr(node: Any, source_bytes: bytes, language: str) -> set[str]:
    names: set[str] = set()
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > MAX_RULES_AST_DEPTH or _is_static_string_literal(cur, source_bytes, language):
            continue
        ntype = cur.type
        if ntype in {"comment", "line_comment", "block_comment", "string_content"}:
            continue
        if ntype == "identifier":
            parent = cur.parent
            if (
                parent is not None
                and parent.type == "attribute"
                and parent.child_by_field_name("attribute") == cur
            ):
                continue
            if (
                parent is not None
                and parent.type == "member_expression"
                and parent.child_by_field_name("property") == cur
            ):
                continue
            if (
                parent is not None
                and parent.type in {"call", "call_expression", "new_expression"}
                and (
                    parent.child_by_field_name("function") == cur
                    or parent.child_by_field_name("constructor") == cur
                )
            ):
                continue
            if (
                parent is not None
                and parent.type == "keyword_argument"
                and parent.child_by_field_name("name") == cur
            ):
                continue
            names.add(_node_text(source_bytes, cur))
        elif language == "rust" and ntype == "macro_invocation":
            raw = _node_text(source_bytes, cur)
            if raw.startswith("format!"):
                names.update(_RUST_FORMAT_IDENT_RE.findall(raw))
                for ch in cur.children:
                    if ch.type == "token_tree":
                        for tok_ch in ch.children:
                            if tok_ch.type not in {
                                "string_literal",
                                "raw_string_literal",
                                "(",
                                ")",
                                ",",
                            }:
                                stack.append((tok_ch, depth + 1))
                continue
        for ch in cur.children:
            stack.append((ch, depth + 1))
    return names


def _call_name_and_args(
    call_node: Any, source_bytes: bytes, language: str
) -> tuple[str, list[Any], dict[str, Any]]:
    callee_node = call_node.child_by_field_name("function") or call_node.child_by_field_name(
        "constructor"
    )
    callee = _node_text(source_bytes, callee_node) if callee_node is not None else ""
    args_node = call_node.child_by_field_name("arguments")
    positional: list[Any] = []
    keywords: dict[str, Any] = {}
    if args_node is None:
        return callee, positional, keywords
    for child in args_node.children:
        ctype = child.type
        if ctype in {"(", ")", ","}:
            continue
        if language == "python" and ctype == "keyword_argument":
            k_node = child.child_by_field_name("name")
            v_node = child.child_by_field_name("value")
            if k_node is not None and v_node is not None:
                keywords[_node_text(source_bytes, k_node)] = v_node
            continue
        positional.append(child)
    return callee, positional, keywords


def _collect_rust_command_args(call_node: Any) -> list[Any]:
    collected: list[Any] = []
    cur = call_node
    depth = 0
    while cur is not None and cur.type == "call_expression" and depth < MAX_RULES_AST_DEPTH:
        args_node = cur.child_by_field_name("arguments")
        if args_node is not None:
            for ch in args_node.children:
                if ch.type not in {"(", ")", ","}:
                    collected.append(ch)
        fn_node = cur.child_by_field_name("function")
        if fn_node is not None and fn_node.type == "field_expression":
            cur = fn_node.child_by_field_name("value")
        else:
            break
        depth += 1
    return collected


def _pick_arg(positional: Sequence[Any], keywords: dict[str, Any], *names: str) -> Any | None:
    if positional:
        return positional[0]
    for name in names:
        if name in keywords:
            return keywords[name]
    return None


def _extract_sink_from_call(
    call_node: Any, source_bytes: bytes, language: str, tainted_vars: dict[str, Any]
) -> _SinkSpec | None:
    callee, positional, keywords = _call_name_and_args(call_node, source_bytes, language)
    callee_norm = callee.strip()
    callee_lower = callee_norm.lower()

    if language == "python":
        if callee_norm in {
            "subprocess.run",
            "subprocess.call",
            "subprocess.Popen",
            "subprocess.check_call",
            "subprocess.check_output",
        }:
            shell_node = keywords.get("shell")
            if shell_node is None:
                return None
            shell_text = _node_text(source_bytes, shell_node).strip()
            if shell_text == "False":
                return None
            if shell_text != "True" and shell_text not in tainted_vars:
                return None
            cmd_node = keywords.get("args") or (positional[0] if positional else None)
            if cmd_node is None:
                return None
            return _SinkSpec(
                rule_id="python-taint-subprocess-shell",
                category="command_injection",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches {callee_norm}(..., shell=True).",
                arg_texts=(_node_text(source_bytes, cmd_node),),
                arg_nodes=(cmd_node,),
            )

        if callee_norm in {
            "os.system",
            "os.popen",
            "subprocess.getoutput",
            "subprocess.getstatusoutput",
        }:
            cmd_node = _pick_arg(positional, keywords, "cmd", "command")
            if cmd_node is None:
                return None
            return _SinkSpec(
                rule_id="python-taint-shell-exec",
                category="command_injection",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches shell sink {callee_norm}().",
                arg_texts=(_node_text(source_bytes, cmd_node),),
                arg_nodes=(cmd_node,),
            )

        if callee_norm in {"eval", "exec"}:
            code_node = _pick_arg(positional, keywords, "source", "object")
            if code_node is None:
                return None
            return _SinkSpec(
                rule_id=f"python-taint-{callee_norm}",
                category="code_execution",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches dynamic execution sink {callee_norm}().",
                arg_texts=(_node_text(source_bytes, code_node),),
                arg_nodes=(code_node,),
            )

        if callee_lower.endswith((".execute", ".executemany", ".raw")):
            sql_node = _pick_arg(positional, keywords, "sql", "query", "operation", "raw_query")
            if sql_node is None or _is_static_string_literal(sql_node, source_bytes, language):
                return None
            return _SinkSpec(
                rule_id="python-taint-sql-injection",
                category="sql_injection",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted SQL query reaches {callee_norm}().",
                arg_texts=(_node_text(source_bytes, sql_node),),
                arg_nodes=(sql_node,),
            )

        if callee_norm in {"pickle.loads", "pickle.load", "dill.loads", "dill.load", "yaml.load"}:
            if callee_norm == "yaml.load":
                loader_node = keywords.get("Loader")
                if loader_node is not None and "SafeLoader" in _node_text(
                    source_bytes, loader_node
                ):
                    return None
            data_node = _pick_arg(positional, keywords, "stream", "data", "file")
            if data_node is None:
                return None
            return _SinkSpec(
                rule_id="python-taint-deserialization",
                category="deserialization",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches unsafe deserializer {callee_norm}().",
                arg_texts=(_node_text(source_bytes, data_node),),
                arg_nodes=(data_node,),
            )

    elif language in {"javascript", "typescript"}:
        if callee_norm in {
            "child_process.exec",
            "child_process.execSync",
            "exec",
            "execSync",
        } or callee_lower.endswith((".exec", ".execsync")):
            # exec / execSync always invokes a shell even when an options/array arg follows.
            if positional:
                cmd_node = positional[0]
                return _SinkSpec(
                    rule_id=f"{language}-taint-child-process-exec",
                    category="command_injection",
                    severity="high",
                    sink_name=callee_norm,
                    message=f"Tainted input reaches command execution sink {callee_norm}().",
                    arg_texts=(_node_text(source_bytes, cmd_node),),
                    arg_nodes=(cmd_node,),
                )

        if callee_norm in {
            "child_process.execFile",
            "child_process.execFileSync",
            "execFile",
            "execFileSync",
        }:
            has_shell_true = any(
                _SHELL_TRUE_RE.search(_node_text(source_bytes, a).lower()) for a in positional[1:]
            )
            if has_shell_true and positional:
                return _SinkSpec(
                    rule_id=f"{language}-taint-spawn-shell",
                    category="command_injection",
                    severity="high",
                    sink_name=callee_norm,
                    message=f"Tainted input reaches shell-enabled {callee_norm}().",
                    arg_texts=tuple(_node_text(source_bytes, n) for n in positional),
                    arg_nodes=tuple(positional),
                )
            return None

        if callee_norm in {"child_process.spawn", "child_process.spawnSync", "spawn", "spawnSync"}:
            has_shell_true = any(
                _SHELL_TRUE_RE.search(_node_text(source_bytes, a).lower()) for a in positional[1:]
            )
            first_arg = (
                _node_text(source_bytes, positional[0]).strip().strip("'\"") if positional else ""
            )
            is_shell_bin = first_arg in _SHELL_BINARIES
            if not has_shell_true and not is_shell_bin:
                return None
            target_nodes = (
                positional[1:2] if is_shell_bin and len(positional) > 1 else positional[:1]
            )
            if target_nodes:
                return _SinkSpec(
                    rule_id=f"{language}-taint-spawn-shell",
                    category="command_injection",
                    severity="high",
                    sink_name=callee_norm,
                    message=f"Tainted input reaches shell-enabled {callee_norm}().",
                    arg_texts=tuple(_node_text(source_bytes, n) for n in target_nodes),
                    arg_nodes=tuple(target_nodes),
                )

        if callee_norm in {"eval", "Function"} and positional:
            return _SinkSpec(
                rule_id=f"{language}-taint-eval",
                category="code_execution",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches dynamic code execution sink {callee_norm}().",
                arg_texts=tuple(_node_text(source_bytes, n) for n in positional),
                arg_nodes=tuple(positional),
            )

        if callee_lower in {"document.write", "document.writeln"} and positional:
            return _SinkSpec(
                rule_id=f"{language}-taint-dom-xss",
                category="xss",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches DOM XSS sink {callee_norm}().",
                arg_texts=tuple(_node_text(source_bytes, n) for n in positional),
                arg_nodes=tuple(positional),
            )

        if callee_lower.endswith(".insertadjacenthtml") and positional:
            target_nodes = positional[1:] if len(positional) > 1 else positional
            return _SinkSpec(
                rule_id=f"{language}-taint-dom-xss",
                category="xss",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches DOM XSS sink {callee_norm}().",
                arg_texts=tuple(_node_text(source_bytes, n) for n in target_nodes),
                arg_nodes=tuple(target_nodes),
            )

        if callee_lower.endswith((".query", ".execute", ".raw")) and positional:
            sql_node = positional[0]
            if _is_static_string_literal(sql_node, source_bytes, language):
                return None
            return _SinkSpec(
                rule_id=f"{language}-taint-sql-injection",
                category="sql_injection",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted SQL query reaches {callee_norm}().",
                arg_texts=(_node_text(source_bytes, sql_node),),
                arg_nodes=(sql_node,),
            )

    elif language == "rust":
        full_call = _node_text(source_bytes, call_node)
        if ("Command::new(" in full_call or "std::process::Command::new(" in full_call) and (
            ".arg(" in full_call or ".args(" in full_call
        ):
            m_bin = re.search(r'Command::new\(\s*"([^"]+)"\s*\)', full_call)
            is_shell_bin = m_bin is not None and m_bin.group(1).lower() in _SHELL_BINARIES
            if is_shell_bin or (m_bin is None):
                arg_nodes = _collect_rust_command_args(call_node)
                if arg_nodes:
                    return _SinkSpec(
                        rule_id="rust-taint-command-shell",
                        category="command_injection",
                        severity="high",
                        sink_name="Command::new",
                        message="Tainted input reaches Rust shell Command invocation.",
                        arg_texts=tuple(_node_text(source_bytes, n) for n in arg_nodes),
                        arg_nodes=tuple(arg_nodes),
                    )

        if callee_lower.endswith((".eval", ".exec")) and positional:
            return _SinkSpec(
                rule_id="rust-taint-eval",
                category="code_execution",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted input reaches Rust dynamic evaluation sink {callee_norm}().",
                arg_texts=tuple(_node_text(source_bytes, n) for n in positional),
                arg_nodes=tuple(positional),
            )

        if (
            callee_lower.endswith(("sqlx::query", "::query", ".execute", ".query"))
            and positional
            and not _is_static_string_literal(positional[0], source_bytes, language)
        ):
            return _SinkSpec(
                rule_id="rust-taint-sql-injection",
                category="sql_injection",
                severity="high",
                sink_name=callee_norm,
                message=f"Tainted SQL query reaches {callee_norm}().",
                arg_texts=(_node_text(source_bytes, positional[0]),),
                arg_nodes=(positional[0],),
            )

    return None
