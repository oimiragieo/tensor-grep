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


def _gpu_search(payload: dict[str, Any]) -> tuple[str, str, int]:
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.pipeline import ConfigurationError, Pipeline
    from tensor_grep.core.result import SearchResult, merge_runtime_routing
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
        return "", "gpu_search requires at least one non-empty pattern\n", 1
    path = payload.get("path", ".")
    gpu_device_ids = payload.get("gpu_device_ids")
    if not isinstance(gpu_device_ids, list) or not gpu_device_ids:
        return "", "gpu_search requires non-empty gpu_device_ids list\n", 1

    requested_gpu_device_ids: list[int] = []
    for raw_device_id in gpu_device_ids:
        try:
            device_id = int(raw_device_id)
        except (TypeError, ValueError):
            return (
                "",
                f"gpu_search received invalid GPU device ID {raw_device_id!r}; expected integers.\n",
                1,
            )
        if device_id < 0:
            return (
                "",
                f"gpu_search received invalid GPU device ID {raw_device_id!r}; device IDs must be non-negative.\n",
                1,
            )
        requested_gpu_device_ids.append(device_id)

    if os.environ.get("CUDA_VISIBLE_DEVICES") == "":
        return (
            "",
            _gpu_device_validation_error(
                requested_ids=requested_gpu_device_ids,
                available_ids=[],
            ),
            1,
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
            1,
        )

    raw_globs = payload.get("globs")
    if raw_globs is None:
        raw_globs = payload.get("glob")
    glob_values = [str(item) for item in raw_globs] if isinstance(raw_globs, list) else None

    config = SearchConfig(
        ignore_case=bool(payload.get("ignore_case", False)),
        smart_case=bool(payload.get("smart_case", False)),
        fixed_strings=bool(payload.get("fixed_strings", False)),
        invert_match=bool(payload.get("invert_match", False)),
        count=bool(payload.get("count", False)),
        context=payload.get("context"),
        max_count=payload.get("max_count"),
        word_regexp=bool(payload.get("word_regexp", False)),
        no_ignore=bool(payload.get("no_ignore", False)),
        hidden=bool(payload.get("hidden", False)),
        max_depth=payload.get("max_depth"),
        text=bool(payload.get("text", False)),
        glob=glob_values,
        gpu_device_ids=requested_gpu_device_ids,
        query_pattern=search_patterns[0],
    )

    try:
        pipeline = Pipeline(config=config)
        backend = pipeline.get_backend()
    except ConfigurationError as exc:
        return "", f"{exc}\n", 1

    try:
        scanner = DirectoryScanner(config)
        candidate_files = list(scanner.walk(path))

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
        include_pattern_metadata = len(search_patterns) > 1
        serialized_matches: list[dict[str, Any]] = []
        matched_files: set[str] = set()

        for current_file in candidate_files:
            for pattern_id, current_pattern in enumerate(search_patterns):
                result = backend.search(current_file, current_pattern, config=config)
                merge_runtime_routing(all_results, result)
                all_results.matches.extend(result.matches)
                all_results.total_matches += result.total_matches
                for fp, count in result.match_counts_by_file.items():
                    all_results.match_counts_by_file[fp] = (
                        all_results.match_counts_by_file.get(fp, 0) + count
                    )
                for match in result.matches:
                    matched_files.add(match.file)
                    serialized: dict[str, Any] = {
                        "file": match.file,
                        "line_number": match.line_number,
                        "text": match.text,
                    }
                    if include_pattern_metadata:
                        serialized["pattern_id"] = pattern_id
                        serialized["pattern_text"] = current_pattern
                    serialized_matches.append(serialized)
        all_results.total_files = len(matched_files)
    except ImportError as exc:
        return "", _gpu_import_error(requested_gpu_device_ids, exc), 1
    except Exception as exc:
        return "", _gpu_runtime_error(requested_gpu_device_ids, exc), 1

    disclosure = format_scanner_incompleteness(scanner)
    if disclosure is not None and not all_results.result_incomplete:
        all_results.incomplete_reason_class, all_results.incomplete_reason = disclosure
        all_results.result_incomplete = True
    stderr_msg = (
        f"tg: {all_results.incomplete_reason or 'search results are incomplete'}\n"
        if all_results.result_incomplete
        else ""
    )
    exit_code = 2 if all_results.result_incomplete else 0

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
        seen_lines: set[tuple[str, int, str]] = set()
        for serialized_match in serialized_matches:
            key = (
                str(serialized_match["file"]),
                int(serialized_match["line_number"]),
                str(serialized_match["text"]),
            )
            if key in seen_lines:
                continue
            seen_lines.add(key)
            lines.append(f"{key[0]}:{key[1]}:{key[2]}")
    return "\n".join(lines) + "\n" if lines else "", stderr_msg, exit_code


def _dispatch_request(request: dict[str, Any]) -> tuple[str, str, int]:
    command = request.get("command")
    args = request.get("args") or []
    payload = request.get("payload")

    if not isinstance(command, str) or not isinstance(args, list):
        return "", "Invalid sidecar request: expected string command and list args\n", 1

    if command == "classify":
        payload_dict = payload if isinstance(payload, dict) else None
        return _classify_payload([str(arg) for arg in args], payload_dict)

    if command == "gpu_search":
        if not isinstance(payload, dict):
            return "", "gpu_search requires a JSON payload\n", 1
        return _gpu_search(payload)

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
        exit_code = 1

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
