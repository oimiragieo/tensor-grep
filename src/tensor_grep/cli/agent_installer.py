"""Agent Integration Installer for tensor-grep.

Configures AI coding agents (Claude Code, Cursor, Codex, OpenCode, Qwen)
to use tensor-grep's built-in MCP server and adds search guidance rules.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any

import typer

SUPPORTED_TARGETS = ("claude", "cursor", "codex", "opencode", "qwen")

START_SENTINEL = "<!-- >>> TENSOR_GREP_START >>> -->"
END_SENTINEL = "<!-- <<< TENSOR_GREP_END <<< -->"

GUIDANCE_BLOCK = f"""{START_SENTINEL}
## Tensor-Grep Workspace Search & Intelligence
Use `tg` exclusively for searching and locating code patterns:
- Text search: `tg search "<pattern>" <path>`
- Edit readiness: `tg prepare <path> "<task>" --json`
- Symbol blast radius: `tg blast-radius <path> <symbol> --json`
- Checkpoint snapshots: `tg checkpoint create . --label "<label>" --json` / `tg checkpoint undo <id> . --json`
{END_SENTINEL}"""


def _resolve_tg_command(home_dir: Path | None = None) -> str:
    """Resolve the appropriate command string for `tg`, preferring the stable managed shim."""
    exe_name = "tg.exe" if sys.platform == "win32" else "tg"
    base_home = home_dir or Path.home()
    managed_shim = base_home / ".tensor-grep" / "bin" / exe_name
    if managed_shim.is_file():
        return str(managed_shim)

    if sys.prefix != sys.base_prefix:
        scripts_dir = Path(sys.prefix) / ("Scripts" if sys.platform == "win32" else "bin")
        tg_bin = scripts_dir / exe_name
        if tg_bin.is_file():
            resolved = tg_bin.resolve()
            if "runtimes" not in resolved.parts:
                return str(resolved)

    which_tg = shutil.which("tg")
    if which_tg:
        return "tg"

    python_bin_dir = Path(sys.executable).parent
    tg_candidate = python_bin_dir / exe_name
    if tg_candidate.is_file():
        resolved = tg_candidate.resolve()
        if "runtimes" not in resolved.parts:
            return str(resolved)

    return "tg"


def _strip_json_comments_and_trailing_commas(text: str) -> str:
    """Strip UTF-8 BOM, C-style comments and trailing commas from JSONC (string-aware)."""
    s = text.lstrip("\ufeff")
    out: list[str] = []
    i, n = 0, len(s)
    in_str = escaped = False
    while i < n:  # pass 1: drop // and /* */ comments outside strings
        c = s[i]
        if in_str:
            out.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
        elif s.startswith("//", i):
            while i < n and s[i] not in "\r\n":
                i += 1
        elif s.startswith("/*", i):
            end = s.find("*/", i + 2)
            if end == -1:
                # council round 6: never silently drop an unterminated comment (and what follows)
                raise ValueError("Cannot safely parse configuration: unterminated /* comment")
            out.append(" ")  # a comment separates tokens: `1/*c*/2` must NOT become `12`
            i = end + 2
        else:
            out.append(c)
            i += 1
    s = "".join(out)
    res: list[str] = []
    in_str = escaped = False
    for k, c in enumerate(s):  # pass 2: drop trailing commas outside strings
        if in_str:
            res.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "," and s[k + 1 :].lstrip()[:1] in ("]", "}"):
            continue
        res.append(c)
    return "".join(res)


def _atomic_write_text(path: Path, content: str) -> None:
    from tensor_grep.cli._index_lock import atomic_write_bytes

    atomic_write_bytes(path, content.encode("utf-8"))


def _update_json_mcp(
    path: Path,
    add_entry: bool = True,
    *,
    opencode: bool = False,
    home_dir: Path | None = None,
) -> bool:
    data: dict[str, Any] = {}
    if path.exists():
        raw_text = path.read_text(encoding="utf-8").lstrip("\ufeff")
        if raw_text.strip():
            try:
                data = json.loads(raw_text)
            except (json.JSONDecodeError, ValueError):
                try:
                    stripped = _strip_json_comments_and_trailing_commas(raw_text)
                    data = {} if not stripped.strip() else json.loads(stripped)
                except (json.JSONDecodeError, ValueError) as exc:
                    raise ValueError(
                        f"Cannot safely parse existing configuration file '{path}': {exc}. "
                        "Refusing to modify to prevent configuration loss."
                    ) from exc

    if not isinstance(data, dict):
        raise ValueError(
            f"Configuration file '{path}' must contain a JSON object; refusing to modify it."
        )
    section_key = "mcp" if opencode else "mcpServers"
    if section_key in data and not isinstance(data[section_key], dict):
        raise ValueError(
            f"'{section_key}' in '{path}' must be a JSON object; refusing to modify it."
        )

    mcp_servers = data.setdefault(section_key, {})
    changed = False

    if opencode:
        legacy_servers = data.get("mcpServers")
        if isinstance(legacy_servers, dict) and "tensor_grep" in legacy_servers:
            del legacy_servers["tensor_grep"]
            if not legacy_servers:
                del data["mcpServers"]
            changed = True

    tg_cmd = _resolve_tg_command(home_dir)
    new_entry: dict[str, Any] = (
        {"type": "local", "command": [tg_cmd, "mcp"]}
        if opencode
        else {"command": tg_cmd, "args": ["mcp"]}
    )
    if add_entry:
        if mcp_servers.get("tensor_grep") != new_entry:
            mcp_servers["tensor_grep"] = new_entry
            changed = True
    else:
        if "tensor_grep" in mcp_servers:
            del mcp_servers["tensor_grep"]
            changed = True

    if changed:
        _atomic_write_text(path, json.dumps(data, indent=2) + "\n")
    return changed


def _parse_toml_table_header(line: str) -> dict[str, Any] | None:
    """Parse a single-line TOML table/array-of-tables header using stdlib tomllib."""
    import tomllib

    stripped = line.lstrip(" \t")
    if not stripped.startswith("["):
        return None
    try:
        parsed = tomllib.loads(stripped + "\n")
    except tomllib.TOMLDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _toml_key_path(parsed: dict[str, Any]) -> tuple[str, ...] | None:
    """Extract a single nested key path from a parsed TOML table header or assignment."""
    parts: list[str] = []
    node: Any = parsed
    while isinstance(node, dict) and len(node) == 1:
        key, nxt = next(iter(node.items()))
        parts.append(str(key))
        if isinstance(nxt, list) and len(nxt) == 1 and isinstance(nxt[0], dict):
            node = nxt[0]
        else:
            node = nxt
    return tuple(parts) if parts else None


def _toml_assignment_key_path(line: str) -> tuple[str, ...] | None:
    """Parse the dotted key path on the left side of a top-level TOML assignment line."""
    import tomllib

    stripped = line.lstrip(" \t")
    if not stripped or stripped.startswith(("#", "[")):
        return None
    in_str = False
    in_lit = False
    esc = False
    eq_idx: int | None = None
    for i, ch in enumerate(stripped):
        if esc:
            esc = False
        elif in_str:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif in_lit:
            if ch == "'":
                in_lit = False
        elif ch == '"':
            in_str = True
        elif ch == "'":
            in_lit = True
        elif ch == "#":
            break
        elif ch == "=":
            eq_idx = i
            break
    if eq_idx is None:
        return None
    key_part = stripped[:eq_idx].strip()
    if not key_part:
        return None
    try:
        parsed = tomllib.loads(f"{key_part} = 0\n")
    except tomllib.TOMLDecodeError:
        return None
    return _toml_key_path(parsed) if isinstance(parsed, dict) else None


def _split_toml_inline_table_lines(
    lines: list[str], start_idx: int
) -> tuple[tuple[str, str, str], int] | None:
    """Split `<prefix>{<body>}<suffix>` for a top-level `mcp_servers = { ... }` inline table.

    Physical newlines are allowed only inside TOML triple-quoted strings.
    """
    first = lines[start_idx]
    eq_idx = first.find("=")
    if eq_idx < 0:
        return None
    brace_start = first.find("{", eq_idx + 1)
    if brace_start < 0 or first[eq_idx + 1 : brace_start].strip():
        return None
    depth = 0
    in_str = False
    in_lit = False
    in_ml_str = False
    in_ml_lit = False
    esc = False
    for end_idx in range(start_idx, len(lines)):
        line = lines[end_idx]
        i = brace_start if end_idx == start_idx else 0
        n = len(line)
        while i < n:
            ch = line[i]
            if esc:
                esc = False
            elif in_ml_str:
                if ch == "\\":
                    esc = True
                elif line.startswith('"""', i):
                    extra = 0
                    while extra < 2 and i + 3 < n and line[i + 3] == '"':
                        i += 1
                        extra += 1
                    in_ml_str = False
                    i += 2
            elif in_ml_lit:
                if line.startswith("'''", i):
                    extra = 0
                    while extra < 2 and i + 3 < n and line[i + 3] == "'":
                        i += 1
                        extra += 1
                    in_ml_lit = False
                    i += 2
            elif in_str:
                if ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                elif ch in "\r\n":
                    return None
            elif in_lit:
                if ch == "'":
                    in_lit = False
                elif ch in "\r\n":
                    return None
            elif ch in "\r\n":
                return None
            elif line.startswith('"""', i):
                in_ml_str = True
                i += 2
            elif line.startswith("'''", i):
                in_ml_lit = True
                i += 2
            elif ch == '"':
                in_str = True
            elif ch == "'":
                in_lit = True
            elif ch == "#":
                return None
            elif ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
                if depth == 0:
                    if ch != "}":
                        return None
                    prefix = first[: brace_start + 1]
                    if end_idx == start_idx:
                        body = first[brace_start + 1 : i]
                    else:
                        body = (
                            first[brace_start + 1 :]
                            + "".join(lines[start_idx + 1 : end_idx])
                            + line[:i]
                        )
                    return (prefix, body, line[i:]), end_idx
            i += 1
        if in_str or in_lit or (not in_ml_str and not in_ml_lit):
            return None
    return None


