from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import re
import sys
import traceback
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tensor_grep.cli.formatters.json_fmt import JSON_OUTPUT_VERSION
from tensor_grep.io.reader_fallback import DEFAULT_MAX_DECOMPRESSED_BYTES, FallbackReader

_CLASSIFY_PROVIDER_ENV = "TENSOR_GREP_CLASSIFY_PROVIDER"
_CYBERT_CLASSIFY_PROVIDERS = {"cybert", "triton"}
DEFAULT_CLASSIFY_MAX_LINES = 500


def _read_request() -> dict[str, Any]:
    raw = sys.stdin.buffer.read()
    if not raw:
        raise ValueError("No JSON request received on stdin")
    request = json.loads(raw.decode("utf-8"))
    if not isinstance(request, dict):
        raise ValueError("Sidecar request must be a JSON object")
    return request


def _extract_exit_code(exc: SystemExit) -> int:
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


def _heuristic_classify_lines(lines: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for line in lines:
        line_lower = line.lower()
        if re.search(
            r"\bcritical\b|\bcrit\b|\bpanic\b|\bemerg(?:ency)?\b|\balert\b|\boom\b|\boutofmemoryerror\b",
            line_lower,
        ):
            results.append({"label": "critical", "confidence": 0.95})
        elif (
            re.search(r"\b[A-Z][A-Za-z0-9_]*(?:Error|Exception)\b", line)
            or re.search(r"\b[a-z0-9]+_(?:error|exception)\b", line_lower)
            or re.search(
                r"\berror\b|\bexception\b|\bfail(?:ed|ure)?\b|\bfatal\b|\btraceback\b",
                line_lower,
            )
        ):
            results.append({"label": "error", "confidence": 0.95})
        elif re.search(r"\bwarn(?:ing)?\b|\bdegraded\b|\bslow\b", line_lower):
            results.append({"label": "warn", "confidence": 0.85})
        elif re.search(r"\btrace\b", line_lower):
            results.append({"label": "trace", "confidence": 0.80})
        elif re.search(r"\bdebug\b", line_lower):
            results.append({"label": "debug", "confidence": 0.80})
        else:
            results.append({"label": "info", "confidence": 0.80})
    return results


def _classify_backend_metadata(
    *,
    provider_requested: str,
    provider_used: str,
    provider_status: str,
    fallback_reason: str | None = None,
    cache: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "provider_requested": provider_requested,
        "provider_used": provider_used,
        "provider_status": provider_status,
        "fallback_reason": fallback_reason,
        "cache": cache or _classify_cache_metadata(provider_requested=provider_requested),
    }


def _classify_cache_metadata(*, provider_requested: str) -> dict[str, Any]:
    offline_sources = [
        name
        for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
        if os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}
    ]
    offline = {"enabled": bool(offline_sources), "sources": offline_sources}
    if provider_requested not in _CYBERT_CLASSIFY_PROVIDERS:
        return {
            "status": "not_applicable",
            "offline": offline,
        }

    if os.environ.get("HF_HUB_CACHE"):
        cache_path = os.environ["HF_HUB_CACHE"]
        source = "HF_HUB_CACHE"
    elif os.environ.get("HF_HOME"):
        cache_path = str(Path(os.environ["HF_HOME"]) / "hub")
        source = "HF_HOME"
    elif os.environ.get("XDG_CACHE_HOME"):
        cache_path = str(Path(os.environ["XDG_CACHE_HOME"]) / "huggingface" / "hub")
        source = "XDG_CACHE_HOME"
    else:
        cache_path = str(Path.home() / ".cache" / "huggingface" / "hub")
        source = "default"

    return {
        "status": "available" if Path(cache_path).is_dir() else "missing",
        "path": cache_path,
        "source": source,
        "offline": offline,
        "local_files_only": True,
    }


def _fallback_reason(exc: BaseException) -> str:
    message = str(exc).strip()
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


