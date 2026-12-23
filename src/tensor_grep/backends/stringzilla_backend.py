import hashlib
import json
import os
from collections import OrderedDict
from pathlib import Path
from typing import ClassVar

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.backends.cache_identity import (
    lexical_absolute_path,
    read_persisted_search_cache,
    write_persisted_search_cache,
)
from tensor_grep.backends.cpu_backend import _open_search_file
from tensor_grep.backends.unicode_fold import ascii_fold_exact, delegate_to_rg
from tensor_grep.core.case_semantics import effective_ignore_case
from tensor_grep.core.config import (
    SearchConfig,
    configured_positive_int,
    is_occurrence_count_mode,
    validate_max_count,
)
from tensor_grep.core.result import MatchLine, SearchResult, split_source_lines

_STRING_INDEX_CACHE_MAX_ENTRIES_ENV = "TENSOR_GREP_STRING_INDEX_CACHE_MAX_ENTRIES"
_DEFAULT_STRING_INDEX_CACHE_MAX_ENTRIES = 512
# Bumped 1 -> 2 by task #262 -- same reasoning as CPUBackend's
# _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION: the persisted `lines` payload's CRLF semantics
# changed (a CRLF file's trailing `\r` is now preserved instead of silently stripped by the
# old `open(file_path, encoding="utf-8")` read + `str.splitlines()`). `(mtime_ns, size)`
# cannot detect that change, so `_load_cached_index` rejects any payload whose
# `format_version` does not match, forcing a transparent recompute on first use. Bumped
# 2 -> 3 when the file signature gained object identity, ctime, and a content fingerprint:
# `(mtime_ns, size)` alone aliases same-size rewrites whose mtime was preserved, and not every
# filesystem exposes an unforgeable or sufficiently precise change time.
_STRING_INDEX_CACHE_FORMAT_VERSION = 3
_FileSignature = tuple[int, int, int, int, int, str]


class _UndecodableText(RuntimeError):
    """The file is TEXT this backend could not decode -- it is NOT binary.

    HUNT-2: `_load_searchable_text` used to return a bare `None` for BOTH the NUL-probe hit and a
    `UnicodeDecodeError`, so both of its call sites labelled the result
    `stringzilla_fixed_strings_skipped_binary`. A caller could not distinguish "this file is
    binary, correctly skipped" from "this file is text I failed to decode", and neither
    `result_incomplete` nor `incomplete_reason_class` was set -- so exit 0 with zero matches was
    indistinguishable from a genuine absence.

    `CPUBackend` already draws exactly this distinction with `_RustUtf8DecodeMismatch`
    (cpu_backend.py:70, raised at :464, caught at :486); this backend simply did not participate.
    """


