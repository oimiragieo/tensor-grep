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
from typing import TYPE_CHECKING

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


def disclose_unsearched_utf16(
    result: SearchResult, search_path: str, candidate_files: list[str] | None, config: SearchConfig
) -> None:
    """Mark a `tg run` result incomplete for UTF-16 files: both AST engines skip them silently."""
    from tensor_grep.backends.ast_backend import normalize_ast_language
    from tensor_grep.cli.ast_scan import _AST_GREP_LANGUAGE_SUFFIXES, _ast_grep_language_applies

    if os.path.isfile(search_path):  # a named file is searched whatever its suffix
        files = [search_path]
    else:
        if candidate_files is None:  # ast-grep walked the folder itself
            from tensor_grep.cli.ast_workflow_rules import _collect_candidate_files
            from tensor_grep.io.directory_scanner import DirectoryScanner

            candidate_files, _, _ = _collect_candidate_files(
                DirectoryScanner(config), [search_path]
            )
        languages = (
            {normalize_ast_language(config.lang)}
            if config.lang
            else set(_AST_GREP_LANGUAGE_SUFFIXES)
        )
        files = [path for path in candidate_files if _ast_grep_language_applies(languages, path)]
    utf16 = [path for path in files if encoding_mark(path) == "utf-16"]
    if utf16 and not result.result_incomplete:  # an earlier cause keeps its reason
        result.result_incomplete = True
        result.incomplete_reason_class = "unreadable_path"
        result.incomplete_reason = (
            f"{len(utf16)} file(s) are UTF-16 and were not searched (e.g. "
            f"{', '.join(utf16[:5])}); re-encode them as UTF-8 or exclude them from PATH."
        )
