"""Lightweight YASA/TaintRadar-style UAST + intraprocedural & 1-hop taint pass.

Supports Python, JavaScript, TypeScript, and Rust with:
- Tree-sitter AST parsing (bounded per-file byte, AST node, depth, and aggregate budgets)
- Fail-closed opened-object confinement (O_NOFOLLOW + fstat/lstat identity + parent checks)
- Intraprocedural def-use edge tracking + 1-hop intra-file helper summaries
- Multi-origin taint propagation, branch-conservative joins, and category-specific sanitizers
"""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from tensor_grep.cli._ast_scan_paths import annotate_taint
from tensor_grep.cli.ast_taint_flow import (
    _NESTED_FUNCTION_TYPES,
    MAX_AST_DEPTH,
    DefUseEdge,
    TaintFlow,
    _analyze_scope_statements,
    _build_helper_summary,
    _extract_handler_params,
    _HelperSummary,
    _TaintState,
    _TaintTracker,
)
from tensor_grep.cli.lang_suffixes import TS_SUFFIXES
from tensor_grep.io.confined import expand_system_link

__all__ = [
    "MAX_AST_DEPTH",
    "MAX_TAINT_AST_NODES",
    "MAX_TAINT_FILES",
    "MAX_TAINT_FILE_BYTES",
    "MAX_TAINT_TOTAL_BYTES",
    "MAX_TAINT_TOTAL_NODES",
    "DefUseEdge",
    "TaintFlow",
    "TaintScanResult",
    "analyze_source_taint",
    "attach_taint_findings_to_scan_payload",
    "detect_taint_language",
    "scan_file_taint",
    "scan_files_taint",
]

MAX_TAINT_FILE_BYTES = 512 * 1024
MAX_TAINT_AST_NODES = 25_000
MAX_TAINT_FILES = 500
MAX_TAINT_TOTAL_BYTES = 16 * 1024 * 1024
MAX_TAINT_TOTAL_NODES = 500_000

_LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    **dict.fromkeys(TS_SUFFIXES, "typescript"),
    ".rs": "rust",
}


@dataclass(frozen=True)
class TaintScanResult:
    """Aggregate taint analysis result across one or more files."""

    flows: tuple[TaintFlow, ...]
    skipped_files: tuple[dict[str, str], ...]
    files_scanned: int
    incomplete: bool = False
    partial_reason: str | None = None
    timed_out: bool = False
    total_bytes: int = 0
    total_nodes: int = 0
    files_examined: int = 0


def detect_taint_language(path: str | Path) -> str | None:
    return _LANGUAGE_BY_SUFFIX.get(Path(path).suffix.lower())


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(reparse_attr and (file_attrs & reparse_attr))