def _split_toml_inline_table_span(line: str) -> tuple[str, str, str] | None:
    """Split `<prefix>{<body>}<suffix>` for a top-level `mcp_servers = { ... }` assignment."""
    lines = line.splitlines(keepends=True)
    if not lines:
        return None
    found = _split_toml_inline_table_lines(lines, 0)
    return found[0] if found is not None else None


def _split_inline_table_entries(body: str) -> list[str]:
    """Split top-level comma-separated entries inside a TOML inline table body."""
    entries: list[str] = []
    start = 0
    depth = 0
    in_str = False
    in_lit = False
    in_ml_str = False
    in_ml_lit = False
    esc = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if esc:
            esc = False
        elif in_ml_str:
            if ch == "\\":
                esc = True
            elif body.startswith('"""', i):
                extra = 0
                while extra < 2 and i + 3 < n and body[i + 3] == '"':
                    i += 1
                    extra += 1
                in_ml_str = False
                i += 2
        elif in_ml_lit:
            if body.startswith("'''", i):
                extra = 0
                while extra < 2 and i + 3 < n and body[i + 3] == "'":
                    i += 1
                    extra += 1
                in_ml_lit = False
                i += 2
        elif in_str:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif in_lit:
            if ch == "'":
                in_lit = False
        elif body.startswith('"""', i):
            in_ml_str = True
            i += 2
        elif body.startswith("'''", i):
            in_ml_lit = True
            i += 2
        elif ch == '"':
            in_str = True
        elif ch == "'":
            in_lit = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            entry = body[start:i].strip()
            if entry:
                entries.append(entry)
            start = i + 1
        i += 1
    tail = body[start:].strip()
    if tail:
        entries.append(tail)
    return entries


