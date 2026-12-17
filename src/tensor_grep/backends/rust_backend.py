import logging
import os
import re
import stat
from pathlib import Path

from tensor_grep.backends.base import (
    BackendExecutionError,
    ComputeBackend,
    PassthroughExecutionError,
)
from tensor_grep.backends.cpu_backend import InvalidRegexError
from tensor_grep.core.case_semantics import effective_ignore_case
from tensor_grep.core.config import SearchConfig, validate_max_count
from tensor_grep.core.result import MatchLine, SearchResult, strip_line_terminator
from tensor_grep.core.subprocess_decoding import decode_diagnostic_output

try:
    from tensor_grep.rust_core import RustBackend as NativeRustBackend

    HAVE_RUST = True
except ImportError:
    HAVE_RUST = False


logger = logging.getLogger(__name__)


def _is_invalid_regex_error(exc: Exception) -> bool:
    if isinstance(exc, (re.error, InvalidRegexError)):
        return True
    message = str(exc).lower()
    return (
        "regex parse error" in message
        or "error parsing regex" in message
        or "invalid regex" in message
    )


_MAX_BINARY_MATCH_BYTES = 64 * 1024 * 1024


def _read_bounded_binary_bytes(file_path: str) -> bytes:
    from tensor_grep.backends.cpu_backend import _open_search_file

    try:
        with _open_search_file(Path(file_path)) as handle:
            raw_bytes = handle.read(_MAX_BINARY_MATCH_BYTES + 1)
    except OSError as exc:
        raise BackendExecutionError(
            f"cannot read {file_path!r} for the binary-file match check: {exc}"
        ) from exc
    if len(raw_bytes) > _MAX_BINARY_MATCH_BYTES:
        raise BackendExecutionError(
            f"binary file {file_path!r} exceeds the {_MAX_BINARY_MATCH_BYTES}-byte match probe limit"
        )
    return raw_bytes


def _first_nul_offset(path: str, *, chunk_size: int = 65536, max_bytes: int | None = None) -> int:
    """Offset of the first NUL byte, scanning in bounded chunks (-1 when none)."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    offset = 0
    with _open_search_file(Path(path)) as handle:
        while max_bytes is None or offset < max_bytes:
            chunk = handle.read(chunk_size)
            if not chunk:
                return -1
            idx = chunk.find(b"\0")
            if idx >= 0:
                return offset + idx
            offset += len(chunk)
    return -1


def _file_contains_literal(path: str, needle: bytes, *, chunk_size: int = 65536) -> bool:
    """Bounded-memory exact byte search; carries len(needle)-1 bytes across chunk boundaries."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    keep = max(len(needle) - 1, 0)
    tail = b""
    with _open_search_file(
        Path(path)
    ) as handle:  # open FIRST: an empty needle must not hide an OSError
        if not needle:
            return True
        while chunk := handle.read(chunk_size):
            window = tail + chunk
            if needle in window:
                return True
            tail = window[-keep:] if keep else b""
    return False


def _requires_captured_search(config: SearchConfig | None) -> bool:
    if config is None:
        return False
    return bool(
        config.json_mode
        or config.rank_bm25
        or config.semantic_rank
        or config.count
        or config.count_matches
        or config.files_with_matches
        or config.files_without_match
        or config.only_matching
        or config.replace_str is not None
        or config.format_type != "rg"
        or config.context is not None
        or config.before_context is not None
        or config.after_context is not None
        or config.passthru
        or config.no_messages
    )


