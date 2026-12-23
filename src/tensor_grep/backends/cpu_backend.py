import errno
import hashlib
import json
import logging
import os
import re
import stat
import sys
import time
import warnings
from collections import OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, ClassVar

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.backends.cache_identity import (
    content_fingerprint,
    lexical_absolute_path,
    read_persisted_search_cache,
    write_persisted_search_cache,
)
from tensor_grep.backends.unicode_fold import ascii_fold_exact, delegate_to_rg
from tensor_grep.cli.subprocess_policy import configured_ripgrep_timeout_seconds
from tensor_grep.core.case_semantics import effective_ignore_case
from tensor_grep.core.config import (
    ConfigurationError,
    SearchConfig,
    configured_positive_int,
    is_occurrence_count_mode,
    validate_max_count,
)
from tensor_grep.core.result import (
    MatchLine,
    SearchResult,
    strip_line_terminator,
)

try:
    from tensor_grep.rust_core import _open_search_file_handle as _native_open_search_file_handle
except ImportError:
    _native_open_search_file_handle = None

logger = logging.getLogger(__name__)
_CPU_LITERAL_INDEX_CACHE_MAX_ENTRIES_ENV = "TENSOR_GREP_CPU_LITERAL_INDEX_CACHE_MAX_ENTRIES"
_DEFAULT_CPU_LITERAL_INDEX_CACHE_MAX_ENTRIES = 512
# Bumped 1 -> 2 by task #262: the persisted `lines` payload's CRLF semantics changed
# (a CRLF file's trailing `\r` is now preserved per line instead of silently stripped by
# the old `Path.read_text().splitlines()` read). `(mtime_ns, size)` alone cannot detect
# that the *interpretation* of a file's bytes changed, only that the bytes themselves
# changed -- an on-disk cache written before this fix has byte-identical `lines` content
# to what a same-file post-fix read would produce MINUS the `\r`, so it would silently
# defeat the fix (and read as WORSE than pre-fix, which was byte-identical to `rg` by
# cancellation) until the source file's mtime/size next changed. `_load_literal_index`
# rejects any payload whose `format_version` does not match, forcing a transparent
# recompute (and on-disk overwrite) on first use after upgrade. Bumped 2 -> 3 when the
# file signature gained object identity, ctime, and a content fingerprint: `(mtime_ns, size)`
# alone aliases same-size rewrites whose mtime was preserved, and not every filesystem exposes
# an unforgeable or sufficiently precise change time.
_CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION = 3
_FileSignature = tuple[int, int, int, int, int, str]


@contextmanager
def _open_search_file(path: Path, *, follow_symlinks: bool = False) -> Iterator[BinaryIO]:
    """Open one regular file; refuse link components unless ``follow_symlinks`` is True."""
    if follow_symlinks:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0),
        )
    elif sys.platform == "win32":
        if _native_open_search_file_handle is None:
            raise OSError("safe search-file opening requires the native extension on Windows")
        import msvcrt

        try:
            handle = _native_open_search_file_handle(str(path))
        except RuntimeError as exc:
            if not os.path.lexists(path):
                raise FileNotFoundError(errno.ENOENT, str(exc), str(path)) from exc
            raise OSError(str(exc)) from exc
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            import ctypes

            close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
            close_handle.argtypes = [ctypes.c_void_p]
            close_handle.restype = ctypes.c_int
            close_handle(ctypes.c_void_p(handle))
            raise
    else:
        descriptor = _open_search_file_posix(path)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or (
            not follow_symlinks and getattr(opened, "st_file_attributes", 0) & 0x400
        ):
            raise OSError(f"refusing non-regular search target: {path}")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            yield stream
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _open_search_file_posix(path: Path) -> int:
    if not all(hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW")):
        raise OSError("safe parent-directory search opening is unsupported on this platform")
    target = path if path.is_absolute() else Path.cwd() / path
    if sys.platform == "darwin" and target.parts[1:2] in {("var",), ("tmp",), ("etc",)}:
        target = Path("/private", *target.parts[1:])
    directory_flags = (
        os.O_RDONLY
        | os.__dict__["O_DIRECTORY"]
        | os.__dict__["O_NOFOLLOW"]
        | getattr(os, "O_CLOEXEC", 0)
    )
    dir_fds = [os.open(target.anchor, directory_flags)]
    try:
        for component in target.parent.parts[1:]:
            if component == ".":
                continue
            if component == "..":
                if len(dir_fds) > 1:
                    os.close(dir_fds.pop())
                continue
            child_fd = os.open(component, directory_flags, dir_fd=dir_fds[-1])
            dir_fds.append(child_fd)
        return os.open(
            target.name,
            os.O_RDONLY
            | os.__dict__["O_NOFOLLOW"]
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0),
            dir_fd=dir_fds[-1],
        )
    finally:
        for fd in reversed(dir_fds):
            os.close(fd)