def _rewrite_inline_mcp_servers_line(
    line: str,
    *,
    insert_entry: str | None = None,
) -> str | None:
    """Strip `tensor_grep` from a `mcp_servers = { ... }` line and optionally insert a new entry."""
    span = _split_toml_inline_table_span(line)
    if span is None:
        return line
    prefix, body, suffix = span
    removed = False
    kept = []
    for entry in _split_inline_table_entries(body):
        entry_key = _toml_assignment_key_path(entry)
        if entry_key is not None and entry_key[0] == "tensor_grep":
            removed = True
            continue
        kept.append(entry)
    if insert_entry is not None:
        kept.append(insert_entry)
    elif not removed:
        return line
    if not kept:
        return None
    return f"{prefix} {', '.join(kept)} {suffix}"


def _advance_toml_lex_state(
    line: str,
    depth: int,
    in_ml_str: bool,
    in_ml_lit: bool,
) -> tuple[int, bool, bool]:
    i, n = 0, len(line)
    in_str = False
    in_lit = False
    esc = False
    while i < n:
        ch = line[i]
        if esc:
            esc = False
        elif in_ml_str:
            if ch == "\\":
                esc = True
            elif line.startswith('"""', i):
                extra = 0
                while extra < 2 and i + 3 < n and line[i + 3] == '"':
                    i += 1
                    extra += 1
                in_ml_str = False
                i += 2
        elif in_ml_lit:
            if line.startswith("'''", i):
                extra = 0
                while extra < 2 and i + 3 < n and line[i + 3] == "'":
                    i += 1
                    extra += 1
                in_ml_lit = False
                i += 2
        elif in_str:
            if ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif in_lit:
            if ch == "'":
                in_lit = False
        elif line.startswith('"""', i):
            in_ml_str = True
            i += 2
        elif line.startswith("'''", i):
            in_ml_lit = True
            i += 2
        elif ch == '"':
            in_str = True
        elif ch == "'":
            in_lit = True
        elif ch == "#":
            break
        elif ch in "[{":
            depth += 1
        elif ch in "]}" and depth > 0:
            depth -= 1
        i += 1
    return depth, in_ml_str, in_ml_lit


