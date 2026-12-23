import logging
import os
import re
import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

from tensor_grep.backends.base import (
    BackendExecutionError,
    ComputeBackend,
    PassthroughExecutionError,
)
from tensor_grep.backends.cpu_backend import InvalidRegexError
from tensor_grep.core.case_semantics import (
    effective_ignore_case,
    smart_case_is_exact,
    smart_case_needs_rg,
)
from tensor_grep.core.config import SearchConfig, is_occurrence_count_mode, validate_max_count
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
        or "error compiling pattern" in message
        or "invalid regex" in message
    )


_MAX_BINARY_MATCH_BYTES = 64 * 1024 * 1024


def _read_bounded_binary_bytes(file_path: str, *, follow_symlinks: bool = False) -> bytes:
    from tensor_grep.backends.cpu_backend import _open_search_file

    try:
        with (
            _open_search_file(Path(file_path), follow_symlinks=True)
            if follow_symlinks
            else _open_search_file(Path(file_path))
        ) as handle:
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


def _first_nul_offset(
    path: str,
    *,
    chunk_size: int = 65536,
    max_bytes: int | None = None,
    follow_symlinks: bool = False,
) -> int:
    """Offset of the first NUL byte, scanning in bounded chunks (-1 when none)."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    offset = 0
    with (
        _open_search_file(Path(path), follow_symlinks=True)
        if follow_symlinks
        else _open_search_file(Path(path))
    ) as handle:
        while max_bytes is None or offset < max_bytes:
            chunk = handle.read(chunk_size)
            if not chunk:
                return -1
            idx = chunk.find(b"\0")
            if idx >= 0:
                return offset + idx
            offset += len(chunk)
    return -1


def _file_contains_literal(
    path: str,
    needle: bytes,
    *,
    chunk_size: int = 65536,
    follow_symlinks: bool = False,
) -> bool:
    """Bounded-memory exact byte search; carries len(needle)-1 bytes across chunk boundaries."""
    from tensor_grep.backends.cpu_backend import _open_search_file

    keep = max(len(needle) - 1, 0)
    tail = b""
    with (
        _open_search_file(Path(path), follow_symlinks=True)
        if follow_symlinks
        else _open_search_file(Path(path))
    ) as handle:  # open FIRST: an empty needle must not hide an OSError
        if not needle:
            return True
        while chunk := handle.read(chunk_size):
            window = tail + chunk
            if needle in window:
                return True
            tail = window[-keep:] if keep else b""
    return False


_NATIVE_SUPPORTED_FLAGS = frozenset({"-F", "-i", "-s", "-S", "-v", "--max-filesize"})
_PASSTHROUGH_SUPPORTED_FLAGS = _NATIVE_SUPPORTED_FLAGS | frozenset({"-P", "--null-data", "-w"})


def _passthrough_unsupported_flag_reason(config: SearchConfig) -> str | None:
    checks: tuple[tuple[bool, str], ...] = (
        (bool(config.no_hidden), "--no-hidden"),
        (bool(config.type_not), "--type-not (-T)"),
        (bool(config.type_add), "--type-add"),
        (bool(config.type_clear), "--type-clear"),
        (bool(config.iglob), "--iglob"),
        (bool(config.unrestricted), "--unrestricted (-u)"),
        (bool(config.no_follow), "--no-follow"),
        (bool(config.no_text), "--no-text"),
        (bool(config.no_binary), "--no-binary"),
        (bool(config.binary), "--binary"),
        (bool(config.glob_case_insensitive), "--glob-case-insensitive"),
        (bool(config.no_glob_case_insensitive), "--no-glob-case-insensitive"),
        (bool(config.ignore_file_case_insensitive), "--ignore-file-case-insensitive"),
        (bool(config.no_ignore_file_case_insensitive), "--no-ignore-file-case-insensitive"),
        (config.sort_by != "none", "--sort"),
        (config.sort_by_reverse != "none", "--sortr"),
        (bool(config.no_fixed_strings), "--no-fixed-strings"),
        (bool(config.no_invert_match), "--no-invert-match"),
        (
            bool(
                config.multiline
                or config.no_multiline
                or config.multiline_dotall
                or config.no_multiline_dotall
            ),
            "--multiline",
        ),
        (
            bool(config.no_pcre2 or config.pcre2_unicode or config.no_pcre2_unicode),
            "--pcre2-unicode / --no-pcre2",
        ),
        (bool(config.crlf or config.no_crlf), "--crlf / --no-crlf"),
        (
            bool((config.encoding and config.encoding != "auto") or config.no_encoding),
            "--encoding / --no-encoding",
        ),
        (bool(config.dfa_size_limit), "--dfa-size-limit"),
        (bool(config.regex_size_limit), "--regex-size-limit"),
        (bool(config.no_search_zip), "--no-search-zip"),
        (bool(config.auto_hybrid_regex or config.no_auto_hybrid_regex), "--auto-hybrid-regex"),
        (bool(config.unicode or config.no_unicode), "--unicode / --no-unicode"),
        (
            bool(
                config.ignore
                or config.ignore_dot
                or config.ignore_exclude
                or config.ignore_files
                or config.ignore_global
                or config.ignore_parent
                or config.ignore_vcs
            ),
            "positive ignore override flag",
        ),
        (bool(config.require_git or config.no_require_git), "--require-git"),
        (bool(config.one_file_system or config.no_one_file_system), "--one-file-system"),
        (bool(config.line_regexp), "--line-regexp (-x)"),
        (bool(config.byte_offset), "--byte-offset (-b)"),
        (config.max_columns is not None, "--max-columns (-M)"),
        (bool(config.trim), "--trim"),
        (bool(config.no_trim), "--no-trim"),
        (bool(config.no_json), "--no-json"),
        (bool(config.no_filename), "--no-filename (-I)"),
        (bool(config.no_column), "--no-column"),
        (bool(config.include_zero or config.no_include_zero), "--include-zero"),
        (bool(config.messages or config.ignore_messages), "--messages / --ignore-messages"),
        (bool(config.stats or config.no_stats), "--stats / --no-stats"),
        (bool(config.quiet), "--quiet (-q)"),
        (bool(config.search_zip), "--search-zip (-z)"),
        (bool(config.no_mmap) or config.mmap is False, "--no-mmap"),
        (bool(config.colors), "--colors"),
        (config.context_separator != "--", "--context-separator"),
        (bool(config.no_context_separator), "--no-context-separator"),
        (config.field_context_separator != "-", "--field-context-separator"),
        (config.field_match_separator != ":", "--field-match-separator"),
        (not config.heading, "--no-heading"),
        (bool(config.pretty), "--pretty (-p)"),
        (bool(config.debug), "--debug"),
        (bool(config.trace), "--trace"),
        (bool(config.no_ignore_messages), "--no-ignore-messages"),
        (bool(config.no_byte_offset), "--no-byte-offset"),
        (bool(config.max_columns_preview), "--max-columns-preview"),
        (bool(config.no_max_columns_preview), "--no-max-columns-preview"),
        (bool(config.line_buffered), "--line-buffered"),
        (bool(config.no_line_buffered), "--no-line-buffered"),
        (bool(config.block_buffered), "--block-buffered"),
        (bool(config.no_block_buffered), "--no-block-buffered"),
        (config.hyperlink_format is not None, "--hyperlink-format"),
        (config.hostname_bin is not None, "--hostname-bin"),
        (bool(config.case_sensitive and not config.no_config), "--case-sensitive (-s)"),
        (bool(config.with_filename), "--with-filename (-H)"),
    )
    for active, label in checks:
        if active:
            return f"passthrough-unsupported flag {label}"
    return None


def _native_unsupported_reason(
    pattern: str,
    config: SearchConfig | None,
    semantics_flags: list[str],
    *,
    for_passthrough: bool = False,
) -> str | None:
    if config is None:
        return None
    if config.pre and not config.no_pre:
        return "preprocessor (--pre / --pre-glob)"
    if config.ignore_file and not config.no_ignore_files:
        return "ignore file (--ignore-file)"
    if is_occurrence_count_mode(config):
        return "occurrence counting (--count-matches / -c -o)"
    if config.count_matches:
        return "inverted occurrence counting (--count-matches -v)"
    if config.files_with_matches:
        return "files with matches (-l)"
    if config.files_without_match:
        return "files without match (-L)"
    if config.only_matching:
        return "only matching (-o)"
    if config.context or config.before_context or config.after_context:
        return "context lines (-A/-B/-C)"
    if (
        config.file_patterns
        or len(config.regexp or []) > 1
        or (config.regexp and config.regexp[0] != pattern)
    ):
        return "multi-pattern (-e/-f)"
    if for_passthrough:
        missing = _passthrough_unsupported_flag_reason(config)
        if missing is not None:
            return missing
    allowed = _PASSTHROUGH_SUPPORTED_FLAGS if for_passthrough else _NATIVE_SUPPORTED_FLAGS
    unsupported_flags = [flag for flag in semantics_flags if flag not in allowed]
    if unsupported_flags:
        return f"semantics flags {unsupported_flags}"
    if (
        not for_passthrough
        and "-S" in semantics_flags
        and (smart_case_needs_rg(config) or not smart_case_is_exact(config, pattern))
    ):
        return "smart case (-S) on ambiguous regex"
    if not for_passthrough:
        patterns = [p for p in (pattern, config.query_pattern or "", *(config.regexp or [])) if p]
        if any(not p.isascii() for p in patterns) and any(
            effective_ignore_case(config, p, strict=False) for p in patterns
        ):
            return "non-ascii case-insensitive pattern"
    return None


def _strip_pcre2_flags(semantics_flags: list[str]) -> list[str]:
    stripped: list[str] = []
    skip_next = False
    for idx, flag in enumerate(semantics_flags):
        if skip_next:
            skip_next = False
            continue
        if flag == "-P":
            continue
        if (
            flag == "--engine"
            and idx + 1 < len(semantics_flags)
            and semantics_flags[idx + 1] == "pcre2"
        ):
            skip_next = True
            continue
        stripped.append(flag)
    return stripped


def _delegate_to_ripgrep(
    file_path: str,
    pattern: str,
    config: SearchConfig | None,
    *,
    follow_symlinks: bool,
    pcre2: bool,
    reason: str,
) -> SearchResult:
    if not follow_symlinks:
        from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry

        _verify_no_link_ancestry(Path(file_path))
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend

    rg_backend = RipgrepBackend()
    if rg_backend.is_available() and (not pcre2 or rg_backend.supports_pcre2()):
        result = rg_backend.search(str(file_path), pattern, config=config)
        if not result.fallback_reason:
            result.fallback_reason = f"RustCoreBackend delegated {reason} to RipgrepBackend"
        return result
    raise BackendExecutionError(
        f"RustCoreBackend cannot honour {reason} and RipgrepBackend is unavailable or "
        "unsupported; refusing unchecked native fallback."
    )


def _resolve_native_method(inner: Any, base_name: str, follow_symlinks: bool) -> Any:
    method_name = base_name if follow_symlinks else f"{base_name}_nofollow"
    method = getattr(inner, method_name, None)
    if method is None:
        if follow_symlinks:
            raise BackendExecutionError(
                f"Rust extension lacks {method_name}(); refusing incomplete native fallback"
            )
        raise BackendExecutionError(
            f"Rust extension lacks {method_name}(); refusing link-following fallback"
        )
    return method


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

    def _file_exceeds_max_filesize(
        self, file_path: str, max_filesize: str, *, follow_symlinks: bool = False
    ) -> bool:
        limit_bytes = self._parse_max_filesize_bytes(max_filesize)
        if limit_bytes is None:
            return False
        try:
            st = os.stat(file_path) if follow_symlinks else os.lstat(file_path)
        except OSError:
            return False
        if not follow_symlinks and (
            stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)
        ):
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_size <= limit_bytes:
            return False
        if not follow_symlinks:
            from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry

            try:
                _verify_no_link_ancestry(Path(file_path))
            except BackendExecutionError:
                return False
        return True

    @staticmethod
    def _should_search_binary_as_text(config: SearchConfig | None) -> bool:
        return bool(config and (config.text or config.binary))

    @staticmethod
    def _is_binary_file(file_path: str, *, follow_symlinks: bool = False) -> bool:
        from tensor_grep.backends.cpu_backend import _open_search_file

        try:
            lstat_res = os.stat(file_path) if follow_symlinks else os.lstat(file_path)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {file_path!r} to check for binary content: {exc}"
            ) from exc
        if stat.S_ISDIR(lstat_res.st_mode) and (
            follow_symlinks or not (getattr(lstat_res, "st_file_attributes", 0) & 0x400)
        ):
            return False
        try:
            with (
                _open_search_file(Path(file_path), follow_symlinks=True)
                if follow_symlinks
                else _open_search_file(Path(file_path))
            ) as handle:
                return b"\0" in handle.read(8192)
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {file_path!r} to check for binary content: {exc}"
            ) from exc

    @staticmethod
    def _binary_notice_text(file_path: str, *, follow_symlinks: bool = False) -> str:
        try:
            offset = (
                _first_nul_offset(file_path, follow_symlinks=True)
                if follow_symlinks
                else _first_nul_offset(file_path)
            )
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

        follow_symlinks = bool(
            config and getattr(config, "follow", False) and not getattr(config, "no_follow", False)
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
                needle = pattern.encode("utf-8", errors="surrogateescape")
                return (
                    _file_contains_literal(file_path, needle, follow_symlinks=True)
                    if follow_symlinks
                    else _file_contains_literal(file_path, needle)
                )
            except OSError as exc:
                # fail closed: an unreadable file is not a "no match"
                raise BackendExecutionError(
                    f"cannot read {file_path!r} for the binary-file match check: {exc}"
                ) from exc
        rg = RipgrepBackend()._get_binary_name()
        if rg is None:
            # No rg: keep the bounded Python re route for supported flags, fail closed otherwise.
            is_fixed = False
            is_invert = False
            unsupported: list[str] = []
            for flag in flags:
                if flag == "-F":
                    is_fixed = True
                elif flag == "--no-fixed-strings":
                    is_fixed = False
                elif flag == "-v":
                    is_invert = True
                elif flag == "--no-invert-match":
                    is_invert = False
                elif flag in ("-i", "-s", "-S"):
                    continue
                else:
                    unsupported.append(flag)
            if is_invert:
                unsupported.append("-v")
            if unsupported:
                raise BackendExecutionError(
                    f"cannot evaluate binary-file match flags {unsupported} without ripgrep"
                )
            haystack = (
                _read_bounded_binary_bytes(file_path, follow_symlinks=True)
                if follow_symlinks
                else _read_bounded_binary_bytes(file_path)
            )
            ignore_case = effective_ignore_case(config, pattern)
            try:
                return (
                    re.search(
                        (re.escape(pattern) if is_fixed else pattern).encode(
                            "utf-8", errors="surrogateescape"
                        ),
                        haystack,
                        flags=re.IGNORECASE if ignore_case else 0,
                    )
                    is not None
                )
            except re.error as exc:
                raise InvalidRegexError(f"invalid regex pattern: {exc}") from exc
        raw_bytes = (
            _read_bounded_binary_bytes(file_path, follow_symlinks=True)
            if follow_symlinks
            else _read_bounded_binary_bytes(file_path)
        )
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
        if proc.returncode == 2 and _is_invalid_regex_error(ValueError(stderr)):
            raise InvalidRegexError(f"invalid regex pattern: {stderr}")
        raise BackendExecutionError(
            f"ripgrep binary-file match check failed (exit {proc.returncode}): {stderr}"
        )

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

        from tensor_grep.backends.ripgrep_backend import RipgrepBackend, _pattern_semantics_flags

        # Validate --engine up front before any target probing or native execution.
        semantics_flags = _pattern_semantics_flags(config)

        ignore_case = False
        fixed_strings = False
        invert_match = False
        count_only = False
        pcre2 = False
        max_filesize = None
        no_ignore_vcs = False

        if config:
            ignore_case = effective_ignore_case(config, pattern, strict=False)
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

        follow_symlinks = bool(
            config and getattr(config, "follow", False) and not getattr(config, "no_follow", False)
        )
        passthrough_unsupported = _native_unsupported_reason(
            pattern, config, semantics_flags, for_passthrough=True
        )
        native_unsupported = _native_unsupported_reason(pattern, config, semantics_flags)
        non_pcre2_unsupported = _native_unsupported_reason(
            pattern, config, _strip_pcre2_flags(semantics_flags)
        )
        will_use_passthrough = (
            (pcre2 or max_filesize is not None or no_ignore_vcs)
            and not _requires_captured_search(config)
            and passthrough_unsupported is None
        )

        if is_occurrence_count_mode(config) or (config and config.count_matches):
            reason = (
                "occurrence counting (--count-matches / -c -o)"
                if is_occurrence_count_mode(config)
                else "inverted occurrence counting (--count-matches -v)"
            )
            return _delegate_to_ripgrep(
                str(file_path),
                pattern,
                config,
                follow_symlinks=follow_symlinks,
                pcre2=pcre2,
                reason=reason,
            )

        if not will_use_passthrough and non_pcre2_unsupported is not None:
            return _delegate_to_ripgrep(
                str(file_path),
                pattern,
                config,
                follow_symlinks=follow_symlinks,
                pcre2=pcre2,
                reason=non_pcre2_unsupported,
            )

        if max_filesize is not None and self._file_exceeds_max_filesize(
            str(file_path), max_filesize, follow_symlinks=follow_symlinks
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

        if not self._should_search_binary_as_text(config) and self._is_binary_file(
            str(file_path), follow_symlinks=follow_symlinks
        ):
            if non_pcre2_unsupported is not None:
                return _delegate_to_ripgrep(
                    str(file_path),
                    pattern,
                    config,
                    follow_symlinks=follow_symlinks,
                    pcre2=pcre2,
                    reason=non_pcre2_unsupported,
                )
            is_pcre2_requested = pcre2 or (
                config is not None and str(config.engine or "default").lower() == "pcre2"
            )
            if is_pcre2_requested:
                rg_backend = RipgrepBackend()
                if not (rg_backend.is_available() and rg_backend.supports_pcre2()):
                    raise BackendExecutionError(
                        "PCRE2 search could not run on binary target because RipgrepBackend "
                        "is unavailable or lacks PCRE2 support; refusing fallback."
                    )
            matches = []
            matched = self._binary_file_matches_pattern(str(file_path), pattern, config)
            if matched and not (config and config.max_count is not None and config.max_count <= 0):
                matches.append(
                    MatchLine(
                        line_number=1,
                        text=(
                            self._binary_notice_text(str(file_path), follow_symlinks=True)
                            if follow_symlinks
                            else self._binary_notice_text(str(file_path))
                        ),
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

        # PCRE2 or advanced limits always route to ripgrep passthrough via Rust
        bridge_fallback_reason: str | None = None
        if pcre2 or max_filesize is not None or no_ignore_vcs:
            if not follow_symlinks:
                from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry

                _verify_no_link_ancestry(Path(file_path))
            if _requires_captured_search(config) or passthrough_unsupported is not None:
                rg_backend = RipgrepBackend()
                if rg_backend.is_available() and (not pcre2 or rg_backend.supports_pcre2()):
                    try:
                        result = rg_backend.search(str(file_path), pattern, config=config)
                        if passthrough_unsupported is not None and not result.fallback_reason:
                            result.fallback_reason = (
                                f"RustCoreBackend delegated {passthrough_unsupported} "
                                "to RipgrepBackend"
                            )
                        return result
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
                    if (
                        config is not None
                        and not _requires_captured_search(config)
                        and passthrough_unsupported
                        == "passthrough-unsupported flag --with-filename (-H)"
                        and _passthrough_unsupported_flag_reason(
                            replace(config, with_filename=False)
                        )
                        is None
                        and native_unsupported is None
                    ):
                        # Preserve directory-loop CPU fallback when rg is absent;
                        # _file_exceeds_max_filesize already ran above.
                        raise BackendExecutionError(
                            "--max-filesize search with --with-filename could not run through "
                            "RipgrepBackend (unavailable); falling back to CPU backend."
                        )
                    raise PassthroughExecutionError(
                        "--max-filesize search could not run through RipgrepBackend "
                        "(unavailable); refusing unchecked fallback."
                    )
                unsupported_reason = native_unsupported or passthrough_unsupported
                if unsupported_reason is not None:
                    raise BackendExecutionError(
                        f"RustCoreBackend cannot honour {unsupported_reason} and RipgrepBackend "
                        "is unavailable; refusing unchecked native fallback."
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
                        smart_case=(
                            False
                            if (config.case_sensitive or config.ignore_case)
                            else config.smart_case
                        )
                        if config
                        else False,
                        globs=(config.glob or []) if config else [],
                        no_ignore=config.no_ignore if config else False,
                        no_ignore_dot=config.no_ignore_dot if config else False,
                        no_ignore_exclude=config.no_ignore_exclude if config else False,
                        no_ignore_files=config.no_ignore_files if config else False,
                        no_ignore_global=config.no_ignore_global if config else False,
                        no_ignore_parent=config.no_ignore_parent if config else False,
                        no_ignore_vcs=no_ignore_vcs,
                        hidden=config.hidden if config else False,
                        follow=follow_symlinks,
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
                    if native_unsupported is not None:
                        raise BackendExecutionError(
                            f"RustCoreBackend cannot honour {native_unsupported} after passthrough "
                            f"failed ({type(exc).__name__}: {exc}); refusing unchecked native fallback."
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

        if native_unsupported is not None:
            return _delegate_to_ripgrep(
                str(file_path),
                pattern,
                config,
                follow_symlinks=follow_symlinks,
                pcre2=pcre2,
                reason=native_unsupported,
            )

        is_dir = Path(str(file_path)).is_dir()
        if count_only and not invert_match:
            count_fn = _resolve_native_method(
                self.inner,
                "count_matches_with_paths" if is_dir else "count_matches",
                follow_symlinks,
            )
            search_fn = None
        else:
            count_fn = None
            search_fn = _resolve_native_method(
                self.inner,
                "search_with_paths" if is_dir else "search",
                follow_symlinks,
            )

        try:
            if count_fn is not None:
                if is_dir:
                    raw_counts = count_fn(
                        pattern=pattern,
                        path=str(file_path),
                        ignore_case=ignore_case,
                        fixed_strings=fixed_strings,
                    )
                    match_counts_by_file: dict[str, int] = {}
                    for f_path, cnt in raw_counts:
                        if config and config.max_count is not None:
                            cnt = 0 if config.max_count <= 0 else min(cnt, config.max_count)
                        if cnt > 0:
                            match_counts_by_file[f_path] = match_counts_by_file.get(f_path, 0) + cnt
                    matched_file_paths = list(match_counts_by_file.keys())
                    total_count = sum(match_counts_by_file.values())
                    return SearchResult(
                        matches=[],
                        matched_file_paths=matched_file_paths,
                        match_counts_by_file=match_counts_by_file,
                        total_files=len(matched_file_paths),
                        total_matches=total_count,
                        routing_backend="RustCoreBackend",
                        routing_reason="rust_count",
                        routing_distributed=False,
                        routing_worker_count=1,
                        fallback_reason=bridge_fallback_reason,
                    )

                total_count = count_fn(
                    pattern=pattern,
                    path=str(file_path),
                    ignore_case=ignore_case,
                    fixed_strings=fixed_strings,
                )
                if config and config.max_count is not None:
                    total_count = 0 if config.max_count <= 0 else min(total_count, config.max_count)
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

            assert search_fn is not None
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

        if is_dir:
            max_count = config.max_count if config else None
            matches = []
            dir_counts_by_file: dict[str, int] = {}
            if max_count is None or max_count > 0:
                for f_path, line_num, text in results:
                    seen_for_file = dir_counts_by_file.get(f_path, 0)
                    if max_count is not None and seen_for_file >= max_count:
                        continue
                    dir_counts_by_file[f_path] = seen_for_file + 1
                    matches.append(
                        MatchLine(
                            line_number=line_num,
                            text=strip_line_terminator(text),
                            file=f_path,
                            citation_matched=True,
                        )
                    )
            matched_paths = list(dir_counts_by_file.keys())
            return SearchResult(
                matches=matches,
                matched_file_paths=matched_paths,
                match_counts_by_file=dir_counts_by_file,
                total_files=len(matched_paths),
                total_matches=len(matches),
                routing_backend="RustCoreBackend",
                routing_reason="rust_regex",
                routing_distributed=False,
                routing_worker_count=1,
                fallback_reason=bridge_fallback_reason,
            )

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
