import logging
import re
import warnings
from contextlib import nullcontext
from typing import Any

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.cudf_backend import CuDFBackend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend, _pattern_semantics_flags
from tensor_grep.backends.rust_backend import RustCoreBackend, _requires_captured_search
from tensor_grep.backends.stringzilla_backend import StringZillaBackend
from tensor_grep.core.case_semantics import effective_ignore_case, smart_case_needs_rg
from tensor_grep.core.config import ConfigurationError as ConfigurationError
from tensor_grep.core.config import SearchConfig, is_occurrence_count_mode
from tensor_grep.core.hardware.memory_manager import MemoryManager
from tensor_grep.core.query_analyzer import QueryAnalyzer, QueryType

logger = logging.getLogger(__name__)

_TS_QUERY_STRING_OR_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|;[^\r\n]*')
_AST_GREP_METAVARIABLE_RE = re.compile(
    r"(?<![A-Za-z0-9_$])(?:\$\$\$(?:[A-Z_][A-Z0-9_]*)?|\$\$?[A-Z_][A-Z0-9_]*)(?![A-Za-z0-9_$])"
)


# Flags (normally emitted by ripgrep_backend._pattern_semantics_flags) each NON-rg engine
# VERIFIABLY implements. Traversal constraints that an engine can silently ignore are appended
# at selection time too. Anything outside the set is routed to rg, or refused when rg is
# unavailable.
#  * Rust search: rust_core/src/lib.rs `search(pattern, path, ignore_case, fixed_strings,
#    invert_match)`; case comes from core/case_semantics (-i/-s/-S resolved Python-side).
#  * Rust count: `count_matches(pattern, path, ignore_case, fixed_strings)` -- no invert input.
#  * CPU (Python re / linear engine): additionally -w/-x (its own word/line wrapping).
#  * StringZilla: literal (-F) search with exact-case lowering only.
_RUST_SEARCH_FLAGS = frozenset({"-F", "-i", "-s", "-S", "-v", "--max-filesize"})
_RUST_COUNT_FLAGS = frozenset({"-F", "-i", "-s", "-S", "--max-filesize"})
_CPU_FLAGS = frozenset({"-F", "-i", "-s", "-S", "-v", "-w", "-x"})
_STRINGZILLA_FLAGS = frozenset({"-F", "-i", "-s", "-S"})


def _unsupported_flags(
    flags: list[str],
    supported: frozenset[str],
    config: SearchConfig,
    rg_available: bool = True,
) -> list[str]:
    bad = [flag for flag in flags if flag not in supported]
    # "-S" is only exact for patterns whose case rg's smart-case scan reads literally.
    if "-S" in flags and smart_case_needs_rg(config) and "-S" not in bad:
        bad.append("-S")
    # -o / -r output is rg's own: the non-rg engines return no per-match offsets or replacement
    # text, and rebuilding it in Python was wrong (capture alternatives, ReDoS, lossy bytes).
    # With rg available these route to rg. WITHOUT rg, main served -o/-r from the selected engine
    # (golden contract `only_matching_*` / `replace_*` on the no-rg lanes), so they are not refused
    # here: the rg JSON printer must never turn a request main served into an error.
    if rg_available and config.only_matching:
        bad.append("-o")
    if rg_available and config.replace_str is not None:
        bad.append("-r")
    # Case-insensitive + non-ASCII pattern: lower()/re.IGNORECASE are not rg's Unicode case
    # folding (backends/unicode_fold.py). An ASCII pattern is still checked against the file
    # content at search time, where the content is known.
    patterns = [config.query_pattern or "", *(config.regexp or [])]
    if any(not p.isascii() for p in patterns) and any(
        effective_ignore_case(config, p, strict=False) for p in patterns
    ):
        bad.append("non-ascii case-insensitive pattern")
    return bad