def _strip_toml_tensor_grep_sections(content: str) -> str:
    """Remove [mcp_servers.tensor_grep] sections, subtables, dotted keys, and inline tables."""
    kept: list[str] = []
    lines = content.splitlines(keepends=True)
    current_table: tuple[str, ...] = ()
    skipping_section = False
    skipping_key = False
    depth = 0
    in_ml_str = False
    in_ml_lit = False
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        skip_line = skipping_section or skipping_key
        if depth == 0 and not in_ml_str and not in_ml_lit:
            parsed_hdr = _parse_toml_table_header(line.rstrip("\r\n"))
            if parsed_hdr is not None:
                hdr_path = _toml_key_path(parsed_hdr) or ()
                current_table = hdr_path
                skipping_section = hdr_path[:2] == ("mcp_servers", "tensor_grep")
                skip_line = skipping_section
            elif not skipping_section:
                key_path = _toml_assignment_key_path(line)
                if key_path is not None and (current_table + key_path)[:2] == (
                    "mcp_servers",
                    "tensor_grep",
                ):
                    skipping_key = True
                    skip_line = True
                elif key_path is not None and current_table + key_path == ("mcp_servers",):
                    rhs = line.split("=", 1)[1].lstrip() if "=" in line else ""
                    if rhs.startswith("{"):
                        found = _split_toml_inline_table_lines(lines, idx)
                        if found is None:
                            raise ValueError(
                                "Cannot safely parse inline or multiline 'mcp_servers' table. "
                                "Convert it to standard [mcp_servers.*] tables before modifying."
                            )
                        _, end_idx = found
                        block = "".join(lines[idx : end_idx + 1])
                        rewritten = _rewrite_inline_mcp_servers_line(block)
                        if rewritten is not None:
                            kept.append(rewritten)
                        idx = end_idx + 1
                        continue
        if not skip_line:
            kept.append(line)
        depth, in_ml_str, in_ml_lit = _advance_toml_lex_state(line, depth, in_ml_str, in_ml_lit)
        if depth == 0 and not in_ml_str and not in_ml_lit:
            skipping_key = False
        idx += 1
    return "".join(kept)


