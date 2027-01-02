"""Search files that start with an encoding mark (BOM) the way ripgrep does.

The engines other than ripgrep read raw bytes: they take UTF-16 for binary data and keep a UTF-8
mark as part of the first line. For such a file they search a temporary UTF-8 copy instead.
"""

from __future__ import annotations

import codecs
import dataclasses
import io
import os
import shutil
import stat
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cache_identity import no_persisted_search_cache

if TYPE_CHECKING:  # pragma: no cover - typing only
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import SearchResult


def encoding_mark(file_path: str) -> str | None:
    """The encoding that the mark at the start of a file names; None without a mark."""
    try:
        # O_NONBLOCK: a named pipe must not hang here. The content is opened safely later.
        descriptor = os.open(
            file_path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        )
    except OSError:
        return None  # the engine opens the file itself and reports the error
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None  # reading a pipe would take its first bytes away from the engine
        start = os.read(descriptor, 3)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if start.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    return "utf-16" if start.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else None


def _needs_copy(file_path: str, config: SearchConfig) -> bool:
    from tensor_grep.backends.rust_backend import RustCoreBackend

    return (
        not config.ast  # the structural engines read marked files and need the file's suffix
        and config.encoding == "auto"
        and encoding_mark(file_path) is not None
        and not (
            config.max_filesize is not None
            and RustCoreBackend()._file_exceeds_max_filesize(
                file_path,
                config.max_filesize,
                follow_symlinks=bool(config.follow and not config.no_follow),
            )
        )
    )