def _enforce_semantics_support(
    backend: ComputeBackend,
    reason: str,
    config: SearchConfig | None,
    flags: list[str],
    rg_backend: ComputeBackend,
    rg_available: bool,
) -> tuple[ComputeBackend, str]:
    """Never let a non-rg engine run a search whose flags it cannot honour."""
    name = type(backend).__name__
    if config is None or config.ltl or config.ast:
        return backend, reason
    supported = {
        "RustCoreBackend": _RUST_COUNT_FLAGS if config.count else _RUST_SEARCH_FLAGS,
        "CPUBackend": _CPU_FLAGS,
        "StringZillaBackend": _STRINGZILLA_FLAGS,
    }.get(name)
    if supported is None:
        return backend, reason  # rg itself, AST, NLP, GPU engines own their semantics
    if is_occurrence_count_mode(config):
        if rg_available:
            return rg_backend, "semantics_require_rg"
        raise BackendExecutionError(
            f"{name} cannot honour occurrence counting (--count-matches / -c -o) and the "
            "'rg' backend is unavailable; refusing to substitute a line count."
        )
    bad = _unsupported_flags(flags, supported, config, rg_available)
    if name == "RustCoreBackend" and rg_available and _requires_captured_search(config):
        if config.max_filesize is not None and "--max-filesize" not in bad:
            bad.append("--max-filesize")
        if config.no_ignore_vcs and "--no-ignore-vcs" not in bad:
            bad.append("--no-ignore-vcs")
    if not bad:
        return backend, reason
    if rg_available:
        return rg_backend, "semantics_require_rg"
    if name != "CPUBackend" and not _unsupported_flags(flags, _CPU_FLAGS, config, rg_available):
        return CPUBackend(), "semantics_python_cpu"
    raise BackendExecutionError(
        f"{name} cannot honour {bad} and the 'rg' backend is unavailable; refusing to run a "
        "search that would silently ignore the flag."
    )