def _update_toml_codex(path: Path, add_entry: bool = True, *, home_dir: Path | None = None) -> bool:
    import tomllib

    content = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    stripped = _strip_toml_tensor_grep_sections(content).strip()
    tg_cmd_toml = json.dumps(_resolve_tg_command(home_dir), ensure_ascii=False)
    if add_entry:
        tg_inline = f'tensor_grep = {{ command = {tg_cmd_toml}, args = ["mcp"] }}'
        lines = stripped.splitlines(keepends=True) if stripped else []
        updated_inline = False
        current_table: tuple[str, ...] = ()
        depth = 0
        in_ml_str = False
        in_ml_lit = False
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            if depth == 0 and not in_ml_str and not in_ml_lit:
                parsed_hdr = _parse_toml_table_header(line.rstrip("\r\n"))
                if parsed_hdr is not None:
                    current_table = _toml_key_path(parsed_hdr) or ()
                    depth, in_ml_str, in_ml_lit = _advance_toml_lex_state(
                        line, depth, in_ml_str, in_ml_lit
                    )
                    idx += 1
                    continue
                key_path = _toml_assignment_key_path(line)
                if key_path is not None and current_table + key_path == ("mcp_servers",):
                    rhs = line.split("=", 1)[1].lstrip() if "=" in line else ""
                    if rhs.startswith("{"):
                        found = _split_toml_inline_table_lines(lines, idx)
                        if found is None:
                            raise ValueError(
                                f"Cannot safely update Codex TOML configuration '{path}': "
                                "inline or multiline 'mcp_servers' table cannot be parsed."
                            )
                        _, end_idx = found
                        block = "".join(lines[idx : end_idx + 1])
                        rewritten = _rewrite_inline_mcp_servers_line(block, insert_entry=tg_inline)
                        if rewritten is not None:
                            lines[idx : end_idx + 1] = [rewritten]
                            updated_inline = True
                            break
            depth, in_ml_str, in_ml_lit = _advance_toml_lex_state(line, depth, in_ml_str, in_ml_lit)
            idx += 1
        if updated_inline:
            new_content = "".join(lines) + "\n"
        else:
            block = f'[mcp_servers.tensor_grep]\ncommand = {tg_cmd_toml}\nargs = ["mcp"]\n'
            new_content = f"{stripped}\n\n{block}" if stripped else block
    else:
        new_content = f"{stripped}\n" if (stripped and stripped != content.strip()) else content
        if stripped != content.strip() and not stripped:
            new_content = ""

    if new_content != content:
        if new_content:
            try:
                parsed = tomllib.loads(new_content)
            except tomllib.TOMLDecodeError as exc:
                raise ValueError(
                    f"Cannot safely update Codex TOML configuration '{path}': {exc}. "
                    "Refusing to write invalid TOML."
                ) from exc
            if add_entry:
                servers = parsed.get("mcp_servers")
                if not isinstance(servers, dict) or not isinstance(
                    servers.get("tensor_grep"), dict
                ):
                    raise ValueError(
                        f"Cannot safely update Codex TOML configuration '{path}': "
                        "updated TOML does not contain [mcp_servers.tensor_grep]. "
                        "Refusing to write invalid TOML."
                    )
        _atomic_write_text(path, new_content)
        return True
    return False


