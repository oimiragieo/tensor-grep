"""Rust module-path rules: which files `mod` names and where a module path leads.

Split out of `repo_map_lang_rust.py`; `repo_map` patch targets are read late, as there.
"""

from __future__ import annotations

import importlib
import os
import re
import sys
import time
import tomllib
from bisect import bisect_right
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from tensor_grep.cli.repo_map_cache import _mtime_aware_cache, get_request_graph_memo
from tensor_grep.cli.symbols_cache import (
    authenticated_content_root,
    authenticated_scan_paths,
    content_build_memo,
)
from tensor_grep.io.project_path import join_project_path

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


# An unclosed comment or string runs to the end: rescanning from each later opener is quadratic.
# shortcut: block comments are not nested-aware; use the tree-sitter parse if that ever matters.
_RUST_NON_CODE = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)|(?<!\w)b?r(\#*)".*?(?:"\1|\Z)|"(?:\\.|[^"\\])*(?:"|\\?\Z)"""
    r"""|'(?:\\.[^'\n]*|[^\\'\n])'""",
    re.DOTALL,
)
_RUST_MOD_OR_BRACE = re.compile(
    r"\bmod\s+(?:r\#)?(?P<name>\w+)\s*(?P<end>[;{])|(?P<open>\{)|(?P<close>\})"
)


def _rust_code_only(source: str) -> str:
    return _RUST_NON_CODE.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), source)


_RUST_PUB_USE = re.compile(r"^(\s*)pub(?:\s*\([^)]*\)\s*|\s+)(?=use\s)")


def _rust_strip_use_visibility(lines: list[str]) -> list[str]:
    """``lines`` with the `pub` taken off a re-export, so the `use` scanners read it."""
    if not any(_RUST_PUB_USE.match(line) for line in lines):
        return lines
    # Only where it is code: a `pub use` inside a comment or a string stays unread.
    code = _rust_code_only("\n".join(lines)).split("\n")
    return [
        _RUST_PUB_USE.sub(r"\1", line) if _RUST_PUB_USE.match(real) else line
        for line, real in zip(lines, code, strict=True)
    ]


# (file-backed module declarations, `a::b` when `mod b;` sits inside inline `mod a {}`;
# brace offsets; inline modules open after each brace)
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


def _rust_case_matches_disk(path: Path) -> bool:
    """False if only letter case differs: the type `Invoice` is not the module `invoice.rs`."""
    named = path.parent if path.name == "mod.rs" else path
    signed = _rust_signed_sources()
    if signed is not None:
        real = signed.get(_path_key(path.parent), {}).get(_path_key(path), path)
        return (real.parent if path.name == "mod.rs" else real).name == named.name

    def build() -> frozenset[str]:
        try:
            return frozenset(os.listdir(named.parent))
        except OSError:
            return frozenset()

    names = _remembered(("rust_names", str(named.parent)), build)
    return named.name in names or named.name.lower() not in {name.lower() for name in names}


def _rust_binds_name(importer: Path, name: str) -> bool:
    """Whether ``importer`` has a module `name` or imports something under that name."""
    word = re.escape(name)
    pattern = (
        rf"\bmod\s+(?:r\#)?{word}\b|\bas\s+{word}\b(?!\s*::)"
        rf"|\buse\s[^;]*::[^;]*\b{word}\s*(?:[;,}}]|::\s*\{{\s*self\b)"
    )
    return _remembered(
        ("rust_binds", str(importer), name),
        lambda: re.search(pattern, _rust_file_facts(importer)[0]) is not None,
    )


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
        return _rust_module_files(origin.joinpath(*rest)), []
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


