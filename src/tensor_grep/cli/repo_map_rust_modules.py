"""Rust module-path rules: which files `mod` names and where a module path leads.

Split out of `repo_map_lang_rust.py`; `repo_map` patch targets are read late, as there.
"""

from __future__ import annotations

import importlib
import os
import re
import sys
from bisect import bisect_right
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from tensor_grep.cli.repo_map_cache import _mtime_aware_cache, get_request_graph_memo
from tensor_grep.cli.symbols_cache import (
    authenticated_content_root,
    authenticated_scan_paths,
    content_build_memo,
)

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

_Built = TypeVar("_Built")


def _remembered(key: tuple[str, ...], build: Callable[[], _Built]) -> _Built:
    """``build()``, once per receipt collection or graph request; every time outside both."""
    memo: dict[Any, Any] | None = content_build_memo()
    if memo is None:
        graph = get_request_graph_memo()
        memo = None if graph is None else graph.setdefault("rust_modules", {})
    if memo is None:
        return build()
    if key not in memo:
        memo[key] = build()
    built: _Built = memo[key]
    return built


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

    def build() -> tuple[str, _RustModuleScan]:
        try:
            return _rust_cached_file_facts(str(path))
        except (OSError, UnicodeDecodeError):
            return "", ([], [], [])

    # The mtime cache stands aside while receipts are collected, so remember it here too.
    return _remembered(("rust_file_facts", str(path)), build)


def _path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _rust_signed_sources() -> dict[str, dict[str, Path]] | None:
    """Signed ``.rs`` scan paths by directory, when a prepare is bound to a signed file list."""
    signed = authenticated_scan_paths()
    if signed is None:
        return None

    def build() -> dict[str, dict[str, Path]]:
        sources: dict[str, dict[str, Path]] = {}
        for name in signed:
            if name.endswith(".rs"):
                directory = sources.setdefault(_path_key(os.path.dirname(name)), {})
                directory[_path_key(name)] = Path(name)
        return sources

    return _remembered(("rust_signed",), build)


def _rust_is_file(path: Path) -> bool:
    """A file the session did not sign is not there: probing it would stale the session."""
    root = authenticated_content_root()
    if root is not None and not Path(_path_key(path)).is_relative_to(_path_key(root)):
        return False
    signed = _rust_signed_sources()
    if signed is not None and path.suffix == ".rs":
        if _path_key(path) not in signed.get(_path_key(path.parent), {}):
            return False
    return bool(_self._is_file_with_receipt(path))


def _rust_declared_names(directory: Path) -> dict[str, set[str]]:
    """Module name -> the files directly in ``directory`` that declare it."""

    def build() -> dict[str, set[str]]:
        signed = _rust_signed_sources()
        sources = (
            directory.glob("*.rs")
            if signed is None
            else signed.get(_path_key(directory), {}).values()
        )
        declared: dict[str, set[str]] = {}
        for source in sources:
            for name in _rust_file_facts(source)[1][0]:
                declared.setdefault(name, set()).add(source.name)
        return declared

    return _remembered(("rust_declared", str(directory)), build)


def _rust_is_crate_root(path: Path) -> bool:
    parent = path.parent
    if path.name in {"lib.rs", "main.rs"}:
        return True
    if path.name == "build.rs":
        return _rust_is_file(parent / "Cargo.toml")
    # A session rooted in `tests/` cannot see the manifest above it; `src/tests/` is a module.
    root = authenticated_content_root() if parent.parent.name != "src" else None
    in_target_dir = (parent.name, parent.parent.name) == ("bin", "src") or (
        parent.name in {"tests", "examples", "benches"}
        and (
            (root is not None and _path_key(root) == _path_key(parent))
            or _rust_is_file(parent.parent / "Cargo.toml")
        )
    )
    # A file there that a neighbour declares is that neighbour's module, not a target.
    return in_target_dir and not _rust_declared_names(parent).get(path.stem, set()) - {path.name}


def _rust_module_base_dir(module_file: Path) -> Path:
    """Directory holding the children of the module defined by ``module_file``."""
    if module_file.name == "mod.rs" or _rust_is_crate_root(module_file):
        return _self._resolved_input_path(module_file.parent)
    return _self._resolved_input_path(module_file.parent / module_file.stem)


def _rust_module_file_for_declaration(module_file: Path, module_name: str) -> Path | None:
    # Beside the file second: a custom Cargo target is a crate root that no name reveals.
    for directory in (_rust_module_base_dir(module_file), module_file.parent):
        base = directory.joinpath(*module_name.split("::"))
        for candidate in (base.parent / f"{base.name}.rs", base / "mod.rs"):
            resolved = _self._resolved_input_path(candidate)
            if _rust_is_file(resolved):
                return resolved
    return None


def _rust_path_from_file_module(path: str, inline: list[str]) -> str:
    """Rewrite a `self::`/`super::` path written inside inline modules as seen from the file."""
    parts = [part.strip() for part in path.split("::")]
    if not inline or parts[0] not in {"self", "super"}:
        return path
    if parts[0] == "self":
        return "::".join(["self", *inline, *parts[1:]])
    supers = next((i for i, part in enumerate(parts) if part != "super"), len(parts))
    if supers <= len(inline):
        return "::".join(["self", *inline[: len(inline) - supers], *parts[supers:]])
    return "::".join(parts[len(inline) :])


def _rust_declares_module(module_file: Path, module_parts: list[str]) -> bool:
    if not _rust_is_file(module_file):
        return False
    declared = set(_rust_file_facts(module_file)[1][0])
    return any("::".join(module_parts[: end + 1]) in declared for end in range(len(module_parts)))


def _rust_module_files(base: Path) -> list[Path]:
    """The two files that may define the module at ``base``."""
    # A malformed module name (e.g. a mis-parsed doc comment) can leave an empty final
    # component, which makes ``with_suffix`` raise; skip the sibling rather than crash.
    try:
        return [base.with_suffix(".rs"), base / "mod.rs"]
    except ValueError:
        return [base / "mod.rs"]


def _rust_relative_files(
    importer: Path, origin: Path, parts: list[str], limit: Path | None
) -> tuple[list[Path], list[Path]]:
    """(files, guesses) for a path walked from the module whose children live in ``origin``."""
    rest = parts[1:] if parts[0] == "self" else parts
    child = ""
    while rest and rest[0] == "super":
        child, origin, rest = origin.name, origin.parent, rest[1:]
    if child and limit is not None and not origin.is_relative_to(limit):
        return [], []  # above the crate root
    if rest and rest[0] == "self":
        rest = rest[1:]
    if rest:
        return _rust_module_files(_self._resolved_input_path(origin.joinpath(*rest))), []
    # A bare `self` / `super` chain names a module itself, not something below `origin`.
    if parts[0] not in {"self", "super"}:
        return [], []
    if not child:
        return [importer], []
    files = [origin.parent / f"{origin.name}.rs", origin / "mod.rs"]
    roots = [origin / "lib.rs", origin / "main.rs"]
    declaring = [root for root in roots if _rust_declares_module(root, [child])]
    # Neither root declares the child: both are only guesses.
    return [*files, *declaring], [] if declaring else roots
