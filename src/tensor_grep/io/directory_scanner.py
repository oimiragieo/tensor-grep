import dataclasses
import errno
import fnmatch
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tensor_grep.core.config import SearchConfig, configured_positive_int
from tensor_grep.io.file_types import TYPE_ALIASES, TYPE_BASENAMES, TYPE_EXTENSIONS

# perf (+10% campaign #6 / F2.4): the 5 broad-scan-guard constants below (plus the private
# `_GENERATED_DIR_NAMES` skip-list they're partly derived from) are now DEFINED in
# `tensor_grep.io.scan_limits` -- a zero-dependency sibling module (no `SearchConfig` import) --
# and re-exported here via the `import ... as ...` idiom (same redundant-alias convention
# `cli/bootstrap.py` already uses for `run_subprocess`) so this module's public surface is
# unchanged for any existing `from tensor_grep.io.directory_scanner import <NAME>` caller. A
# caller that wants ONLY the constants (`cli/bootstrap.py`'s 3 guard helpers, `cli/main.py`'s
# module-level broad-scan literals, `cli/scan_guardrails.py`) should import directly from
# `tensor_grep.io.scan_limits` instead -- that path never executes THIS module's own
# `SearchConfig` import (see `tensor_grep.io.scan_limits`'s module docstring for the full
# rationale and `tests/unit/test_bootstrap_fast_path_imports.py` for the regression tests that
# pin it).
from tensor_grep.io.scan_limits import (
    _GENERATED_DIR_NAMES,
    CACHEDIR_TAG_SIGNATURE,
)
from tensor_grep.io.scan_limits import (
    BROAD_WORKSPACE_MARKED_ROOT_CHILD_THRESHOLD as BROAD_WORKSPACE_MARKED_ROOT_CHILD_THRESHOLD,
)
from tensor_grep.io.scan_limits import (
    BROAD_WORKSPACE_PROJECT_CHILD_THRESHOLD as BROAD_WORKSPACE_PROJECT_CHILD_THRESHOLD,
)
from tensor_grep.io.scan_limits import (
    BROAD_WORKSPACE_PROJECT_MARKERS as BROAD_WORKSPACE_PROJECT_MARKERS,
)
from tensor_grep.io.scan_limits import (
    IMPLICIT_SEARCH_WALK_FILE_CEILING as IMPLICIT_SEARCH_WALK_FILE_CEILING,
)
from tensor_grep.io.scan_limits import (
    UNBOUNDED_VENDORED_ROOT_DIR_NAMES as UNBOUNDED_VENDORED_ROOT_DIR_NAMES,
)

if TYPE_CHECKING:
    from pathspec.gitignore import GitIgnoreSpec

_GENERATED_RELATIVE_DIRS = {
    ".claude/context",
}

# The Rust PyO3 directory scanner (`RustDirectoryScanner`) is NOT exported by the `rust_core`
# extension (only `RustBackend` + functions are), so the old `from rust_core import
# RustDirectoryScanner` always raised and this flag was permanently False — the Python walk below was
# always the only scan path. Kept as a documented flag so a future native scanner can re-enable a
# fast path (which must also export the class) without re-plumbing the call site.
HAS_RUST_SCANNER = False

# Defensive traversal budget (round-5 Q14 hardening): a pathological tree (very deep/wide fanout,
# or a filesystem fan-bomb) must not make a single `walk()` call consume unbounded time/memory.
# Counts total dir+file entries the walk touches; once the cap is exceeded the walk STOPS and
# flags the truncation (never a silent drop) -- mirroring the `possibly_truncated` /
# `truncation_cause` DoS-guard style used by `cli/inventory.py` and `cli/repo_map.py`.
# Env-overridable for the rare legitimately-huge monorepo.
_MAX_SCAN_ENTRIES_ENV = "TG_DIR_SCAN_MAX_ENTRIES"
DEFAULT_MAX_SCAN_ENTRIES = 200_000

# Defensive byte cap on `.gitignore` (round-5 Q15 hardening): a giant (crafted or accidental)
# .gitignore must not be slurped into memory whole. Read at most this many bytes; the rest is
# ignored and flagged via `gitignore_truncated` rather than silently swallowed.
_GITIGNORE_MAX_BYTES_ENV = "TG_GITIGNORE_MAX_BYTES"
DEFAULT_GITIGNORE_MAX_BYTES = 1024 * 1024  # 1 MiB is generous for a real .gitignore

# Task #276 slice 1: `os.walk()`'s DEFAULT `onerror=None` silently swallows an `os.scandir()`
# failure (e.g. a permission-denied or since-deleted subdirectory) -- the offending subtree is
# simply omitted from the walk with no exception, no truncation flag, nothing. A caller reading
# `scan_truncated` had no way to learn results are missing; `tg search --cpu`/`--force-cpu`
# exited 0 with a silently partial result. Cap the sample of offending paths recorded (a tree
# with thousands of denied dirs must not accumulate unboundedly) while still counting every hit.
_MAX_UNREADABLE_PATH_SAMPLE = 5


_IGNORE_SOURCE_NAMES: tuple[str, ...] = (".gitignore", ".ignore", ".rgignore")
_MAX_GLOB_BRACE_EXPANSIONS = 256
_MAX_GLOB_BRACE_NESTING = 64

_configured_positive_int = configured_positive_int


