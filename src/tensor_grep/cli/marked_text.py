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
import tempfile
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


def disclose_unsearched_sources(
    result: SearchResult,
    backend: object,
    search_path: str,
    candidate_files: list[str] | None,
    config: SearchConfig,
) -> bool:
    """Mark a `tg run` result incomplete for files the engine could not decode; True if it did.

    ast-grep names its own files (`scanned_files`) and reads only UTF-8. The native engine
    searches `candidate_files` and decodes them lossily, so only UTF-16/32 hides text from it.
    """
    if config.ast_stdin:
        return False
    wrapper = type(backend).__name__ == "AstGrepWrapperBackend"
    listed: list[str] = getattr(backend, "scanned_files", None) or []
    if wrapper:
        cast(Any, backend).scanned_files = None
    if os.path.isfile(search_path):  # a named file counts whatever its suffix
        files = [search_path]
    elif wrapper:
        files = listed
    else:
        from tensor_grep.backends.ast_backend import normalize_ast_language
        from tensor_grep.cli.ast_scan import (
            _AST_GREP_LANGUAGE_SUFFIXES,
            _ast_grep_language_applies,
        )

        languages = (
            {normalize_ast_language(config.lang)}
            if config.lang
            else set(_AST_GREP_LANGUAGE_SUFFIXES)
        )
        files = [
            path for path in candidate_files or [] if _ast_grep_language_applies(languages, path)
        ]

    if wrapper:  # reads each file once; a UTF-16/32 mark is never valid UTF-8
        from tensor_grep.cli.ast_scan import _undecodable_ast_scope_files

        # An unreadable file already has ast-grep's own warning.
        quiet = SimpleNamespace(record=lambda exc: None)
        files = _undecodable_ast_scope_files(files, None, quiet)

    from tensor_grep.cli.output_envelope import _looks_like_binary_path

    missed: dict[str, list[str]] = {}
    for path in files:
        if wide := _wide_encoding(path):
            missed.setdefault(wide, []).append(path)
        elif wrapper and encoding_mark(path) != "utf-16" and not _looks_like_binary_path(path):
            missed.setdefault("not valid UTF-8", []).append(path)
    if not missed or result.result_incomplete:  # an earlier cause keeps its reason
        return False
    result.result_incomplete = True
    result.incomplete_reason_class = "unreadable_path"
    result.incomplete_reason = (
        "; ".join(
            f"{len(paths)} file(s) are {kind} and were not searched "
            f"(e.g. {', '.join(_printable(path) for path in sorted(paths)[:5])})"
            for kind, paths in sorted(missed.items())
        )
        + "; re-encode them as UTF-8 or exclude them from PATH."
    )
    return True