class Pipeline:
    @staticmethod
    def _raise_explicit_gpu_configuration_error(
        config: SearchConfig | None,
        detail: str,
        cause: Exception | None = None,
    ) -> None:
        requested_ids = list(config.gpu_device_ids or []) if config is not None else []
        message = (
            "GPU acceleration is experimental. "
            f"Explicit GPU device selection {requested_ids} "
            f"could not initialize a GPU backend: {detail}"
        )
        if cause is not None:
            raise ConfigurationError(message) from cause
        raise ConfigurationError(message)

    @staticmethod
    def _raise_explicit_ast_configuration_error(
        detail: str,
        cause: Exception | None = None,
    ) -> None:
        message = f"Explicit AST search requires AST dependencies: {detail}"
        if cause is not None:
            raise ConfigurationError(message) from cause
        raise ConfigurationError(message)

    @staticmethod
    def _supports_native_ast_pattern(config: SearchConfig | None) -> bool:
        if config is None:
            return False
        pattern = (config.query_pattern or "").strip()
        if not pattern:
            return False
        unquoted = _TS_QUERY_STRING_OR_COMMENT_RE.sub(" ", pattern)
        if _AST_GREP_METAVARIABLE_RE.search(unquoted):
            return False
        if pattern.startswith("("):
            return True
        return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", pattern))

    @staticmethod
    def _normalize_device_chunk_plan(
        device_chunk_plan: list[tuple[int, int]],
    ) -> list[tuple[int, int]]:
        """
        Normalize scheduler-provided (device_id, chunk_mb) plan.
        - Drop non-positive chunk entries.
        - Deduplicate device IDs while preserving first-seen order.
        - Keep the largest chunk size for duplicate devices.
        """
        normalized: list[tuple[int, int]] = []
        index_by_device: dict[int, int] = {}
        for device_id, chunk_mb in device_chunk_plan:
            if chunk_mb <= 0:
                continue
            if device_id not in index_by_device:
                index_by_device[device_id] = len(normalized)
                normalized.append((device_id, chunk_mb))
                continue
            slot = index_by_device[device_id]
            existing_device_id, existing_chunk_mb = normalized[slot]
            if chunk_mb > existing_chunk_mb:
                normalized[slot] = (existing_device_id, chunk_mb)
        return normalized

    @staticmethod
    def _count_needs_rg_semantics(config: SearchConfig | None) -> bool:
        """Flags RustCoreBackend.count_matches(pattern, path, ignore_case, fixed) cannot honour."""
        if config is None or config.ltl:
            # LTL expressions are not regexes: rg cannot run them, so never reroute them there.
            return False
        return bool(
            config.word_regexp
            or config.line_regexp
            or config.smart_case
            or config.max_count is not None
            or config.null_data
            or config.stop_on_nonmatch
        )

    @staticmethod
    def _needs_columns(config: SearchConfig | None) -> bool:
        """True when the output renders a column (rg text --column / --vimgrep).

        JSON does not count: it omits the field when no authoritative offset exists.
        """
        if config is None:
            return False
        return bool(config.vimgrep or (config.column and not config.no_column))

    @staticmethod
    def _needs_python_cpu(config: SearchConfig | None) -> bool:
        if config is None:
            return False
        return bool(
            config.context
            or config.before_context
            or config.after_context
            or config.line_regexp
            or config.word_regexp
            or config.ltl
        )

    @staticmethod
    def _is_complex_regex(config: SearchConfig | None) -> bool:
        if config is None or config.fixed_strings:
            return False
        pattern = (config.query_pattern or "").strip()
        if not pattern:
            return False
        # Heuristic: treat dense metacharacter patterns as complex regex workloads.
        metachar_count = sum(1 for ch in pattern if ch in r".*+?[](){}|\\")
        return metachar_count >= 3 or len(pattern) >= 32

    @classmethod
    def _should_try_gpu(cls, config: SearchConfig | None, needs_python_cpu: bool) -> bool:
        if config is None:
            return False
        engine = str(config.engine or "default").lower()
        if (
            config.ast
            or config.count
            or config.fixed_strings
            or engine in {"pcre2", "auto"}
            or (config.pcre2 and not config.no_pcre2)
            or (config.auto_hybrid_regex and not config.no_auto_hybrid_regex)
            or (config.pcre2_unicode and not config.no_pcre2_unicode)
        ):
            return False
        if needs_python_cpu:
            return False
        large_input = config.input_total_bytes >= 256 * 1024 * 1024
        return large_input and cls._is_complex_regex(config)

    @staticmethod
    def _should_honor_explicit_gpu_ids(config: SearchConfig | None, needs_python_cpu: bool) -> bool:
        if config is None:
            return False
        if not config.gpu_device_ids:
            return False
        if config.ast or config.count or config.fixed_strings:
            return False
        if needs_python_cpu:
            return False
        return True

    @staticmethod
    def _detect_query_type(config: SearchConfig | None) -> QueryType:
        if config is None or not config.query_pattern:
            return QueryType.FAST
        return QueryAnalyzer().analyze(config.query_pattern).query_type

    def __init__(self, force_cpu: bool = False, config: SearchConfig | None = None):
        self.backend: ComputeBackend
        self.config = config
        selected_backend_name = "unknown"
        selected_backend_reason = "unknown"
        selected_gpu_device_ids: list[int] = []
        selected_gpu_chunk_plan_mb: list[tuple[int, int]] = []
        fallback_reason: str | None = None
        span_ctx: Any = nullcontext()

        try:
            from opentelemetry import trace

            tracer = trace.get_tracer(__name__)
            span_ctx = tracer.start_as_current_span("pipeline.select_backend")
        except ImportError:
            pass

        with span_ctx as span:
            if span is not None:
                span.set_attribute("force_cpu", force_cpu)
                span.set_attribute("config.ast", bool(config and config.ast))
                span.set_attribute("config.count", bool(config and config.count))
                span.set_attribute("config.fixed_strings", bool(config and config.fixed_strings))

            # Validates --engine up front (raises BackendExecutionError for a bogus value)
            # before ANY backend is chosen or run, including with force_cpu=True.
            semantics_flags = _pattern_semantics_flags(config)
            if config and config.max_filesize is not None:
                semantics_flags.append("--max-filesize")

            # The rust backend is our fallback now because it's 30x faster than pure python for counts/simple strings
            rust_backend = RustCoreBackend()

            # Native ripgrep backend for standard regex parsing (if installed)
            rg_backend = RipgrepBackend()

            # StringZilla backend for ultra-fast fixed string SIMD matching
            sz_backend = StringZillaBackend()

            needs_python_cpu = self._needs_python_cpu(config)
            should_try_gpu = self._should_try_gpu(config, needs_python_cpu)
            explicit_gpu_requested = self._should_honor_explicit_gpu_ids(config, needs_python_cpu)
            query_type = self._detect_query_type(config)
            has_multi_pattern = bool(
                config and (config.file_patterns or len(config.regexp or []) > 1)
            )
            rg_available = rg_backend.is_available()
            rust_available = rust_backend.is_available()

            if rg_available:
                fallback_backend: ComputeBackend = rg_backend
            elif needs_python_cpu or not rust_available:
                fallback_backend = CPUBackend()
            else:
                fallback_backend = rust_backend

            if config and config.ltl and is_occurrence_count_mode(config):
                raise ConfigurationError(
                    "--ltl cannot be combined with occurrence counting (--count-matches or -c -o): "
                    "ripgrep cannot evaluate temporal queries."
                )
            if config and config.ltl and config.invert_match and not config.no_invert_match:
                raise ConfigurationError("--ltl cannot be combined with --invert-match (-v).")
            if (
                config
                and not config.ast
                and is_occurrence_count_mode(config)
                and config.gpu_device_ids
            ):
                self._raise_explicit_gpu_configuration_error(
                    config,
                    "occurrence count (--count-matches / -c -o) search has no GPU backend",
                )
            engine = str(config.engine or "default").lower() if config else "default"
            pcre2_active = bool(
                config and ((config.pcre2 and not config.no_pcre2) or engine == "pcre2")
            )
            auto_hybrid_active = bool(
                config and config.auto_hybrid_regex and not config.no_auto_hybrid_regex
            )
            pcre2_unicode_active = bool(
                config and config.pcre2_unicode and not config.no_pcre2_unicode
            )
            if (
                config
                and config.ltl
                and (pcre2_active or auto_hybrid_active or pcre2_unicode_active or engine == "auto")
            ):
                raise ConfigurationError(
                    "--ltl cannot be combined with PCRE2 or hybrid regex flags (or --engine auto): "
                    "LTL semantics run on the Python CPU backend."
                )
            if (
                config
                and config.ast
                and (pcre2_active or pcre2_unicode_active or auto_hybrid_active or engine == "auto")
            ):
                raise ConfigurationError(
                    "PCRE2 or hybrid regex (--pcre2 / --engine pcre2 / --pcre2-unicode / "
                    "--auto-hybrid-regex / --engine auto) cannot be combined with --ast."
                )
            if config and (pcre2_active or pcre2_unicode_active):
                if config.gpu_device_ids:
                    flag_label = (
                        "--pcre2"
                        if config.pcre2 and not config.no_pcre2
                        else "--pcre2-unicode"
                        if pcre2_unicode_active
                        else "--engine pcre2"
                    )
                    self._raise_explicit_gpu_configuration_error(
                        config, f"PCRE2 ({flag_label}) search has no GPU backend"
                    )
                if rg_available and rg_backend.supports_pcre2():
                    self.backend = rg_backend
                    selected_backend_reason = "pcre2_explicit_ripgrep"
                else:
                    raise ConfigurationError(
                        "PCRE2 requested but no PCRE2-capable 'rg' backend is available."
                    )
            elif config and (engine == "auto" or auto_hybrid_active) and config.gpu_device_ids:
                flag_label = "--engine auto" if engine == "auto" else "--auto-hybrid-regex"
                self._raise_explicit_gpu_configuration_error(
                    config, f"hybrid regex ({flag_label}) search has no GPU backend"
                )
            elif config and config.pre and not config.no_pre:
                if config.ast:
                    raise ConfigurationError("--pre is not supported with --ast")
                if config.ltl:
                    raise ConfigurationError(
                        "--pre cannot be combined with --ltl: LTL semantics run on the "
                        "Python CPU backend, which does not run preprocessors."
                    )
                if config.gpu_device_ids:
                    self._raise_explicit_gpu_configuration_error(
                        config, "preprocessed (--pre) search has no GPU backend"
                    )
                if rg_available:
                    self.backend = rg_backend
                    selected_backend_reason = "pre_explicit_ripgrep"
                else:
                    raise ConfigurationError(
                        "--pre/--pre-glob requires the 'rg' backend, which is not available "
                        "here. Install ripgrep, or pass --no-pre; refusing rather than "
                        "searching raw bytes."
                    )
            elif config and (config.multiline or config.multiline_dotall) and not config.ast:
                # Fail loud, as pcre2 already does above. `multiline` has exactly ONE consumer
                # in the package -- backends/ripgrep_backend.py:585-592 -- so any other
                # selection silently drops it and runs a LINE-oriented search. That returns
                # exit 1, which docs/CONTRACTS.md defines as "complete search, no matches": a
                # false complete, indistinguishable from the pattern genuinely being absent.
                #
                # The condition EXCLUDES `ast` on purpose: a greedy `elif multiline` spliced
                # ahead of the later arms would capture `-U --ast`, which belongs to the AST
                # arm (the `elif config and config.ast:` branch BELOW this one -- deliberately
                # not cited by line, because inserting this gate shifts every line under it
                # by the length of this block). Nothing is lost there because ast-grep
                # matches TREE STRUCTURE,
                # not a regex character stream, and the wrapper has an explicit multi-line
                # pattern branch -- backends/ast_wrapper_backend.py:130-146, which forks on
                # whether the pattern contains a newline. There is no `.` for
                # --multiline-dotall to redefine and no line-orientation for -U to lift.
                # (v8 cited :143 for this, which is the ERROR STRING inside that branch, not
                # the branch -- a citation that mentions the word 'multiline' in prose rather
                # than proving behaviour. Council round 6 caught it.)
                # Council round 2 caught the greediness itself in v2.
                #
                # It deliberately does NOT exclude `ltl`. `-U --ltl` would otherwise reach the
                # semantics arm below (the one whose body does `self.backend = CPUBackend()`
                # when `config.ltl` is set) and get CPUBackend, which never reads
                # `config.multiline` -- so `-U` is DISCARDED and
                # the search runs line-oriented, returning the same false complete this gate
                # exists to remove. Routing it to rg is not an option either (that would drop
                # LTL semantics), so the only honest answer is to refuse the combination.
                if config.ltl:
                    raise ConfigurationError(
                        "--multiline cannot be combined with --ltl: LTL semantics run on the "
                        "Python CPU backend, which has no multiline mode, so '-U' would be "
                        "silently discarded."
                    )
                #
                # This gate is the SINGLE CURE FOR BOTH DOORS, not a Python-only patch.
                # The native TEXT route already fails closed on its own:
                # search_requires_ripgrep_passthrough (rust_core/src/main.rs:9095-9132,
                # the multiline ORs at :9129-9130)
                # checks multiline/multiline_dotall and require_ripgrep_or_exit
                # (main.rs:1517-1525) exits 2 when rg is missing -- "incomplete", not a
                # false complete. But that list lives inside `!args.json && !args.ndjson`
                # (main.rs:9097-9099): the native STRUCTURED route instead re-dispatches
                # --json/--ndjson + -U back to the Python sidecar
                # (search_format_python_passthrough_args, main.rs:1676/:1737), landing HERE.
                # So this gate is what makes the structured native route correct too. (v1-v8 of this plan claimed the opposite, citing
                # main.rs:3552-3553; those lines are inside a #[cfg(test)] helper at
                # main.rs:3526 and never ship. Corrected in v9.)
                if config.gpu_device_ids:
                    # Mirrors the existing explicit-GPU guard in the `config.ast` arm
                    # (`_raise_explicit_gpu_configuration_error`). An EXPLICIT GPU
                    # request that this arm cannot honor must raise, not be quietly
                    # re-routed to rg -- silently downgrading it is the same defect class
                    # this whole plan exists to remove.
                    self._raise_explicit_gpu_configuration_error(
                        config, "multiline search has no GPU backend"
                    )
                if rg_available:
                    self.backend = rg_backend
                    selected_backend_reason = "multiline_explicit_ripgrep"
                else:
                    raise ConfigurationError(
                        "--multiline/--multiline-dotall requires the 'rg' backend, which is "
                        "not available here. Install ripgrep, or drop the flag and search "
                        "line-by-line; refusing rather than returning a line-oriented result "
                        "that would look like a complete no-match answer."
                    )
            elif config and not config.ast and is_occurrence_count_mode(config):
                if rg_available:
                    self.backend = rg_backend
                    selected_backend_reason = "count_matches_rg_semantics"
                else:
                    raise BackendExecutionError(
                        "occurrence counting (--count-matches or -c -o) requires the 'rg' backend, "
                        "which is unavailable; refusing to substitute a line count."
                    )
            elif (
                config
                and config.count
                and not config.ast
                and query_type is not QueryType.NLP
                and self._count_needs_rg_semantics(config)
            ):
                # The native count signature has no word/line/smart-case/max-count/null-data/
                # stop-on-nonmatch inputs; route to rg (or fail closed) instead of returning a
                # count that silently ignores the flag. Sits BEFORE the force_cpu arm: that arm
                # would otherwise send these configs to the same native count.
                if config.gpu_device_ids:
                    self._raise_explicit_gpu_configuration_error(
                        config, "count (-c) search has no GPU backend"
                    )
                if rg_available:
                    self.backend = rg_backend
                    selected_backend_reason = "count_rg_semantics"
                elif config.null_data or config.stop_on_nonmatch:
                    raise BackendExecutionError(
                        "count (-c) with --null-data/--stop-on-nonmatch requires the 'rg' "
                        "backend, which is unavailable; refusing to return a count that "
                        "ignores the flag."
                    )
                else:
                    self.backend = CPUBackend()
                    selected_backend_reason = "count_python_cpu_semantics"
            elif (
                config
                and self._needs_columns(config)
                and rg_available
                and not config.ast
                and not config.count
                and not config.ltl
                and not config.gpu_device_ids
                and query_type is not QueryType.NLP
            ):
                # Only rg returns per-match submatch byte offsets; the native/CPU engines return
                # (line, text) only, so a column rendered from them would be a guess. Sits before
                # the force_cpu arm for the same reason the -c semantics guard does.
                self.backend = rg_backend
                selected_backend_reason = "column_rg_offsets"
            elif force_cpu and not (config and config.ast):
                if rust_available and not needs_python_cpu:
                    self.backend = rust_backend
                    selected_backend_reason = "force_cpu_rust"
                else:
                    self.backend = CPUBackend()
                    selected_backend_reason = "force_cpu_python_cpu"
            elif config and config.ast and config.gpu_device_ids:
                # round-4: AST search has no GPU backend, but _should_honor_explicit_gpu_ids
                # excludes ast, so an explicit --gpu-device-ids request silently fell through.
                self._raise_explicit_gpu_configuration_error(
                    config, "AST search has no GPU backend"
                )
            elif config and config.ast:
                try:
                    from tensor_grep.backends.ast_backend import AstBackend
                    from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend

                    ast_backend = AstBackend()
                    ast_wrapper = AstGrepWrapperBackend()
                    supports_native_ast_pattern = self._supports_native_ast_pattern(config)
                    if (
                        config.ast_prefer_native
                        and supports_native_ast_pattern
                        and ast_backend.is_available()
                    ):
                        self.backend = ast_backend
                        selected_backend_reason = "ast_backend_available"
                    elif ast_wrapper.is_available():
                        self.backend = ast_wrapper
                        selected_backend_reason = "ast_wrapper_available"
                    elif supports_native_ast_pattern and ast_backend.is_available():
                        self.backend = ast_backend
                        selected_backend_reason = "ast_backend_available_fallback"
                    elif not supports_native_ast_pattern:
                        self._raise_explicit_ast_configuration_error(
                            "ast-grep wrapper backend is required for this pattern but is not available"
                        )
                    else:
                        self._raise_explicit_ast_configuration_error("no AST backend is available")
                except ImportError as exc:
                    self._raise_explicit_ast_configuration_error(
                        "backend imports failed",
                        cause=exc,
                    )
            elif query_type is QueryType.NLP:
                from tensor_grep.backends.cybert_backend import CybertBackend

                cybert_backend = CybertBackend()
                if cybert_backend.is_available():
                    self.backend = cybert_backend
                    selected_backend_reason = "nlp_cybert"
                elif config and config.gpu_device_ids:
                    # round-4: cybert (the only GPU-capable NLP path) is unavailable; an explicit
                    # --gpu-device-ids request must not silently fall back to a non-GPU backend.
                    self._raise_explicit_gpu_configuration_error(
                        config, "NLP classification backend (cybert) is unavailable"
                    )
                else:
                    self.backend = fallback_backend
                    selected_backend_reason = "nlp_backend_unavailable_fallback"
                    # The ENGINE was swapped (NLP -> the generic fallback backend), so this
                    # owes a durable `fallback_reason` and not just a local
                    # `selected_backend_reason`. Only `fallback_reason` is propagated onto the
                    # result envelope (cli/main.py + cli/mcp_server.py read
                    # `getattr(pipeline, "fallback_reason", None)`), so without this the JSON
                    # looked like a clean run of the engine the caller asked for. The sibling
                    # torch -> CPU swaps below already stamp it; this arm did not.
                    fallback_reason = (
                        "NLP classification backend (cybert) is unavailable; "
                        "served this query with the standard search backend instead"
                    )
            elif config and config.count and config.gpu_device_ids:
                # round-4: count (-c) search has no GPU backend; fail loud rather than silently
                # taking the rust/rg count fast path and dropping the explicit GPU request.
                self._raise_explicit_gpu_configuration_error(
                    config, "count (-c) search has no GPU backend"
                )
            elif (
                config
                and config.count
                and rust_available
                and not config.ltl  # native count ignores LTL: the CPU LTL arm owns it
                and not has_multi_pattern
                and not self._count_needs_rg_semantics(config)
            ):
                # For pure counting, our Rust backend beats rg and everything else
                self.backend = rust_backend
                selected_backend_reason = "count_rust_fast_path"
            elif config and config.fixed_strings and config.gpu_device_ids:
                # Audit MED: `--gpu-device-ids` with fixed-string (-F) search is a user-explicit
                # GPU request, but _should_honor_explicit_gpu_ids excludes fixed_strings (no GPU
                # fixed-string backend exists yet), so without this guard the request silently
                # falls through to the StringZilla/CPU fast path below — dropping the explicit GPU
                # intent with no diagnostic. Fail loud, as pcre2/AST already do. Revisit to route
                # to GPU once a fixed-string GPU kernel ships.
                self._raise_explicit_gpu_configuration_error(
                    config,
                    "fixed-string (-F) search has no GPU backend",
                )
            elif (
                config
                and config.fixed_strings
                and sz_backend.is_available()
                and not needs_python_cpu
                and not has_multi_pattern
                and config.max_filesize is None
            ):
                # For literal string searches without context boundaries, StringZilla's SIMD destroys C
                self.backend = sz_backend
                selected_backend_reason = "fixed_strings_stringzilla_fast_path"
            elif config and config.gpu_device_ids and needs_python_cpu:
                # round-4: context/line-regexp/word-regexp/LTL routes have no GPU backend
                # (_should_honor_explicit_gpu_ids excludes needs_python_cpu); fail loud instead
                # of silently taking the rg/CPU semantics path and dropping the GPU request.
                self._raise_explicit_gpu_configuration_error(
                    config, "context/line-regexp/word-regexp/LTL search has no GPU backend"
                )
            elif config and (
                config.context
                or config.before_context
                or config.after_context
                or config.line_regexp
                or config.word_regexp
                or config.ltl
            ):
                # Use native rg for supported semantics when available; keep Python for LTL or no-rg fallback.
                if config.ltl or not rg_available:
                    self.backend = CPUBackend()
                    selected_backend_reason = "python_cpu_semantics_required"
                else:
                    self.backend = rg_backend
                    selected_backend_reason = "rg_semantics_fast_path"
            elif explicit_gpu_requested:
                # Explicit per-request GPU routing override.
                # Inject memory manager to get chunk sizes across selected/routable GPUs.
                memory_manager = MemoryManager()
                preferred_gpu_ids = config.gpu_device_ids if config else None
                device_chunk_plan = self._normalize_device_chunk_plan(
                    memory_manager.get_device_chunk_plan_mb(preferred_ids=preferred_gpu_ids)
                )
                chunk_sizes = [chunk_mb for _, chunk_mb in device_chunk_plan]
                device_ids = [device_id for device_id, _ in device_chunk_plan]
                selected_gpu_chunk_plan_mb = list(device_chunk_plan)

                # If no chunk sizes were returned but we didn't force CPU, something is wrong with CUDA, fallback
                if not chunk_sizes:
                    self._raise_explicit_gpu_configuration_error(
                        config,
                        "no routable GPU chunk plan was available",
                    )
                else:
                    cudf_backend = CuDFBackend(chunk_sizes_mb=chunk_sizes, device_ids=device_ids)
                    if cudf_backend.is_available():
                        self.backend = cudf_backend
                        selected_backend_reason = "gpu_explicit_ids_cudf"
                        selected_gpu_device_ids = list(device_ids)
                    else:
                        try:
                            from tensor_grep.backends.torch_backend import TorchBackend

                            torch_backend = TorchBackend(
                                device_ids=device_ids,
                                chunk_sizes_mb=chunk_sizes,
                            )
                            if torch_backend.is_available():
                                self.backend = torch_backend
                                selected_backend_reason = "gpu_explicit_ids_torch"
                                selected_gpu_device_ids = list(device_ids)
                            else:
                                self._raise_explicit_gpu_configuration_error(
                                    config,
                                    "CuDF and Torch GPU backends were unavailable",
                                )
                        except ImportError as exc:
                            self._raise_explicit_gpu_configuration_error(
                                config,
                                "Torch backend imports failed after CuDF was unavailable",
                                cause=exc,
                            )
            elif rg_available:
                # Default search path: always delegate to native rg for best end-to-end CLI speed.
                self.backend = rg_backend
                selected_backend_reason = "rg_default_fast_path"
            elif should_try_gpu:
                # Heuristic GPU path for large/complex regex when rg is unavailable.
                memory_manager = MemoryManager()
                preferred_gpu_ids = config.gpu_device_ids if config else None
                device_chunk_plan = self._normalize_device_chunk_plan(
                    memory_manager.get_device_chunk_plan_mb(preferred_ids=preferred_gpu_ids)
                )
                chunk_sizes = [chunk_mb for _, chunk_mb in device_chunk_plan]
                device_ids = [device_id for device_id, _ in device_chunk_plan]
                selected_gpu_chunk_plan_mb = list(device_chunk_plan)

                if not chunk_sizes:
                    fallback_reason = (
                        "GPU backend unavailable (experimental); running on CPU. "
                        "Reason: no routable GPU chunk plan returned "
                        "(CUDA device enumeration failed or CUDA is unavailable)."
                    )
                    logger.warning(fallback_reason)
                    warnings.warn(fallback_reason, stacklevel=2)
                    self.backend = fallback_backend
                    selected_backend_reason = "gpu_selected_no_chunk_sizes_fallback"
                else:
                    cudf_backend = CuDFBackend(chunk_sizes_mb=chunk_sizes, device_ids=device_ids)
                    if cudf_backend.is_available():
                        self.backend = cudf_backend
                        selected_backend_reason = "gpu_heuristic_cudf"
                        selected_gpu_device_ids = list(device_ids)
                    else:
                        try:
                            from tensor_grep.backends.torch_backend import TorchBackend

                            torch_backend = TorchBackend(
                                device_ids=device_ids,
                                chunk_sizes_mb=chunk_sizes,
                            )
                            if torch_backend.is_available():
                                self.backend = torch_backend
                                selected_backend_reason = "gpu_heuristic_torch"
                                selected_gpu_device_ids = list(device_ids)
                            else:
                                fallback_reason = (
                                    "GPU backend unavailable (experimental); running on CPU. "
                                    "Reason: neither cuDF nor Torch GPU backend was available."
                                )
                                logger.warning(fallback_reason)
                                warnings.warn(fallback_reason, stacklevel=2)
                                self.backend = fallback_backend
                                selected_backend_reason = "gpu_heuristic_no_gpu_backend_fallback"
                        except ImportError:
                            fallback_reason = (
                                "GPU backend unavailable (experimental); running on CPU. "
                                "Reason: Torch backend import failed."
                            )
                            logger.warning(fallback_reason)
                            warnings.warn(fallback_reason, stacklevel=2)
                            self.backend = fallback_backend
                            selected_backend_reason = "gpu_heuristic_torch_import_error_fallback"
            elif rust_available and not needs_python_cpu:
                # Secondary fast path when rg is unavailable and GPU heuristics do not match.
                self.backend = rust_backend
                selected_backend_reason = "rust_secondary_fast_path"
            else:
                self.backend = fallback_backend
                selected_backend_reason = "fallback_backend"

            self.backend, selected_backend_reason = _enforce_semantics_support(
                self.backend,
                selected_backend_reason,
                config,
                semantics_flags,
                rg_backend,
                rg_available,
            )

            selected_backend_name = type(self.backend).__name__
            if span is not None:
                span.set_attribute("backend.selected", selected_backend_name)
                span.set_attribute("backend.reason", selected_backend_reason)
                span.set_attribute("needs_python_cpu", needs_python_cpu)
                span.set_attribute("should_try_gpu", should_try_gpu)
                span.set_attribute(
                    "backend.gpu_device_ids", ",".join(map(str, selected_gpu_device_ids))
                )
                span.set_attribute(
                    "backend.gpu_chunk_plan_mb",
                    ",".join(
                        f"{device_id}:{chunk_mb}"
                        for device_id, chunk_mb in selected_gpu_chunk_plan_mb
                    ),
                )

        self.selected_backend_name = selected_backend_name
        self.selected_backend_reason = selected_backend_reason
        self.selected_gpu_device_ids = selected_gpu_device_ids
        self.selected_gpu_chunk_plan_mb = selected_gpu_chunk_plan_mb
        self.fallback_reason = fallback_reason

    def get_backend(self) -> ComputeBackend:
        return self.backend