class StringZillaBackend(ComputeBackend):
    """
    A backend utilizing the StringZilla native C++/SIMD library.
    It specializes in ultra-fast exact string matching and line splitting,
    avoiding standard Python regex overhead completely for simple literal searches.
    """

    _shared_index_cache: ClassVar[
        OrderedDict[
            tuple[str, bool, bool],
            tuple[_FileSignature, list[str], dict[str, list[int]]],
        ]
    ] = OrderedDict()

    @classmethod
    def _clear_shared_caches(cls) -> None:
        cls._shared_index_cache.clear()

    @staticmethod
    def _configured_positive_int(env_var: str, default: int) -> int:
        return configured_positive_int(env_var, default)

    @classmethod
    def _index_cache_max_entries(cls) -> int:
        return cls._configured_positive_int(
            _STRING_INDEX_CACHE_MAX_ENTRIES_ENV,
            _DEFAULT_STRING_INDEX_CACHE_MAX_ENTRIES,
        )

    @classmethod
    def _remember_index(
        cls,
        cache_key: tuple[str, bool, bool],
        cache_entry: tuple[_FileSignature, list[str], dict[str, list[int]]],
    ) -> None:
        cls._shared_index_cache.pop(cache_key, None)
        cls._shared_index_cache[cache_key] = cache_entry
        while len(cls._shared_index_cache) > cls._index_cache_max_entries():
            cls._shared_index_cache.popitem(last=False)

    def is_available(self) -> bool:
        try:
            import importlib.util

            return importlib.util.find_spec("stringzilla") is not None
        except ImportError:
            return False

    def _is_index_enabled(self) -> bool:
        return os.environ.get("TENSOR_GREP_STRING_INDEX", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    def _build_file_signature(
        self, file_path: str, *, follow_symlinks: bool = False
    ) -> _FileSignature:
        return (
            self._read_search_bytes(file_path, follow_symlinks=True)
            if follow_symlinks
            else self._read_search_bytes(file_path)
        )[1]

    def _get_index_cache_dir(self) -> Path:
        override = os.environ.get("TENSOR_GREP_STRING_INDEX_DIR")
        if override:
            return lexical_absolute_path(Path(override).expanduser())
        if os.name == "nt":
            local_appdata = os.environ.get("LOCALAPPDATA")
            if local_appdata:
                return Path(local_appdata) / "tensor-grep" / "string-index"
        xdg_cache_home = os.environ.get("XDG_CACHE_HOME")
        if xdg_cache_home:
            return Path(xdg_cache_home) / "tensor-grep" / "string-index"
        return Path.home() / ".cache" / "tensor-grep" / "string-index"

    @staticmethod
    def _should_search_binary_as_text(config: SearchConfig | None) -> bool:
        return bool(config and (config.text or config.binary))

    @staticmethod
    def _read_search_bytes(
        file_path: str, *, follow_symlinks: bool = False
    ) -> tuple[bytes, _FileSignature]:
        with (
            _open_search_file(Path(file_path), follow_symlinks=True)
            if follow_symlinks
            else _open_search_file(Path(file_path))
        ) as file_obj:
            opened = os.fstat(file_obj.fileno())
            raw = file_obj.read()
            after = os.fstat(file_obj.fileno())
        opened_ctime = getattr(opened, "st_ctime_ns", int(opened.st_ctime * 1_000_000_000))
        after_ctime = getattr(after, "st_ctime_ns", int(after.st_ctime * 1_000_000_000))
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened_ctime) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after_ctime,
        ) or len(raw) != opened.st_size:
            raise OSError(f"search target changed while reading: {file_path}")
        signature: _FileSignature = (
            opened.st_dev,
            opened.st_ino,
            opened.st_mtime_ns,
            opened_ctime,
            opened.st_size,
            hashlib.sha256(raw).hexdigest(),
        )
        return raw, signature

    @classmethod
    def _read_search_file(
        cls,
        file_path: str,
        *,
        treat_binary_as_text: bool,
        follow_symlinks: bool = False,
    ) -> tuple[str | None, _FileSignature]:
        raw, signature = (
            cls._read_search_bytes(file_path, follow_symlinks=True)
            if follow_symlinks
            else cls._read_search_bytes(file_path)
        )
        if not treat_binary_as_text and b"\x00" in raw[:4096]:
            return None, signature
        try:
            errors = "replace" if treat_binary_as_text else "strict"
            return raw.decode("utf-8", errors=errors), signature
        except UnicodeDecodeError as exc:
            raise _UndecodableText(str(exc)) from exc

    @classmethod
    def _load_searchable_text(
        cls,
        file_path: str,
        *,
        treat_binary_as_text: bool,
        follow_symlinks: bool = False,
    ) -> str | None:
        return (
            cls._read_search_file(
                file_path, treat_binary_as_text=treat_binary_as_text, follow_symlinks=True
            )
            if follow_symlinks
            else cls._read_search_file(file_path, treat_binary_as_text=treat_binary_as_text)
        )[0]

    def _get_index_cache_path(
        self,
        file_path: str,
        ignore_case: bool,
        treat_binary_as_text: bool,
        file_signature: _FileSignature | None = None,
        *,
        follow_symlinks: bool = False,
    ) -> Path:
        signature = file_signature or (
            self._build_file_signature(file_path, follow_symlinks=True)
            if follow_symlinks
            else self._build_file_signature(file_path)
        )
        digest = hashlib.sha256(
            (
                f"{lexical_absolute_path(file_path)}::{signature[0]}::{signature[1]}::"
                f"{int(ignore_case)}::{int(treat_binary_as_text)}"
            ).encode()
        ).hexdigest()
        # The format version is baked into the FILENAME, not just the payload's own
        # "format_version" field -- see the identical comment on
        # CPUBackend._get_prefilter_cache_path for the forward-direction corruption this
        # closes (an OLDER install sharing this cache dir with a NEWER one would otherwise
        # read a newer-version payload verbatim, having no idea the schema field exists at all). A
        # pre-#262 `{digest}.json` (no `-vN` suffix) is now permanently orphaned rather than
        # overwritten -- bounded by ordinary cache size, not a leak; reaping it would defeat
        # the point (an old reader still using it needs it to stay put).
        return self._get_index_cache_dir() / f"{digest}-v{_STRING_INDEX_CACHE_FORMAT_VERSION}.json"

    def _build_line_trigram_index(self, lines: list[str]) -> dict[str, list[int]]:
        index: dict[str, set[int]] = {}
        for line_idx, line in enumerate(lines):
            if len(line) < 3:
                continue
            for start in range(len(line) - 2):
                trigram = line[start : start + 3]
                index.setdefault(trigram, set()).add(line_idx)
        return {trigram: sorted(line_numbers) for trigram, line_numbers in index.items()}

    @staticmethod
    def _compress_line_indexes(line_indexes: list[int]) -> list[list[int]]:
        if not line_indexes:
            return []

        ranges: list[list[int]] = []
        start = line_indexes[0]
        end = line_indexes[0]
        for line_index in line_indexes[1:]:
            if line_index == end + 1:
                end = line_index
                continue
            ranges.append([start, end])
            start = line_index
            end = line_index
        ranges.append([start, end])
        return ranges

    @staticmethod
    def _decompress_line_indexes(encoded_ranges: list[list[int]]) -> list[int]:
        line_indexes: list[int] = []
        for start, end in encoded_ranges:
            line_indexes.extend(range(start, end + 1))
        return line_indexes

    @staticmethod
    def _intersect_sorted_line_indexes(postings: list[list[int]]) -> list[int]:
        if not postings:
            return []
        shared = postings[0]
        for posting in postings[1:]:
            left_index = 0
            right_index = 0
            intersection: list[int] = []
            while left_index < len(shared) and right_index < len(posting):
                left = shared[left_index]
                right = posting[right_index]
                if left == right:
                    intersection.append(left)
                    left_index += 1
                    right_index += 1
                elif left < right:
                    left_index += 1
                else:
                    right_index += 1
            if not intersection:
                return []
            shared = intersection
        return shared

    def _extract_trigrams(self, pattern: str) -> list[str]:
        return [pattern[i : i + 3] for i in range(len(pattern) - 2)]

    def _load_cached_index(
        self,
        file_path: str,
        ignore_case: bool,
        treat_binary_as_text: bool,
        cache_signature: _FileSignature | None = None,
        *,
        follow_symlinks: bool = False,
    ) -> tuple[list[str], dict[str, list[int]]] | None:
        cache_key = (file_path, ignore_case, treat_binary_as_text)
        cached = self._shared_index_cache.get(cache_key)
        if cached:
            cache_signature = cache_signature or (
                self._build_file_signature(file_path, follow_symlinks=True)
                if follow_symlinks
                else self._build_file_signature(file_path)
            )
            if cached[0] == cache_signature:
                self._shared_index_cache.move_to_end(cache_key)
                return cached[1], cached[2]
            self._shared_index_cache.pop(cache_key, None)

        if not self._is_index_enabled():
            return None

        if cache_signature is None:
            cache_signature = (
                self._build_file_signature(file_path, follow_symlinks=True)
                if follow_symlinks
                else self._build_file_signature(file_path)
            )
        cache_path = (
            self._get_index_cache_path(
                file_path,
                ignore_case,
                treat_binary_as_text,
                cache_signature,
                follow_symlinks=True,
            )
            if follow_symlinks
            else self._get_index_cache_path(
                file_path,
                ignore_case,
                treat_binary_as_text,
                cache_signature,
            )
        )

        try:
            payload = json.loads(read_persisted_search_cache(cache_path).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None

        if not isinstance(payload, dict):
            return None

        if payload.get("format_version") != _STRING_INDEX_CACHE_FORMAT_VERSION:
            # Stale (pre-#262, or any future incompatible) cache -- treat as a miss so the
            # caller recomputes and overwrites this file with the current format.
            return None

        if payload.get("file_signature") != list(cache_signature):
            return None

        raw_lines = payload.get("lines")
        raw_index = payload.get("trigram_index")
        if not isinstance(raw_lines, list) or not isinstance(raw_index, dict):
            return None

        if not all(isinstance(line, str) for line in raw_lines):
            return None
        lines = list(raw_lines)
        trigram_index: dict[str, list[int]] = {}
        for trigram, values in raw_index.items():
            if not isinstance(trigram, str) or not isinstance(values, list):
                return None
            parsed_values: list[int] = []
            for v in values:
                if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v < len(lines)):
                    return None
                if parsed_values and v <= parsed_values[-1]:
                    return None
                parsed_values.append(v)
            trigram_index[trigram] = parsed_values

        self._remember_index(cache_key, (cache_signature, lines, trigram_index))
        return lines, trigram_index

    def _persist_index(
        self,
        file_path: str,
        ignore_case: bool,
        treat_binary_as_text: bool,
        lines: list[str],
        trigram_index: dict[str, list[int]],
        content_digest: str,
        cache_signature: _FileSignature | None = None,
        *,
        follow_symlinks: bool = False,
    ) -> None:
        cache_signature = cache_signature or (
            self._build_file_signature(file_path, follow_symlinks=True)
            if follow_symlinks
            else self._build_file_signature(file_path)
        )
        if cache_signature[-1] != content_digest:
            return
        self._remember_index(
            (file_path, ignore_case, treat_binary_as_text),
            (
                cache_signature,
                lines,
                trigram_index,
            ),
        )
        if not self._is_index_enabled():
            return

        cache_path = (
            self._get_index_cache_path(
                file_path,
                ignore_case,
                treat_binary_as_text,
                cache_signature,
                follow_symlinks=True,
            )
            if follow_symlinks
            else self._get_index_cache_path(
                file_path,
                ignore_case,
                treat_binary_as_text,
                cache_signature,
            )
        )
        payload = {
            "format_version": _STRING_INDEX_CACHE_FORMAT_VERSION,
            "file_signature": list(cache_signature),
            "lines": lines,
            "trigram_index": trigram_index,
        }
        write_persisted_search_cache(
            cache_path,
            json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
        )

    @staticmethod
    def _undecodable_result(file_path: str) -> SearchResult:
        # Undecodable TEXT is NOT binary: disclose it rather than label it `skipped_binary` and
        # return a trustworthy-looking zero. `unreadable_path` is the established class for this
        # event (ripgrep_backend sets exactly that string).
        return SearchResult(
            matches=[],
            total_files=0,
            total_matches=0,
            routing_backend="StringZillaBackend",
            routing_reason="stringzilla_fixed_strings_undecodable_text",
            routing_distributed=False,
            routing_worker_count=1,
            result_incomplete=True,
            incomplete_reason=f"{file_path} is not valid UTF-8 text and was not searched",
            incomplete_reason_class="unreadable_path",
        )

    def _search_with_index(
        self, file_path: str, pattern: str, config: SearchConfig | None, ignore_case: bool
    ) -> SearchResult | None:
        if len(pattern) < 3:
            return None

        if config and config.invert_match:
            # H5: the trigram index only answers "which lines contain every trigram
            # of the pattern" -- there is no cheap index-based way to enumerate the
            # lines that DON'T contain the pattern. Fall through to the full-scan
            # path in search(), which honors invert_match directly, rather than
            # silently returning the (wrong, non-inverted) indexed result.
            return None

        treat_binary_as_text = self._should_search_binary_as_text(config)
        follow_symlinks = bool(
            config and getattr(config, "follow", False) and not getattr(config, "no_follow", False)
        )
        try:
            content, cache_signature = (
                self._read_search_file(
                    file_path,
                    treat_binary_as_text=treat_binary_as_text,
                    follow_symlinks=True,
                )
                if follow_symlinks
                else self._read_search_file(file_path, treat_binary_as_text=treat_binary_as_text)
            )
        except _UndecodableText:
            return self._undecodable_result(file_path)
        cached = (
            self._load_cached_index(
                file_path,
                ignore_case,
                treat_binary_as_text,
                cache_signature,
                follow_symlinks=True,
            )
            if follow_symlinks
            else self._load_cached_index(
                file_path,
                ignore_case,
                treat_binary_as_text,
                cache_signature,
            )
        )
        routing_reason = "stringzilla_fixed_strings_index_cache"
        if cached is None:
            if content is None:
                return SearchResult(
                    matches=[],
                    total_files=0,
                    total_matches=0,
                    routing_backend="StringZillaBackend",
                    routing_reason="stringzilla_fixed_strings_skipped_binary",
                    routing_distributed=False,
                    routing_worker_count=1,
                )
            # split_source_lines, never `str.splitlines()`: it treats `\r\n` as one break and
            # strips it entirely, eating a CRLF line's genuine trailing `\r` (task #262).
            source_lines = split_source_lines(content)
            normalized_lines = (
                [line.lower() for line in source_lines] if ignore_case else source_lines
            )
            trigram_index = self._build_line_trigram_index(normalized_lines)
            if follow_symlinks:
                self._persist_index(
                    file_path,
                    ignore_case,
                    treat_binary_as_text,
                    source_lines,
                    trigram_index,
                    cache_signature[-1],
                    cache_signature,
                    follow_symlinks=True,
                )
            else:
                self._persist_index(
                    file_path,
                    ignore_case,
                    treat_binary_as_text,
                    source_lines,
                    trigram_index,
                    cache_signature[-1],
                    cache_signature,
                )
            routing_reason = "stringzilla_fixed_strings_index"
        else:
            source_lines, trigram_index = cached

        postings: list[list[int]] = []
        normalized_pattern = pattern.lower() if ignore_case else pattern
        for trigram in self._extract_trigrams(normalized_pattern):
            line_numbers = trigram_index.get(trigram)
            if not line_numbers:
                return SearchResult(
                    matches=[],
                    total_files=0,
                    total_matches=0,
                    routing_backend="StringZillaBackend",
                    routing_reason=routing_reason,
                    routing_distributed=False,
                    routing_worker_count=1,
                )
            postings.append(line_numbers)

        candidate_line_indexes = self._intersect_sorted_line_indexes(postings)
        matches = []
        max_count = config.max_count if config else None
        for line_idx in candidate_line_indexes:
            line = source_lines[line_idx]
            haystack = line.lower() if ignore_case else line
            if normalized_pattern in haystack:
                matches.append(
                    MatchLine(
                        line_number=line_idx + 1,
                        text=line,
                        file=file_path,
                        citation_matched=True,
                    )
                )
                # H6: cap to config.max_count, matching cpu_backend's per-file cap
                # semantics -- never return every match once the cap is reached.
                if max_count is not None and max_count > 0 and len(matches) >= max_count:
                    break

        return SearchResult(
            matches=matches,
            total_files=1 if matches else 0,
            total_matches=len(matches),
            routing_backend="StringZillaBackend",
            routing_reason=routing_reason,
            routing_distributed=False,
            routing_worker_count=1,
        )

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        # audit D3: removed the outer `try/except Exception: raise e` wrapper — it only
        # obscured the original traceback without providing any fallback behaviour.
        # audit #10: replaced with a wrap that converts a native StringZilla fault (or any
        # other failure in this method) into BackendExecutionError per the Backend
        # Fail-Closed Contract (base.py), instead of letting it escape raw -- main.py's
        # per-file loop only retries on the CPU fallback for BackendExecutionError (`except
        # BackendExecutionError`); an unwrapped native error falls into its broad `except
        # Exception` and re-raises uncaught instead of degrading to CPU.
        if is_occurrence_count_mode(config):
            raise BackendExecutionError(
                "StringZillaBackend does not support occurrence counting "
                "(--count-matches / -c -o); use RipgrepBackend."
            )
        try:
            # Import kept for its availability-gate side effect (raises ImportError when
            # stringzilla is genuinely absent, caught below) even though `sz.Str` is no
            # longer used for line-splitting -- see the split_source_lines comment below.
            import stringzilla as sz  # noqa: F401

            if config is not None and config.max_count is not None and config.max_count <= 0:
                # rg/cpu_backend parity: `-m 0` searches nothing.
                return SearchResult(
                    matches=[],
                    total_files=0,
                    total_matches=0,
                    routing_backend="StringZillaBackend",
                    routing_reason="stringzilla_max_count_zero",
                    routing_distributed=False,
                    routing_worker_count=1,
                )
            follow_symlinks = bool(
                config
                and getattr(config, "follow", False)
                and not getattr(config, "no_follow", False)
            )
            ignore_case = effective_ignore_case(config, pattern)
            if ignore_case and not (
                ascii_fold_exact(pattern, file_path, follow_symlinks=True)
                if follow_symlinks
                else ascii_fold_exact(pattern, file_path)
            ):
                # lower() is not rg's Unicode case folding (final sigma, ...): let rg decide
                return delegate_to_rg(file_path, pattern, config)
            if config and config.fixed_strings:
                indexed = self._search_with_index(file_path, pattern, config, ignore_case)
                if indexed is not None:
                    return indexed

            try:
                content = (
                    self._load_searchable_text(
                        file_path,
                        treat_binary_as_text=self._should_search_binary_as_text(config),
                        follow_symlinks=True,
                    )
                    if follow_symlinks
                    else self._load_searchable_text(
                        file_path,
                        treat_binary_as_text=self._should_search_binary_as_text(config),
                    )
                )
            except _UndecodableText:
                # CALLER 2 (HUNT-2). Reached by any NON-fixed-string search, and by a
                # fixed-string search whose pattern is under 3 chars or uses invert_match --
                # `_search_with_index` returns None early in those cases. Fixing only caller 1
                # would leave every one of those paths still mislabelling undecodable text, and
                # a single-arm test would not notice. That is the `-e`/`-f` then
                # `--count-matches` drift in bootstrap.py, repeated.
                return self._undecodable_result(file_path)
            if content is None:
                return SearchResult(
                    matches=[],
                    total_files=0,
                    total_matches=0,
                    routing_backend="StringZillaBackend",
                    routing_reason="stringzilla_fixed_strings_skipped_binary",
                    routing_distributed=False,
                    routing_worker_count=1,
                )

            # split_source_lines, never `str.splitlines()` or StringZilla's own
            # `Str.splitlines()`: both treat `\r\n` as a single line break and strip it
            # entirely, eating a CRLF line's genuine trailing `\r` before a single match is
            # evaluated (task #262) -- independent of the old trailing-empty-entry
            # compensation below, which `split_source_lines`'s own pop-if-trailing-empty
            # already folds in.
            lines = split_source_lines(content)
            matches = []
            invert_match = bool(config and config.invert_match)
            max_count = config.max_count if config else None

            for i, line in enumerate(lines):
                haystack = line.lower() if ignore_case else line
                needle = pattern.lower() if ignore_case else pattern
                found = haystack.find(needle) != -1
                # H5: honor invert_match -- a matching line under invert_match is one
                # where the pattern is ABSENT, the complement of the normal result.
                matched = (not found) if invert_match else found
                if matched:
                    matches.append(
                        MatchLine(
                            line_number=i + 1,
                            text=line,
                            file=file_path,
                            citation_matched=True,
                        )
                    )
                    # H6: cap to config.max_count, matching cpu_backend's per-file cap
                    # semantics -- never return every match once the cap is reached.
                    if max_count is not None and max_count > 0 and len(matches) >= max_count:
                        break

            return SearchResult(
                matches=matches,
                total_files=1 if matches else 0,
                total_matches=len(matches),
                routing_backend="StringZillaBackend",
                routing_reason="stringzilla_fixed_strings",
                routing_distributed=False,
                routing_worker_count=1,
            )
        except Exception as e:
            raise BackendExecutionError(
                f"StringZillaBackend failed to search {file_path}: {e}"
            ) from e