def _verify_no_link_ancestry(path: Path) -> None:
    """Verify neither ``path`` nor any parent component is a symlink/reparse point."""
    try:
        lstat_res = os.lstat(path)
    except OSError as exc:
        raise BackendExecutionError(f"cannot inspect {str(path)!r}: {exc}") from exc
    if stat.S_ISREG(lstat_res.st_mode) and not (
        getattr(lstat_res, "st_file_attributes", 0) & 0x400
    ):
        try:
            with _open_search_file(path):
                return
        except OSError as exc:
            raise BackendExecutionError(
                f"refusing symbolic link or unreadable search target {str(path)!r}: {exc}"
            ) from exc
    target = path if path.is_absolute() else Path.cwd() / path
    current = Path(target.anchor) if target.anchor else Path(".")
    for part in target.parts[1:] if target.anchor else target.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise BackendExecutionError(f"cannot inspect {str(current)!r}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            raise BackendExecutionError(f"refusing symbolic link search target: {current}")


def _is_anchored_open_failure(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        return True
    msg = str(exc)
    if "[NativeSearchOpenFailure]" in msg:
        return True
    lowered = msg.lower()
    return any(
        needle in lowered
        for needle in (
            "failed to open native search path",
            "refusing non-regular search target",
            "refusing symbolic",
            "symbolic links",
            "reparse",
            "no-follow",
        )
    )


def compute_native_walk_deadline() -> float:
    """Wall-clock deadline (``time.monotonic()`` epoch) for a native, in-process multi-file
    search walk (the CLI's per-file loop over ``CPUBackend``/``TorchBackend`` results).

    Reuses the SAME resolver ripgrep's own subprocess timeout uses
    (``subprocess_policy.configured_ripgrep_timeout_seconds``) so the native engine path is
    bounded by the identical budget as the rg route. Without this, a search that cannot
    route through rg (native ``--json`` aggregate, ``--rank``, tensor-only flags, or rg
    absent from PATH) has NO limit at all and can hang until manually killed on a
    large/unscoped tree -- the critical unscoped-search-hang bug (Fix B).
    """
    return time.monotonic() + configured_ripgrep_timeout_seconds()


def native_walk_deadline_exceeded(deadline: float) -> bool:
    return time.monotonic() >= deadline


class InvalidRegexError(ValueError):
    """Raised when regex syntax is invalid and fixed-string fallback was not requested."""


class _NativeAdapterTypeError(RuntimeError):
    """A `TypeError` raised by the NATIVE search call specifically.

    Deliberately NOT a `TypeError` subclass: it exists so the fail-closed handler can be scoped to
    the native adapter alone. If it were a `TypeError`, widening would creep back the first time
    someone moved the handler, and a `TypeError` from `MatchLine`/`SearchResult` construction
    would again be reported as a native-engine failure.
    """


class _RustUtf8DecodeMismatch(RuntimeError):
    """Internal signal: Rust returned no matches on a non-UTF-8 file; retry via Python decode.

    Typed so the fallback handler can triage a non-UTF-8 retry (fall open, safe) apart from a
    Rust *syntax* rejection (ReDoS class, must fail closed) by exception type, not message luck.
    """


class CPUBackend(ComputeBackend):
    _shared_literal_index_cache: ClassVar[
        OrderedDict[tuple[str, bool], tuple[_FileSignature, list[str], dict[str, list[int]]]]
    ] = OrderedDict()

    @classmethod
    def _clear_shared_caches(cls) -> None:
        cls._shared_literal_index_cache.clear()

    @staticmethod
    def _configured_positive_int(env_var: str, default: int) -> int:
        return configured_positive_int(env_var, default)

    @classmethod
    def _literal_index_cache_max_entries(cls) -> int:
        return cls._configured_positive_int(
            _CPU_LITERAL_INDEX_CACHE_MAX_ENTRIES_ENV,
            _DEFAULT_CPU_LITERAL_INDEX_CACHE_MAX_ENTRIES,
        )

    @classmethod
    def _remember_literal_index(
        cls,
        cache_key: tuple[str, bool],
        cache_entry: tuple[_FileSignature, list[str], dict[str, list[int]]],
    ) -> None:
        cls._shared_literal_index_cache.pop(cache_key, None)
        cls._shared_literal_index_cache[cache_key] = cache_entry
        while len(cls._shared_literal_index_cache) > cls._literal_index_cache_max_entries():
            cls._shared_literal_index_cache.popitem(last=False)

    @staticmethod
    def _build_file_signature(file_path: str, *, follow_symlinks: bool = False) -> _FileSignature:
        # Bind identity and digest to the same safely opened object. The digest is required on
        # Windows (st_ctime is creation time on supported runtimes) and remains load-bearing on
        # filesystems where change time can be restored, aliased, or observed too coarsely.
        with (
            _open_search_file(Path(file_path), follow_symlinks=True)
            if follow_symlinks
            else _open_search_file(Path(file_path))
        ) as file_obj:
            stat_result = os.fstat(file_obj.fileno())
            content_digest = content_fingerprint(file_obj)
        return (
            stat_result.st_dev,
            stat_result.st_ino,
            stat_result.st_mtime_ns,
            getattr(stat_result, "st_ctime_ns", int(stat_result.st_ctime * 1_000_000_000)),
            stat_result.st_size,
            content_digest,
        )

    @staticmethod
    def _should_search_binary_as_text(config: SearchConfig | None) -> bool:
        return bool(config and (config.text or config.binary))

    @staticmethod
    def _is_binary_file(path: Path, *, follow_symlinks: bool = False) -> bool:
        try:
            with (
                _open_search_file(path, follow_symlinks=True)
                if follow_symlinks
                else _open_search_file(path)
            ) as file_obj:
                return b"\x00" in file_obj.read(4096)
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {str(path)!r} to check for binary content: {exc}"
            ) from exc

    @staticmethod
    def _is_persistent_prefilter_enabled() -> bool:
        return os.environ.get("TENSOR_GREP_CPU_REGEX_INDEX", "1").strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    @staticmethod
    def _get_prefilter_cache_dir() -> Path:
        override = os.environ.get("TENSOR_GREP_CPU_REGEX_INDEX_DIR")
        if override:
            return lexical_absolute_path(Path(override).expanduser())
        if os.name == "nt":
            local_appdata = os.environ.get("LOCALAPPDATA")
            if local_appdata:
                return Path(local_appdata) / "tensor-grep" / "cpu-regex-index"
        xdg_cache_home = os.environ.get("XDG_CACHE_HOME")
        if xdg_cache_home:
            return Path(xdg_cache_home) / "tensor-grep" / "cpu-regex-index"
        return Path.home() / ".cache" / "tensor-grep" / "cpu-regex-index"

    @classmethod
    def _get_prefilter_cache_path(
        cls,
        file_path: str,
        ignore_case: bool,
        file_signature: _FileSignature | None = None,
        *,
        follow_symlinks: bool = False,
    ) -> Path:
        signature = file_signature or (
            cls._build_file_signature(file_path, follow_symlinks=True)
            if follow_symlinks
            else cls._build_file_signature(file_path)
        )
        key = (
            f"{lexical_absolute_path(file_path)}::{signature[0]}::{signature[1]}::"
            f"{int(ignore_case)}"
        )
        digest = hashlib.sha256(key.encode()).hexdigest()
        # The format version is baked into the FILENAME, not just the payload's own
        # "format_version" field (task #262 forward-direction finding): an OLDER tg install
        # sharing this cache dir with a NEWER one (upgrade in place, or two versions on the
        # same machine) has no idea the payload schema field exists at all, so it would
        # happily read a newer-version payload verbatim and re-corrupt it (observed: a v2 payload's
        # already-correct `\r` gets a SECOND `\r` appended by the old stdout-writing bug,
        # worse than either version alone). Versioning the path makes the two physically
        # unable to share a file -- an old reader just sees `cache miss` on the new path and
        # a new reader never opens the old one, no cross-version read in either direction.
        # A pre-#262 `{digest}.json` (no `-vN` suffix) is now permanently orphaned rather
        # than overwritten -- bounded by ordinary cache size, not a leak, and reaping it
        # would defeat the point (an old reader still using it needs it to stay put).
        return (
            cls._get_prefilter_cache_dir()
            / f"{digest}-v{_CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION}.json"
        )

    @staticmethod
    def _build_line_trigram_index(lines: list[str]) -> dict[str, list[int]]:
        index: dict[str, set[int]] = {}
        for line_idx, line in enumerate(lines):
            if len(line) < 3:
                continue
            for start in range(len(line) - 2):
                trigram = line[start : start + 3]
                index.setdefault(trigram, set()).add(line_idx)
        return {trigram: sorted(line_numbers) for trigram, line_numbers in index.items()}

    @staticmethod
    def _extract_required_literal(pattern: str) -> str | None:
        if any(token in pattern for token in ("|", "(", ")", "[", "]", "{", "}", "?", "+", "\\")):
            return None

        literals: list[str] = []
        current: list[str] = []
        for ch in pattern:
            if ch == "*":
                # The atom immediately before '*' is optional (zero-or-more) and must never be
                # folded into a required literal — e.g. "colou*r" matches "color" (zero u's), so
                # the required substring is "colo", not "colou". The guard above already excludes
                # groups/classes/alternation, so the atom is always the single trailing char.
                # Pop just that char (not the whole run) so "flagx*ok" still yields "flag". The
                # `if current` guards avoid IndexError when '*' leads or follows .^$* (".*abc").
                if current:
                    current.pop()
                if current:
                    literals.append("".join(current))
                current = []
                continue
            if ch in {".", "^", "$"}:
                if current:
                    literals.append("".join(current))
                    current = []
                continue
            current.append(ch)

        if current:
            literals.append("".join(current))

        literal = max(literals, key=len, default="")
        return literal if len(literal) >= 3 else None

    def _load_literal_index(
        self, file_path: str, ignore_case: bool, *, follow_symlinks: bool = False
    ) -> tuple[list[str], dict[str, list[int]]] | None:
        cache_key = (file_path, ignore_case)
        cache_signature: _FileSignature | None = None
        cached = self._shared_literal_index_cache.get(cache_key)
        if cached:
            cache_signature = (
                self._build_file_signature(file_path, follow_symlinks=True)
                if follow_symlinks
                else self._build_file_signature(file_path)
            )
            if cached[0] == cache_signature:
                self._shared_literal_index_cache.move_to_end(cache_key)
                return cached[1], cached[2]
            self._shared_literal_index_cache.pop(cache_key, None)
        if not self._is_persistent_prefilter_enabled():
            return None
        if cache_signature is None:
            cache_signature = (
                self._build_file_signature(file_path, follow_symlinks=True)
                if follow_symlinks
                else self._build_file_signature(file_path)
            )
        cache_path = (
            self._get_prefilter_cache_path(
                file_path, ignore_case, cache_signature, follow_symlinks=True
            )
            if follow_symlinks
            else self._get_prefilter_cache_path(file_path, ignore_case, cache_signature)
        )
        try:
            payload = json.loads(read_persisted_search_cache(cache_path).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict) or payload.get("file_signature") != list(cache_signature):
            return None
        if payload.get("format_version") != _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION:
            # Stale (pre-#262, or any future incompatible) cache -- treat as a miss so the
            # caller recomputes and overwrites this file with the current format.
            return None
        raw_lines = payload.get("lines")
        raw_index = payload.get("trigram_index")
        if not isinstance(raw_lines, list) or not isinstance(raw_index, dict):
            return None
        if not all(isinstance(line, str) for line in raw_lines):
            return None
        trigram_index: dict[str, list[int]] = {}
        for trigram, values in raw_index.items():
            if not isinstance(trigram, str) or not isinstance(values, list):
                return None
            parsed_values: list[int] = []
            for v in values:
                if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v < len(raw_lines)):
                    return None
                parsed_values.append(v)
            trigram_index[trigram] = parsed_values
        self._remember_literal_index(cache_key, (cache_signature, raw_lines, trigram_index))
        return raw_lines, trigram_index

    def _store_literal_index(
        self,
        file_path: str,
        ignore_case: bool,
        lines: list[str],
        trigram_index: dict[str, list[int]],
        content_digest: str,
        *,
        follow_symlinks: bool = False,
    ) -> None:
        cache_signature = (
            self._build_file_signature(file_path, follow_symlinks=True)
            if follow_symlinks
            else self._build_file_signature(file_path)
        )
        if cache_signature[-1] != content_digest:
            return
        self._remember_literal_index(
            (file_path, ignore_case),
            (
                cache_signature,
                lines,
                trigram_index,
            ),
        )
        if not self._is_persistent_prefilter_enabled():
            return
        cache_path = (
            self._get_prefilter_cache_path(
                file_path, ignore_case, cache_signature, follow_symlinks=True
            )
            if follow_symlinks
            else self._get_prefilter_cache_path(file_path, ignore_case, cache_signature)
        )
        payload = {
            "format_version": _CPU_LITERAL_INDEX_CACHE_FORMAT_VERSION,
            "file_signature": list(cache_signature),
            "lines": lines,
            "trigram_index": trigram_index,
        }
        write_persisted_search_cache(
            cache_path,
            json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
        )

    @classmethod
    def _candidate_line_indexes(
        cls, trigram_index: dict[str, list[int]], literal: str
    ) -> list[int]:
        trigrams = [literal[i : i + 3] for i in range(len(literal) - 2)]
        candidate_sets = []
        for trigram in trigrams:
            line_numbers = trigram_index.get(trigram)
            if not line_numbers:
                return []
            candidate_sets.append(set(line_numbers))
        return sorted(set.intersection(*candidate_sets)) if candidate_sets else []

    @staticmethod
    def _compile_regexes(
        pattern: str, flags: int, config: SearchConfig
    ) -> tuple[re.Pattern[str], re.Pattern[bytes]]:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", FutureWarning)
            try:
                body = re.escape(pattern) if config.fixed_strings else pattern
                if config.line_regexp:
                    wrapped = f"^(?:{body})\\r?$"
                elif config.word_regexp:
                    wrapped = f"(?<!\\w)(?:{body})(?!\\w)"
                else:
                    wrapped = body
                return re.compile(wrapped, flags), re.compile(wrapped.encode("utf-8"), flags)
            except re.error as exc:
                raise InvalidRegexError(f"invalid regex pattern: {exc}") from exc

    @staticmethod
    def _fallback_pattern_is_provably_linear(config: SearchConfig) -> bool:
        """Gate for EVERY path that could re-run a pattern through Python's backtracking `re`
        after the linear-time Rust engine declined/failed (audit #111 + review hardening;
        sibling to the audit #6/#16 fixes in `_search_word_line_context_via_rust` / `_search_ltl`
        / the `--pcre2` residual).

        The ONLY pattern shape this backend can prove is safe for Python's backtracking engine is
        `fixed_strings`: `_compile_regexes` runs those through `re.escape`, producing a literal
        automaton with no quantifier and no alternation, which cannot catastrophically backtrack
        regardless of the raw pattern text. EVERY other pattern fails closed.

        No STATIC analysis of the raw pattern is or can be the gate. "Rust already ran this
        pattern in O(n)" is not evidence Python's `re` can run the SAME pattern safely (the
        premise already refuted for `--pcre2`: nested quantifiers like `(a+)+$` are valid,
        linear-time-safe Rust syntax that catastrophically backtracks under Python's engine). And
        an earlier attempt to admit "patterns with no quantifier metacharacter (`*+?{`)" was
        PROVABLY UNSOUND -- catastrophic backtracking has a second source besides repetition:
        variable-length ALTERNATION. `(a|aa)(a|aa)...(a|aa)b` (i.e. `"(a|aa)"*k + "b"`) contains
        no quantifier char at all yet backtracks 2^k, so any static char allow-list is a bypass
        waiting to be dialed. Only the structural `fixed_strings` guarantee is sound.
        """
        return bool(config.fixed_strings)

    def is_available(self) -> bool:
        return True

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        routing_reason = "cpu_python_regex"
        if config is None:
            from tensor_grep.core.config import SearchConfig

            config = SearchConfig()

        validate_max_count(config)
        if config.pre and not config.no_pre:
            raise ConfigurationError(
                "CPUBackend does not support --pre / --pre-glob; install ripgrep (rg) "
                "or pass --no-pre."
            )
        if config.ltl and config.invert_match and not config.no_invert_match:
            raise ConfigurationError("--ltl cannot be combined with --invert-match (-v).")

        if is_occurrence_count_mode(config):
            raise BackendExecutionError(
                "CPUBackend does not support occurrence counting (--count-matches / -c -o); "
                "use RipgrepBackend."
            )

        # Short-circuit non-positive caps so all CPUBackend paths agree on zero matches.
        if config.max_count is not None and config.max_count <= 0:
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="CPUBackend",
                routing_reason="cpu_max_count_zero",
                routing_distributed=False,
                routing_worker_count=1,
            )

        path = Path(file_path)
        follow_symlinks = bool(config.follow and not config.no_follow)
        try:
            lstat_res = os.lstat(file_path)
        except FileNotFoundError:
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="CPUBackend",
                routing_reason="cpu_missing_file",
                routing_distributed=False,
                routing_worker_count=1,
            )
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot inspect search target {file_path!r}: {exc}"
            ) from exc
        if not follow_symlinks and (
            stat.S_ISLNK(lstat_res.st_mode)
            or bool(getattr(lstat_res, "st_file_attributes", 0) & 0x400)
        ):
            raise BackendExecutionError(f"refusing symbolic link search target: {file_path}")
        if not stat.S_ISREG(lstat_res.st_mode) and not (follow_symlinks and path.is_file()):
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="CPUBackend",
                routing_reason="cpu_missing_file",
                routing_distributed=False,
                routing_worker_count=1,
            )

        if not self._should_search_binary_as_text(config) and self._is_binary_file(
            path, follow_symlinks=follow_symlinks
        ):
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="CPUBackend",
                routing_reason="cpu_binary_skipped",
                routing_distributed=False,
                routing_worker_count=1,
            )

        if config.ltl:
            result = self._search_ltl(path, pattern, config)
            result.routing_backend = "CPUBackend"
            result.routing_reason = "cpu_ltl_python"
            result.routing_distributed = False
            result.routing_worker_count = 1
            return result

        # ReDoS Protection:
        # Instead of using Python's standard `re` module (which uses backtracking and is vulnerable
        # to ReDoS attacks), we route complex pure-python CPU requests to the native Rust `regex` crate.
        # Rust's regex engine uses Finite Automata which mathematically guarantees O(m) linear time execution.
        #
        # Audit #6 (ReDoS gate bypass): -C/-A/-B/-w/-x used to disable this Rust attempt entirely
        # (the old `rust_semantics_supported` gate below) and drop straight to the unbounded
        # backtracking Python loop further down -- e.g. `(a+)+$` via `-w`/`-C` could hang
        # forever, even though the SAME pattern via a plain (no -C/-w/-x) search is safe. These
        # flags now route through `_search_word_line_context_via_rust`, which resolves the
        # MATCH-SET via the linear Rust engine and assembles context windows / applies -w/-x
        # wrapping in pure Python (no regex evaluation at all on that side) -- see that method's
        # docstring for the full rationale, including why it fails closed instead of falling
        # open to Python `re` on its residual (Rust absent / --pcre2).
        needs_word_or_context_rust_routing = bool(
            getattr(config, "context", False)
            or getattr(config, "before_context", False)
            or getattr(config, "after_context", False)
            or getattr(config, "line_regexp", False)
            or getattr(config, "word_regexp", False)
        )
        if needs_word_or_context_rust_routing:
            return self._search_word_line_context_via_rust(path, file_path, pattern, config)

        # Every request reaching this point is the "simple" pattern case (no -C/-A/-B/-w/-x --
        # those already returned above via `_search_word_line_context_via_rust`, and --ltl
        # returned even earlier); always attempt the linear-time Rust engine first. Routed
        # through `_rust_match_set` -- the SOLE native-adapter call site in this class -- so
        # there is exactly one place in the file that calls `rust_backend.search(...)` with
        # `invert_match`. See that method's docstring and the `except TypeError` handler below
        # for why this must never silently retry without `invert_match`.
        try:
            # Inner try scopes the TypeError guard to the NATIVE CALL ONLY. Widening it over the
            # whole body would let a TypeError from `Path.read_text`, the `max_count` slice, or
            # `MatchLine`/`SearchResult` construction below raise a message blaming the native
            # engine -- which would be false -- and would convert a recoverable `fixed_strings`
            # Python fallback into a hard refusal. Re-raised as-is so the existing handlers below
            # classify it exactly as they did before this change.
            try:
                rust_results = self._rust_match_set(
                    file_path,
                    pattern,
                    effective_ignore_case(config, pattern),
                    config.fixed_strings,
                    config.invert_match,
                    follow_symlinks=follow_symlinks,
                )
            except TypeError as exc:
                raise _NativeAdapterTypeError(str(exc)) from exc

            # If Rust returns no matches on a file that is not valid UTF-8, fall back to Python
            # decoding path (latin-1/replace) for compatibility.
            if not rust_results:
                try:
                    with (
                        _open_search_file(Path(file_path), follow_symlinks=True)
                        if follow_symlinks
                        else _open_search_file(Path(file_path))
                    ) as file_obj:
                        file_obj.read().decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise _RustUtf8DecodeMismatch(
                        "Rust backend UTF-8 decode mismatch, using Python fallback"
                    ) from exc
                except OSError as exc:
                    raise BackendExecutionError(
                        f"cannot read {file_path!r} after native search: {exc}"
                    ) from exc

            rust_results = self._slice_max_count(rust_results, config.max_count)

            matches = [
                MatchLine(
                    line_number=r[0],
                    text=strip_line_terminator(str(r[1])),
                    file=file_path,
                    citation_matched=True,
                )
                for r in rust_results
            ]

            return SearchResult(
                matches=matches,
                total_files=1 if matches else 0,
                total_matches=len(matches),
                routing_backend="CPUBackend",
                routing_reason="cpu_rust_regex",
                routing_distributed=False,
                routing_worker_count=1,
            )

        except _RustUtf8DecodeMismatch as exc:
            # Audit #111 (ReDoS gate bypass, third instance -- sibling to #6/#16 above): this
            # branch used to assume "Rust already compiled + ran the pattern in O(n), so it's
            # ReDoS-safe" and fall through UNCONDITIONALLY to the Python latin-1/replace decode
            # loop below. That premise is the SAME one already refuted for `--pcre2` two blocks
            # down: nested quantifiers like `(a+)+$` are valid, linear-time-safe Rust syntax that
            # catastrophically backtracks under Python's backtracking `re` -- and, as the review
            # security gate proved, so does quantifier-free variable-length ALTERNATION
            # (`(a|aa)...(a|aa)b` backtracks 2^k with no `*+?{` char), so NO static pattern check
            # is a sound gate. The only shape provably safe for the Python fallback is
            # `fixed_strings` (re.escape'd -> literal automaton). Fail CLOSED for everything else
            # (Backend Fail-Closed Contract, matching the -w/-x/-C/--ltl/--pcre2 siblings) rather
            # than silently swapping to the ReDoS-hazardous backtracking engine. This does fail
            # closed a legit non-ASCII regex on a non-UTF-8 file (e.g. `caf\xe9\d+` on latin-1) --
            # the correct security-over-availability trade; such users can pass --fixed-strings
            # or use ripgrep (a genuine byte-safe engine).
            if isinstance(exc, BackendExecutionError):
                raise
            if _is_anchored_open_failure(exc):
                raise BackendExecutionError(
                    f"native search open failed (refusing fallback): {exc}"
                ) from exc
            if not self._fallback_pattern_is_provably_linear(config):
                raise BackendExecutionError(
                    "cannot safely evaluate this non-fixed-strings pattern through CPUBackend's "
                    f"non-UTF-8-file Python fallback ({type(exc).__name__}: {exc}); its "
                    "backtracking engine has no linear-time guarantee for an arbitrary pattern; "
                    "use ripgrep (a genuine byte-safe engine) or pass --fixed-strings"
                ) from exc
            # fixed_strings only: re.escape'd -> provably linear -> safe to decode the file in
            # Python (latin-1/replace) and match the literal as text.
            logger.debug(
                "Rust UTF-8 decode mismatch for %s, using Python decode (fixed-strings): %s",
                file_path,
                exc,
            )
        except (ImportError, ModuleNotFoundError) as exc:
            # Native extension genuinely absent: Python `re` is the ONLY available engine.
            # Availability over ReDoS-strictness for this environment condition (expected).
            logger.debug("rust_core unavailable for %s, using Python regex: %s", file_path, exc)
        except _NativeAdapterTypeError as exc:
            # Plan Task 5 Step 3. The removed retry (`.search(...)` again WITHOUT `invert_match`)
            # targeted a checkpoint THAT NO LONGER EXISTS: `invert_match` is a REQUIRED positional
            # on the extension (`rust_core/src/lib.rs`, no `#[pyo3(signature=...)]` default) and
            # has been since before this adapter shipped. `backends/rust_backend.py` already
            # deleted the identical 4-arg fallback (R7a) for exactly this reason -- this is the
            # same fix applied to the CPU adapter's twin.
            #
            # Be precise about what the old retry could and could not do, because the obvious
            # story is wrong: on a CURRENT build the retry raises `TypeError` again (the argument
            # is required), so it never silently succeeds. The silent wrong answer was reachable
            # only under version skew -- an OLD extension lacking the parameter -- and there the
            # retry was CORRECT for `invert_match=False` and WRONG for `-v`, where it returned the
            # MATCHING set instead of the inverted one and presented it as success.
            #
            # So this trades a working `invert_match=False` path on a stale build for refusing to
            # answer the opposite question on `-v`. That is the right trade: dropping
            # `invert_match` changes what the result MEANS, not merely how it was computed, and
            # the caller cannot tell from the exception which case they are in. It must also not
            # fall through to the `fixed_strings` Python fallback below, which would recompute
            # correctly only by accident of this exception's cause.
            raise BackendExecutionError(
                "cannot safely evaluate this pattern through CPUBackend: a TypeError reached the "
                f"native-search adapter ({exc}). Retrying without invert_match is not safe -- on "
                "a stale extension it returns the MATCHING set instead of the inverted set when "
                "-v is set. Install ripgrep, or rebuild rust_core so its search() signature "
                "matches this adapter"
            ) from exc
        except Exception as exc:
            # Lazy import avoids a circular import (rust_backend imports InvalidRegexError from
            # this module); by call time both modules are fully loaded. Single source of truth.
            from tensor_grep.backends.rust_backend import _is_invalid_regex_error

            if _is_invalid_regex_error(exc) and not getattr(config, "pcre2", False):
                # Rust rejected the pattern's SYNTAX (backreference / look-around) — the
                # canonical ReDoS class. Refuse to run it through the backtracking Python
                # engine; direct the user to the explicit --pcre2 opt-in (mirrors ripgrep -P).
                raise InvalidRegexError(
                    "pattern needs backreference/look-around syntax the linear-time engine "
                    f"rejects; pass --pcre2 to opt into the backtracking engine explicitly ({exc})"
                ) from exc
            if getattr(config, "pcre2", False):
                # Audit #16: --pcre2 is a "Python-re-is-unavoidable" residual -- CPUBackend
                # has no real PCRE2 engine, only Python `re` as an approximation, and Python
                # `re` is backtracking (ReDoS-hazardous) regardless of WHY Rust could not
                # service the request. Previously this fell open silently on the premise
                # that "Rust accepted the syntax, so the pattern provably contains no
                # catastrophic-backtracking construct" -- that premise is FALSE (nested
                # quantifiers like `(a+)+$` are valid Rust syntax that Rust's automata engine
                # runs in guaranteed O(n), but the exact construct that blows up Python's
                # backtracking engine). Fail closed (Backend Fail-Closed Contract) instead of
                # silently swapping to a ReDoS-hazardous engine; direct users who need real
                # PCRE2 semantics to ripgrep itself (which has a genuine PCRE2 engine).
                raise BackendExecutionError(
                    "cannot safely evaluate this pattern through CPUBackend's --pcre2 "
                    f"approximation ({type(exc).__name__}: {exc}); use ripgrep for real "
                    "PCRE2 support or drop --pcre2"
                ) from exc
            # Rust failed at runtime for a reason unrelated to pattern syntax (native panic /
            # IO / version skew) and the caller did NOT request --pcre2. review hardening
            # (audit #111, must-fix #2): this used to fall open to Python `re` "for robustness",
            # but that is the NEXT ReDoS hole -- a hazard pattern (`(a+)+$` OR the quantifier-free
            # alternation bomb `(a|aa)...b`) would then backtrack unbounded whenever Rust hit a
            # transient runtime fault. We cannot prove an arbitrary pattern safe for the
            # backtracking engine, so fail CLOSED unless it is a `fixed_strings` literal
            # (re.escape'd -> provably linear), matching the -w/-x/-C/--ltl/--pcre2 siblings which
            # all fail closed on ANY Rust failure. (Genuine Rust ABSENCE is handled by the
            # ImportError branch above, which still falls open -- Python is then the only engine,
            # a dev/broken-install condition, not the shipped MCP-reachable binary.)
            if isinstance(exc, BackendExecutionError):
                raise
            if _is_anchored_open_failure(exc):
                raise BackendExecutionError(
                    f"native search open failed (refusing fallback): {exc}"
                ) from exc
            if not self._fallback_pattern_is_provably_linear(config):
                raise BackendExecutionError(
                    "cannot safely evaluate this non-fixed-strings pattern through CPUBackend "
                    f"after a native-engine runtime failure ({type(exc).__name__}: {exc}); its "
                    "backtracking engine has no linear-time guarantee for an arbitrary pattern; "
                    "use ripgrep or pass --fixed-strings"
                ) from exc
            # fixed_strings only: re.escape'd -> provably linear -> safe to run through Python.
            logger.warning(
                "Rust backend failed for %s, using Python regex (fixed-strings): %s",
                file_path,
                exc,
            )

        if effective_ignore_case(config, pattern) and not (
            ascii_fold_exact(pattern, file_path, follow_symlinks=True)
            if follow_symlinks
            else ascii_fold_exact(pattern, file_path)
        ):
            # re.IGNORECASE is not rg's Unicode case folding (U+0130/U+0131 vs i): rg decides
            return delegate_to_rg(file_path, pattern, config)

        matches = []
        flags = 0

        if effective_ignore_case(config, pattern):
            flags |= re.IGNORECASE

        regex_str, regex = self._compile_regexes(pattern=pattern, flags=flags, config=config)
        prefilter_literal = None
        routing_reason = "cpu_python_regex"
        ignore_case = effective_ignore_case(config, pattern)
        invert_match = bool(config.invert_match)
        _bytes_regex_usable = isinstance(getattr(regex, "pattern", None), bytes)
        _pattern_is_ascii = pattern.isascii()
        _bytes_exact_on_ascii_lines = (
            _bytes_regex_usable
            and _pattern_is_ascii
            and "\\s" not in pattern
            and "\\S" not in pattern
        )
        _bytes_exact_on_all_lines = (
            _bytes_regex_usable
            and _pattern_is_ascii
            and not ignore_case
            and (
                config.fixed_strings
                or (
                    not config.word_regexp
                    and not any(tok in pattern for tok in ("\\", ".", "[^", "(?"))
                )
            )
        )
        source_lines: list[str] | None = None
        candidate_line_indexes: set[int] | None = None
        if not (
            config.fixed_strings
            or config.invert_match
            or config.context
            or config.before_context
            or config.after_context
            or config.line_regexp
            or config.word_regexp
            or config.ltl
        ):
            prefilter_literal = self._extract_required_literal(pattern)
            if prefilter_literal:
                try:
                    cached_index = (
                        self._load_literal_index(file_path, ignore_case, follow_symlinks=True)
                        if follow_symlinks
                        else self._load_literal_index(file_path, ignore_case)
                    )
                except OSError as exc:
                    raise BackendExecutionError(
                        f"CPU backend search failed for {file_path}: {exc}"
                    ) from exc
                if cached_index is None:
                    # `Path.read_text(...).splitlines()` (the old code here) reads in Python's
                    # default universal-newlines TEXT mode, which translates every `\r\n` (and a
                    # bare `\r`) to `\n` on READ -- before `source_lines` ever exists. That
                    # silently strips a CRLF file's own `\r` regardless of anything fixed at the
                    # stdout-writing layer (task #262). Read raw bytes and split on a bare `\n`
                    # only (never `str.splitlines()`, same reasoning) so a genuine trailing `\r`
                    # survives, matching how the Rust engine and real `rg` both treat it.
                    try:
                        with (
                            _open_search_file(path, follow_symlinks=True)
                            if follow_symlinks
                            else _open_search_file(path)
                        ) as file_obj:
                            source_bytes = file_obj.read()
                    except OSError as exc:
                        raise BackendExecutionError(
                            f"CPU backend search failed for {file_path}: {exc}"
                        ) from exc
                    raw_lines = (
                        source_bytes.removesuffix(b"\n").split(b"\n") if source_bytes else []
                    )
                    source_lines = [self._decode_line_body(raw) for raw in raw_lines]
                    normalized_lines = (
                        [line.lower() for line in source_lines] if ignore_case else source_lines
                    )
                    trigram_index = self._build_line_trigram_index(normalized_lines)
                    try:
                        if follow_symlinks:
                            self._store_literal_index(
                                file_path,
                                ignore_case,
                                source_lines,
                                trigram_index,
                                hashlib.sha256(source_bytes).hexdigest(),
                                follow_symlinks=True,
                            )
                        else:
                            self._store_literal_index(
                                file_path,
                                ignore_case,
                                source_lines,
                                trigram_index,
                                hashlib.sha256(source_bytes).hexdigest(),
                            )
                    except OSError as exc:
                        raise BackendExecutionError(
                            f"CPU backend search failed for {file_path}: {exc}"
                        ) from exc
                    routing_reason = "cpu_python_regex_prefilter"
                else:
                    source_lines, trigram_index = cached_index
                    routing_reason = "cpu_python_regex_prefilter_cache"
                literal = prefilter_literal.lower() if ignore_case else prefilter_literal
                candidate_line_indexes = set(self._candidate_line_indexes(trigram_index, literal))

        total_matches_count = 0
        try:
            if source_lines is not None:
                candidate_indexes = (
                    sorted(candidate_line_indexes)
                    if candidate_line_indexes is not None
                    else range(len(source_lines))
                )
                for zero_idx in candidate_indexes:
                    line_text = source_lines[zero_idx]
                    if regex_str.search(line_text):
                        matches.append(
                            MatchLine(
                                line_number=zero_idx + 1,
                                text=line_text,
                                file=file_path,
                                citation_matched=True,
                            )
                        )
                        total_matches_count += 1

                        if self._max_count_reached(total_matches_count, config.max_count):
                            break
            else:
                with (
                    _open_search_file(path, follow_symlinks=True)
                    if follow_symlinks
                    else _open_search_file(path)
                ) as f:
                    for line_idx, line_bytes in enumerate(f, 1):
                        line_body = line_bytes.removesuffix(b"\n")
                        if _bytes_exact_on_all_lines or (
                            _bytes_exact_on_ascii_lines and line_body.isascii()
                        ):
                            matched = bool(regex.search(line_body))
                            if invert_match:
                                matched = not matched
                            if not matched:
                                continue
                            line_text = self._decode_line_body(line_body)
                        else:
                            line_text = self._decode_line_body(line_body)
                            matched = bool(regex_str.search(line_text))
                            if invert_match:
                                matched = not matched
                            if not matched:
                                continue

                        matches.append(
                            MatchLine(
                                line_number=line_idx,
                                text=line_text,
                                file=file_path,
                                citation_matched=True,
                            )
                        )
                        total_matches_count += 1

                        if self._max_count_reached(total_matches_count, config.max_count):
                            break
        except BackendExecutionError:
            raise
        except Exception as exc:
            raise BackendExecutionError(
                f"CPU backend search failed for {file_path}: {exc}"
            ) from exc

        return SearchResult(
            matches=matches,
            total_files=1 if total_matches_count > 0 else 0,
            total_matches=total_matches_count,
            routing_backend="CPUBackend",
            routing_reason=routing_reason,
            routing_distributed=False,
            routing_worker_count=1,
        )

    @staticmethod
    def _decode_line_body(line_body: bytes) -> str:
        try:
            return line_body.decode("utf-8")
        except UnicodeDecodeError:
            return line_body.decode("latin-1")

    @staticmethod
    def _decode_line(line_bytes: bytes) -> str:
        try:
            return strip_line_terminator(line_bytes.decode("utf-8"))
        except UnicodeDecodeError:
            try:
                return strip_line_terminator(line_bytes.decode("latin-1"))
            except Exception:
                return strip_line_terminator(line_bytes.decode("utf-8", errors="replace"))

    @staticmethod
    def _build_rust_query(pattern: str, config: SearchConfig) -> tuple[str, bool]:
        """Translate ``pattern`` + ``config`` into ``(pattern_to_send_to_rust, fixed_strings_flag)``.

        Pure literal searches (``fixed_strings=True`` without ``line_regexp`` or ``word_regexp``)
        preserve the fast ``memmem`` path by returning ``(pattern, True)``. Otherwise any
        ``fixed_strings`` pattern is escaped with ``re.escape`` and wrapped with ``grep-regex``
        precedence (``line_regexp`` before ``word_regexp``), using ``\\b{start-half}`` /
        ``\\b{end-half}`` so whole-word semantics match ripgrep on alternations and non-word tokens.
        """
        if config.fixed_strings and not config.line_regexp and not config.word_regexp:
            return pattern, True
        body = re.escape(pattern) if config.fixed_strings else pattern
        if config.line_regexp:
            # The Rust engine splits on '\n' and keeps a trailing '\r' on CRLF files, whereas
            # the old Python path stripped '\r' before applying '^pat$'. To preserve -x's
            # "whole line equals pattern" semantics on BOTH LF and CRLF inputs (byte-identical
            # to the pre-fix Python behavior on benign LF files, and non-regressive on Windows
            # CRLF files), allow an optional trailing '\r'. `\r?` is a single-atom, non-nested
            # quantifier -- it cannot itself introduce catastrophic backtracking, and the user
            # pattern is evaluated only by the linear-time Rust engine regardless.
            return f"^(?:{body})\\r?$", False
        if config.word_regexp:
            return f"\\b{{start-half}}(?:{body})\\b{{end-half}}", False
        return pattern, False

    def _rust_match_set(
        self,
        file_path: str,
        rust_pattern: str,
        ignore_case: bool,
        fixed_strings: bool,
        invert_match: bool,
        follow_symlinks: bool = False,
    ) -> list[tuple[int, str]]:
        """Run ONE pattern through the linear-time Rust engine and return its raw
        ``(line_number, text)`` matches (Rust applies ``invert_match`` itself, so the returned
        set is already the correct one either way). Raises on ANY failure (Rust genuinely
        absent, syntax rejection, a runtime fault, or a `TypeError` from the call itself) --
        callers decide the fail-closed response; this helper never falls open to Python `re`
        itself (that is exactly the audit #6/#16 hazard), and it never retries.

        Plan Task 5 Step 3. This used to catch `TypeError` and retry WITHOUT `invert_match`,
        for "an older rust_core build lacking the kwarg". That checkpoint no longer exists:
        `invert_match` is a REQUIRED positional in `rust_core/src/lib.rs` with no
        `#[pyo3(signature=...)]` default, so on a current build the retry simply raises again.
        `backends/rust_backend.py` already removed the identical 4-arg fallback (R7a) on the same
        grounds. The silent wrong answer was reachable only under version skew (an OLD extension),
        where the retry was CORRECT for `invert_match=False` but returned the MATCHING set instead
        of the inverted one for `-v` -- presenting the opposite of the requested answer as success.
        Refusing is the right trade, because dropping `invert_match` changes what the result MEANS.
        This is the SOLE call site in the class that invokes
        `rust_backend.search(...)` -- the primary "simple" search path routes through here too --
        so there is exactly one native adapter and zero TypeError compatibility retries.
        """
        from tensor_grep.rust_core import RustBackend

        rust_backend = RustBackend()
        # Bind to an annotated local before returning: the PyO3 extension is untyped, so returning
        # its result directly trips mypy's `no-any-return` against this method's declared
        # `list[tuple[int, str]]`. The sibling adapter in `backends/rust_backend.py` avoids it the
        # same way (it binds `results` and iterates rather than returning the call).
        if not follow_symlinks:
            if not hasattr(rust_backend, "search_nofollow"):
                raise BackendExecutionError(
                    "Rust extension lacks search_nofollow(); refusing link-following fallback"
                )
            nofollow_results: list[tuple[int, str]] = rust_backend.search_nofollow(
                pattern=rust_pattern,
                path=file_path,
                ignore_case=ignore_case,
                fixed_strings=fixed_strings,
                invert_match=invert_match,
            )
            return nofollow_results
        results: list[tuple[int, str]] = rust_backend.search(
            pattern=rust_pattern,
            path=file_path,
            ignore_case=ignore_case,
            fixed_strings=fixed_strings,
            invert_match=invert_match,
        )
        return results

    def _search_word_line_context_via_rust(
        self, path: Path, file_path: str, pattern: str, config: SearchConfig
    ) -> SearchResult:
        """Route the -w/-x/-C/-A/-B match-set through the linear-time Rust engine, then
        assemble context windows (or apply -w/-x wrapping) purely in Python -- no backtracking
        regex is ever evaluated on this path.

        Audit #6 (ReDoS gate bypass): -C/-A/-B/-w/-x previously disabled the Rust attempt
        entirely and routed straight to Python's backtracking `re` with NO deadline --
        `(a+)+$` via `-w`/`-C` could hang forever even though nested quantifiers are valid Rust
        syntax that Rust's automata engine runs in guaranteed O(n) (the "Rust accepted syntax
        so it's safe" reasoning that justified skipping Rust here was false). When Rust is
        present (the common case) this eliminates the Python-re hazard entirely: no residual,
        no subprocess, no possibility of hanging.

        THE RESIDUAL (audit #16, "robustness over completeness"): if Rust is genuinely absent,
        or Rust cannot service the request for any reason (syntax rejection, --pcre2 needing an
        engine CPUBackend does not have, or a runtime fault), we FAIL CLOSED -- raise
        `BackendExecutionError` -- rather than silently falling open to backtracking Python
        `re` with no bound. A visible refusal cannot hang and is fully compliant with the
        Backend Fail-Closed Contract; callers can install ripgrep (which has a real, separate
        engine) or drop the -C/-A/-B/-w/-x/--pcre2 flag combination.
        """
        rust_query_pattern, rust_query_fixed_strings = self._build_rust_query(pattern, config)
        ignore_case = effective_ignore_case(config, pattern)

        try:
            rust_results = self._rust_match_set(
                file_path,
                rust_query_pattern,
                ignore_case,
                rust_query_fixed_strings,
                config.invert_match,
                follow_symlinks=bool(config.follow and not config.no_follow),
            )
        except Exception as exc:
            raise BackendExecutionError(
                "cannot safely evaluate this pattern through CPUBackend's -C/-A/-B/-w/-x path "
                f"without the linear-time Rust engine ({type(exc).__name__}: {exc}); install "
                "ripgrep, or drop the -C/-A/-B/-w/-x/--pcre2 flag combination"
            ) from exc

        needs_context = bool(
            getattr(config, "context", False)
            or getattr(config, "before_context", False)
            or getattr(config, "after_context", False)
        )

        if not needs_context:
            rust_results = self._slice_max_count(rust_results, config.max_count)
            matches = [
                MatchLine(
                    line_number=r[0],
                    text=strip_line_terminator(str(r[1])),
                    file=file_path,
                    citation_matched=True,
                )
                for r in rust_results
            ]
            return SearchResult(
                matches=matches,
                total_files=1 if matches else 0,
                total_matches=len(matches),
                routing_backend="CPUBackend",
                routing_reason="cpu_rust_regex",
                routing_distributed=False,
                routing_worker_count=1,
            )

        matched_line_numbers = {int(r[0]) for r in rust_results}
        follow_symlinks = bool(config.follow and not config.no_follow)
        return (
            self._assemble_context_matches(
                path, file_path, config, matched_line_numbers, follow_symlinks=True
            )
            if follow_symlinks
            else self._assemble_context_matches(path, file_path, config, matched_line_numbers)
        )

    def _assemble_context_matches(
        self,
        path: Path,
        file_path: str,
        config: SearchConfig,
        matched_line_numbers: set[int],
        *,
        follow_symlinks: bool = False,
    ) -> SearchResult:
        """Build -A/-B/-C context windows around a PRECOMPUTED match-line-number set (produced
        by the linear-time Rust engine, already reflecting -w/-x wrapping and invert_match).
        This is pure line-number bookkeeping -- no regex is evaluated here at all, so it cannot
        ReDoS regardless of how hostile the underlying pattern or file content is.
        """
        default_ctx = config.context if config.context is not None else 0
        before_lines = config.before_context if config.before_context is not None else default_ctx
        after_lines = config.after_context if config.after_context is not None else default_ctx
        before_lines = max(0, before_lines)
        after_lines = max(0, after_lines)

        matches: list[MatchLine] = []
        total_matches_count = 0
        before_queue: deque[tuple[int, str]] = deque(maxlen=before_lines)
        context_after_remaining = 0
        limit_reached = False

        try:
            with (
                _open_search_file(path, follow_symlinks=True)
                if follow_symlinks
                else _open_search_file(path)
            ) as file_obj:
                for line_idx, line_bytes in enumerate(file_obj, 1):
                    line_text = self._decode_line(line_bytes)
                    matched = False if limit_reached else line_idx in matched_line_numbers

                    if matched:
                        while before_queue:
                            b_idx, b_text = before_queue.popleft()
                            matches.append(
                                MatchLine(
                                    line_number=b_idx,
                                    text=b_text,
                                    file=file_path,
                                    citation_matched=False,
                                )
                            )
                        matches.append(
                            MatchLine(
                                line_number=line_idx,
                                text=line_text,
                                file=file_path,
                                citation_matched=True,
                            )
                        )
                        total_matches_count += 1
                        context_after_remaining = after_lines

                        if self._max_count_reached(total_matches_count, config.max_count):
                            limit_reached = True
                            if context_after_remaining == 0:
                                break
                    elif context_after_remaining > 0:
                        matches.append(
                            MatchLine(
                                line_number=line_idx,
                                text=line_text,
                                file=file_path,
                                citation_matched=False,
                            )
                        )
                        context_after_remaining -= 1
                        if limit_reached and context_after_remaining == 0:
                            break
                    elif limit_reached:
                        break
                    else:
                        if before_lines > 0:
                            before_queue.append((line_idx, line_text))
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {file_path!r} to assemble context matches: {exc}"
            ) from exc

        return SearchResult(
            matches=matches,
            total_files=1 if total_matches_count > 0 else 0,
            total_matches=total_matches_count,
            routing_backend="CPUBackend",
            routing_reason="cpu_rust_regex_context",
            routing_distributed=False,
            routing_worker_count=1,
        )

    @staticmethod
    def _compile_ltl(pattern: str, flags: int) -> tuple[re.Pattern[str], re.Pattern[str]]:
        # Supported grammar (minimal v1): A -> eventually B
        ltl_match = re.match(r"^\s*(.+?)\s*->\s*eventually\s+(.+?)\s*$", pattern, re.IGNORECASE)
        if ltl_match is None:
            raise ValueError("Unsupported LTL query. Use: 'A -> eventually B'")
        left_expr, right_expr = ltl_match.group(1), ltl_match.group(2)
        try:
            return re.compile(left_expr, flags), re.compile(right_expr, flags)
        except re.error as exc:
            raise InvalidRegexError(f"invalid regex pattern: {exc}") from exc

    def _search_ltl(self, path: Path, pattern: str, config: SearchConfig) -> SearchResult:
        if config.invert_match and not config.no_invert_match:
            raise ConfigurationError("--ltl cannot be combined with --invert-match (-v).")
        flags = 0
        if effective_ignore_case(config, pattern):
            flags |= re.IGNORECASE

        # `_compile_ltl` is preserved as the sole grammar parser (tests monkeypatch it) and
        # still gives us the two sub-expression strings via `.pattern`; we no longer evaluate
        # these compiled objects with `.search()` against untrusted file content, though --
        # audit #6/#16 (ReDoS gate bypass): --ltl unconditionally used Python's backtracking
        # `re.search()` per line with NO deadline, so e.g. `(a+)+$ -> eventually X` could hang
        # forever. Both sub-expressions are now resolved to a MATCH-SET via the linear-time
        # Rust engine; the existing O(n) two-pointer sequence assembly below is unchanged, just
        # driven by set-membership instead of a live regex call.
        left_regex, right_regex = self._compile_ltl(pattern, flags)
        ignore_case = bool(flags & re.IGNORECASE)
        follow_symlinks = bool(config.follow and not config.no_follow)

        try:
            if follow_symlinks:
                left_rows = self._rust_match_set(
                    str(path), left_regex.pattern, ignore_case, False, False, follow_symlinks=True
                )
                right_rows = self._rust_match_set(
                    str(path), right_regex.pattern, ignore_case, False, False, follow_symlinks=True
                )
            else:
                left_rows = self._rust_match_set(
                    str(path), left_regex.pattern, ignore_case, False, False
                )
                right_rows = self._rust_match_set(
                    str(path), right_regex.pattern, ignore_case, False, False
                )
            left_match_lines = {int(r[0]) for r in left_rows}
            right_match_lines = {int(r[0]) for r in right_rows}
        except Exception as exc:
            # THE RESIDUAL (rust-absent or any Rust-side failure): Python `re` is the only other
            # engine, but running it unbounded on --ltl sub-expressions is exactly the hazard
            # this fix closes. FAIL CLOSED (Backend Fail-Closed Contract) rather than silently
            # falling open -- a visible refusal cannot hang.
            raise BackendExecutionError(
                "cannot safely evaluate this --ltl query through CPUBackend without the "
                f"linear-time Rust engine ({type(exc).__name__}: {exc}); install ripgrep or "
                "drop --ltl"
            ) from exc

        lines: list[tuple[int, str]] = []
        try:
            with (
                _open_search_file(path, follow_symlinks=True)
                if follow_symlinks
                else _open_search_file(path)
            ) as file_obj:
                for line_idx, line_bytes in enumerate(file_obj, 1):
                    lines.append((line_idx, self._decode_line(line_bytes)))
        except OSError as exc:
            raise BackendExecutionError(
                f"cannot read {str(path)!r} for --ltl search: {exc}"
            ) from exc

        matches: list[MatchLine] = []
        sequence_count = 0

        # DoS fix: the old inner "scan forward per left-match" was O(n^2) — a
        # left-matches-often/right-rarely query (every line matches A, none matches B)
        # scanned to EOF for each of the ~n left hits. Precompute, in ONE backward pass, the
        # nearest right-match index at-or-after each position so each left hit resolves its
        # "eventually B" in O(1). Total O(n) with identical results (still the FIRST right
        # match strictly after the left line).
        total_lines = len(lines)
        next_right_at_or_after: list[int | None] = [None] * (total_lines + 1)
        nearest_right: int | None = None
        for probe in range(total_lines - 1, -1, -1):
            if lines[probe][0] in right_match_lines:
                nearest_right = probe
            next_right_at_or_after[probe] = nearest_right

        for idx, (left_line_no, left_text) in enumerate(lines):
            if left_line_no not in left_match_lines:
                continue
            right_match_idx = next_right_at_or_after[idx + 1]  # first right STRICTLY after idx
            if right_match_idx is None:
                continue

            right_line_no, right_text = lines[right_match_idx]
            matches.append(
                MatchLine(
                    line_number=left_line_no,
                    text=left_text,
                    file=str(path),
                    citation_matched=True,
                )
            )
            matches.append(
                MatchLine(
                    line_number=right_line_no,
                    text=right_text,
                    file=str(path),
                    citation_matched=True,
                )
            )
            sequence_count += 1

            if self._max_count_reached(sequence_count, config.max_count):
                break

        return SearchResult(
            matches=matches,
            match_counts_by_file={str(path): len(matches)} if matches else {},
            total_files=1 if sequence_count > 0 else 0,
            total_matches=len(matches),
            routing_backend="CPUBackend",
            routing_reason="cpu_ltl_python",
            routing_distributed=False,
            routing_worker_count=1,
        )

    @staticmethod
    def _slice_max_count(
        rows: list[tuple[int, str]], max_count: int | None
    ) -> list[tuple[int, str]]:
        if max_count is None:
            return rows
        if max_count <= 0:
            return []
        return rows[:max_count]

    @staticmethod
    def _max_count_reached(count: int, max_count: int | None) -> bool:
        return max_count is not None and max_count > 0 and count >= max_count