class RustCoreBackend(ComputeBackend):
    """Python wrapper implementing the ComputeBackend interface around the PyO3 Rust extension."""

    def __init__(self) -> None:
        if HAVE_RUST:
            self.inner = NativeRustBackend()
        else:
            self.inner = None

    def is_available(self) -> bool:
        return HAVE_RUST

    @staticmethod
    def _parse_max_filesize_bytes(value: str) -> int | None:
        match = re.fullmatch(r"(\d+)([KMG]?)", value)
        if not match:
            return None
        amount = int(match.group(1))
        if amount == 0:
            return None  # ripgrep defines --max-filesize 0 as unlimited
        suffix = match.group(2)
        multiplier_by_suffix = {
            "": 1,
            "K": 1024,
            "M": 1024**2,
            "G": 1024**3,
        }
        return amount * multiplier_by_suffix[suffix]

    def _file_exceeds_max_filesize(self, file_path: str, max_filesize: str) -> bool:
        limit_bytes = self._parse_max_filesize_bytes(max_filesize)
        if limit_bytes is None:
            return False
        path = Path(file_path)
        if not path.is_file():
            return False
        try:
            return path.stat().st_size > limit_bytes
        except OSError:
            return False

    @staticmethod
    def _should_search_binary_as_text(config: SearchConfig | None) -> bool:
        return bool(config and (config.text or config.binary))

    @staticmethod
    def _is_binary_file(file_path: str) -> bool:
        from tensor_grep.backends.cpu_backend import _open_search_file

        try:
            lstat_res = os.lstat(file_path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {file_path!r} to check for binary content: {exc}"
            ) from exc
        if stat.S_ISDIR(lstat_res.st_mode) and not (
            getattr(lstat_res, "st_file_attributes", 0) & 0x400
        ):
            return False
        try:
            with _open_search_file(Path(file_path)) as handle:
                return b"\0" in handle.read(8192)
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {file_path!r} to check for binary content: {exc}"
            ) from exc

    @staticmethod
    def _binary_notice_text(file_path: str) -> str:
        try:
            offset = _first_nul_offset(file_path)
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {file_path!r} to locate binary NUL offset: {exc}"
            ) from exc
        if offset < 0:
            offset = 0
        # ripgrep prints the NUL escape as "\0", not "/0" -- mirrors
        # `RipgrepFormatter._binary_notice` (audit B19) and the native Rust emitter's
        # `emit_binary_match_warning` (task #263's second defect: both used to spell it "/0").
        return f'binary file matches (found "\\0" byte around offset {offset})'

    @staticmethod
    def _binary_file_matches_pattern(
        file_path: str, pattern: str, config: SearchConfig | None
    ) -> bool:
        # backends must not import from `cli` (declared layering): reuse ripgrep_backend's
        # already-baselined seams for the rg binary and the bounded subprocess runner
        from tensor_grep.backends.ripgrep_backend import (
            RipgrepBackend,
            _pattern_semantics_flags,
            configured_ripgrep_timeout_seconds,
            run_subprocess,
        )

        # ONE source of truth for pattern semantics (case / fixed / engine / -w / -x): the very
        # code RipgrepBackend._build_cmd uses. Validates --engine first (raises on a bogus
        # value) before ANY path, including the rg-free literal shortcut.
        flags = _pattern_semantics_flags(config)
        if (
            flags == ["-F"]  # exactly: no case/-w/-x/engine/--no-fixed-strings flag in play
            and "\n" not in pattern  # rg rejects a literal newline without multiline: delegate
            and "\r" not in pattern
        ):
            # An exact case-sensitive literal has no regex semantics and no ReDoS surface:
            # keep the rg-free bounded path (chunks with overlap).
            try:
                return _file_contains_literal(
                    file_path, pattern.encode("utf-8", errors="surrogateescape")
                )
            except OSError as exc:
                # fail closed: an unreadable file is not a "no match"
                raise BackendExecutionError(
                    f"cannot read {file_path!r} for the binary-file match check: {exc}"
                ) from exc
        rg = RipgrepBackend()._get_binary_name()
        if rg is None:
            # No rg: keep main's route (Python re over the bytes) rather than turning a request
            # main served into an error; the semantics differ only for exotic regex syntax.
            haystack = _read_bounded_binary_bytes(file_path)
            ignore_case = effective_ignore_case(config, pattern)
            try:
                return (
                    re.search(
                        (re.escape(pattern) if "-F" in flags else pattern).encode(
                            "utf-8", errors="surrogateescape"
                        ),
                        haystack,
                        flags=re.IGNORECASE if ignore_case else 0,
                    )
                    is not None
                )
            except re.error as exc:
                raise InvalidRegexError(f"invalid regex pattern: {exc}") from exc
        raw_bytes = _read_bounded_binary_bytes(file_path)
        cmd = [str(rg), "-a", "-q", "--no-config", *flags]
        cmd += ["-e", pattern, "-"]
        proc = run_subprocess(
            cmd,
            input=raw_bytes,
            capture_output=True,
            text=False,
            check=False,
            timeout_seconds=configured_ripgrep_timeout_seconds(),
        )
        if proc.returncode == 0:
            return True
        if proc.returncode == 1:
            return False
        stderr = decode_diagnostic_output(proc.stderr).strip()[:300]
        raise InvalidRegexError(f"invalid regex pattern: {stderr}")

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        if not self.inner:
            # audit #14: is_available() (HAVE_RUST) gates pipeline selection of this backend,
            # so this is normally unreachable -- but a direct caller that skips the
            # is_available() gate must not get a silent empty-but-success SearchResult for
            # what is actually a missing native extension. Per the Backend Fail-Closed
            # Contract (base.py), a backend must raise BackendExecutionError instead of
            # returning an empty result that is indistinguishable from a genuine no-match.
            raise BackendExecutionError(
                "RustCoreBackend requires the native tensor_grep.rust_core extension, "
                "which is not available (HAVE_RUST is False)."
            )

        ignore_case = False
        fixed_strings = False
        invert_match = False
        count_only = False
        pcre2 = False
        max_filesize = None
        no_ignore_vcs = False

        if config:
            ignore_case = effective_ignore_case(config, pattern)
            if config.fixed_strings:
                fixed_strings = True
            if config.invert_match:
                invert_match = True
            if config.count:
                count_only = True
            if config.pcre2:
                pcre2 = True
            if config.max_filesize is not None:
                max_filesize = config.max_filesize
            if config.no_ignore_vcs:
                no_ignore_vcs = True

        if max_filesize is not None and self._file_exceeds_max_filesize(
            str(file_path), max_filesize
        ):
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="RustCoreBackend",
                routing_reason="rust_max_filesize_skipped",
                routing_distributed=False,
                routing_worker_count=1,
            )

        if not self._should_search_binary_as_text(config) and self._is_binary_file(str(file_path)):
            matches = []
            matched = self._binary_file_matches_pattern(str(file_path), pattern, config)
            if matched and not (config and config.max_count is not None and config.max_count <= 0):
                matches.append(
                    MatchLine(
                        line_number=1,
                        text=self._binary_notice_text(str(file_path)),
                        file=str(file_path),
                        meta_variables={"binary_notice": True},
                    )
                )
            return SearchResult(
                matches=matches,
                total_files=1 if matches else 0,
                total_matches=len(matches),
                binary_match_files=len(matches),
                routing_backend="RustCoreBackend",
                routing_reason="rust_binary_notice" if matches else "rust_binary_skipped",
                routing_distributed=False,
                routing_worker_count=1,
            )

        follow_symlinks = bool(config and getattr(config, "follow", False))
        # PCRE2 or advanced limits always route to ripgrep passthrough via Rust
        bridge_fallback_reason: str | None = None
        if pcre2 or max_filesize is not None or no_ignore_vcs:
            if not follow_symlinks:
                from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry

                _verify_no_link_ancestry(Path(file_path))
            if _requires_captured_search(config):
                from tensor_grep.backends.ripgrep_backend import RipgrepBackend

                rg_backend = RipgrepBackend()
                if rg_backend.is_available() and (not pcre2 or rg_backend.supports_pcre2()):
                    try:
                        return rg_backend.search(str(file_path), pattern, config=config)
                    except BackendExecutionError as exc:
                        if pcre2 or max_filesize is not None:
                            raise PassthroughExecutionError(str(exc)) from exc
                        raise
                if pcre2:
                    raise PassthroughExecutionError(
                        "PCRE2 search could not run through RipgrepBackend "
                        "(unavailable or unsupported); refusing fallback."
                    )
                if max_filesize is not None:
                    raise PassthroughExecutionError(
                        "--max-filesize search could not run through RipgrepBackend "
                        "(unavailable); refusing unchecked fallback."
                    )
                logger.warning(
                    "RipgrepBackend unavailable for captured --no-ignore-vcs search; "
                    "falling back to Python/Rust path"
                )
                bridge_fallback_reason = (
                    "RipgrepBackend unavailable; "
                    "limit/sort flags may not be honored by the Python fallback"
                )
            else:
                try:
                    # Every argument is passed by KEYWORD (matching the exact parameter names of
                    # `execute_ripgrep` in rust_core/src/lib.rs) so that any future Rust-side signature
                    # drift (an inserted/reordered/renamed parameter) raises a loud TypeError instead of
                    # silently shifting every trailing bool into the wrong flag (R1a).
                    exit_code = self.inner.execute_ripgrep(
                        patterns=[pattern],
                        path=str(file_path),
                        ignore_case=ignore_case,
                        fixed_strings=fixed_strings,
                        invert_match=invert_match,
                        count=count_only,
                        count_matches=False,
                        line_number=config.line_number if config else True,
                        column=config.column if config else False,
                        only_matching=config.only_matching if config else False,
                        context=config.context if config else None,
                        before_context=config.before_context if config else None,
                        after_context=config.after_context if config else None,
                        max_count=config.max_count if config else None,
                        word_regexp=config.word_regexp if config else False,
                        smart_case=config.smart_case if config else False,
                        globs=(config.glob or []) if config else [],
                        no_ignore=config.no_ignore if config else False,
                        no_ignore_dot=config.no_ignore_dot if config else False,
                        no_ignore_exclude=config.no_ignore_exclude if config else False,
                        no_ignore_files=config.no_ignore_files if config else False,
                        no_ignore_global=config.no_ignore_global if config else False,
                        no_ignore_parent=config.no_ignore_parent if config else False,
                        no_ignore_vcs=no_ignore_vcs,
                        hidden=config.hidden if config else False,
                        follow=config.follow if config else False,
                        text=config.text if config else False,
                        files_with_matches=False,
                        files_without_match=False,
                        file_types=(config.file_type or []) if config else [],
                        color=config.color if config else None,
                        replace=config.replace_str if config else None,
                        passthru=config.passthru if config else False,
                        no_config=config.no_config if config else False,
                        pcre2=pcre2,
                        max_filesize=max_filesize,
                        # Previously hardcoded in the PyO3 bridge (audit #3) — forward them so a
                        # passthrough search honors these flags. no_line_number carries the resolved
                        # "hide" decision (rg_passthrough checks no_line_number before line_number).
                        no_line_number=not (config.line_number if config else True),
                        path_separator=config.path_separator if config else None,
                        vimgrep=config.vimgrep if config else False,
                        sort_files=config.sort_files if config else False,
                        max_depth=config.max_depth if config else None,
                        null=config.null if config else False,
                        null_data=config.null_data if config else False,
                    )
                    if exit_code not in (0, 1):
                        raise PassthroughExecutionError(
                            f"Native ripgrep search on {file_path} failed with exit status {exit_code}; "
                            "output may be partial; refusing to retry the streamed search."
                        )
                    # Results are emitted directly to stdout by the ripgrep binary, so the exact match
                    # count is unknowable here. Reflect FOUND-vs-NOT-FOUND via rg's exit code (0 = at
                    # least one match) so the CLI reports the correct exit status / is_empty instead of
                    # treating a non-empty passthrough result as empty (and exiting 1 on a real match).
                    return SearchResult(
                        matches=[],
                        total_files=1 if exit_code == 0 else 0,
                        total_matches=1 if exit_code == 0 else 0,
                        routing_backend="RustCoreBackend",
                        routing_reason="rust_pcre2_passthrough"
                        if pcre2
                        else "rust_limit_passthrough",
                        routing_distributed=False,
                        routing_worker_count=1,
                    )
                except PassthroughExecutionError:
                    raise
                except Exception as exc:
                    if _is_invalid_regex_error(exc):
                        raise InvalidRegexError(f"invalid regex pattern: {exc}") from exc
                    if pcre2:
                        # PCRE2 semantics differ from Python `re`; the fall-through native engine cannot
                        # preserve them, so FAIL CLOSED rather than silently returning wrong matches
                        # through a different engine (audit #1).
                        raise BackendExecutionError(
                            f"PCRE2 search could not run through the native ripgrep bridge "
                            f"({type(exc).__name__}: {exc}); refusing to fall back to an engine that "
                            f"does not implement PCRE2 semantics."
                        ) from exc
                    if max_filesize is not None:
                        raise BackendExecutionError(
                            f"--max-filesize search could not run through the native ripgrep bridge "
                            f"({type(exc).__name__}: {exc}); refusing an unchecked native fallback."
                        ) from exc
                    # no_ignore_vcs / null / sort_files: record a VISIBLE fallback reason so routing
                    # metadata reflects the engine swap instead of a silent contract downgrade.
                    logger.warning(
                        "Native ripgrep passthrough failed (%s: %s); falling back to Python/Rust path",
                        type(exc).__name__,
                        exc,
                    )
                    bridge_fallback_reason = (
                        f"native ripgrep passthrough failed ({type(exc).__name__}); "
                        "limit/sort flags may not be honored by the Python fallback"
                    )

        try:
            if count_only and not invert_match:
                # Use highly-optimized Rayon parallel count fast-path
                if not follow_symlinks:
                    if not hasattr(self.inner, "count_matches_nofollow"):
                        raise BackendExecutionError(
                            "Rust extension lacks count_matches_nofollow(); refusing link-following fallback"
                        )
                    count_fn = self.inner.count_matches_nofollow
                else:
                    count_fn = self.inner.count_matches
                total_count = count_fn(
                    pattern=pattern,
                    path=str(file_path),
                    ignore_case=ignore_case,
                    fixed_strings=fixed_strings,
                )
                if config and config.max_count is not None and config.max_count <= 0:
                    total_count = 0
                return SearchResult(
                    matches=[],  # No lines needed for count
                    matched_file_paths=[str(file_path)] if total_count > 0 else [],
                    match_counts_by_file={str(file_path): total_count} if total_count > 0 else {},
                    total_files=1 if total_count > 0 else 0,
                    total_matches=total_count,
                    routing_backend="RustCoreBackend",
                    routing_reason="rust_count",
                    routing_distributed=False,
                    routing_worker_count=1,
                    fallback_reason=bridge_fallback_reason,
                )

            # Single signature, keyword args: the extension has supported `invert_match` since
            # before this bridge shipped, so the old 4-arg fallback (R7a) targeted a checkpoint
            # that no longer exists and — worse — swallowed a real TypeError raised *inside* the
            # Rust function under the same exception type, which would silently drop
            # invert_match and return wrong results instead of surfacing the failure.
            if not follow_symlinks:
                if not hasattr(self.inner, "search_nofollow"):
                    raise BackendExecutionError(
                        "Rust extension lacks search_nofollow(); refusing link-following fallback"
                    )
                search_fn = self.inner.search_nofollow
            else:
                search_fn = self.inner.search
            results = search_fn(
                pattern=pattern,
                path=str(file_path),
                ignore_case=ignore_case,
                fixed_strings=fixed_strings,
                invert_match=invert_match,
            )
        except Exception as exc:
            if _is_invalid_regex_error(exc):
                raise InvalidRegexError(f"invalid regex pattern: {exc}") from exc
            # Never return an empty success-shaped result for a real failure: a native
            # panic / encoding / IO / version-skew error must surface as an error the
            # caller can fall back on, not as a silent no-match (audit B2).
            raise BackendExecutionError(
                f"RustCoreBackend failed to search {file_path}: {exc}"
            ) from exc

        if config and config.max_count is not None:
            results = [] if config.max_count <= 0 else results[: config.max_count]

        matches = []
        for line_num, text in results:
            clean_text = strip_line_terminator(text)
            matches.append(
                MatchLine(
                    line_number=line_num,
                    text=clean_text,
                    file=str(file_path),
                    citation_matched=True,
                )
            )

        total_matches = len(matches)

        return SearchResult(
            matches=matches,
            total_files=1 if total_matches > 0 else 0,
            total_matches=total_matches,
            routing_backend="RustCoreBackend",
            routing_reason="rust_regex",
            routing_distributed=False,
            routing_worker_count=1,
            fallback_reason=bridge_fallback_reason,
        )