def _find_managed_guidance_span(content: str) -> tuple[int, int] | None:
    """Return the (start, end) span of the tensor-grep managed block outside fenced code."""
    fence_char: str | None = None
    fence_len = 0
    block_start: int | None = None
    offset = 0
    for line in content.splitlines(keepends=True):
        stripped = line.lstrip(" ")
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[0]
            count = len(stripped) - len(stripped.lstrip(marker))
            if fence_char is None:
                fence_char = marker
                fence_len = count
            elif marker == fence_char and count >= fence_len and stripped[count:].strip() == "":
                fence_char = None
                fence_len = 0
        elif fence_char is None:
            if block_start is None:
                idx = line.find(START_SENTINEL)
                if idx != -1:
                    block_start = offset + idx
            else:
                idx = line.find(END_SENTINEL)
                if idx != -1:
                    return (block_start, offset + idx + len(END_SENTINEL))
        offset += len(line)
    return None


def _update_markdown_guidance(path: Path, add_entry: bool = True) -> bool:
    content = path.read_bytes().decode("utf-8-sig") if path.exists() else ""
    span = _find_managed_guidance_span(content)
    eol = "\r\n" if "\r\n" in content else "\n"
    block = GUIDANCE_BLOCK.replace("\n", eol)

    if add_entry:
        if span is not None:
            start, end = span
            new_content = content[:start] + block + content[end:]
        elif not content or not content.strip():
            new_content = block + eol
        else:
            new_content = content + eol + block + eol
        if new_content != content:
            _atomic_write_text(path, new_content)
            return True
    elif span is not None:
        start, end = span
        before = content[:start]
        after = content[end:]
        if not before.strip() and not after.strip():
            path.unlink(missing_ok=True)
            return True
        if after.startswith("\r\n"):
            after = after[2:]
        elif after.startswith("\n"):
            after = after[1:]
        if before.endswith("\r\n"):
            before = before[:-2]
        elif before.endswith("\n"):
            before = before[:-1]
        new_content = before + after
        if new_content != content:
            _atomic_write_text(path, new_content)
            return True
    return False