def _classify_lines_with_metadata(
    lines: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    provider = os.environ.get(_CLASSIFY_PROVIDER_ENV, "heuristic").strip().lower() or "heuristic"
    if provider not in _CYBERT_CLASSIFY_PROVIDERS:
        return _heuristic_classify_lines(lines), _classify_backend_metadata(
            provider_requested=provider,
            provider_used="heuristic",
            provider_status="local",
        )

    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            from tensor_grep.backends.cybert_backend import CybertBackend

            backend = CybertBackend()
            if hasattr(backend, "classify_with_metadata"):
                results, provider_metadata = backend.classify_with_metadata(lines)
            else:
                results = backend.classify(lines)
                provider_metadata = {
                    "provider_used": "cybert",
                    "provider_status": "provider",
                    "fallback_reason": None,
                }
        return results, _classify_backend_metadata(
            provider_requested=provider,
            provider_used=str(provider_metadata.get("provider_used", "cybert")),
            provider_status=str(provider_metadata.get("provider_status", "provider")),
            fallback_reason=provider_metadata.get("fallback_reason"),
            cache=_classify_cache_metadata(provider_requested=provider),
        )
    except Exception as exc:
        return _heuristic_classify_lines(lines), _classify_backend_metadata(
            provider_requested=provider,
            provider_used="heuristic",
            provider_status="fallback",
            fallback_reason=_fallback_reason(exc),
        )


def _classify_line_budget(
    total_lines: int, max_lines: int | None, *, stopped_before_eof: bool = False
) -> dict[str, Any]:
    return _classify_line_budget_impl(total_lines, max_lines, stopped_before_eof=stopped_before_eof)


def _apply_classify_line_budget(
    lines: list[str],
    max_lines: int | None = DEFAULT_CLASSIFY_MAX_LINES,
) -> tuple[list[str], dict[str, Any]]:
    budget = _classify_line_budget(len(lines), max_lines)
    return lines[: int(budget["emitted_lines"])], budget


def _resolved_source_path(source_path: str | None) -> str | None:
    if not source_path:
        return None
    expanded = Path(source_path).expanduser()
    try:
        return str(expanded.resolve())
    except OSError:
        return str(expanded)


def _enrich_classifications(
    results: list[dict[str, Any]],
    lines: list[str],
    *,
    source_path: str | None = None,
    typicality_report: Any = None,
) -> list[dict[str, Any]]:
    return _enrich_classifications_impl(
        results,
        lines,
        source_path=source_path,
        typicality_report=typicality_report,
    )


def _classify_payload(args: Sequence[str], payload: dict[str, Any] | None) -> tuple[str, str, int]:
    format_type = "json"
    max_lines = DEFAULT_CLASSIFY_MAX_LINES
    positional_args: list[str] = []
    index = 0
    end_of_options = False
    while index < len(args):
        arg = args[index]
        if not end_of_options and arg == "--":
            end_of_options = True
            index += 1
            continue
        if not end_of_options and arg == "--format" and index + 1 < len(args):
            format_type = str(args[index + 1])
            index += 2
            continue
        if not end_of_options and arg.startswith("--format="):
            format_type = arg.split("=", 1)[1]
            index += 1
            continue
        if not end_of_options and arg == "--max-lines" and index + 1 < len(args):
            try:
                max_lines = int(str(args[index + 1]))
            except ValueError:
                return "", "invalid --max-lines value\n", 2
            index += 2
            continue
        if not end_of_options and arg.startswith("--max-lines="):
            try:
                max_lines = int(arg.split("=", 1)[1])
            except ValueError:
                return "", "invalid --max-lines value\n", 2
            index += 1
            continue
        positional_args.append(str(arg))
        index += 1

    content = None
    source_path = None
    if payload is not None:
        content = payload.get("content")
        raw_source_path = payload.get("file") or payload.get("path")
        if isinstance(raw_source_path, str):
            source_path = raw_source_path

    if isinstance(content, str):
        raw_lines = content.splitlines(keepends=True)
        if content and not raw_lines:
            raw_lines = [content]
        if not raw_lines:
            # Audit MED: this branch (empty content, e.g. a zero-byte file) previously returned
            # exit 1 with NO stdout AND no stderr — a silent failure, unlike every other
            # early-return in this function. Populate stderr with an explanatory message.
            return "", "no content to classify (input is empty)\n", 1
        budgeted_lines, line_budget = _apply_classify_line_budget(raw_lines, max_lines)
    else:
        if len(positional_args) != 1:
            return _dispatch_cli("classify", list(args))
        source_path = positional_args[0]
        target_path = Path(source_path).expanduser()
        try:
            if not target_path.exists():
                raise FileNotFoundError(f"No such file or directory: '{source_path}'")
            if target_path.is_dir():
                raise IsADirectoryError(f"Is a directory: '{source_path}'")
            if not target_path.is_file():
                raise OSError(f"Not a regular file: '{source_path}'")
            is_gzip = str(target_path).lower().endswith(".gz")
            reader = FallbackReader(max_bytes=_CLASSIFY_MAX_DECOMPRESSED_BYTES if is_gzip else None)
            budgeted_lines, line_budget = _read_budgeted_classify_lines(
                reader.read_lines(str(target_path)),
                max_lines,
                is_gzip=is_gzip,
            )
        except (gzip.BadGzipFile, zlib.error, EOFError, OSError) as exc:
            return "", f"failed to read classify input: {exc}\n", 1
        if not budgeted_lines:
            return "", "no content to classify (input is empty)\n", 1
    results, classification_backend = _classify_lines_with_metadata(budgeted_lines)
    from tensor_grep.cli.log_typicality import score_log_typicality

    typicality = score_log_typicality(budgeted_lines)
    if format_type == "json":
        return (
            json.dumps({
                "version": JSON_OUTPUT_VERSION,
                "schema_version": JSON_OUTPUT_VERSION,
                "classification_backend": classification_backend,
                "line_budget": line_budget,
                "classifications": _enrich_classifications(
                    results,
                    budgeted_lines,
                    source_path=source_path,
                    typicality_report=typicality,
                ),
                "typicality_anomaly_count": len(typicality.anomalies),
                "typicality_anomalies": [entry.to_dict() for entry in typicality.anomalies[:20]],
            })
            + "\n",
            "",
            0,
        )

    from tensor_grep.cli.formatters.human_fmt import format_classify_human

    return (
        format_classify_human(results, budgeted_lines, line_budget, typicality_report=typicality)
        + "\n",
        "",
        0,
    )


def _dispatch_cli(command: str, args: list[str]) -> tuple[str, str, int]:
    from tensor_grep.cli.bootstrap import main_entry

    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    original_argv = sys.argv[:]
    exit_code = 0

    try:
        sys.argv = ["tg", command, *args]
        with contextlib.redirect_stdout(stdout_buffer), contextlib.redirect_stderr(stderr_buffer):
            try:
                main_entry()
            except SystemExit as exc:
                exit_code = _extract_exit_code(exc)
    finally:
        sys.argv = original_argv

    return stdout_buffer.getvalue(), stderr_buffer.getvalue(), exit_code


def _format_gpu_device_ids(device_ids: Sequence[int]) -> str:
    return "[" + ", ".join(str(device_id) for device_id in device_ids) + "]"


def _detect_available_gpu_device_ids() -> list[int]:
    from tensor_grep.core.hardware.device_detect import DeviceDetector

    detector = DeviceDetector()
    if hasattr(detector, "enumerate_device_ids"):
        return [int(device_id) for device_id in detector.enumerate_device_ids()]
    if hasattr(detector, "get_device_ids"):
        return [int(device_id) for device_id in detector.get_device_ids()]
    return []


def _gpu_device_validation_error(
    *,
    requested_ids: Sequence[int],
    available_ids: Sequence[int],
) -> str:
    requested_text = _format_gpu_device_ids(requested_ids)
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        return (
            "CUDA is unavailable for requested GPU device IDs "
            f"{requested_text}: CUDA_VISIBLE_DEVICES is empty, so no GPUs are visible to the sidecar.\n"
        )

    available_text = _format_gpu_device_ids(available_ids) if available_ids else "none"
    return (
        f"Requested GPU device IDs {requested_text} are not available to the sidecar. "
        f"Available device IDs: {available_text}.\n"
    )


def _gpu_import_error(requested_ids: Sequence[int], exc: ImportError) -> str:
    requested_text = _format_gpu_device_ids(requested_ids)
    message = (
        f"CUDA GPU backends could not be imported for requested GPU device IDs {requested_text}: "
        f"{exc}."
    )
    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        message += " CUDA_VISIBLE_DEVICES is empty, so no GPUs are visible to the sidecar."
    return message + "\n"


def _gpu_runtime_error(requested_ids: Sequence[int], exc: Exception) -> str:
    requested_text = _format_gpu_device_ids(requested_ids)
    return f"GPU search failed for requested GPU device IDs {requested_text}: {exc}\n"


def _format_only_matching_span(found: re.Match[str], config: Any) -> str:
    if config.replace_str is None:
        return found.group(0)
    if config.fixed_strings and "$" not in config.replace_str:
        return str(config.replace_str)
    from tensor_grep.cli import rg_replacement as _rg_replacement

    return _rg_replacement.expand_ripgrep_replacement(config.replace_str, found)


def _extract_only_matching_spans(match: Any, pattern: str, config: Any) -> list[Any]:
    from dataclasses import replace

    from tensor_grep.cli.rg_post_process import _regex, iter_rust_regex_matches

    compiled = _regex(pattern, config, text=match.text)
    return [
        replace(match, text=_format_only_matching_span(found, config))
        for found in iter_rust_regex_matches(
            compiled, match.text, word_regexp=bool(config.word_regexp)
        )
    ]


def _extract_multi_pattern_only_matching_spans(
    match: Any,
    search_patterns: list[str],
    combined_regex: re.Pattern[str],
    compiled_patterns: list[re.Pattern[str]],
    config: Any,
    pid: int | None,
) -> list[tuple[Any, int | None, str | None]]:
    from dataclasses import replace

    from tensor_grep.cli.rg_post_process import iter_rust_regex_matches

    extracted: list[tuple[Any, int | None, str | None]] = []
    for found in iter_rust_regex_matches(
        combined_regex, match.text, word_regexp=bool(config.word_regexp)
    ):
        span_text = _format_only_matching_span(found, config)
        out_pid: int | None = None
        out_ptext: str | None = None
        if pid is not None:
            start, end = found.span()
            for cand_idx, cand_re in enumerate(compiled_patterns):
                pm = cand_re.match(match.text, start)
                if pm is not None and pm.end() == end:
                    out_pid = cand_idx
                    out_ptext = search_patterns[cand_idx]
                    break
            if out_pid is None:
                for cand_idx, cand_re in enumerate(compiled_patterns):
                    pm = cand_re.search(match.text, start, end)
                    if pm is not None and pm.start() == start and pm.end() == end:
                        out_pid = cand_idx
                        out_ptext = search_patterns[cand_idx]
                        break
        extracted.append((replace(match, text=span_text), out_pid, out_ptext))
    return extracted


def _is_context_match(match: Any) -> bool:
    return (
        getattr(match, "citation_matched", None) is False
        or getattr(match, "rg_kind", None) == "context"
    )


def _context_window_bounds(config: Any) -> tuple[int, int]:
    raw_before = getattr(config, "before_context", None)
    raw_after = getattr(config, "after_context", None)
    raw_context = getattr(config, "context", None)
    before_lines = raw_before if raw_before is not None else (raw_context or 0)
    after_lines = raw_after if raw_after is not None else (raw_context or 0)
    return max(int(before_lines), 0), max(int(after_lines), 0)


def _optional_context_int(payload: dict[str, Any], field: str) -> int | None:
    value = payload.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(
            f"gpu_search received invalid {field} {value!r}; expected non-negative integers."
        )
    return int(value)


def _post_process_gpu_matches(
    matches: list[Any],
    search_patterns: list[str],
    config: Any,
    pattern_attribution: list[tuple[int | None, str | None]] | None = None,
    *,
    per_pattern_spans: dict[tuple[int, int], set[tuple[int, int]]] | None = None,
) -> list[tuple[Any, int | None, str | None]]:
    from tensor_grep.cli.error_handling import _combine_multi_patterns
    from tensor_grep.cli.rg_post_process import (
        _regex,
        apply_rg_submatches_to_match,
        attribute_rg_submatch_pattern,
        lookup_rg_match_submatches,
        needs_rg_span_extraction,
        post_process_matches,
    )
    from tensor_grep.core.case_semantics import effective_ignore_case, smart_case_is_exact

    if not matches:
        return []
    # For -v -o (or -v -r), ripgrep emits the full inverted lines without span extraction.
    if config.invert_match or not (config.only_matching or config.replace_str is not None):
        if pattern_attribution is None:
            return [(m, None, None) for m in matches]
        return [
            (m, None, None) if _is_context_match(m) else (m, pid, ptext)
            for m, (pid, ptext) in zip(matches, pattern_attribution, strict=True)
        ]

    needs_rg = needs_rg_span_extraction(matches, search_patterns, config)
    rg_file_cache: dict[str, dict[int, tuple[bytes, tuple[dict[str, Any], ...]]]] = {}

    if len(search_patterns) == 1:
        out_single: list[tuple[Any, int | None, str | None]] = []
        literal_replace = config.replace_str is None or (
            config.fixed_strings and "$" not in config.replace_str
        )
        for match in matches:
            if _is_context_match(match) or getattr(match, "rg_kind", None) is not None:
                out_single.append((match, None, None))
            elif needs_rg:
                match_subs = getattr(match, "submatches", None)
                if match_subs and literal_replace and "\ufffd" not in match.text:
                    for pm in apply_rg_submatches_to_match(match, match_subs, config):
                        out_single.append((pm, None, None))
                else:
                    raw_line_bytes, subs = lookup_rg_match_submatches(
                        match, search_patterns, config, rg_file_cache
                    )
                    for pm in apply_rg_submatches_to_match(
                        match, subs, config, raw_line_bytes=raw_line_bytes
                    ):
                        out_single.append((pm, None, None))
            elif config.only_matching:
                for pm in _extract_only_matching_spans(match, search_patterns[0], config):
                    out_single.append((pm, None, None))
            else:
                for pm in post_process_matches([match], search_patterns[0], config, False):
                    out_single.append((pm, None, None))
        return out_single

    import dataclasses

    combined = _combine_multi_patterns(search_patterns, fixed_strings=config.fixed_strings)
    # Resolve smart-case on the original patterns before _combine_multi_patterns introduces "(?".
    all_exact = all(smart_case_is_exact(config, pat) for pat in search_patterns)
    case_flags = {effective_ignore_case(config, pat, strict=False) for pat in search_patterns}
    if all_exact and len(case_flags) == 1:
        resolved_ignore = next(iter(case_flags))
        post_cfg = dataclasses.replace(
            config, fixed_strings=False, ignore_case=resolved_ignore, smart_case=False
        )
    elif all_exact and len(case_flags) > 1:
        post_cfg = dataclasses.replace(
            config, fixed_strings=False, ignore_case=False, smart_case=False
        )
    else:
        post_cfg = dataclasses.replace(config, fixed_strings=False)

    word_context_text = (
        "".join({ch for m in matches if not m.text.isascii() for ch in m.text})
        if post_cfg.word_regexp and not needs_rg
        else None
    )
    combined_regex = (
        _regex(combined, post_cfg, text=word_context_text)
        if (config.only_matching and not needs_rg)
        else None
    )
    compiled_patterns = (
        [
            _regex(
                _combine_multi_patterns([p], fixed_strings=config.fixed_strings),
                post_cfg,
                text=word_context_text,
            )
            for p in search_patterns
        ]
        if config.only_matching
        else None
    )
    out: list[tuple[Any, int | None, str | None]] = []
    lazy_rg_pattern_subs: dict[int, dict[int, tuple[bytes, tuple[dict[str, Any], ...]]]] = {}
    exact_span_cache: dict[tuple[int, int, int, int], bool] = {}
    resolved_per_pattern_spans = per_pattern_spans or {}
    for idx, match in enumerate(matches):
        if _is_context_match(match):
            out.append((match, None, None))
            continue
        pid, ptext = pattern_attribution[idx] if pattern_attribution is not None else (None, None)
        if getattr(match, "rg_kind", None) is not None:
            out.append((match, pid, ptext))
            continue
        if needs_rg:
            raw_line_bytes, subs = lookup_rg_match_submatches(
                match, search_patterns, config, rg_file_cache
            )
            if not config.only_matching:
                for pm in apply_rg_submatches_to_match(
                    match, subs, config, raw_line_bytes=raw_line_bytes
                ):
                    out.append((pm, pid, ptext))
            else:
                assert compiled_patterns is not None
                for sub in subs:
                    span_match = apply_rg_submatches_to_match(
                        match, [sub], config, raw_line_bytes=raw_line_bytes
                    )[0]
                    if pid is not None:
                        out_pid, out_ptext = attribute_rg_submatch_pattern(
                            match,
                            raw_line_bytes,
                            sub,
                            search_patterns,
                            compiled_patterns,
                            config,
                            per_pattern_spans=resolved_per_pattern_spans,
                            lazy_rg_pattern_subs=lazy_rg_pattern_subs,
                            exact_span_cache=exact_span_cache,
                        )
                    else:
                        out_pid, out_ptext = None, None
                    out.append((span_match, out_pid, out_ptext))
        elif combined_regex is not None and compiled_patterns is not None:
            out.extend(
                _extract_multi_pattern_only_matching_spans(
                    match,
                    search_patterns,
                    combined_regex,
                    compiled_patterns,
                    post_cfg,
                    pid,
                )
            )
        else:
            for pm in post_process_matches([match], combined, post_cfg, False):
                out.append((pm, pid, ptext))
    return out


def _record_unreadable_candidate(scanner: Any, current_file: str, exc: OSError) -> None:
    if getattr(exc, "filename", None) is None:
        exc = OSError(getattr(exc, "errno", None), str(exc), current_file)
    scanner._on_walk_error(exc)


def _candidate_within_max_filesize(
    scanner: Any, current_file: str, max_filesize_bytes: int
) -> bool:
    try:
        return Path(current_file).stat().st_size <= max_filesize_bytes
    except OSError as exc:
        _record_unreadable_candidate(scanner, current_file, exc)
        return False


def _candidate_is_searchable_text(scanner: Any, current_file: str, config: Any) -> bool:
    if config.text or config.binary:
        return True
    try:
        return not _is_binary_candidate_file(current_file)
    except OSError as exc:
        _record_unreadable_candidate(scanner, current_file, exc)
        return False


def _is_binary_candidate_file(file_path: str) -> bool:
    from tensor_grep.backends import cpu_backend

    if (
        sys.platform != "win32"
        or getattr(cpu_backend, "_native_open_search_file_handle", None) is not None
    ):
        with cpu_backend._open_search_file(Path(file_path)) as handle:
            return b"\x00" in handle.read(8192)
    with open(file_path, "rb") as handle:
        return b"\x00" in handle.read(8192)


def _collect_gpu_file_entries(
    backend: Any,
    current_file: str,
    search_patterns: list[str],
    config: Any,
    all_results: Any,
) -> tuple[list[tuple[Any, int | None, str | None]], int]:
    import dataclasses

    from tensor_grep.core.result import MatchLine, merge_runtime_routing, split_source_lines

    if len(search_patterns) == 1:
        line_cfg = dataclasses.replace(
            config,
            only_matching=False,
            replace_str=None,
            count=False,
            count_matches=False,
        )
        result = backend.search(current_file, search_patterns[0], config=line_cfg)
        merge_runtime_routing(all_results, result)
        if config.max_count is not None and config.max_count <= 0:
            return [], 0
        kept = [
            dataclasses.replace(m, rg_kind=None) if getattr(m, "rg_kind", None) == "match" else m
            for m in result.matches
        ]
        line_match_count = sum(1 for m in kept if not _is_context_match(m))
        return _post_process_gpu_matches(kept, search_patterns, config), line_match_count

    if config.invert_match:
        excluded_lines: set[int] = set()
        sub_base = dataclasses.replace(
            config,
            invert_match=False,
            max_count=None,
            context=None,
            before_context=None,
            after_context=None,
            only_matching=False,
            replace_str=None,
            count=False,
            count_matches=False,
            regexp=None,
        )
        for current_pattern in search_patterns:
            sub_cfg = dataclasses.replace(sub_base, query_pattern=current_pattern)
            result = backend.search(current_file, current_pattern, config=sub_cfg)
            merge_runtime_routing(all_results, result)
            for match in result.matches:
                if not _is_context_match(match):
                    excluded_lines.add(match.line_number)

        if config.max_count is not None and config.max_count <= 0:
            return [], 0
        with open(current_file, encoding="utf-8", errors="replace", newline="") as handle:
            file_lines = split_source_lines(handle.read())
        kept_lines: list[MatchLine] = []
        limit = config.max_count if config.max_count is not None else None
        for line_no, line_text in enumerate(file_lines, 1):
            if line_no in excluded_lines:
                continue
            kept_lines.append(
                MatchLine(
                    line_number=line_no,
                    text=line_text,
                    file=current_file,
                    citation_matched=True,
                )
            )
            if limit is not None and len(kept_lines) >= limit:
                break
        line_match_count = len(kept_lines)
        before_lines, after_lines = _context_window_bounds(config)
        if not (before_lines or after_lines) or not kept_lines:
            return [(m, None, None) for m in kept_lines], line_match_count
        kept_map = {m.line_number: m for m in kept_lines}
        allowed_context: set[int] = set()
        for m_ln in kept_map:
            start_ln = max(1, m_ln - before_lines)
            end_ln = min(len(file_lines), m_ln + after_lines)
            for c_ln in range(start_ln, end_ln + 1):
                if c_ln not in kept_map:
                    allowed_context.add(c_ln)
        ordered_invert: list[tuple[Any, int | None, str | None]] = []
        for ln in sorted(kept_map.keys() | allowed_context):
            if ln in kept_map:
                ordered_invert.append((kept_map[ln], None, None))
            else:
                ordered_invert.append((
                    MatchLine(
                        line_number=ln,
                        text=file_lines[ln - 1],
                        file=current_file,
                        citation_matched=False,
                    ),
                    None,
                    None,
                ))
        return ordered_invert, line_match_count

    sub_base = dataclasses.replace(
        config,
        max_count=None,
        only_matching=False,
        replace_str=None,
        count=False,
        count_matches=False,
        regexp=None,
    )
    match_winners: dict[int, tuple[MatchLine, int, str]] = {}
    context_rows: dict[int, MatchLine] = {}
    per_pattern_spans: dict[tuple[int, int], set[tuple[int, int]]] = {}
    for pattern_id, current_pattern in enumerate(search_patterns):
        sub_cfg = dataclasses.replace(sub_base, query_pattern=current_pattern)
        result = backend.search(current_file, current_pattern, config=sub_cfg)
        merge_runtime_routing(all_results, result)
        for match in result.matches:
            if _is_context_match(match):
                if match.line_number not in context_rows:
                    context_rows[match.line_number] = match
            else:
                normalized_match = (
                    dataclasses.replace(match, rg_kind=None)
                    if getattr(match, "rg_kind", None) == "match"
                    else match
                )
                if getattr(normalized_match, "submatches", None):
                    per_pattern_spans.setdefault(
                        (normalized_match.line_number, pattern_id), set()
                    ).update(
                        (int(sub["start"]), int(sub["end"]))
                        for sub in normalized_match.submatches or ()
                    )
                if normalized_match.line_number not in match_winners:
                    match_winners[normalized_match.line_number] = (
                        normalized_match,
                        pattern_id,
                        current_pattern,
                    )
                if normalized_match.line_number not in context_rows:
                    context_rows[normalized_match.line_number] = dataclasses.replace(
                        normalized_match, citation_matched=False
                    )

    if config.max_count is not None and config.max_count <= 0:
        return [], 0
    ordered_matches = [match_winners[line_no] for line_no in sorted(match_winners)]
    if config.max_count is not None:
        ordered_matches = ordered_matches[: config.max_count]
    line_match_count = len(ordered_matches)
    if not ordered_matches:
        return [], 0

    kept_match_map = {entry[0].line_number: entry for entry in ordered_matches}
    before_lines, after_lines = _context_window_bounds(config)
    allowed_context_lines: set[int] = set()
    if before_lines or after_lines:
        for m_ln in kept_match_map:
            start_ln = max(1, m_ln - before_lines)
            end_ln = m_ln + after_lines
            for c_ln in range(start_ln, end_ln + 1):
                if c_ln not in kept_match_map:
                    allowed_context_lines.add(c_ln)

    ordered: list[tuple[MatchLine, int | None, str | None]] = []
    for line_no in sorted(kept_match_map.keys() | (allowed_context_lines & context_rows.keys())):
        if line_no in kept_match_map:
            ordered.append(kept_match_map[line_no])
        else:
            ordered.append((context_rows[line_no], None, None))
    matches = [entry[0] for entry in ordered]
    attribution: list[tuple[int | None, str | None]] = [(entry[1], entry[2]) for entry in ordered]
    return (
        _post_process_gpu_matches(
            matches,
            search_patterns,
            config,
            attribution,
            per_pattern_spans=per_pattern_spans,
        ),
        line_match_count,
    )


def _gpu_search(payload: dict[str, Any]) -> tuple[str, str, int]:
    import dataclasses

    from tensor_grep.backends.rust_backend import RustCoreBackend
    from tensor_grep.core.case_semantics import effective_ignore_case, smart_case_is_exact
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.pipeline import ConfigurationError, Pipeline
    from tensor_grep.core.result import SearchResult
    from tensor_grep.io.directory_scanner import (
        DirectoryScanner,
        format_scanner_incompleteness,
    )

    pattern = payload.get("pattern", "")
    raw_patterns = payload.get("patterns")
    if isinstance(raw_patterns, list) and raw_patterns:
        search_patterns = [str(item) for item in raw_patterns if str(item)]
    elif pattern:
        search_patterns = [str(pattern)]
    else:
        search_patterns = []
    if not search_patterns:
        return "", "gpu_search requires at least one non-empty pattern\n", 2
    path = payload.get("path", ".")
    gpu_device_ids = payload.get("gpu_device_ids")
    if not isinstance(gpu_device_ids, list) or not gpu_device_ids:
        return "", "gpu_search requires non-empty gpu_device_ids list\n", 2

    requested_gpu_device_ids: list[int] = []
    for raw_device_id in gpu_device_ids:
        if isinstance(raw_device_id, (bool, float)):
            return (
                "",
                f"gpu_search received invalid GPU device ID {raw_device_id!r}; expected integers.\n",
                2,
            )
        try:
            device_id = int(raw_device_id)
        except (TypeError, ValueError):
            return (
                "",
                f"gpu_search received invalid GPU device ID {raw_device_id!r}; expected integers.\n",
                2,
            )
        if device_id < 0:
            return (
                "",
                f"gpu_search received invalid GPU device ID {raw_device_id!r}; device IDs must be non-negative.\n",
                2,
            )
        requested_gpu_device_ids.append(device_id)

    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        return (
            "",
            _gpu_device_validation_error(
                requested_ids=requested_gpu_device_ids,
                available_ids=[],
            ),
            2,
        )

    available_gpu_device_ids = _detect_available_gpu_device_ids()
    if any(
        device_id not in set(available_gpu_device_ids) for device_id in requested_gpu_device_ids
    ):
        return (
            "",
            _gpu_device_validation_error(
                requested_ids=requested_gpu_device_ids,
                available_ids=available_gpu_device_ids,
            ),
            2,
        )

    raw_globs = payload.get("globs")
    if raw_globs is None:
        raw_globs = payload.get("glob")
    glob_values = [str(item) for item in raw_globs] if isinstance(raw_globs, list) else None

    raw_replace = payload.get("replace")
    replace_str = str(raw_replace) if raw_replace is not None else None
    raw_max_filesize = payload.get("max_filesize")
    max_filesize = str(raw_max_filesize) if raw_max_filesize is not None else None
    raw_color = payload.get("color")
    color = str(raw_color) if raw_color is not None else "auto"

    try:
        context = _optional_context_int(payload, "context")
        before_context = _optional_context_int(payload, "before_context")
        after_context = _optional_context_int(payload, "after_context")
    except ValueError as exc:
        return "", f"{exc}\n", 2

    config = SearchConfig(
        ignore_case=bool(payload.get("ignore_case", False)),
        smart_case=bool(payload.get("smart_case", False)),
        fixed_strings=bool(payload.get("fixed_strings", False)),
        invert_match=bool(payload.get("invert_match", False)),
        count=bool(payload.get("count", False)),
        context=context,
        before_context=before_context,
        after_context=after_context,
        max_count=payload.get("max_count"),
        word_regexp=bool(payload.get("word_regexp", False)),
        no_ignore=bool(payload.get("no_ignore", False)),
        no_ignore_vcs=bool(payload.get("no_ignore_vcs", False)),
        hidden=bool(payload.get("hidden", False)),
        max_depth=payload.get("max_depth"),
        max_filesize=max_filesize,
        text=bool(payload.get("text", False)),
        glob=glob_values,
        line_number=bool(payload.get("line_number", True)),
        only_matching=bool(payload.get("only_matching", False)),
        replace_str=replace_str,
        color=color,
        gpu_device_ids=requested_gpu_device_ids,
        query_pattern=search_patterns[0],
        regexp=search_patterns if len(search_patterns) > 1 else None,
    )
    if (
        len(search_patterns) > 1
        and all(smart_case_is_exact(config, pat) for pat in search_patterns)
        and any(not effective_ignore_case(config, pat) for pat in search_patterns)
    ):
        config = dataclasses.replace(config, ignore_case=False, smart_case=False)

    try:
        if color not in ("auto", "never"):
            raise ConfigurationError(f"--color={color!r} is not supported by the GPU sidecar.")
        max_filesize_bytes: int | None = None
        if max_filesize is not None:
            if not re.fullmatch(r"\d+[KMG]?", max_filesize):
                raise ConfigurationError(
                    f"Invalid --max-filesize value {max_filesize!r} for GPU sidecar."
                )
            max_filesize_bytes = RustCoreBackend._parse_max_filesize_bytes(max_filesize)
        pipeline = Pipeline(config=config)
        backend = pipeline.get_backend()
    except ConfigurationError as exc:
        return "", f"{exc}\n", 2

    try:
        scanner = DirectoryScanner(config)
        candidate_files = list(scanner.walk(path))
        if max_filesize_bytes is not None:
            candidate_files = [
                current_file
                for current_file in candidate_files
                if _candidate_within_max_filesize(scanner, current_file, max_filesize_bytes)
            ]

        all_results = SearchResult(matches=[], total_files=0, total_matches=0)
        all_results.sidecar_used = True
        all_results.requested_gpu_device_ids = list(requested_gpu_device_ids)
        all_results.routing_backend = getattr(
            pipeline, "selected_backend_name", backend.__class__.__name__
        )
        all_results.routing_reason = getattr(pipeline, "selected_backend_reason", "unknown")
        all_results.routing_gpu_device_ids = list(
            getattr(pipeline, "selected_gpu_device_ids", []) or []
        )
        pipeline_fallback = getattr(pipeline, "fallback_reason", None)
        if isinstance(pipeline_fallback, str) and pipeline_fallback:
            all_results.fallback_reason = pipeline_fallback
        serialized_matches: list[dict[str, Any]] = []
        matched_files: set[str] = set()

        for current_file in candidate_files:
            if not _candidate_is_searchable_text(scanner, current_file, config):
                continue

            file_entries, line_match_count = _collect_gpu_file_entries(
                backend,
                current_file,
                search_patterns,
                config,
                all_results,
            )
            if line_match_count > 0:
                all_results.match_counts_by_file[current_file] = line_match_count
                matched_files.add(current_file)
            all_results.total_matches += line_match_count
            if config.count:
                continue

            for match, pid, ptext in file_entries:
                all_results.matches.append(match)
                matched_files.add(match.file)
                serialized: dict[str, Any] = {
                    "file": match.file,
                    "line_number": match.line_number,
                    "text": match.text,
                }
                if pid is not None and ptext is not None:
                    serialized["pattern_id"] = pid
                    serialized["pattern_text"] = ptext
                serialized_matches.append(serialized)
        all_results.total_files = len(matched_files)
    except ImportError as exc:
        return "", _gpu_import_error(requested_gpu_device_ids, exc), 2
    except ConfigurationError as exc:
        return "", f"{exc}\n", 2
    except re.error as exc:
        return "", f"invalid regex pattern: {exc}\n", 2
    except Exception as exc:
        return "", _gpu_runtime_error(requested_gpu_device_ids, exc), 2

    disclosure = format_scanner_incompleteness(scanner)
    if disclosure is not None and not all_results.result_incomplete:
        all_results.incomplete_reason_class, all_results.incomplete_reason = disclosure
        all_results.result_incomplete = True
    stderr_msg = (
        f"tg: {all_results.incomplete_reason or 'search results are incomplete'}\n"
        if all_results.result_incomplete
        else ""
    )
    exit_code = 2 if all_results.result_incomplete else (0 if all_results.total_matches > 0 else 1)

    if payload.get("json"):
        import json as json_mod

        from tensor_grep.cli.formatters.json_fmt import _routing_envelope

        # Reuse the canonical routing envelope so the sidecar emits the SAME routing +
        # GPU proof/unsupported contract fields as the CLI/MCP JSON path (sidecar_used,
        # gpu_evidence_status, gpu_proof, native_gpu_unavailable, not_gpu_proof_reason)
        # instead of a hand-built subset that silently drifts from docs/CONTRACTS.md.
        response = {
            **_routing_envelope(all_results),
            "total_matches": all_results.total_matches,
            "total_files": all_results.total_files,
            "matches": serialized_matches,
        }
        return json_mod.dumps(response) + "\n", stderr_msg, exit_code

    lines: list[str] = []
    if config.count:
        for file_path, count in all_results.match_counts_by_file.items():
            lines.append(f"{file_path}:{count}")
    else:
        for serialized_match in serialized_matches:
            file_name = str(serialized_match["file"])
            text = str(serialized_match["text"])
            if config.line_number:
                lines.append(f"{file_name}:{int(serialized_match['line_number'])}:{text}")
            else:
                lines.append(f"{file_name}:{text}")
    return "\n".join(lines) + "\n" if lines else "", stderr_msg, exit_code


def _git_check(root: str) -> tuple[str, str, int]:
    """Whether the native checkpoint may start git in ``root``, by the rule Python uses."""
    from tensor_grep.cli.diff_impact_git import git_executable
    from tensor_grep.cli.git_project_config import may_hold_repository

    # tg asks only when it saw metadata, so seeing none means the two looked at different folders.
    if not any(map(may_hold_repository, (Path(root), *Path(root).parents))):
        return "", f"git was not started: no repository metadata found at or above {root}\n", 1
    try:
        git = git_executable(root, "ls-files")
    except OSError as exc:  # GitRefused
        return "", f"{exc}\n", 1
    if not os.path.isfile(git):
        return "", "git was not started: Python found no git to check the project with\n", 1
    return "", "", 0


def _dispatch_request(request: dict[str, Any]) -> tuple[str, str, int]:
    command = request.get("command")
    args = request.get("args") or []
    payload = request.get("payload")

    if not isinstance(command, str) or not isinstance(args, list):
        return "", "Invalid sidecar request: expected string command and list args\n", 2

    if command == "classify":
        payload_dict = payload if isinstance(payload, dict) else None
        return _classify_payload([str(arg) for arg in args], payload_dict)

    if command == "gpu_search":
        if not isinstance(payload, dict):
            return "", "gpu_search requires a JSON payload\n", 2
        return _gpu_search(payload)

    if command == "git_check":
        return _git_check(str(args[0]))

    if command in {"run", "scan", "test", "new"}:
        return _dispatch_cli(command, [str(arg) for arg in args])

    return "", f"Unsupported sidecar command: {command}\n", 2


def _console_text(text: str) -> str:
    return text.replace("\r\n", "\n")


def main() -> int:
    pid = os.getpid()
    try:
        request = _read_request()
        stdout_text, stderr_text, exit_code = _dispatch_request(request)
    except Exception:
        stdout_text = ""
        stderr_text = traceback.format_exc()
        exit_code = 2

    response = {
        "stdout": _console_text(stdout_text),
        "stderr": _console_text(stderr_text),
        "exit_code": int(exit_code),
        "pid": pid,
    }
    sys.stdout.write(json.dumps(response))
    sys.stdout.flush()
    return 0


def _enrich_classifications_impl(
    results: list[dict[str, Any]],
    lines: list[str],
    *,
    source_path: str | None = None,
    typicality_report: Any = None,
) -> list[dict[str, Any]]:
    has_indexed = any("line_index" in result for result in results)
    if has_indexed and not all("line_index" in result for result in results):
        raise ValueError("Classification entries must either all include line_index or all omit it")
    if results and not has_indexed and len(results) != len(lines):
        raise ValueError(
            f"Classification result count ({len(results)}) does not match "
            f"input line count ({len(lines)})"
        )
    resolved_path = _resolved_source_path(source_path)
    if typicality_report is None:
        from tensor_grep.cli.log_typicality import score_log_typicality

        typicality_report = score_log_typicality(lines)
    scores = typicality_report.scores if typicality_report is not None else ()
    enriched: list[dict[str, Any]] = []
    seen_indices: set[int] = set()
    for fallback_idx, result in enumerate(results):
        item = dict(result)
        raw_idx = item.pop("line_index", fallback_idx)
        if (
            isinstance(raw_idx, bool)
            or not isinstance(raw_idx, int)
            or not (0 <= raw_idx < len(lines))
        ):
            raise ValueError(
                f"Classification line_index {raw_idx!r} out of range for {len(lines)} lines"
            )
        if raw_idx in seen_indices:
            raise ValueError(f"Classification contains duplicate line_index {raw_idx}")
        seen_indices.add(raw_idx)
        snippet = lines[raw_idx]
        item["file"] = resolved_path
        item["path"] = resolved_path
        item["line"] = raw_idx + 1
        item["snippet"] = snippet.rstrip("\r\n")
        if raw_idx < len(scores):
            item["anomaly_score"] = scores[raw_idx].anomaly_score
            item["typicality"] = scores[raw_idx].typicality
        enriched.append(item)
    return enriched


_CLASSIFY_MAX_DECOMPRESSED_BYTES = DEFAULT_MAX_DECOMPRESSED_BYTES
_CLASSIFY_PLAIN_OMITTED_COUNT_CAP = 1000


def _classify_line_budget_impl(
    total_lines: int, max_lines: int | None, *, stopped_before_eof: bool = False
) -> dict[str, Any]:
    effective_max = None if max_lines is None or max_lines <= 0 else max_lines
    emitted_lines = total_lines if effective_max is None else min(total_lines, effective_max)
    omitted_lines = max(0, total_lines - emitted_lines)
    base: dict[str, Any] = {
        "max_lines": effective_max,
        "total_lines": None if stopped_before_eof else total_lines,
        "emitted_lines": emitted_lines,
        "omitted_lines": None if stopped_before_eof else omitted_lines,
        "truncated": True if stopped_before_eof else omitted_lines > 0,
    }
    if stopped_before_eof:
        base.update({
            "total_lines_exact": False,
            "min_total_lines": total_lines,
            "min_omitted_lines": omitted_lines,
        })
    return base


def _read_budgeted_classify_lines(
    line_iter: Any,
    max_lines: int | None = DEFAULT_CLASSIFY_MAX_LINES,
    *,
    is_gzip: bool = False,
) -> tuple[list[str], dict[str, Any]]:
    """Stream classify lines without materializing unbounded input beyond *max_lines*."""
    effective_max = None if max_lines is None or max_lines <= 0 else max_lines
    kept: list[str] = []
    total_lines = 0
    streamed_bytes = 0
    omitted_cap = 1 if is_gzip else _CLASSIFY_PLAIN_OMITTED_COUNT_CAP
    stopped_before_eof = False
    for line in line_iter:
        if is_gzip:
            streamed_bytes += len(line.encode("utf-8", errors="replace"))
            if streamed_bytes > _CLASSIFY_MAX_DECOMPRESSED_BYTES:
                raise OSError(
                    f"decompressed input exceeds {_CLASSIFY_MAX_DECOMPRESSED_BYTES} bytes"
                )
        total_lines += 1
        if effective_max is None or len(kept) < effective_max:
            kept.append(line)
        if effective_max is not None and total_lines >= effective_max + omitted_cap:
            stopped_before_eof = True
            break
    return kept, _classify_line_budget(
        total_lines, max_lines, stopped_before_eof=stopped_before_eof
    )


if __name__ == "__main__":
    raise SystemExit(main())
