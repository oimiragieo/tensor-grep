"""Rust module-path rules: which files `mod` names and where a module path leads.

Split out of `repo_map_lang_rust.py`; `repo_map` patch targets are read late, as there.
"""

from __future__ import annotations

import importlib
import re
import sys
from bisect import bisect_right
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.cli.repo_map_cache import _mtime_aware_cache
from tensor_grep.cli.symbols_cache import content_build_memo

if TYPE_CHECKING:
    from tensor_grep.cli import repo_map as _self
else:

    class _RepoMapProxy:
        """Late-binding view of `tensor_grep.cli.repo_map`."""

        __slots__ = ()

        def __getattr__(self, name: str) -> Any:
            module = sys.modules.get("tensor_grep.cli.repo_map")
            if module is None:
                module = importlib.import_module("tensor_grep.cli.repo_map")
            return getattr(module, name)

    _self = _RepoMapProxy()


# shortcut: block comments are not nested-aware; use the tree-sitter parse if that ever matters.
_RUST_NON_CODE = re.compile(
    r"""//[^\n]*|/\*.*?\*/|(?<!\w)b?r(\#*)".*?"\1|"(?:\\.|[^"\\])*"|'(?:\\.[^'\n]*|[^\\'\n])'""",
    re.DOTALL,
)
_RUST_MOD_OR_BRACE = re.compile(
    r"\bmod\s+(?:r\#)?(?P<name>\w+)\s*(?P<end>[;{])|(?P<open>\{)|(?P<close>\})"
)


def _rust_code_only(source: str) -> str:
    return _RUST_NON_CODE.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), source)


# (file-backed module declarations, brace offsets, inline modules open after each brace)
_RustModuleScan = tuple[list[str], list[int], list[tuple[str, ...]]]


def _rust_scan_modules(code: str) -> _RustModuleScan:
    declared: list[str] = []
    offsets: list[int] = []
    stacks: list[tuple[str, ...]] = []
    blocks: list[str] = []  # one per open brace: the inline module name, else ""
    for match in _RUST_MOD_OR_BRACE.finditer(code):
        if match.group("open"):
            blocks.append("")
        elif match.group("close"):
            del blocks[-1:]
        elif match.group("end") == "{":
            blocks.append(match.group("name"))
        else:
            # `#[path = ...]` is not followed: the declared name is the best lead.
            declared.append("::".join([*filter(None, blocks), match.group("name")]))
            continue
        offsets.append(match.end())
        stacks.append(tuple(filter(None, blocks)))
    return declared, offsets, stacks


def _rust_inline_at(scan: _RustModuleScan, offset: int) -> tuple[str, ...]:
    """Inline modules open at ``offset``."""
    index = bisect_right(scan[1], offset)
    return scan[2][index - 1] if index else ()


def _rust_mod_declarations(source: str) -> list[str]:
    """Modules that live in their own file, `a::b` when `mod b;` sits inside inline `mod a {}`."""
    return _rust_scan_modules(_rust_code_only(source))[0]


@_mtime_aware_cache(maxsize=1024)
def _rust_cached_file_facts(path_str: str) -> tuple[str, _RustModuleScan]:
    code = _rust_code_only(_self._read_text_with_receipt(Path(path_str)))
    return code, _rust_scan_modules(code)


def _rust_file_facts(path: Path) -> tuple[str, _RustModuleScan]:
    """A file's code without comments and literals, and its module scan; empty if unreadable."""
    memo = content_build_memo()  # the mtime cache stands aside while receipts are collected
    key = ("rust_file_facts", str(path))
    if memo is not None and key in memo:
        cached: tuple[str, _RustModuleScan] = memo[key]
        return cached
    try:
        facts = _rust_cached_file_facts(str(path))
    except (OSError, UnicodeDecodeError):
        facts = "", ([], [], [])
    if memo is not None:
        memo[key] = facts
    return facts