def _rust_is_external_crate(importer: Path, name: str, crate_entry: Path | None) -> bool:
    """Only `std`, and only while nothing local may answer to it.

    `core`, `alloc`, `test` and `proc_macro` are ordinary local names, and a dependency is not
    evidence: it can be redirected to a local file. A missed caller is worse than an extra one.
    """
    if name != "std":
        return False
    for directory in (importer.parent, _rust_module_base_dir(importer)):
        if any(map(_rust_is_file, (directory / f"{name}.rs", directory / name / "mod.rs"))):
            return False
    local = (
        rf"\bmod\s+(?:r\#)?{name}\b|\bas\s+{name}\b"
        rf"|\buse\s+(?:crate|self|super)\b[^;]*\b{name}\b"
    )
    manifest = _rust_nearest_manifest(importer)
    if manifest:
        data = _rust_manifest_data(manifest)
        if data is None or _rust_declares_crate(data, name):
            return False
    roots = (
        [crate_entry.with_name("lib.rs"), crate_entry.with_name("main.rs")] if crate_entry else []
    )
    for path in (importer, *roots):
        if _rust_is_file(path) and re.search(local, _rust_file_facts(path)[0]):
            return False
    # A top-level local glob puts names in scope that this file never spells.
    code, scan = _rust_file_facts(importer)
    return not any(
        not _rust_inline_at(scan, match.start())
        for match in re.finditer(r"\buse\s+(?:crate|self|super)\b[^;]*\*", code)
    )


def _rust_nearest_manifest(importer: Path, stop: Path | None = None) -> Path | None:
    for directory in importer.parents:
        manifest = directory / "Cargo.toml"
        if _rust_is_file(manifest):
            return manifest
        if directory == stop:
            break
    return None


def _toml_table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rust_manifest_data(manifest: Path) -> dict[str, Any] | None:
    """The parsed manifest, or None when it cannot be read or parsed."""

    def build() -> dict[str, Any] | None:
        try:
            return tomllib.loads(_self._read_text_with_receipt(manifest))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return None

    return _remembered(("rust_manifest", str(manifest)), build)


def _rust_declares_crate(data: dict[str, Any], name: str) -> bool:
    """Whether the manifest names its package, library or a (renamed) dependency ``name``."""
    tables = [data, *map(_toml_table, _toml_table(data.get("target")).values())]
    kinds = ("dependencies", "dev-dependencies", "build-dependencies")
    own = [_toml_table(data.get(key)).get("name") for key in ("package", "lib")]
    return name in own or any(
        name in _toml_table(table.get(kind)) for table in tables for kind in kinds
    )


def _rust_own_library_entry(
    importer: Path, crate_name: str, repo_root: Path | str | None
) -> Path | None:
    """The library root ``crate_name`` names: the importer's own, or a path dependency's."""
    manifest = _rust_nearest_manifest(importer, _self._normalized_repo_root(repo_root))
    if manifest is None:
        return None
    data = _rust_manifest_data(manifest)
    if data is None:
        return None
    library, package = _toml_table(data.get("lib")), _toml_table(data.get("package"))
    name = str(library.get("name") or package.get("name") or "")
    if _self._normalize_rust_crate_name(name) != crate_name:
        named = package.get("build")  # `true` means the default
        script = join_project_path(manifest.parent, named if isinstance(named, str) else "build.rs")
        in_script = script is not None and importer == Path(os.path.normpath(script))
        found = _rust_path_dependencies(manifest, data, in_script).get(crate_name)
        if found is None:
            return None
        manifest = found / "Cargo.toml"
        data = _rust_manifest_data(manifest) if _rust_is_file(manifest) else None
        if data is None:
            return None
        library = _toml_table(data.get("lib"))
    named = join_project_path(manifest.parent, str(library.get("path", "src/lib.rs")))
    if named is None:
        return None
    entry = _self._resolved_input_path(named)
    return entry if _rust_is_file(entry) else None


def _rust_path_dependencies(
    manifest: Path, data: dict[str, Any], in_script: bool
) -> dict[str, Path]:
    """Name that code uses -> folder, for every dependency the manifest gives a path."""

    def build() -> dict[str, Path]:
        tables = [data, *map(_toml_table, _toml_table(data.get("target")).values())]
        names: dict[str, Path] = {}
        workspace: tuple[Path, dict[str, Any]] | None = None
        # A build script sees only its own table. Other files get that one last: a module of
        # the script is not recognised as such.
        kinds: tuple[str, ...] = ("build-dependencies",)
        if not in_script:
            kinds = ("dependencies", "dev-dependencies", *kinds)
        for kind in kinds:
            keys: dict[str, Path] = {}
            libraries: dict[str, Path] = {}
            for key, spec in (item for t in tables for item in _toml_table(t.get(kind)).items()):
                spec, base = _toml_table(spec), manifest.parent
                if spec.get("workspace") is True:
                    workspace = workspace or _rust_workspace_dependencies(manifest)
                    base, spec = workspace[0], _toml_table(workspace[1].get(key))
                path = spec.get("path")
                folder = join_project_path(base, path) if isinstance(path, str) else None
                if folder is None:
                    continue
                folder = Path(os.path.normpath(folder))
                keys.setdefault(_self._normalize_rust_crate_name(key), folder)
                # Not renamed: code uses the library's own name, which can differ from the key.
                if "package" not in spec:
                    found = folder / "Cargo.toml"
                    own = (_rust_manifest_data(found) or {}) if _rust_is_file(found) else {}
                    library = str(_toml_table(own.get("lib")).get("name") or "")
                    libraries.setdefault(_self._normalize_rust_crate_name(library), folder)
            for name, folder in (*keys.items(), *libraries.items()):
                names.setdefault(name, folder)
        return names

    return _remembered(("rust_path_dependencies", str(manifest), str(in_script)), build)