def search_decoded(
    search: Callable[[str, SearchConfig], SearchResult], file_path: str, config: SearchConfig
) -> SearchResult:
    """Run ``search`` on ``file_path``, or on a UTF-8 copy that the result never mentions."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    if not _needs_copy(file_path, config):
        return search(file_path, config)
    copy = ""
    copied = False
    try:
        with (
            tempfile.TemporaryDirectory(prefix="tg-text-", ignore_cleanup_errors=True) as folder,
            no_persisted_search_cache(),
        ):
            copy = os.path.join(os.path.realpath(folder), "text")
            with (
                _open_search_file(
                    Path(file_path), follow_symlinks=bool(config.follow and not config.no_follow)
                ) as source,
                open(copy, "w", encoding="utf-8", newline="") as target,
            ):
                if source.read(3) != codecs.BOM_UTF8:
                    source.seek(0)
                    text = io.TextIOWrapper(source, "utf-16", errors="replace", newline="")
                    shutil.copyfileobj(text, target)
                    text.detach()
                else:  # byte for byte: invalid UTF-8 after the mark stays as it is
                    shutil.copyfileobj(source, target.buffer)
            copied = True
            result = search(copy, dataclasses.replace(config, max_filesize=None))
    except BackendExecutionError as exc:
        message = str(exc)
        if copy:
            for spell in (lambda path: repr(path)[1:-1], str):  # messages quote paths either way
                message = message.replace(spell(copy), spell(file_path))
        raise type(exc)(message) from exc
    except (OSError, UnicodeError) as exc:
        if copied:
            raise  # from the engine, not from making the copy
        raise BackendExecutionError(f"cannot decode {file_path!r} for the search: {exc}") from exc

    def name(path: str) -> str:
        return file_path if path == copy else path

    result.matches = [dataclasses.replace(match, file=name(match.file)) for match in result.matches]
    result.matched_file_paths = [name(path) for path in result.matched_file_paths]
    result.match_counts_by_file = {
        name(path): count for path, count in result.match_counts_by_file.items()
    }
    return result


def _wide_encoding(file_path: str) -> str | None:
    """ "UTF-16" or "UTF-32" for a marked file with text after the mark; else None."""
    try:
        with open(file_path, "rb") as handle:
            start = handle.read(5)
    except OSError:
        return None
    for name, marks in (
        ("UTF-32", (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)),  # before UTF-16: same two bytes
        ("UTF-16", (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)),
    ):
        for mark in marks:
            if start.startswith(mark):
                return name if len(start) > len(mark) else None
    return None


def _printable(name: str) -> str:
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in name)


_UNCHECKED = "could not be checked"
_AST_GREP_SIZE_LIMIT = 3_000_000  # ast-grep never calls a smaller file too large
_ENCODINGS = {"UTF-16", "UTF-32", "not valid UTF-8"}
_READ_SECONDS = 2.0  # then stop looking for skipped files ast-grep only counted


def _why_skipped(file_path: str) -> tuple[bool, str | None]:
    """Whether this non-empty file is one ast-grep could not search, and what to call that."""
    from tensor_grep.cli.ast_scan import _undecodable_ast_scope_files
    from tensor_grep.cli.output_envelope import _looks_like_binary_path

    errors: list[Exception] = []
    unreadable = SimpleNamespace(record=errors.append)
    bad = _undecodable_ast_scope_files([file_path], None, unreadable)
    if errors:
        return True, _UNCHECKED
    if not bad:
        return False, None
    if wide := _wide_encoding(file_path):  # a UTF-16/32 mark is never valid UTF-8
        return True, wide
    silent = encoding_mark(file_path) == "utf-16" or _looks_like_binary_path(file_path)
    return True, None if silent else "not valid UTF-8"


def _read_order(file_path: str) -> int:
    try:
        return 2 if os.stat(file_path).st_size else 0
    except OSError:
        return 1


def _parses(file_path: str, languages: set[str]) -> bool:
    """Whether ast-grep opens a file passed by name; unlike its folder walk, case matters."""
    from tensor_grep.cli.ast_scan import _AST_GREP_LANGUAGE_SUFFIXES

    suffix = Path(file_path).suffix
    return any(
        suffix in _AST_GREP_LANGUAGE_SUFFIXES.get(name, ()) for name in languages - {"markdown"}
    )


def _unnamed_beyond_parserless(folders: list[str], missing: int, languages: set[str]) -> int:
    """How many of the ``missing`` files in ``folders`` have a parser, at least.

    ast-grep names every file it parses, so unnamed files are only news beyond the ones it has no
    parser for. The walk stops once those explain them all.
    """
    from tensor_grep.cli.ast_scan import _ast_grep_language_applies

    parsers = languages - {"markdown"}  # ast-grep before 0.43 has none for Markdown
    for top in folders:
        for _, below, names in os.walk(top):
            below[:] = [name for name in below if not name.startswith(".")]  # as ast-grep does
            missing -= sum(
                not name.startswith(".") and not _ast_grep_language_applies(parsers, name)
                for name in names
            )
            if missing <= 0:
                return 0
    return missing


def disclose_unsearched_sources(
    result: SearchResult,
    backend: object,
    named_paths: list[str],
    candidate_files: list[str] | None,
    config: SearchConfig,
    *,
    text_mode: bool = True,
) -> bool:
    """Mark a structural result incomplete for files the engine did not search.

    ast-grep reports how many files it skipped (``scan_report``), and only then are files reopened.
    The native engine searches ``candidate_files`` and decodes them lossily, so only UTF-16/32
    hides text from it. True means this is the only cause of incompleteness.
    """
    from tensor_grep.backends.ast_backend import normalize_ast_language
    from tensor_grep.backends.ast_wrapper_backend import _PLAN_ONLY_SUFFIXES
    from tensor_grep.cli.ast_scan import _AST_GREP_LANGUAGE_SUFFIXES, _ast_grep_language_applies
    from tensor_grep.cli.terminal_output import sanitize_terminal_controls

    if config.ast_stdin:
        return False
    wrapper = type(backend).__name__ == "AstGrepWrapperBackend"
    languages = (
        {normalize_ast_language(config.lang)} if config.lang else set(_AST_GREP_LANGUAGE_SUFFIXES)
    )
    found: dict[str, set[str]] = {}
    notes: list[str] = []
    quiet: list[str] = []  # worth saying, but no reason to call the result incomplete
    roots = [os.path.normcase(os.path.abspath(path)) for path in named_paths]
    counted: Counter[str] = Counter()

    asked_for = {os.path.abspath(path) for path in named_paths if os.path.isfile(path)}
    # `tg search --ast` hands ast-grep every file it finds, whatever the language.
    selected = {os.path.abspath(path) for path in candidate_files or []} - asked_for
    plan_only = set().union(*(_PLAN_ONLY_SUFFIXES.get(name, set()) for name in languages))

    def report_file(kind: str, path: str) -> None:
        # ast-grep opens more suffixes than tg knows, so only a file that tg itself picked and that
        # is of another language is left out.
        suffix = Path(path).suffix.lower()
        if (
            not config.lang
            or os.path.abspath(path) not in selected
            or _ast_grep_language_applies(languages, path)
            or suffix in plan_only
            or (suffix == ".html" and languages & {"javascript", "typescript", "css"})
        ):
            found.setdefault(kind, set()).add(path)

    def check(path: str) -> tuple[bool, str | None]:
        explained, kind = _why_skipped(path) if wrapper else (False, _wide_encoding(path))
        if kind:
            report_file(kind, path)
        return explained, kind

    def explains(path: str, why: str | None) -> bool:
        """Whether this record accounts for one skipped file; the file itself has to agree."""
        full = os.path.normcase(os.path.abspath(path))
        within = sum(full == root or full.startswith(os.path.join(root, "")) for root in roots)
        if counted[full] >= within:  # not under a searched root, or already counted for it
            return False
        counted[full] += 1
        try:
            size = os.stat(path).st_size
        except OSError:
            report_file(_UNCHECKED, path)
            return False
        if size == 0 or why == "emptyFile":
            return size == 0 and why in (None, "emptyFile")
        if why == "fileTooLarge":
            if size <= _AST_GREP_SIZE_LIMIT:
                return False
            report_file("too large", path)
            return True
        if why not in (None, "error", "invalidUtf8", "ioError", "permissionDenied"):
            return False
        explained, kind = check(path)
        if why in ("ioError", "permissionDenied"):
            return kind == _UNCHECKED
        if why == "error" and not config.lang:  # the pattern does not parse in its language
            return explained or _ast_grep_language_applies(languages, path)
        return explained

    for path in named_paths:  # a file the user named counts whatever its suffix
        if os.path.isfile(path):
            check(path)
    if not wrapper:
        for path in candidate_files or []:
            if _ast_grep_language_applies(languages, path):
                check(path)
    elif report := getattr(backend, "scan_report", None):
        cast(Any, backend).scan_report = None
        for path in report.piped:
            check(path)
        if report.unsupported:
            result.skipped_files_note = (
                "This ast-grep cannot list the files it scanned, so files it skipped were not "
                "checked; upgrade to ast-grep 0.39 or newer."
            )
        remaining = report.skipped
        stopped = False
        deadline = time.monotonic() + _READ_SECONDS
        for path, why in report.reasons:
            # A pattern that fits no file of a language gives one such record for each of them.
            if why == "error" and time.monotonic() > deadline:
                stopped = True
                continue
            remaining -= explains(path, why)
        if remaining > 0 and not report.reasons:  # a named skip leaves nothing to look for
            # Empty files first, then names that are gone: neither costs a read.
            ordered = sorted(report.files, key=_read_order)
            for path in ordered:
                stopped = time.monotonic() > deadline
                if remaining <= 0 or stopped:
                    break
                remaining -= explains(path, None)
        if remaining > 0:
            unexplained = (
                f"{remaining} skipped file(s), not all named: tg stopped looking for them"
                if stopped
                else f"ast-grep skipped {remaining} file(s) for a reason tg could not find "
                "(for example, too large)"
            )
            # Without a language ast-grep also counts files the pattern simply does not fit.
            if config.lang:
                notes.append(unexplained)
            else:
                quiet.append(f"{unexplained}, or the pattern does not fit their language")
        missing = report.missing - sum(
            os.path.isfile(path) and not _parses(path, languages) for path in report.unlisted
        )
        # Without a language, ast-grep counts files it has no parser for and does not name them.
        if missing > 0 and not config.lang:
            folders = [path for path in report.unlisted if os.path.isdir(path)]
            missing = _unnamed_beyond_parserless(folders, missing, languages)
        if missing > 0:
            (notes if config.lang else quiet).append(
                f"ast-grep scanned {missing} file(s) that it did not name, so they were not checked"
            )
        if report.unusable:
            notes.append(
                "skipped files could not be checked: ast-grep's file report does not add up"
            )

    if quiet:
        result.skipped_files_note = "; ".join(quiet)
        if text_mode and not config.json_mode:
            note = sanitize_terminal_controls(result.skipped_files_note)
            sys.stderr.write(f"tg: note: {note}\n")

    parts = [
        f"{len(paths)} file(s) "
        + (kind if kind == _UNCHECKED else f"are {kind} and were not searched")
        + f" (e.g. {', '.join(_printable(path) for path in sorted(paths)[:5])})"
        for kind, paths in sorted(found.items())
    ] + notes
    if not parts:
        return False
    reason = "; ".join(parts)
    if _ENCODINGS & set(found):
        reason += "; re-encode them as UTF-8 or exclude them from PATH."
    if result.result_incomplete:  # an earlier cause keeps its class
        result.incomplete_reason = f"{result.incomplete_reason}; {reason}"
        return False
    result.result_incomplete = True
    result.incomplete_reason_class = "unreadable_path"
    result.incomplete_reason = reason
    return True