def _stat_is_reparse_or_symlink(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(reparse_attr and (file_attrs & reparse_attr))


_WIN_FILE_READ_API: tuple[Any, Any, Any, Any] | None = None


def _get_win_file_api() -> tuple[Any, Any, Any, Any]:
    global _WIN_FILE_READ_API
    if _WIN_FILE_READ_API is None:
        import ctypes
        from ctypes import wintypes

        ctypes_mod: Any = ctypes
        kernel32 = ctypes_mod.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create_file.restype = wintypes.HANDLE
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        _WIN_FILE_READ_API = (
            ctypes,
            create_file,
            close_handle,
            ctypes.c_void_p(-1).value,
        )
    return _WIN_FILE_READ_API


def _win_open_nontraversing_fd(path: Path, *, directory: bool) -> int:
    import msvcrt

    ctypes, create_file, close_handle, invalid_handle = _get_win_file_api()
    # Pin parent directories with FILE_SHARE_READ | FILE_SHARE_WRITE (3) to deny rename/delete;
    # open leaf files with GENERIC_READ + full share + FILE_FLAG_OPEN_REPARSE_POINT.
    desired_access = 0 if directory else 0x80000000
    share_mode = 3 if directory else 7
    flags_attrs = 0x02200000 if directory else 0x00200000
    handle = create_file(
        os.path.abspath(path),
        desired_access,
        share_mode,
        None,
        3,
        flags_attrs,
        None,
    )
    if handle in (None, invalid_handle):
        if _is_reparse_or_symlink(path):
            raise ValueError(f"Refusing symlink or reparse point: {path}")
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        open_flags = os.O_RDONLY | (0 if directory else getattr(os, "O_BINARY", 0))
        msvcrt_mod: Any = msvcrt
        fd = int(msvcrt_mod.open_osfhandle(handle, open_flags))
        handle = None
        return fd
    finally:
        if handle is not None:
            close_handle(handle)


def _open_pinned_dir_chain(
    anchor_root: Path, dir_parts: tuple[str, ...]
) -> list[tuple[int, Path, tuple[int, int]]]:
    chain: list[tuple[int, Path, tuple[int, int]]] = []
    try:
        if os.name == "posix":
            dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
            root_lstat = os.lstat(anchor_root)
            if not stat.S_ISDIR(root_lstat.st_mode) or _stat_is_reparse_or_symlink(root_lstat):
                raise ValueError(f"Refusing symlink or non-directory root: {anchor_root}")
            cur_fd = os.open(anchor_root, dir_flags)
            chain.append((cur_fd, anchor_root, (root_lstat.st_dev, root_lstat.st_ino)))
            root_fstat = os.fstat(cur_fd)
            if not stat.S_ISDIR(root_fstat.st_mode) or (
                root_fstat.st_dev,
                root_fstat.st_ino,
            ) != (root_lstat.st_dev, root_lstat.st_ino):
                raise ValueError(f"Refusing changed root directory identity: {anchor_root}")
            cur_path = anchor_root
            for part in dir_parts:
                cur_path = cur_path / part
                try:
                    part_lstat = os.stat(part, dir_fd=cur_fd, follow_symlinks=False)
                except OSError as exc:
                    if _is_reparse_or_symlink(cur_path):
                        raise ValueError(
                            f"Refusing symlink or reparse component in path: {cur_path}"
                        ) from exc
                    raise
                if not stat.S_ISDIR(part_lstat.st_mode) or _stat_is_reparse_or_symlink(part_lstat):
                    raise ValueError(f"Refusing symlink or reparse component in path: {cur_path}")
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                except OSError as exc:
                    raise ValueError(
                        f"Refusing symlink or reparse component in path: {cur_path}"
                    ) from exc
                chain.append((next_fd, cur_path, (part_lstat.st_dev, part_lstat.st_ino)))
                part_fstat = os.fstat(next_fd)
                if not stat.S_ISDIR(part_fstat.st_mode) or (
                    part_fstat.st_dev,
                    part_fstat.st_ino,
                ) != (part_lstat.st_dev, part_lstat.st_ino):
                    raise ValueError(f"Refusing changed directory identity in path: {cur_path}")
                cur_fd = next_fd
        else:
            components = [
                anchor_root,
                *(anchor_root.joinpath(*dir_parts[:i]) for i in range(1, len(dir_parts) + 1)),
            ]
            for comp_path in components:
                comp_lstat = os.lstat(comp_path)
                if not stat.S_ISDIR(comp_lstat.st_mode) or _stat_is_reparse_or_symlink(comp_lstat):
                    raise ValueError(f"Refusing symlink or reparse component in path: {comp_path}")
                comp_fd = _win_open_nontraversing_fd(comp_path, directory=True)
                chain.append((comp_fd, comp_path, (comp_lstat.st_dev, comp_lstat.st_ino)))
                comp_fstat = os.fstat(comp_fd)
                if (
                    not stat.S_ISDIR(comp_fstat.st_mode)
                    or _stat_is_reparse_or_symlink(comp_fstat)
                    or (comp_fstat.st_dev, comp_fstat.st_ino)
                    != (comp_lstat.st_dev, comp_lstat.st_ino)
                ):
                    raise ValueError(f"Refusing symlink or changed directory in path: {comp_path}")
        _verify_pinned_dir_chain(chain)
        return chain
    except BaseException:
        for dir_fd, _comp_path, _ident in reversed(chain):
            try:
                os.close(dir_fd)
            except OSError:
                pass
        raise


def _verify_pinned_dir_chain(chain: list[tuple[int, Path, tuple[int, int]]]) -> None:
    for dir_fd, comp_path, expected_id in chain:
        opened_st = os.fstat(dir_fd)
        path_st = os.lstat(comp_path)
        if (
            not stat.S_ISDIR(opened_st.st_mode)
            or not stat.S_ISDIR(path_st.st_mode)
            or _stat_is_reparse_or_symlink(opened_st)
            or _stat_is_reparse_or_symlink(path_st)
            or (opened_st.st_dev, opened_st.st_ino) != expected_id
            or (path_st.st_dev, path_st.st_ino) != expected_id
        ):
            raise ValueError(f"Refusing symlink or changed parent directory: {comp_path}")


def _validate_confined_file(
    file_path: str | Path,
    *,
    root_dir: Path | None = None,
    max_bytes: int = MAX_TAINT_FILE_BYTES,
) -> tuple[Path, bytes]:
    """Read ``file_path`` failing closed on symlinks, junctions, escapes, or oversized files."""
    candidate = Path(file_path).expanduser()
    rel_parts: tuple[str, ...] = ()
    anchor_root: Path

    if root_dir is not None:
        abs_raw_root = expand_system_link(Path(os.path.abspath(root_dir.expanduser())))
        if _is_reparse_or_symlink(abs_raw_root):
            raise ValueError(f"Refusing symlink or reparse point root_dir: {abs_raw_root}")
        if candidate.is_absolute():
            abs_candidate = expand_system_link(Path(os.path.abspath(candidate)))
            if not abs_candidate.is_relative_to(abs_raw_root):
                raise ValueError(f"Refusing path outside root_dir: {candidate}")
            rel_parts = abs_candidate.relative_to(abs_raw_root).parts
        else:
            abs_candidate = Path(os.path.abspath(abs_raw_root / candidate))
            if not abs_candidate.is_relative_to(abs_raw_root):
                raise ValueError(f"Refusing path outside root_dir: {candidate}")
            rel_parts = abs_candidate.relative_to(abs_raw_root).parts

        if ".." in rel_parts or not rel_parts:
            raise ValueError(f"Refusing non-regular or root path: {candidate}")
        anchor_root = Path(abs_raw_root.anchor)
        root_rel_parts = abs_raw_root.relative_to(anchor_root).parts
        dir_parts = root_rel_parts + rel_parts[:-1]
        leaf_name = rel_parts[-1]
        target = abs_raw_root.joinpath(*rel_parts)
    else:
        target = Path(os.path.abspath(candidate))
        anchor_root = Path(target.anchor)
        rel_parts = target.relative_to(anchor_root).parts
        if ".." in rel_parts or not rel_parts:
            raise ValueError(f"Refusing non-regular or root path: {candidate}")
        dir_parts = rel_parts[:-1]
        leaf_name = rel_parts[-1]

    dir_parts = expand_system_link(anchor_root.joinpath(*dir_parts)).parts[1:]
    chain = _open_pinned_dir_chain(anchor_root, dir_parts)
    try:
        parent_fd = chain[-1][0]
        if os.name == "posix":
            try:
                initial = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                if _is_reparse_or_symlink(target):
                    raise ValueError(f"Refusing symlink or reparse point: {target}") from exc
                raise
        else:
            initial = os.lstat(target)

        if not stat.S_ISREG(initial.st_mode) or _stat_is_reparse_or_symlink(initial):
            raise ValueError(f"Refusing non-regular or reparse file: {target}")
        if initial.st_size > max_bytes:
            raise ValueError(
                f"file_too_large: {target} is {initial.st_size} bytes (limit {max_bytes})"
            )

        if os.name == "posix":
            flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            try:
                fd = os.open(leaf_name, flags, dir_fd=parent_fd)
            except OSError as exc:
                if _is_reparse_or_symlink(target):
                    raise ValueError(f"Refusing symlink or reparse point: {target}") from exc
                raise
        elif sys.platform == "win32":
            fd = _win_open_nontraversing_fd(target, directory=False)
        else:
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))

        try:
            opened = os.fstat(fd)
            if (
                not stat.S_ISREG(opened.st_mode)
                or _stat_is_reparse_or_symlink(opened)
                or (opened.st_dev, opened.st_ino) != (initial.st_dev, initial.st_ino)
            ):
                raise ValueError(f"Refusing changed file identity during open: {target}")
            if opened.st_size > max_bytes:
                raise ValueError(
                    f"file_too_large: {target} is {opened.st_size} bytes (limit {max_bytes})"
                )
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(fd, min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > max_bytes:
                raise ValueError(f"file_too_large: {target} exceeded limit {max_bytes}")
            after = os.fstat(fd)
            if (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ) != (
                opened.st_dev,
                opened.st_ino,
                opened.st_size,
                opened.st_mtime_ns,
                opened.st_ctime_ns,
            ):
                raise ValueError(f"Refusing changed opened file identity: {target}")
        finally:
            os.close(fd)

        current = (
            os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
            if os.name == "posix"
            else os.lstat(target)
        )
        if (
            not stat.S_ISREG(current.st_mode)
            or _stat_is_reparse_or_symlink(current)
            or (current.st_dev, current.st_ino) != (initial.st_dev, initial.st_ino)
        ):
            raise ValueError(f"Refusing swapped file after read: {target}")
        _verify_pinned_dir_chain(chain)
        return target, raw
    finally:
        for dir_fd, _comp_path, _ident in reversed(chain):
            try:
                os.close(dir_fd)
            except OSError:
                pass


@lru_cache(maxsize=8)
def _get_ts_parser(language: str, is_tsx: bool = False) -> Any:
    import tree_sitter

    if language == "python":
        import tree_sitter_python

        return tree_sitter.Parser(tree_sitter.Language(tree_sitter_python.language()))
    if language == "javascript":
        import tree_sitter_javascript

        return tree_sitter.Parser(tree_sitter.Language(tree_sitter_javascript.language()))
    if language == "typescript":
        import tree_sitter_typescript

        lang_ptr = (
            tree_sitter_typescript.language_tsx()
            if is_tsx
            else tree_sitter_typescript.language_typescript()
        )
        return tree_sitter.Parser(tree_sitter.Language(lang_ptr))
    if language == "rust":
        import tree_sitter_rust

        return tree_sitter.Parser(tree_sitter.Language(tree_sitter_rust.language()))
    raise ValueError(f"Unsupported taint analysis language: {language}")


def _count_ast_nodes_bounded(root: Any, max_nodes: int) -> tuple[int, bool]:
    stack: list[tuple[Any, int]] = [(root, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > max_nodes:
            raise ValueError(f"node_limit_exceeded: AST exceeds {max_nodes} nodes")
        if depth > MAX_AST_DEPTH:
            raise ValueError(f"depth_exceeded: AST depth exceeds {MAX_AST_DEPTH}")
        for ch in node.children:
            stack.append((ch, depth + 1))
    return count, False


def _analyze_source_taint_internal(
    source: str,
    *,
    language: str,
    file_path: str = "<memory>",
    categories: frozenset[str] | None = None,
    max_nodes: int = MAX_TAINT_AST_NODES,
    max_bytes: int = MAX_TAINT_FILE_BYTES,
) -> tuple[list[TaintFlow], int, int, bool]:
    norm_lang = language.strip().lower()
    if norm_lang not in {"python", "javascript", "typescript", "rust"}:
        return [], 0, 0, False
    if len(source) > max_bytes:
        raise ValueError(f"file_too_large: source exceeds {max_bytes} bytes")
    source_bytes = source.encode("utf-8", errors="replace")
    if len(source_bytes) > max_bytes:
        raise ValueError(f"file_too_large: source exceeds {max_bytes} bytes")

    is_tsx = norm_lang == "typescript" and file_path.lower().endswith(".tsx")
    parser = _get_ts_parser(norm_lang, is_tsx=is_tsx)
    tree = parser.parse(source_bytes)
    node_count, count_depth_truncated = _count_ast_nodes_bounded(tree.root_node, max_nodes)

    tracker = _TaintTracker(depth_truncated=count_depth_truncated)
    lines = source.splitlines()

    fn_nodes: list[Any] = []
    stack: list[tuple[Any, int]] = [(tree.root_node, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_AST_DEPTH:
            tracker.depth_truncated = True
            continue
        if node.type in {
            "function_definition",
            "function_declaration",
            "arrow_function",
            "function_item",
        }:
            fn_nodes.append(node)
        for ch in reversed(node.children):
            stack.append((ch, depth + 1))

    helper_summaries: dict[str, _HelperSummary] = {}
    try:
        for fn_node in fn_nodes:
            summary = _build_helper_summary(fn_node, source_bytes, norm_lang, tracker)
            if summary is not None and summary.name not in helper_summaries:
                helper_summaries[summary.name] = summary

        flows: list[TaintFlow] = []
        top_stmts = [ch for ch in tree.root_node.children if ch.type not in _NESTED_FUNCTION_TYPES]
        flows.extend(
            _analyze_scope_statements(
                top_stmts,
                initial_tainted={},
                source_bytes=source_bytes,
                language=norm_lang,
                lines=lines,
                file_path=file_path,
                helper_summaries=helper_summaries,
                tracker=tracker,
            )
        )

        for fn_node in fn_nodes:
            body_node = fn_node.child_by_field_name("body")
            if body_node is None:
                continue
            init_tainted: dict[str, tuple[_TaintState, ...]] = {}
            fn_line = fn_node.start_point[0] + 1
            for pname in _extract_handler_params(fn_node, source_bytes, norm_lang):
                init_tainted[pname] = (
                    _TaintState(
                        source_line=fn_line,
                        source_expr=f"param:{pname}",
                        origin_var=pname,
                        def_line=fn_line,
                        edges=(),
                        path_nodes=(f"param:{pname}@L{fn_line}",),
                    ),
                )
            flows.extend(
                _analyze_scope_statements(
                    body_node.children,
                    initial_tainted=init_tainted,
                    source_bytes=source_bytes,
                    language=norm_lang,
                    lines=lines,
                    file_path=file_path,
                    helper_summaries=helper_summaries,
                    tracker=tracker,
                )
            )
    except RecursionError:
        tracker.depth_truncated = True
        flows = []

    if tracker.depth_truncated:
        flows = []

    if categories is not None:
        flows = [flow for flow in flows if flow.category in categories]

    flows.sort(key=lambda item: (item.file, item.sink_line, item.rule_id))
    return flows, len(source_bytes), node_count, tracker.depth_truncated


def analyze_source_taint(
    source: str,
    *,
    language: str,
    file_path: str = "<memory>",
    categories: frozenset[str] | None = None,
    max_nodes: int = MAX_TAINT_AST_NODES,
    max_bytes: int = MAX_TAINT_FILE_BYTES,
) -> list[TaintFlow]:
    """Run intraprocedural + 1-hop lightweight taint analysis on an in-memory source string."""
    flows, _nbytes, _nnodes, depth_trunc = _analyze_source_taint_internal(
        source,
        language=language,
        file_path=file_path,
        categories=categories,
        max_nodes=max_nodes,
        max_bytes=max_bytes,
    )
    if depth_trunc:
        raise ValueError(f"depth_exceeded: AST nesting exceeds MAX_AST_DEPTH={MAX_AST_DEPTH}")
    return flows


def scan_file_taint(
    file_path: str | Path,
    *,
    language: str | None = None,
    root_dir: Path | None = None,
    categories: frozenset[str] | None = None,
    max_bytes: int = MAX_TAINT_FILE_BYTES,
    max_nodes: int = MAX_TAINT_AST_NODES,
) -> list[TaintFlow]:
    """Fail-closed single-file taint scan enforcing symlink/path confinement and budgets."""
    resolved, raw = _validate_confined_file(file_path, root_dir=root_dir, max_bytes=max_bytes)
    lang = language or detect_taint_language(resolved)
    if lang is None:
        return []
    text = raw.decode("utf-8", errors="replace")
    flows, _nbytes, _nnodes, depth_trunc = _analyze_source_taint_internal(
        text,
        language=lang,
        file_path=str(resolved),
        categories=categories,
        max_nodes=max_nodes,
        max_bytes=max_bytes,
    )
    if depth_trunc:
        raise ValueError(f"depth_exceeded: AST depth exceeds {MAX_AST_DEPTH}")
    return flows


def scan_files_taint(
    file_paths: Iterable[str | Path],
    *,
    root_dir: Path | None = None,
    languages: set[str] | None = None,
    categories: frozenset[str] | None = None,
    max_bytes: int = MAX_TAINT_FILE_BYTES,
    max_nodes: int = MAX_TAINT_AST_NODES,
    max_files: int = MAX_TAINT_FILES,
    max_total_bytes: int = MAX_TAINT_TOTAL_BYTES,
    max_total_nodes: int = MAX_TAINT_TOTAL_NODES,
    deadline_monotonic: float | None = None,
) -> TaintScanResult:
    """Scan a bounded list of files, tracking skipped/timed-out/truncated paths."""
    all_flows: list[TaintFlow] = []
    skipped: list[dict[str, str]] = []
    scanned = 0
    files_examined = 0
    total_bytes = 0
    total_nodes = 0
    incomplete = False
    timed_out = False
    partial_reason: str | None = None

    for candidate in file_paths:
        lang = detect_taint_language(candidate)
        if lang is None:
            continue
        if languages is not None and lang not in languages:
            continue
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            skipped.append({
                "file": str(candidate),
                "reason": "deadline: taint scan deadline exceeded",
            })
            incomplete = True
            timed_out = True
            partial_reason = "deadline"
            break
        if files_examined >= max_files:
            skipped.append({
                "file": str(candidate),
                "reason": f"scan_limit: max_files ({max_files}) exceeded",
            })
            incomplete = True
            partial_reason = partial_reason or "scan_limit"
            break
        if total_bytes >= max_total_bytes or total_nodes >= max_total_nodes:
            skipped.append({
                "file": str(candidate),
                "reason": "scan_limit: aggregate taint budget exceeded",
            })
            incomplete = True
            partial_reason = partial_reason or "scan_limit"
            break

        files_examined += 1
        remaining_bytes = min(max_bytes, max(0, max_total_bytes - total_bytes))
        remaining_nodes = min(max_nodes, max(0, max_total_nodes - total_nodes))
        try:
            resolved, raw = _validate_confined_file(
                candidate, root_dir=root_dir, max_bytes=remaining_bytes
            )
            total_bytes += len(raw)
            text = raw.decode("utf-8", errors="replace")
            flows, _fbytes, fnodes, depth_trunc = _analyze_source_taint_internal(
                text,
                language=lang,
                file_path=str(resolved),
                categories=categories,
                max_nodes=remaining_nodes,
                max_bytes=remaining_bytes,
            )
            total_nodes += fnodes
        except ImportError as exc:
            skipped.append({"file": str(candidate), "reason": f"missing_parser: {exc}"})
            incomplete = True
            partial_reason = partial_reason or "missing_parser"
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                incomplete = True
                timed_out = True
                partial_reason = "deadline"
                break
            continue
        except (OSError, ValueError, RuntimeError, RecursionError) as exc:
            reason_str = str(exc).lower()
            if "file_too_large" in reason_str and max_total_bytes - total_bytes < max_bytes:
                total_bytes = max_total_bytes
                skipped.append({
                    "file": str(candidate),
                    "reason": "scan_limit: aggregate byte budget exceeded",
                })
                incomplete = True
                partial_reason = partial_reason or "scan_limit"
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    timed_out = True
                    partial_reason = "deadline"
                break
            if "node_limit_exceeded" in reason_str and max_total_nodes - total_nodes < max_nodes:
                total_nodes = max_total_nodes
                skipped.append({
                    "file": str(candidate),
                    "reason": "scan_limit: aggregate AST node budget exceeded",
                })
                incomplete = True
                partial_reason = partial_reason or "scan_limit"
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    timed_out = True
                    partial_reason = "deadline"
                break
            skipped.append({"file": str(candidate), "reason": str(exc)})
            incomplete = True
            if (
                "too_large" in reason_str
                or "node_limit_exceeded" in reason_str
                or "depth_exceeded" in reason_str
            ):
                partial_reason = partial_reason or "scan_limit"
            else:
                partial_reason = partial_reason or "unreadable_path"
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                incomplete = True
                timed_out = True
                partial_reason = "deadline"
                break
            continue

        if depth_trunc:
            skipped.append({
                "file": str(resolved),
                "reason": f"depth_exceeded: depth > {MAX_AST_DEPTH}",
            })
            incomplete = True
            partial_reason = partial_reason or "scan_limit"
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                incomplete = True
                timed_out = True
                partial_reason = "deadline"
                break
            continue

        scanned += 1
        all_flows.extend(flows)

        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            incomplete = True
            timed_out = True
            partial_reason = "deadline"
            break

    all_flows.sort(key=lambda item: (item.file, item.sink_line, item.rule_id))
    return TaintScanResult(
        flows=tuple(all_flows),
        skipped_files=tuple(skipped),
        files_scanned=scanned,
        incomplete=incomplete,
        partial_reason=partial_reason,
        timed_out=timed_out,
        total_bytes=total_bytes,
        total_nodes=total_nodes,
        files_examined=files_examined,
    )


def _discover_bounded_taint_candidates(root_dir: Path) -> list[str]:
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.io.directory_scanner import DirectoryScanner

    scanner = DirectoryScanner(SearchConfig(ast=True, ast_prefer_native=True))
    found: list[str] = []
    for item in scanner.walk(str(root_dir)):
        found.append(item)
        if len(found) >= MAX_TAINT_FILES * 4:
            break
    return found


def _stamp_taint_incomplete_on_payload(payload: dict[str, Any], reason: str) -> None:
    payload["taint_incomplete"] = True
    taint_note = (
        f"Lightweight taint analysis was incomplete ({reason}); omitted files are NOT proven clean."
    )
    if payload.get("partial"):
        current = str(payload.get("remediation") or "").strip()
        if taint_note not in current:
            payload["remediation"] = f"{current} {taint_note}".strip()
    else:
        payload["partial"] = True
        payload["partial_reason"] = reason
        payload["remediation"] = taint_note


def _stamp_scanner_discovery_incompleteness(
    payload: dict[str, Any], active_scanner: Any
) -> tuple[bool, str | None]:
    if active_scanner is None:
        return False, None
    scan_truncated = bool(getattr(active_scanner, "scan_truncated", False))
    gitignore_truncated = bool(getattr(active_scanner, "gitignore_truncated", False))
    unreadable_count = int(getattr(active_scanner, "unreadable_path_count", 0) or 0)
    if not (scan_truncated or gitignore_truncated or unreadable_count):
        return False, None
    if scan_truncated:
        payload["scan_truncated"] = True
        payload["scan_truncation_cause"] = getattr(active_scanner, "scan_truncation_cause", None)
    if gitignore_truncated:
        payload["gitignore_truncated"] = True
    if unreadable_count and "unreadable_paths" not in payload:
        payload["unreadable_paths"] = {
            "count": unreadable_count,
            "sample": list(getattr(active_scanner, "unreadable_path_sample", [])),
        }
    reason = (
        "unreadable_path"
        if unreadable_count and not scan_truncated and not gitignore_truncated
        else "incomplete_discovery"
    )
    return True, reason


def attach_taint_findings_to_scan_payload(
    payload: dict[str, Any],
    *,
    candidate_files: Sequence[str] | None,
    root_dir: Path,
    ruleset_name: str | None,
    languages: set[str] | None = None,
    deadline_monotonic: float | None = None,
    candidate_resolver: (
        Callable[[], Sequence[str] | tuple[Sequence[str], bool, str | None]] | None
    ) = None,
    scanner_getter: Callable[[], Any] | None = None,
    fast_path_rules_present: bool = False,
    sarif_inline_check: Callable[..., bool] | None = None,
) -> None:
    """Wire lightweight taint findings into ``_run_ast_scan_payload`` additively."""
    from tensor_grep.cli.rule_packs import get_taint_categories_for_pack

    categories = get_taint_categories_for_pack(ruleset_name) if ruleset_name else None
    if ruleset_name and categories is not None and not categories:
        return

    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        _stamp_taint_incomplete_on_payload(payload, "deadline")
        return

    discovery_partial = False
    discovery_partial_reason: str | None = None
    resolved_files: Sequence[str]
    if candidate_files is None:
        if candidate_resolver is not None:
            resolved_or_meta = candidate_resolver()
            if isinstance(resolved_or_meta, tuple) and len(resolved_or_meta) == 3:
                resolved_files, meta_partial, meta_reason = resolved_or_meta
                discovery_partial = bool(meta_partial)
                discovery_partial_reason = meta_reason
            else:
                resolved_files = resolved_or_meta
        elif root_dir.is_dir():
            resolved_files = _discover_bounded_taint_candidates(root_dir)
        else:
            resolved_files = ()
        if fast_path_rules_present and not resolved_files:
            discovery_partial = True
            discovery_partial_reason = discovery_partial_reason or "incomplete_discovery"
    else:
        resolved_files = candidate_files

    active_scanner = scanner_getter() if scanner_getter is not None else None
    scanner_partial, scanner_reason = _stamp_scanner_discovery_incompleteness(
        payload, active_scanner
    )
    if scanner_partial:
        discovery_partial = True
        discovery_partial_reason = discovery_partial_reason or scanner_reason

    if discovery_partial and not payload.get("partial"):
        payload["partial"] = True
        payload["partial_reason"] = discovery_partial_reason or "incomplete_discovery"
        payload["remediation"] = (
            "Discovery or reading was incomplete; this result does NOT prove omitted files "
            "are clean. Narrow the scope or resolve the reported access/truncation issue."
        )

    if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
        _stamp_taint_incomplete_on_payload(payload, "deadline")
        return

    if not resolved_files:
        return

    taint_result = scan_files_taint(
        resolved_files,
        root_dir=root_dir,
        languages=languages,
        categories=categories,
        deadline_monotonic=deadline_monotonic,
    )
    if taint_result.flows or ruleset_name:
        payload["taint_findings"] = [flow.to_dict() for flow in taint_result.flows]
        payload["taint_matches"] = len(taint_result.flows)
        if sarif_inline_check is not None:
            annotate_taint(
                payload["taint_findings"],
                taint_result.flows,
                root_dir,
                sarif_inline_check,
                lambda path: _validate_confined_file(path, root_dir=root_dir)[1],
            )
    if taint_result.skipped_files:
        payload["taint_skipped_files"] = list(taint_result.skipped_files)
    if taint_result.incomplete:
        _stamp_taint_incomplete_on_payload(
            payload, taint_result.partial_reason or "unreadable_path"
        )
