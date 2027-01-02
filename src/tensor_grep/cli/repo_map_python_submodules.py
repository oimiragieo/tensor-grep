"""Which submodules a Python `from` import loads."""

from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import Any

from tensor_grep.cli import lang_registry
from tensor_grep.cli import repo_map as _repo_map
from tensor_grep.cli.repo_map_cache import get_request_graph_memo, request_graph_memo
from tensor_grep.cli.repo_map_lang_python import (
    _python_module_candidates,
    _python_relative_base_dir,
)


def _python_submodule_file(directory: Path, name: str) -> Path | None:
    """`name/__init__.py` or `name.py` in `directory`, spelled as it is stored on disk."""
    for parts in ((name, "__init__.py"), (f"{name}.py",)):
        candidate = directory.joinpath(*parts)
        if not _repo_map._is_file_with_receipt(candidate):
            continue
        memo = get_request_graph_memo()
        listing = memo["dir_listings"].get(directory) if memo is not None else None
        if listing is None:
            try:
                listing = frozenset(os.listdir(directory))
            except OSError:
                return None
            if memo is not None:
                memo["dir_listings"][directory] = listing
        # Windows and macOS find `server.py` for `Server`; Python does not import it.
        if parts[0] in listing:
            return candidate
    return None


def _python_package_binds(init_file: Path, name: str) -> bool:
    """Whether the package's own code defines `name`, which then wins over a submodule."""
    try:
        if _repo_map._file_size_with_receipt(init_file) > _repo_map._max_parse_bytes():
            return False
        tree = _repo_map._cached_ast_parse(lang_registry.read_source_text(init_file))
    except (OSError, SyntaxError, UnicodeError):
        return False
    found = False
    statements: list[ast.AST] = list(tree.body)
    while statements:
        node = statements.pop()
        bound: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound = [node.name]
        elif isinstance(node, ast.Assign) or (
            isinstance(node, ast.AnnAssign) and node.value is not None
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bound = [
                leaf.id
                for target in targets
                for leaf in ast.walk(target)
                if isinstance(leaf, ast.Name) and isinstance(leaf.ctx, ast.Store)
            ]
        elif isinstance(node, ast.ImportFrom):
            # `from . import x` inside the package loads the submodule `x` itself.
            own = (node.level == 1 and not node.module) or (
                not node.level and (node.module or "").split(".")[-1] == init_file.parent.name
            )
            if own and any(a.name == name and a.asname in {None, name} for a in node.names):
                return False  # also as the fallback of a `try`
            bound = [
                alias.asname or alias.name
                for alias in node.names
                if not own or alias.asname not in {None, alias.name}
            ]
        elif isinstance(node, ast.Import):
            itself = f"{init_file.parent.name}.{name}"  # `import app.x as x`
            if any(a.asname == name and f".{a.name}".endswith(f".{itself}") for a in node.names):
                return False
            bound = [alias.asname or alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, (ast.If, ast.Try)):
            statements.extend(ast.iter_child_nodes(node))
        elif isinstance(node, ast.ExceptHandler):
            statements.extend(node.body)
        found = found or name in bound
    return found


def _python_submodule(
    importer_path: Path,
    module: str,
    name: str,
    repo_root: Path | str | None,
    level: int,
) -> Path | None:
    """The file `from <module> import <name>` loads as a submodule, if any.

    An empty `module` is `from . import <name>`.
    """
    if module:
        paths = _python_module_candidates(importer_path, module, repo_root, level=level)["paths"]
    else:
        paths = [_python_relative_base_dir(importer_path, level) / "__init__.py"]
    for path in paths:
        if _repo_map._is_file_with_receipt(path):
            if path.name != "__init__.py" or _python_package_binds(path, name):
                return None
            return _python_submodule_file(path.parent, name)
    for path in paths:  # a namespace package has no `__init__.py`
        if path.name == "__init__.py" and (hit := _python_submodule_file(path.parent, name)):
            return hit
    return None


def _python_expand_submodules(
    importer_path: Path, entries: list[dict[str, Any]], repo_root: Path | str | None
) -> list[dict[str, Any]]:
    """One entry for each submodule a `from` import loads, and one for the package's own names."""
    expanded: list[dict[str, Any]] = []
    with request_graph_memo():
        for entry in entries:
            plain = {key: value for key, value in entry.items() if key != "names"}
            module, level = str(entry.get("module", "")), int(entry.get("level", 0) or 0)
            if entry.get("from_package"):
                if _python_submodule(importer_path, "", module, repo_root, level):
                    del plain["from_package"]
                expanded.append(plain)
                continue
            names = entry.get("names") or []
            found = [
                name
                for name in names
                if _python_submodule(importer_path, module, name, repo_root, level)
            ]
            expanded.extend({**plain, "module": f"{module}.{name}"} for name in found)
            if not found or len(found) < len(names):
                expanded.append(plain)
    return expanded
