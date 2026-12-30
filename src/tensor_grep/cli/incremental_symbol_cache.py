"""Python import target resolver."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from tensor_grep.io.project_path import join_project_path


@lru_cache(maxsize=8192)
def _normalized_path_str(path_str: str) -> Path:
    p = Path(path_str)
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def _normalized_path(path: Path | str) -> Path:
    return _normalized_path_str(str(path))


def _is_within_root(candidate: Path, root: Path | None) -> bool:
    if root is None:
        return True
    try:
        return candidate.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _probe_module_file(base_dir: Path, parts: list[str], root: Path | None) -> Path | None:
    if not parts:
        init_file = base_dir / "__init__.py"
        if init_file.is_file() and _is_within_root(init_file, root):
            return _normalized_path(init_file)
        return None
    py_file = base_dir.joinpath(*parts).with_suffix(".py")
    if py_file.is_file() and _is_within_root(py_file, root):
        return _normalized_path(py_file)
    pkg_init = base_dir.joinpath(*parts, "__init__.py")
    if pkg_init.is_file() and _is_within_root(pkg_init, root):
        return _normalized_path(pkg_init)
    return None


def _candidate_package_roots(importer: Path, root: Path | None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path | None) -> None:
        if p is None:
            return
        norm = _normalized_path(p)
        key = str(norm)
        if key not in seen:
            seen.add(key)
            roots.append(norm)

    if root is not None:
        _add(root)
        src_dir = root / "src"
        if src_dir.is_dir():
            _add(src_dir)

    current = importer.parent
    _add(current)
    if root is not None and _is_within_root(current, root):
        while current != root and current.parent != current:
            current = current.parent
            _add(current)

    pkg_top = importer.parent
    while (pkg_top / "__init__.py").is_file():
        parent = pkg_top.parent
        if parent == pkg_top:
            break
        pkg_top = parent
    _add(pkg_top)
    return roots


def resolve_python_import_target(
    importer_path: Path | str,
    module_name: str,
    repo_root: Path | str | None = None,
    *,
    level: int = 0,
    imported_names: tuple[str, ...] | list[str] = (),
) -> Path | None:
    """Resolve an intra-package or relative Python import to a local `.py` file path.

    Handles both relative imports (`from . import detail_tier`, `from ..cli import detail_tier`)
    and intra-package absolute imports (`from tensor_grep.cli import detail_tier`,
    `import tensor_grep.cli.detail_tier`), returning `None` when no local file exists.
    """
    importer = _normalized_path(importer_path)
    root = _normalized_path(repo_root) if repo_root is not None else None
    parts = [part for part in module_name.split(".") if part]
    if join_project_path(importer.parent, *parts, *imported_names) is None:
        return None
    clean_names = [name for name in imported_names if name and name != "*"]

    if level > 0:
        base_dir = importer.parent
        for _ in range(max(0, level - 1)):
            base_dir = base_dir.parent
        for name in clean_names:
            hit = _probe_module_file(base_dir, [*parts, name], root)
            if hit is not None:
                return hit
        return _probe_module_file(base_dir, parts, root)

    if not parts:
        return None

    for search_root in _candidate_package_roots(importer, root):
        for name in clean_names:
            hit = _probe_module_file(search_root, [*parts, name], root)
            if hit is not None:
                return hit
        hit = _probe_module_file(search_root, parts, root)
        if hit is not None:
            return hit
    return None