def _rust_workspace_dependencies(manifest: Path) -> tuple[Path, dict[str, Any]]:
    """The workspace folder above ``manifest`` and its shared dependency table."""
    for base in manifest.parents:
        root = base / "Cargo.toml"
        workspace = (_rust_manifest_data(root) or {}) if _rust_is_file(root) else {}
        if "workspace" in workspace:
            shared = _toml_table(workspace["workspace"]).get("dependencies")
            return base, _toml_table(shared)
    return manifest.parent, {}


# (monotonic deadline, flag) for the file being scanned; set by the refs/callers loops.
_SCAN_DEADLINE: ContextVar[tuple[float, Any] | None] = ContextVar("tg_rust_scan", default=None)
_monotonic = time.monotonic


def _rust_scan_expired() -> bool:
    limit = _SCAN_DEADLINE.get()
    if limit is None or _monotonic() < limit[0]:
        return False
    limit[1].hit = True
    return True


def _rust_capture_pattern(*names: str) -> re.Pattern[str]:
    """`{name}`, `{name:..}`, or `name$` as a width or precision; `{{..}}` is escaped braces."""
    joined = "(?:" + "|".join(re.escape(name) for name in sorted(names)) + ")"
    before = r"(?:(?<!\w)|(?<=[<>^+\-#.:]0))"  # `0MAX$` is the zero flag, then MAX
    sized = rf"[^{{}}:\"]*:[^{{}}\"]*?{before}{joined}\$"
    return re.compile(rf"(?<!\{{)(?:\{{\{{)*\{{(?:{joined}[:}}]|{sized})")


# Attributes whose arguments are expressions: thiserror, displaydoc, builder and rstest.
_RUST_EXPRESSION_ATTRIBUTES = frozenset({"error", "display", "default", "values", "with"})


def _rust_mark_token_tree(
    children: list[Any],
    live: bool,
    in_attribute: bool,
    call_ids: set[int],
    macro_name_ids: set[int],
) -> list[bool]:
    """Mark call and macro names in one pass: a sibling lookup per token is cubic.

    Returns, per child, whether its tokens are code: always inside a macro, and in an attribute
    only after `=` or in the arguments of an expression attribute (not `cfg(all(unix))`).
    """
    kinds = [child.type for child in children]
    opened: list[int] = []
    closed: dict[int, int] = {}
    for index, kind in enumerate(kinds):
        if kind in {"<", "<<"}:
            opened.extend([index] * len(kind))
        elif kind in {">", ">>"}:
            for _ in kind:
                if opened:
                    closed[opened.pop()] = index
    lives: list[bool] = []
    assigned = False
    for index, child in enumerate(children):
        if in_attribute and kinds[index] in {"=", ","}:
            assigned = kinds[index] == "="
        arguments = (
            in_attribute
            and index > 0
            and kinds[index] == "token_tree"
            and (children[index - 1].text or b"").decode() in _RUST_EXPRESSION_ATTRIBUTES
        )
        lives.append(live or assigned or arguments)
        after = index + 1
        if kinds[after : after + 2] == ["!", "token_tree"]:
            macro_name_ids.add(child.id)
        if not lives[index] or (index and kinds[index - 1] in {"fn", "struct", "enum"}):
            continue
        if kinds[after : after + 2] == ["::", "<"]:
            after = closed.get(after + 1, len(kinds)) + 1
        if after < len(kinds) and kinds[after] == "token_tree":
            opening = children[after].child(0)
            if opening is not None and opening.type == "(":
                call_ids.add(child.id)
    return lives