def _positive_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _explicit_hidden_glob_segments(
    raw_globs: list[str] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract hidden dir/file segment patterns from positive globs (e.g. ``-g .gitignore``)."""
    if not raw_globs:
        return (), ()
    dir_pats: list[str] = []
    file_pats: list[str] = []
    for raw_glob in raw_globs:
        if raw_glob.startswith("!"):
            continue
        for expanded in _expand_glob_braces(raw_glob):
            parts = [
                p for p in expanded.replace("\\", "/").split("/") if p and p not in (".", "..")
            ]
            if not parts:
                continue
            for seg in parts[:-1]:
                if seg.startswith(".") and seg not in dir_pats:
                    dir_pats.append(seg)
            last = parts[-1]
            if last.startswith("."):
                if last not in file_pats:
                    file_pats.append(last)
                if last not in dir_pats:
                    dir_pats.append(last)
    return tuple(dir_pats), tuple(file_pats)


def _strip_dot_slash(path_str: str) -> str:
    while path_str.startswith("./"):
        path_str = path_str[2:]
    return path_str


def _walk_extra_candidates(
    base_path: Path,
    file_path: Path,
    relative_path: Path | None,
    cwd: Path | None,
) -> tuple[str, ...]:
    extras: list[str] = []
    if not base_path.is_absolute():
        if base_path != Path("."):
            rel_target = (base_path / relative_path) if relative_path is not None else base_path
            rel_posix = _strip_dot_slash(rel_target.as_posix())
            if rel_posix:
                extras.append(rel_posix)
        return tuple(extras)

    if cwd is not None:
        try:
            cwd_rel = _strip_dot_slash(file_path.relative_to(cwd).as_posix())
        except ValueError:
            cwd_rel = ""
        if cwd_rel:
            extras.append(cwd_rel)
    full_posix = file_path.as_posix()
    if full_posix:
        extras.append(full_posix)
        stripped_root = full_posix.removeprefix("/")
        if stripped_root and stripped_root != full_posix:
            extras.append(stripped_root)
    return tuple(extras)


def _ignore_truncation_note(scanner: Any) -> str:
    cap = (
        _positive_int(getattr(scanner, "gitignore_max_bytes", None)) or DEFAULT_GITIGNORE_MAX_BYTES
    )
    return (
        f"ignore file (.gitignore/.ignore/.rgignore) exceeded TG_GITIGNORE_MAX_BYTES "
        f"({cap} bytes) and was truncated; raise TG_GITIGNORE_MAX_BYTES to honor the full file"
    )


def classify_scanner_incompleteness(
    scanner: Any,
    *,
    strict_attributes: bool = True,
    surface_label: str = "directory scan",
) -> dict[str, Any]:
    """Classify scanner truncation signals with strict precedence and MagicMock safety."""
    # Read `scanner.scan_truncated` FIRST as a bare attribute read when strict so missing-attr
    # test doubles raise AttributeError rather than silently appearing complete.
    scan_truncated = (
        scanner.scan_truncated
        if strict_attributes
        else bool(getattr(scanner, "scan_truncated", False))
    )
    ignore_truncated = getattr(scanner, "gitignore_truncated", False) is True
    if strict_attributes and scan_truncated:
        unreadable_count = _positive_int(scanner.unreadable_path_count)
        cause = scanner.scan_truncation_cause
        if cause not in ("max-scan-entries", "unreadable_path"):
            raise AssertionError(
                "DirectoryScanner reported scan_truncated=True with an unrecognized "
                f"scan_truncation_cause={cause!r}; add an explicit "
                "incomplete_reason_class mapping for this cause before shipping it."
            )
    else:
        unreadable_count = _positive_int(getattr(scanner, "unreadable_path_count", 0))
        cause = getattr(scanner, "scan_truncation_cause", None) if scan_truncated else None

    if not (scan_truncated or unreadable_count > 0 or ignore_truncated):
        return {
            "truncated": False,
            "truncation_cause": None,
            "reason_class": None,
            "budget_remediable": None,
            "unreadable_path_count": 0,
            "gitignore_truncated": False,
            "entry_limit_truncated": False,
            "reason": None,
        }

    ignore_note = _ignore_truncation_note(scanner) if ignore_truncated else ""
    max_entries = (
        scanner.max_scan_entries
        if strict_attributes and scan_truncated
        else _positive_int(getattr(scanner, "max_scan_entries", None)) or DEFAULT_MAX_SCAN_ENTRIES
    )
    if unreadable_count > 0 or cause == "unreadable_path":
        if surface_label == "directory scan":
            sample_iter = (
                scanner.unreadable_path_sample
                if strict_attributes and scan_truncated
                else getattr(scanner, "unreadable_path_sample", ())
            )
            sample = ", ".join(sample_iter or ()) or "an unreadable path"
            reason = (
                f"directory scan skipped {unreadable_count} unreadable path(s) "
                f"(e.g. {sample}) and returned partial results. More budget will not fix "
                "this: the path(s) need to become readable, or scope the search away from "
                "them."
            )
            if cause == "max-scan-entries":
                reason += (
                    f" (the scan also exceeded its entry budget of {max_entries} "
                    "entries and stopped early; raise TG_DIR_SCAN_MAX_ENTRIES or narrow the "
                    "path after resolving the unreadable path(s))."
                )
        else:
            reason = f"{surface_label} encountered unreadable path(s); returning partial results."
        if ignore_note:
            reason += f" Additionally, {ignore_note}."
        return {
            "truncated": True,
            "truncation_cause": "unreadable_path",
            "reason_class": "unreadable_path",
            "budget_remediable": False,
            "unreadable_path_count": unreadable_count,
            "gitignore_truncated": ignore_truncated,
            "entry_limit_truncated": cause == "max-scan-entries",
            "reason": reason,
        }

    if cause == "max-scan-entries":
        if surface_label == "directory scan":
            reason = (
                "directory scan exceeded its entry budget "
                f"({max_entries} entries) and was stopped; returning partial "
                "results. Scope the search to a smaller path, or raise "
                "TG_DIR_SCAN_MAX_ENTRIES."
            )
        else:
            reason = (
                f"{surface_label} stopped at the scanner entry limit "
                "(TG_DIR_SCAN_MAX_ENTRIES); returning partial results."
            )
        if ignore_note:
            reason += f" Additionally, {ignore_note}."
        return {
            "truncated": True,
            "truncation_cause": "scan_limit",
            "reason_class": "scan_limit",
            "budget_remediable": True,
            "unreadable_path_count": 0,
            "gitignore_truncated": ignore_truncated,
            "entry_limit_truncated": True,
            "reason": reason,
        }

    if ignore_truncated and not scan_truncated:
        return {
            "truncated": True,
            "truncation_cause": "scan_limit",
            "reason_class": "scan_limit",
            "budget_remediable": True,
            "unreadable_path_count": 0,
            "gitignore_truncated": True,
            "entry_limit_truncated": False,
            "reason": f"{surface_label} truncated an {ignore_note}; returning partial results.",
        }

    return {
        "truncated": True,
        "truncation_cause": "unknown",
        "reason_class": None,
        "budget_remediable": False,
        "unreadable_path_count": 0,
        "gitignore_truncated": ignore_truncated,
        "entry_limit_truncated": False,
        "reason": f"{surface_label} stopped early; returning partial results.",
    }


def apply_scan_limit_truncation_to_result(
    all_results: Any,
    scan_limit_payload: dict[str, Any],
    *,
    scanner_truncated: bool,
    surface_label: str,
) -> None:
    """Propagate MCP scan_limit truncation metadata onto a SearchResult."""
    if not scanner_truncated:
        return
    all_results.result_incomplete = True
    trunc_cause = scan_limit_payload.get("truncation_cause")
    unreadable_count = scan_limit_payload.get("unreadable_path_count", 0)
    ignore_truncated = scan_limit_payload.get("gitignore_truncated") is True
    ignore_suffix = (
        " Additionally, ignore file (.gitignore/.ignore/.rgignore) exceeded "
        "TG_GITIGNORE_MAX_BYTES and was truncated."
        if ignore_truncated
        else ""
    )
    if trunc_cause == "unreadable_path" or unreadable_count:
        scan_limit_payload["budget_remediable"] = False
        if all_results.incomplete_reason is None or all_results.incomplete_reason_class in {
            "scan_limit",
            "deadline",
            "timeout",
        }:
            all_results.incomplete_reason = (
                f"{surface_label} encountered unreadable path(s); returning partial results."
                f"{ignore_suffix}"
            )
            all_results.incomplete_reason_class = "unreadable_path"
    elif trunc_cause == "scan_limit":
        if all_results.incomplete_reason is None:
            if ignore_truncated and not scan_limit_payload.get("entry_limit_truncated", False):
                all_results.incomplete_reason = (
                    f"{surface_label} truncated an ignore file (.gitignore/.ignore/.rgignore) "
                    "at TG_GITIGNORE_MAX_BYTES; returning partial results."
                )
            else:
                all_results.incomplete_reason = (
                    f"{surface_label} stopped at the scanner entry limit "
                    f"(TG_DIR_SCAN_MAX_ENTRIES); returning partial results.{ignore_suffix}"
                )
            all_results.incomplete_reason_class = "scan_limit"
        elif all_results.incomplete_reason_class is None:
            scan_limit_payload["budget_remediable"] = False
    elif all_results.incomplete_reason is None:
        all_results.incomplete_reason = f"{surface_label} stopped early; returning partial results."


def format_scanner_incompleteness(
    scanner: Any, *, strict_attributes: bool = True
) -> tuple[str, str] | None:
    """Return ``(incomplete_reason_class, incomplete_reason)`` for a truncated walk, else ``None``."""
    info = classify_scanner_incompleteness(
        scanner, strict_attributes=strict_attributes, surface_label="directory scan"
    )
    if not info["truncated"] or info["reason_class"] is None or info["reason"] is None:
        return None
    return (str(info["reason_class"]), str(info["reason"]))


def _expand_glob_braces(
    pattern: str, *, max_expanded: int = _MAX_GLOB_BRACE_EXPANSIONS
) -> list[str]:
    """Expand ripgrep-style ``{a,b}`` glob alternations with escape, nesting, and fanout bounds."""
    if "{" not in pattern and "}" not in pattern:
        return [pattern]
    from tensor_grep.core.pipeline import ConfigurationError

    prefix = "!" if pattern.startswith("!") else ""
    body = pattern[1:] if prefix else pattern
    length = len(body)

    def _combine(left: list[str], right: list[str]) -> list[str]:
        if len(left) * len(right) > max_expanded:
            raise ConfigurationError(
                f"Glob brace expansion exceeds limit of {max_expanded} patterns: {pattern!r}"
            )
        return [a + b for a in left for b in right]

    def _parse_seq(idx: int, *, stop_on_brace_end: bool, depth: int = 0) -> tuple[list[str], int]:
        results = [""]
        lit: list[str] = []
        in_class = False

        def _flush_lit() -> None:
            nonlocal results
            if lit:
                chunk = "".join(lit)
                lit.clear()
                results = [r + chunk for r in results]

        while idx < length:
            ch = body[idx]
            if ch == "\\":
                if idx + 1 < length:
                    nxt = body[idx + 1]
                    lit.append("," if (stop_on_brace_end and nxt == ",") else "\\" + nxt)
                    idx += 2
                else:
                    lit.append("\\")
                    idx += 1
                continue
            if ch == "[":
                in_class = True
            if in_class:
                lit.append(ch)
                if ch == "]":
                    in_class = False
                idx += 1
                continue
            if ch == "{":
                if depth >= _MAX_GLOB_BRACE_NESTING:
                    raise ConfigurationError(
                        f"Glob brace nesting exceeds limit of {_MAX_GLOB_BRACE_NESTING}: {pattern!r}"
                    )
                _flush_lit()
                group_items, idx = _parse_group(idx + 1, depth + 1)
                results = _combine(results, group_items)
                continue
            if ch == "}":
                if stop_on_brace_end:
                    _flush_lit()
                    return results, idx
                raise ConfigurationError(f"Unbalanced '}}' in glob pattern {pattern!r}")
            if stop_on_brace_end and ch == ",":
                _flush_lit()
                return results, idx
            lit.append(ch)
            idx += 1

        if stop_on_brace_end:
            raise ConfigurationError(f"Unbalanced '{{' in glob pattern {pattern!r}")
        _flush_lit()
        return results, idx

    def _parse_group(idx: int, depth: int) -> tuple[list[str], int]:
        branches: list[str] = []
        while True:
            seq_items, idx = _parse_seq(idx, stop_on_brace_end=True, depth=depth)
            if len(branches) + len(seq_items) > max_expanded:
                raise ConfigurationError(
                    f"Glob brace expansion exceeds limit of {max_expanded} patterns: {pattern!r}"
                )
            branches.extend(seq_items)
            if idx >= length:
                raise ConfigurationError(f"Unbalanced '{{' in glob pattern {pattern!r}")
            if body[idx] == ",":
                idx += 1
                continue
            return branches, idx + 1

    expanded, _ = _parse_seq(0, stop_on_brace_end=False)
    return [f"{prefix}{item}" for item in expanded]


def is_cache_folder(folder: Path) -> bool:
    """A CACHEDIR.TAG with its signature; the file name alone says nothing."""
    tag = folder / "CACHEDIR.TAG"
    try:
        if _is_link_or_junction(tag) or not tag.is_file():
            return False
        with tag.open("rb") as handle:
            return handle.read(len(CACHEDIR_TAG_SIGNATURE)) == CACHEDIR_TAG_SIGNATURE
    except OSError:
        return False


def _is_git_marker(marker: Path) -> bool:
    """A `.git` that git itself wrote: a folder with HEAD, or a `gitdir:` file."""
    try:
        if marker.is_dir():
            return (marker / "HEAD").is_file()
        if not marker.is_file():
            return False
        with marker.open("rb") as handle:
            return handle.read(7) == b"gitdir:"
    except OSError:
        return False


def _any_pattern(spec: "GitIgnoreSpec") -> re.Pattern[str]:
    """All of one ignore file's patterns as one regex to `match`: most entries match none."""
    combined = getattr(spec, "_tg_any", None)
    if combined is None:
        regexes = [r for pat in spec.patterns if (r := getattr(pat, "regex", None)) is not None]
        anywhere, anchored = [], []
        for regex in regexes:
            body = regex.pattern.replace("(?P<ps_d>", "(?:")
            body = body[1:] if body.startswith("^") else f".*?{body}"
            if body.startswith("(?:.+/)?"):
                anywhere.append(body[len("(?:.+/)?") :])
            else:
                anchored.append(body)
        if anywhere:
            anchored.append(f"(?:.+/)?(?:{'|'.join(f'(?:{body})' for body in anywhere)})")
        combined = re.compile(
            "|".join(f"(?:{body})" for body in anchored) or "(?!)",
            regexes[0].flags if regexes else 0,
        )
        spec._tg_any = combined  # type: ignore[attr-defined]
    return combined


def _is_link_or_junction(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


class DirectoryScanner:
    def __init__(
        self,
        config: SearchConfig | None = None,
        *,
        max_scan_entries: int | None = None,
        gitignore_max_bytes: int | None = None,
    ):
        self.config = config or SearchConfig()
        self.max_scan_entries = (
            max_scan_entries
            if max_scan_entries is not None
            else _configured_positive_int(_MAX_SCAN_ENTRIES_ENV, DEFAULT_MAX_SCAN_ENTRIES)
        )
        self.gitignore_max_bytes = (
            gitignore_max_bytes
            if gitignore_max_bytes is not None
            else _configured_positive_int(_GITIGNORE_MAX_BYTES_ENV, DEFAULT_GITIGNORE_MAX_BYTES)
        )
        # Truncation signals -- sticky (never reset to False) so a scanner instance reused across
        # multiple `walk()` calls (see `ast_workflows.py`) doesn't lose an earlier truncation.
        self.scan_truncated = False
        self.scan_truncation_cause: str | None = None
        self.gitignore_truncated = False
        # Folders skipped by name only: (folder, walk root, ignore rules, depth left).
        self._name_skipped: list[tuple[Path, Path, list[Any], int | None]] = []
        # Unreadable-path diagnostics (task #276 slice 1) -- also sticky, same rationale as
        # above. `unreadable_path_count` is the TRUE total (never capped); `unreadable_path_sample`
        # is a bounded preview for a human-readable message.
        self.unreadable_path_count = 0
        self.unreadable_path_sample: list[str] = []
        self._compiled_globs_key: tuple[tuple[str, ...], bool] | None = None
        self._compiled_globs: list[tuple[bool, re.Pattern[str]]] = []

    def _read_capped_ignore_lines(self, ignore_path: Path) -> list[str] | None:
        fd: int | None = None
        try:
            st_link = ignore_path.lstat()
            if not stat.S_ISREG(st_link.st_mode) or (
                getattr(st_link, "st_file_attributes", 0) & 0x400
            ):
                return None
            if sys.platform == "win32":
                import ctypes
                import msvcrt
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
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
                handle = create_file(
                    os.path.abspath(ignore_path),
                    0x80000000,
                    0x00000007,
                    None,
                    3,
                    0x00200000,
                    None,
                )
                if handle in (None, ctypes.c_void_p(-1).value):
                    return None
                try:
                    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
                    handle = None
                finally:
                    if handle is not None:
                        close_handle(handle)
            else:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                fd = os.open(str(ignore_path), flags)
            st_fd = os.fstat(fd)
            if not stat.S_ISREG(st_fd.st_mode) or (getattr(st_fd, "st_file_attributes", 0) & 0x400):
                return None
            with os.fdopen(fd, "rb") as handle:
                fd = None
                raw = handle.read(self.gitignore_max_bytes + 1)
        except OSError:
            return None
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

        if len(raw) > self.gitignore_max_bytes:
            overflow_byte = raw[self.gitignore_max_bytes : self.gitignore_max_bytes + 1]
            raw = raw[: self.gitignore_max_bytes]
            self.gitignore_truncated = True
            # Drop a dangling partial final line so a byte-boundary cut mid-pattern (e.g.
            # "*.logger\n" cut to "*.log") isn't fed to pathspec as a misleading glob.
            if not raw.endswith(b"\n") and overflow_byte != b"\n":
                last_newline = raw.rfind(b"\n")
                raw = raw[:last_newline] if last_newline != -1 else b""

        return raw.decode("utf-8-sig", errors="replace").splitlines()

    def _compile_ignore_spec(self, patterns: list[str]) -> "GitIgnoreSpec":
        import pathspec
        from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

        case_insensitive = bool(
            self.config.ignore_file_case_insensitive
            and not self.config.no_ignore_file_case_insensitive
        )
        if not case_insensitive:
            return pathspec.GitIgnoreSpec.from_lines(patterns)

        compiled: list[GitIgnoreSpecPattern] = []
        for raw_line in patterns:
            pat = GitIgnoreSpecPattern(raw_line)
            if pat.regex is not None:
                pat = GitIgnoreSpecPattern(
                    re.compile(pat.regex.pattern, pat.regex.flags | re.IGNORECASE),
                    include=pat.include,
                )
            compiled.append(pat)
        return pathspec.GitIgnoreSpec(compiled)

    def _load_ignore_spec(
        self,
        base_path: Path,
        *,
        is_root: bool = False,
        sources: tuple[str, ...] = _IGNORE_SOURCE_NAMES,
    ) -> "list[tuple[int, GitIgnoreSpec]]":
        specs: list[tuple[int, GitIgnoreSpec]] = []
        if not (
            self.config.no_ignore or self.config.no_ignore_files or self.config.unrestricted > 0
        ):
            for priority, ignore_name in enumerate(_IGNORE_SOURCE_NAMES):
                if ignore_name not in sources:
                    continue
                if ignore_name == ".gitignore" and self.config.no_ignore_vcs:
                    continue
                if ignore_name != ".gitignore" and self.config.no_ignore_dot:
                    continue
                patterns = self._read_capped_ignore_lines(base_path / ignore_name)
                if patterns is not None:
                    specs.append((priority, self._compile_ignore_spec(patterns)))

        # Explicit --ignore-file entries apply once at cwd with lower precedence than discovered
        # ignore files (handled by _load_explicit_ignore_specs during walk()). Keep a fallback here
        # only when callers invoke _load_ignore_spec directly.
        if is_root and self.config.ignore_file and not self.config.no_ignore_files:
            base_priority = -len(self.config.ignore_file)
            for idx, raw_ignore in enumerate(self.config.ignore_file):
                ignore_path = Path(raw_ignore)
                patterns = self._read_capped_ignore_lines(ignore_path)
                if patterns is None:
                    self._on_walk_error(
                        OSError(errno.ENOENT, "ignore file could not be read", str(ignore_path))
                    )
                    continue
                specs.append((base_priority + idx, self._compile_ignore_spec(patterns)))
        return specs

    def _load_explicit_ignore_specs(
        self, anchor_dir: Path
    ) -> "list[tuple[Path, int, GitIgnoreSpec]]":
        # Explicit --ignore-file entries survive --no-ignore/-u, are anchored to cwd (not the
        # search root), and have LOWER precedence than discovered ignore files (matching rg).
        # --no-ignore-files disables ALL --ignore-file flags in ripgrep, including later ones.
        if not (self.config.ignore_file and not self.config.no_ignore_files):
            return []
        specs: list[tuple[Path, int, GitIgnoreSpec]] = []
        base_priority = -len(self.config.ignore_file)
        for idx, raw_ignore in enumerate(self.config.ignore_file):
            ignore_path = Path(raw_ignore)
            patterns = self._read_capped_ignore_lines(ignore_path)
            if patterns is None:
                self._on_walk_error(
                    OSError(errno.ENOENT, "ignore file could not be read", str(ignore_path))
                )
                continue
            specs.append((anchor_dir, base_priority + idx, self._compile_ignore_spec(patterns)))
        return specs

    def _load_parent_ignore_specs(self, base_path: Path) -> "list[tuple[Path, int, GitIgnoreSpec]]":
        # rg reads .ignore/.rgignore from every parent, .gitignore only up to the repository root.
        # A structural scan takes only the latter: a file outside the repository must not hide code.
        if self.config.no_ignore_parent:
            return []
        directory = Path(os.path.abspath(base_path))
        # An MCP private copy: what is above it is the temp folder, not the user's project.
        if any(d.name.startswith("tensor-grep-mcp-scan-") for d in (directory, *directory.parents)):
            return []
        # Structural scans want a real repository: an empty `.git` must not let a file hide code.
        repo_root = next(
            (
                d
                for d in (directory, *directory.parents)
                if (_is_git_marker(d / ".git") if self.config.ast else (d / ".git").exists())
            ),
            None,
        )
        specs: list[tuple[Path, int, GitIgnoreSpec]] = []
        for parent in reversed(directory.parents):
            in_repo = repo_root is not None and parent.is_relative_to(repo_root)
            # Only files that apply are read: a large one that does not must not mark the scan partial.
            sources = tuple(
                name
                for name in _IGNORE_SOURCE_NAMES
                if (in_repo if name == ".gitignore" else not self.config.ast)
            )
            specs.extend(
                (parent, priority, spec)
                for priority, spec in self._load_ignore_spec(parent, sources=sources)
            )
        return specs

    @staticmethod
    def _ancestor_spec_stack(
        base_path: Path,
        root_path: Path,
        dir_specs: "dict[Path, list[tuple[int, GitIgnoreSpec]]]",
        explicit_specs: "list[tuple[Path, int, GitIgnoreSpec]] | None" = None,
    ) -> "list[tuple[Path, int, GitIgnoreSpec]]":
        # Source precedence applies across ancestors; depth breaks ties within a source.
        chain: list[Path] = []
        directory = root_path
        while True:
            chain.append(directory)
            if directory == base_path or directory.parent == directory:
                break
            directory = directory.parent
        chain.reverse()
        stack = [
            *(explicit_specs or ()),
            *((d, priority, spec) for d in chain for priority, spec in dir_specs.get(d, ())),
        ]
        stack.sort(key=lambda item: item[1])
        return stack

    def _path_ignored_by_stack(
        self,
        path: Path,
        is_dir: bool,
        spec_stack: "list[tuple[Path, int, GitIgnoreSpec]]",
    ) -> bool:
        # Apply lower-priority sources first, then shallowest-first within each source, so a
        # deeper `!keep.log` overrides a parent's `*.log`. A pattern counts only when it matches
        # the entry itself, as in rg: the walk has already pruned ignored folders, and a folder
        # above the search path (or one a -g glob selected) must not hide what is inside it.
        decision: bool | None = None
        text, absolute = str(path), path.is_absolute()
        full = text if absolute else os.path.abspath(path)
        for spec_dir, _, spec in spec_stack:
            # Plain string slicing for the usual case; Path.relative_to per entry is slow.
            base = str(spec_dir)
            same_kind = spec_dir.is_absolute() == absolute
            prefix = "" if base == "." and not absolute else base + os.sep
            candidate = text if same_kind else full
            try:
                if candidate.startswith(prefix):
                    rel = candidate[len(prefix) :].replace(os.sep, "/")
                elif same_kind:
                    rel = path.relative_to(spec_dir).as_posix()
                else:
                    rel = Path(full).relative_to(os.path.abspath(spec_dir)).as_posix()
            except ValueError:
                # Path is outside spec_dir (e.g. explicit --ignore-file anchored to cwd while
                # searching a sibling directory): evaluate only unrooted patterns against the
                # basename so cwd-rooted patterns like `/keep.txt` never re-anchor to base_path.
                if not path.name:
                    continue
                rel = f"{path.name}/" if is_dir else path.name
                for pat in spec.patterns:
                    pat_regex = getattr(pat, "regex", None)
                    if pat.include is None or pat_regex is None:
                        continue
                    if not pat_regex.pattern.startswith("^(?:.+/)?"):
                        continue
                    if pat_regex.match(rel) is not None:
                        decision = pat.include
                continue
            if not rel or rel == ".":
                continue
            if is_dir:
                rel = f"{rel}/"
            if _any_pattern(spec).match(rel) is None:
                continue
            # Without the folder slash, so that `x/**` can match a parent of `rel` but not `rel`.
            bare = rel.removesuffix("/")
            for pat in spec.patterns:
                regex = getattr(pat, "regex", None)
                if pat.include is None or regex is None:
                    continue
                # `x/**` (a regex ending in a bare slash) matches inside x, not x itself.
                if regex.pattern.endswith("/"):
                    matched = regex.search(bare) is not None
                else:
                    matched = any(
                        found.groupdict().get("ps_d") is None or found.end("ps_d") == len(rel)
                        for found in regex.finditer(rel)
                    )
                if matched:
                    decision = pat.include
        return bool(decision)

    def _should_descend_dir(self, base_path: Path, root: Path, directory: str) -> bool:
        if self.config.no_ignore or self.config.no_ignore_files or self.config.unrestricted > 0:
            return True
        normalized = directory.lower()
        candidate = root / directory
        try:
            relative = candidate.relative_to(base_path).as_posix().lower()
        except ValueError:
            relative = directory.lower()
        base_prefixed = f"{base_path.name.lower()}/{relative}"
        # Text search follows ignore files only, like rg; structural scans also skip by name.
        if self.config.ast and normalized in _GENERATED_DIR_NAMES:
            return False
        return (
            relative not in _GENERATED_RELATIVE_DIRS
            and base_prefixed not in _GENERATED_RELATIVE_DIRS
        )

    def _on_walk_error(self, exc: OSError) -> None:
        """``os.walk()`` ``onerror`` callback (task #276 slice 1).

        The default (``onerror=None``) makes `os.walk` silently skip a directory it cannot
        `os.scandir()` (permission denied, or removed mid-walk) -- no exception, no signal,
        the subtree just never appears. That is indistinguishable from "this subtree has no
        files", so a caller (e.g. `tg search --cpu`) reported a confidently-empty-looking but
        actually-partial result at exit 0. Recording the failure here and flagging
        `scan_truncated` turns that into an explicit, machine-visible partial-coverage signal.

        Never raises: matches `os.walk`'s "keep walking the rest of the tree" contract -- an
        unreadable directory is a partial-coverage fact, not a fatal error for the whole scan.
        """
        self.scan_truncated = True
        if self.scan_truncation_cause is None:
            # First-truncation-cause-wins (mirrors `SearchResult.incomplete_reason`'s
            # first-wins merge convention): if the entry-count cap (below) is hit later in the
            # same walk, its unconditional assignment takes over as the more severe stop
            # reason, but this one is never silently lost either -- `unreadable_path_count`/
            # `unreadable_path_sample` stay populated regardless of which cause "wins" here.
            self.scan_truncation_cause = "unreadable_path"
        self.unreadable_path_count += 1
        if len(self.unreadable_path_sample) < _MAX_UNREADABLE_PATH_SAMPLE:
            offending_path = getattr(exc, "filename", None) or str(exc)
            self.unreadable_path_sample.append(str(offending_path))

    def skipped_folders_with_files(
        self, names: frozenset[str], counts: "Callable[[Path], bool]"
    ) -> list[Path]:
        """Folders named in `names` that the walk skipped by name and that hold files in scope."""
        found: list[Path] = []
        for folder, scope, rules, depth_left in self._name_skipped:
            if folder.name.lower() not in names or is_cache_folder(folder):
                continue
            probe = DirectoryScanner(
                dataclasses.replace(self.config, max_depth=depth_left),
                max_scan_entries=self.max_scan_entries,
                gitignore_max_bytes=self.gitignore_max_bytes,
            )
            # Path globs are relative to the scanned root, not to this folder.
            holds_files = any(
                counts(path)
                for path in map(Path, probe.walk(str(folder), inherited=rules, scope=scope))
            )
            # A folder that cannot be read through is not proven empty.
            if (
                holds_files
                or probe.scan_truncated
                or probe.skipped_folders_with_files(names, counts)
            ):
                found.append(folder)
        return found

    def walk(
        self, path_str: str, *, inherited: "list[Any] | None" = None, scope: Path | None = None
    ) -> Iterator[str]:
        from tensor_grep.core.pipeline import ConfigurationError

        for option in ("iglob", "type_add", "type_clear"):
            if getattr(self.config, option):
                raise ConfigurationError(
                    f"--{option.replace('_', '-')} is not supported by the Python scanner"
                )
        for option in ("file_type", "type_not"):
            flag = "--type" if option == "file_type" else "--type-not"
            for type_name in getattr(self.config, option) or ():
                if type_name not in TYPE_EXTENSIONS and type_name not in TYPE_ALIASES:
                    raise ConfigurationError(
                        f"{flag} type {type_name!r} is not supported by the Python scanner"
                    )

        if self.config.max_depth is not None and self.config.max_depth < 0:
            raise ConfigurationError(
                f"--max-depth must not be negative (got {self.config.max_depth})"
            )
        self._ensure_compiled_globs()

        base_path = Path(path_str)
        scope = base_path if scope is None else scope

        if not base_path.exists():
            self._on_walk_error(
                FileNotFoundError(errno.ENOENT, "search path does not exist", path_str)
            )
            return

        try:
            cwd: Path | None = Path.cwd()
        except OSError:
            cwd = None

        if base_path.is_file():
            extra_candidates = _walk_extra_candidates(base_path, base_path, None, cwd)
            if self._should_include_file(
                base_path, Path(base_path.name), extra_candidates=extra_candidates
            ):
                yield str(base_path)
            return

        # Python scan path (the only path — the native RustDirectoryScanner fast path was never
        # exported by rust_core; see HAS_RUST_SCANNER above).
        max_depth = self.config.max_depth
        base_depth = len(base_path.parts)
        include_hidden = bool(
            (self.config.hidden or self.config.unrestricted >= 2) and not self.config.no_hidden
        )
        follow_symlinks = bool(self.config.follow and not self.config.no_follow)
        hidden_dir_globs, hidden_file_globs = (
            ((), ()) if include_hidden else _explicit_hidden_glob_segments(self.config.glob)
        )
        glob_case_insensitive = bool(
            self.config.glob_case_insensitive and not self.config.no_glob_case_insensitive
        )

        def _hidden_name_allowed(name: str, patterns: tuple[str, ...]) -> bool:
            if not patterns:
                return False
            if glob_case_insensitive:
                candidate = name.lower()
                return any(fnmatch.fnmatchcase(candidate, pat.lower()) for pat in patterns)
            return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)

        # Nested-ignore support: cache each directory's ignore specs as os.walk descends, then
        # test paths against the full ancestor chain so nested ignore files are honored too.
        explicit_anchor = cwd if cwd is not None else base_path
        explicit_ignore_specs = self._load_explicit_ignore_specs(explicit_anchor)
        outer_specs = [
            *explicit_ignore_specs,
            *(self._load_parent_ignore_specs(base_path) if inherited is None else inherited),
        ]
        dir_specs: dict[Path, list[tuple[int, GitIgnoreSpec]]] = {
            base_path: self._load_ignore_spec(base_path, is_root=False)
        }

        def _relative_posix(path: Path) -> str:
            return path.relative_to(scope).as_posix()

        dir_ancestors: dict[Path, frozenset[tuple[int, int]]] = {}
        if follow_symlinks:
            try:
                root_stat = os.stat(base_path)
                dir_ancestors[base_path] = frozenset({(root_stat.st_dev, root_stat.st_ino)})
            except OSError as exc:
                self._on_walk_error(exc)
                return

        entries_visited = 0

        for root, dirs, files in os.walk(
            base_path, onerror=self._on_walk_error, followlinks=follow_symlinks
        ):
            # Traversal budget (Q14): count this root plus every dir/file entry it exposes
            # BEFORE any filtering, since those are the entries the walk had to stat via
            # readdir. Once the budget is exceeded, stop descending and surface truncation
            # rather than silently dropping the rest of the tree.
            entries_visited += 1 + len(dirs) + len(files)
            if entries_visited > self.max_scan_entries:
                self.scan_truncated = True
                self.scan_truncation_cause = "max-scan-entries"
                dirs.clear()
                break

            current_depth = len(Path(root).parts) - base_depth

            if max_depth is not None and current_depth >= max_depth:
                if follow_symlinks:
                    dir_ancestors.pop(Path(root), None)
                dirs.clear()  # Stop walking deeper
                continue

            # Filter directories (hidden, etc)
            if not include_hidden:
                dirs[:] = [
                    d
                    for d in dirs
                    if not d.startswith(".") or _hidden_name_allowed(d, hidden_dir_globs)
                ]

            root_path = Path(root)
            if root_path not in dir_specs:
                dir_specs[root_path] = self._load_ignore_spec(root_path)
            spec_stack = self._ancestor_spec_stack(base_path, root_path, dir_specs, outer_specs)

            kept_dirs: list[str] = []
            for directory in dirs:
                candidate = root_path / directory
                selected = (
                    self._glob_decision(
                        candidate,
                        Path(_relative_posix(candidate)),
                        _walk_extra_candidates(
                            scope, candidate, Path(_relative_posix(candidate)), cwd
                        ),
                        is_dir=True,
                    )
                    if self.config.glob
                    else None
                )
                if selected is False or (
                    selected is None
                    and spec_stack
                    and self._path_ignored_by_stack(candidate, True, spec_stack)
                ):
                    continue
                if not self._should_descend_dir(base_path, root_path, directory):
                    # A link that would not be followed anyway is not looked into.
                    if not follow_symlinks and _is_link_or_junction(candidate):
                        continue
                    depth_left = None if max_depth is None else max_depth - current_depth - 1
                    self._name_skipped.append((candidate, scope, spec_stack, depth_left))
                    continue
                kept_dirs.append(directory)
            dirs[:] = kept_dirs

            if follow_symlinks:
                current_ancestors = dir_ancestors.pop(root_path, frozenset())
                next_dirs: list[str] = []
                for directory in dirs:
                    candidate = root_path / directory
                    try:
                        st = os.stat(candidate)
                    except OSError as exc:
                        self._on_walk_error(exc)
                        continue
                    dir_key = (st.st_dev, st.st_ino)
                    if dir_key in current_ancestors:
                        continue
                    dir_ancestors[candidate] = current_ancestors | {dir_key}
                    next_dirs.append(directory)
                dirs[:] = next_dirs

            for file_name in files:
                # Filter hidden files
                if (
                    not include_hidden
                    and file_name.startswith(".")
                    and not _hidden_name_allowed(file_name, hidden_file_globs)
                ):
                    continue

                file_path = Path(root) / file_name
                # SYMLINK-FOLLOW DISCLOSURE. `os.walk(followlinks=False)` (the default above) stops
                # us DESCENDING into a symlinked directory -- it does NOT stop a symlink-to-a-file
                # appearing in `files`. Every consumer of this walk then does a plain
                # `open(path, "rb")`, which follows the link to its real target regardless of the
                # walk's setting. So a git-tracked symlink (an ordinary mode-120000 blob) pointing
                # at `~/.ssh/id_rsa`, a sibling project's `.env`, or /etc/passwd disclosed that
                # file's contents into search output, the on-disk symbol cache, and -- because this
                # is the walker behind `tg agent`/`orient`/the MCP tools -- an LLM agent's context.
                #
                # Proven on a temp fixture before the fix: a link at `repo/leak.txt` -> an
                # out-of-root `secret.txt` was YIELDED by this loop and `open()` returned its
                # contents.
                #
                # `checkpoint_store.py` already carries this guard (`is_dir() and not
                # is_symlink()`), and AGENTS.md names symlink-follow as a repo-wide SWEEP target
                # rather than a one-file patch -- this is the core walker the sweep missed, which
                # matters more than the site it landed on: checkpoint create/restore is occasional,
                # this is the default read path for ordinary search.
                #
                # Skipped, not resolved-and-bounded: a link whose target sits INSIDE the root is
                # still reachable by its real path, so skipping loses no legitimate content while
                # a resolve-then-compare would have to get root-containment exactly right on every
                # platform to avoid reintroducing the escape.
                try:
                    file_lstat = os.lstat(file_path)
                except FileNotFoundError:
                    is_link = False
                except OSError as exc:
                    self._on_walk_error(exc)
                    continue
                else:
                    is_link = stat.S_ISLNK(file_lstat.st_mode) or bool(
                        getattr(file_lstat, "st_file_attributes", 0) & 0x400
                    )
                if is_link:
                    if not follow_symlinks or not file_path.is_file():
                        continue
                relative_path = Path(_relative_posix(file_path))
                extra_candidates = _walk_extra_candidates(scope, file_path, relative_path, cwd)
                if (
                    spec_stack
                    and not (
                        self.config.glob
                        and self._glob_decision(file_path, relative_path, extra_candidates)
                    )
                    and self._path_ignored_by_stack(file_path, False, spec_stack)
                ):
                    continue
                if self._should_include_file(
                    file_path, relative_path, extra_candidates=extra_candidates
                ):
                    yield str(file_path)

    def _ensure_compiled_globs(self) -> list[tuple[bool, re.Pattern[str]]]:
        raw_globs = tuple(self.config.glob or ())
        case_insensitive = bool(
            self.config.glob_case_insensitive and not self.config.no_glob_case_insensitive
        )
        cache_key = (raw_globs, case_insensitive)
        if self._compiled_globs_key == cache_key:
            return self._compiled_globs

        compiled: list[tuple[bool, re.Pattern[str]]] = []
        if raw_globs:
            from pathspec.patterns.gitignore.base import GitIgnorePatternError
            from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern

            from tensor_grep.core.pipeline import ConfigurationError

            for raw_glob in raw_globs:
                is_exclude = raw_glob.startswith("!")
                for expanded in _expand_glob_braces(raw_glob):
                    body = expanded[1:] if is_exclude else expanded
                    if body.startswith(("!", "#")):
                        body = "\\" + body
                    try:
                        pattern_obj = GitIgnoreSpecPattern(body)
                    except GitIgnorePatternError as exc:
                        raise ConfigurationError(
                            f"Invalid glob pattern {raw_glob!r}: {exc}"
                        ) from exc
                    if pattern_obj.regex is None:
                        continue
                    flags = (
                        pattern_obj.regex.flags | re.IGNORECASE
                        if case_insensitive
                        else pattern_obj.regex.flags & ~re.IGNORECASE
                    )
                    compiled.append((is_exclude, re.compile(pattern_obj.regex.pattern, flags)))

        self._compiled_globs_key = cache_key
        self._compiled_globs = compiled
        return compiled

    def _glob_decision(
        self,
        path: Path,
        relative_path: Path | None,
        extra_candidates: tuple[str, ...],
        *,
        is_dir: bool = False,
    ) -> bool | None:
        """The last -g glob that matches: True selects, False excludes, None matches nothing."""
        candidates: list[str] = []
        if relative_path is not None:
            rel_posix = _strip_dot_slash(relative_path.as_posix())
            if rel_posix:
                candidates.append(rel_posix)
        elif not path.is_absolute():
            rel_posix = _strip_dot_slash(path.as_posix())
            if rel_posix:
                candidates.append(rel_posix)
        elif path.name:
            candidates.append(path.name)
        for extra in extra_candidates:
            cleaned = _strip_dot_slash(extra)
            if cleaned and cleaned not in candidates:
                candidates.append(cleaned)

        decision: bool | None = None
        for is_exclude, compiled_re in self._ensure_compiled_globs():
            # A `name/` glob matches folders only, which it can only see with the slash.
            dir_only = is_dir and compiled_re.pattern.endswith("(?P<ps_d>/)")
            # A folder is matched as itself: a match on a parent was already decided there.
            if any(
                (match := compiled_re.search(text := f"{candidate}/" if dir_only else candidate))
                is not None
                and (
                    match.groupdict().get("ps_d") is None
                    or (match.end("ps_d") == len(text) if is_dir else is_exclude)
                )
                for candidate in candidates
            ):
                decision = not is_exclude
        return decision

    def _should_include_file(
        self,
        file_path: Path,
        relative_path: Path | None = None,
        *,
        extra_candidates: tuple[str, ...] = (),
    ) -> bool:
        # Check explicit globs with ripgrep-compatible boundary, brace, and case rules
        if self.config.glob:
            saw_include = any(not glob.startswith("!") for glob in self.config.glob)
            matched_glob = self._glob_decision(file_path, relative_path, extra_candidates)
            if matched_glob is False or (matched_glob is None and saw_include):
                return False

        # Check explicit types (extensions)
        if self.config.file_type:
            matched_type = False
            ext = file_path.suffix.lstrip(".")
            for t in self.config.file_type:
                type_name = TYPE_ALIASES.get(t, t)
                if ext in TYPE_EXTENSIONS.get(
                    type_name, ()
                ) or file_path.name in TYPE_BASENAMES.get(type_name, ()):
                    matched_type = True
                    break
            if not matched_type:
                return False

        if self.config.type_not:
            ext = file_path.suffix.lstrip(".")
            for t in self.config.type_not:
                type_name = TYPE_ALIASES.get(t, t)
                if ext in TYPE_EXTENSIONS.get(
                    type_name, ()
                ) or file_path.name in TYPE_BASENAMES.get(type_name, ()):
                    return False

        return True