def install_agent_integration(
    target: str,
    home_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Install tensor-grep MCP integration and search guidance for an agent."""
    home = home_dir or Path.home()
    target_lower = target.lower()

    if target_lower == "all":
        results = {}
        all_files: list[str] = []
        for t in SUPPORTED_TARGETS:
            res = install_agent_integration(t, home_dir=home, dry_run=dry_run)
            results[t] = res
            all_files.extend(res.get("files", []))
        status = "dry_run" if dry_run else "installed"
        return {
            "target": "all",
            "status": status,
            "files": all_files,
            "details": results,
        }

    if target_lower not in SUPPORTED_TARGETS:
        raise ValueError(f"Unsupported agent target '{target}'. Supported: {SUPPORTED_TARGETS}")

    files_modified = []
    if target_lower == "claude":
        cfg = home / ".claude.json"
        md = home / ".claude" / "CLAUDE.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            _update_json_mcp(cfg, add_entry=True, home_dir=home)
            _update_markdown_guidance(md, add_entry=True)

    elif target_lower == "cursor":
        cfg = home / ".cursor" / "mcp.json"
        files_modified.append(cfg)
        if not dry_run:
            _update_json_mcp(cfg, add_entry=True, home_dir=home)

    elif target_lower == "codex":
        cfg = home / ".codex" / "config.toml"
        md = home / ".codex" / "AGENTS.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            _update_toml_codex(cfg, add_entry=True, home_dir=home)
            _update_markdown_guidance(md, add_entry=True)

    elif target_lower == "opencode":
        cfg = home / ".config" / "opencode" / "opencode.json"
        md = home / ".config" / "opencode" / "AGENTS.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            _update_json_mcp(cfg, add_entry=True, opencode=True, home_dir=home)
            _update_markdown_guidance(md, add_entry=True)

    elif target_lower == "qwen":
        cfg = home / ".qwen" / "settings.json"
        md = home / ".qwen" / "QWEN.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            _update_json_mcp(cfg, add_entry=True, home_dir=home)
            _update_markdown_guidance(md, add_entry=True)

    status = "dry_run" if dry_run else "installed"
    return {
        "target": target_lower,
        "status": status,
        "files": [str(f) for f in files_modified],
    }


def uninstall_agent_integration(
    target: str,
    home_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Uninstall tensor-grep MCP integration and search guidance for an agent."""
    home = home_dir or Path.home()
    target_lower = target.lower()

    if target_lower == "all":
        results = {}
        all_files: list[str] = []
        for t in SUPPORTED_TARGETS:
            res = uninstall_agent_integration(t, home_dir=home, dry_run=dry_run)
            results[t] = res
            all_files.extend(res.get("files", []))
        status = "dry_run" if dry_run else "uninstalled"
        return {
            "target": "all",
            "status": status,
            "files": all_files,
            "details": results,
        }

    if target_lower not in SUPPORTED_TARGETS:
        raise ValueError(f"Unsupported agent target '{target}'. Supported: {SUPPORTED_TARGETS}")

    files_modified = []
    if target_lower == "claude":
        cfg = home / ".claude.json"
        md = home / ".claude" / "CLAUDE.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            if cfg.exists():
                _update_json_mcp(cfg, add_entry=False, home_dir=home)
            if md.exists():
                _update_markdown_guidance(md, add_entry=False)

    elif target_lower == "cursor":
        cfg = home / ".cursor" / "mcp.json"
        files_modified.append(cfg)
        if not dry_run and cfg.exists():
            _update_json_mcp(cfg, add_entry=False, home_dir=home)

    elif target_lower == "codex":
        cfg = home / ".codex" / "config.toml"
        md = home / ".codex" / "AGENTS.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            if cfg.exists():
                _update_toml_codex(cfg, add_entry=False, home_dir=home)
            if md.exists():
                _update_markdown_guidance(md, add_entry=False)

    elif target_lower == "opencode":
        cfg = home / ".config" / "opencode" / "opencode.json"
        md = home / ".config" / "opencode" / "AGENTS.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            if cfg.exists():
                _update_json_mcp(cfg, add_entry=False, opencode=True, home_dir=home)
            if md.exists():
                _update_markdown_guidance(md, add_entry=False)

    elif target_lower == "qwen":
        cfg = home / ".qwen" / "settings.json"
        md = home / ".qwen" / "QWEN.md"
        files_modified.extend([cfg, md])
        if not dry_run:
            if cfg.exists():
                _update_json_mcp(cfg, add_entry=False, home_dir=home)
            if md.exists():
                _update_markdown_guidance(md, add_entry=False)

    status = "dry_run" if dry_run else "uninstalled"
    return {
        "target": target_lower,
        "status": status,
        "files": [str(f) for f in files_modified],
    }


def install_command(
    target: str = typer.Option(
        "all",
        "--target",
        "-t",
        help="Agent target to configure: claude, cursor, codex, opencode, qwen, or all.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Simulate configuration without writing files.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm installation without prompting.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON output.",
    ),
) -> None:
    """Configure AI coding agents (Claude Code, Cursor, Codex, OpenCode, Qwen) to use tensor-grep's built-in MCP server."""
    try:
        res = install_agent_integration(target=target, dry_run=dry_run)
    except (ValueError, OSError) as exc:
        if json_output:
            typer.echo(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if json_output:
        typer.echo(json.dumps(res, indent=2))
    else:
        typer.echo(f"tensor-grep MCP integration {res['status']} for {res['target']}")
        for f in res.get("files", []):
            typer.echo(f"  configured: {f}")


def uninstall_command(
    target: str = typer.Option(
        "all",
        "--target",
        "-t",
        help="Agent target to remove: claude, cursor, codex, opencode, qwen, or all.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Simulate removal without writing files.",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm uninstallation without prompting.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON output.",
    ),
) -> None:
    """Remove tensor-grep MCP integration and search guidance from AI coding agents."""
    try:
        res = uninstall_agent_integration(target=target, dry_run=dry_run)
    except (ValueError, OSError) as exc:
        if json_output:
            typer.echo(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from None

    if json_output:
        typer.echo(json.dumps(res, indent=2))
    else:
        typer.echo(f"tensor-grep MCP integration {res['status']} for {res['target']}")
        for f in res.get("files", []):
            typer.echo(f"  uninstalled: {f}")
