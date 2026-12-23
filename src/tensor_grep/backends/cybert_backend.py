import base64
import binascii
import contextlib
import gzip
import importlib.util
import logging
import math
import os
import re
import stat
import sys
import urllib.parse
import zlib
from dataclasses import replace
from typing import Any

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.core.config import SearchConfig, validate_max_count
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.io import reader_fallback as _reader_fallback

logger = logging.getLogger(__name__)

_DEFAULT_TRITON_TIMEOUT_SECONDS = 5.0
_TRITON_TIMEOUT_ENV_VAR = "TENSOR_GREP_TRITON_TIMEOUT_SECONDS"
_HF_OFFLINE_ENV_VARS = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")


def _truthy_env_value(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _huggingface_offline_status() -> dict[str, Any]:
    sources = [name for name in _HF_OFFLINE_ENV_VARS if _truthy_env_value(os.environ.get(name))]
    return {"enabled": bool(sources), "sources": sources}


def _resolve_huggingface_cache_path() -> tuple[str, str]:
    if os.environ.get("HF_HUB_CACHE"):
        return os.environ["HF_HUB_CACHE"], "HF_HUB_CACHE"
    if os.environ.get("HF_HOME"):
        return os.path.join(os.environ["HF_HOME"], "hub"), "HF_HOME"
    if os.environ.get("XDG_CACHE_HOME"):
        return os.path.join(os.environ["XDG_CACHE_HOME"], "huggingface", "hub"), "XDG_CACHE_HOME"
    return os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub"), "default"


def huggingface_cache_status() -> dict[str, Any]:
    cache_path, source = _resolve_huggingface_cache_path()
    offline = _huggingface_offline_status()
    return {
        "status": "available" if os.path.isdir(cache_path) else "missing",
        "path": cache_path,
        "source": source,
        "offline": offline,
        "local_files_only": True,
    }


def _huggingface_tokenizer_kwargs() -> dict[str, Any]:
    status = huggingface_cache_status()
    return {
        "cache_dir": status["path"],
        "local_files_only": True,
    }


def _basic_tokenize(lines: list[str]) -> dict[str, Any]:
    rows: list[list[int]] = []
    for line in lines:
        row = [max(1, ord(char) % 30522) for char in line[:128]]
        rows.append(row or [0])

    width = max((len(row) for row in rows), default=1)
    padded = [row + [0] * (width - len(row)) for row in rows]
    try:
        import numpy as np

        return {"input_ids": np.array(padded, dtype="int64")}
    except ImportError:
        return {"input_ids": padded}


def _get_triton_timeout_seconds() -> float:
    raw_timeout = os.environ.get(_TRITON_TIMEOUT_ENV_VAR)
    if raw_timeout is None:
        return _DEFAULT_TRITON_TIMEOUT_SECONDS

    try:
        parsed_timeout = float(raw_timeout)
        if math.isnan(parsed_timeout):
            logger.debug("Ignoring invalid %s=%r", _TRITON_TIMEOUT_ENV_VAR, raw_timeout)
            return _DEFAULT_TRITON_TIMEOUT_SECONDS
        # Intentionally allow float("inf") so operators can disable Triton HTTP timeouts
        # entirely, while still clamping accidental negative values to zero seconds.
        return max(parsed_timeout, 0.0)
    except ValueError:
        logger.debug("Ignoring invalid %s=%r", _TRITON_TIMEOUT_ENV_VAR, raw_timeout)
        return _DEFAULT_TRITON_TIMEOUT_SECONDS


def _module_is_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError, AttributeError):
        return module_name in sys.modules


def _has_cybert_runtime_dependencies() -> bool:
    return all(
        _module_is_available(module_name)
        for module_name in ("numpy", "transformers", "tritonclient.http")
    )


def _create_triton_http_client(url: str) -> Any:
    import tritonclient.http as httpclient

    timeout_seconds = _get_triton_timeout_seconds()

    return httpclient.InferenceServerClient(
        url=url,
        connection_timeout=timeout_seconds,
        network_timeout=timeout_seconds,
    )


def _triton_model_ready(client: Any, model_name: str) -> bool:
    try:
        if not client.is_server_live():
            return False
        if not client.is_server_ready():
            return False
        return bool(client.is_model_ready(model_name))
    except Exception:
        return False


def deobfuscate_payload(line: str) -> str:
    """
    Attempts to decode common cybersecurity obfuscation techniques (Base64, URL encoding)
    before vectorization to increase transformer confidence against payloads.
    """
    decoded = urllib.parse.unquote(line)

    # Simple heuristic to extract Base64 payloads (length > 16, valid characters)
    b64_pattern = re.compile(r"(?:[A-Za-z0-9+/]{4}){4,}(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")
    for match in b64_pattern.findall(decoded):
        try:
            b64_decoded = base64.b64decode(match).decode("utf-8")
            if all(32 <= ord(c) < 127 or c in "\r\n\t" for c in b64_decoded):
                decoded = decoded.replace(match, f" [DECODED_B64: {b64_decoded}] ")
        except (ValueError, binascii.Error):
            pass

    return decoded


def tokenize(lines: list[str]) -> dict[str, Any]:
    # Pre-process for cybersecurity telemetry context
    cleaned_lines = [deobfuscate_payload(line) for line in lines]

    # -------------------------------------------------------------
    # PHASE 3.2: GPU-Accelerated Tokenization (Zero-Copy cuDF Handoff)
    # If the environment has cuDF installed and an explicit vocab path is configured,
    # tokenize directly in VRAM using the C++ subword tokenizer instead of transferring
    # strings back to the CPU for HuggingFace Transformers.
    # -------------------------------------------------------------
    vocab_path = os.environ.get("TG_CYBERT_VOCAB_PATH", "").strip()
    if vocab_path and os.path.isfile(vocab_path):
        try:
            import cudf
            from cudf.core.subword_tokenize import subword_tokenize

            # In a fully integrated pipeline, `cleaned_lines` would already be a cuDF Series
            # But for compatibility, we map it to the GPU here.
            gpu_series = cudf.Series(cleaned_lines)

            tokens = subword_tokenize(
                gpu_series,
                vocab_path,
                max_length=128,
                stride=0,
                do_lower_case=True,
                do_truncate=True,
            )

            # Convert cuDF tensors to numpy arrays (or torch via DLPack)
            # dlpack is preferred: torch.from_dlpack(tokens.input_ids.to_dlpack())
            return {"input_ids": tokens.input_ids.values_host}
        except ImportError:
            pass
        except Exception as exc:
            logger.warning(
                "cuDF tokenization failed, falling back to transformers tokenizer: %s", exc
            )

    try:
        from transformers import AutoTokenizer
    except ImportError:
        return _basic_tokenize(cleaned_lines)

    try:
        tokenizer = AutoTokenizer.from_pretrained(  # type: ignore
            "bert-base-uncased",
            **_huggingface_tokenizer_kwargs(),
        )
        return dict(tokenizer(cleaned_lines, padding=True, truncation=True, return_tensors="np"))
    except Exception as exc:
        logger.debug(
            "transformers tokenizer unavailable; using deterministic fallback tokenizer: %s",
            exc,
        )
        return _basic_tokenize(cleaned_lines)


class CybertBackend(ComputeBackend):
    model_name = "cybert"

    def __init__(self, url: str = "localhost:8000"):
        self.url = url
        self.labels = ["info", "warn", "error"]

    def is_available(self) -> bool:
        if not _has_cybert_runtime_dependencies():
            return False

        try:
            client = _create_triton_http_client(self.url)
        except Exception:
            return False

        return _triton_model_ready(client, self.model_name)

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        _ = pattern
        if config is not None and config.max_count == 0:
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="CybertBackend",
                routing_reason="nlp_cybert",
            )
        lines = _read_cybert_lines(file_path)
        if not lines:
            return SearchResult(
                matches=[],
                total_files=0,
                total_matches=0,
                routing_backend="CybertBackend",
                routing_reason="nlp_cybert",
            )

        threshold = getattr(config, "nlp_threshold", 0.0) if config else 0.0
        classify_config = config
        if config is not None and threshold > 0.0:
            classify_config = replace(config, nlp_threshold=0.0)

        # Audit HIGH (silent-fallback): the old `try: classify() except Exception:
        # heuristic()` swallowed EVERY failure (Triton down, tokenization/inference error,
        # or an unvalidated logits-shape IndexError) into keyword-heuristic hits labeled as
        # real CyBERT output with no signal. Use classify_with_metadata so an EXPECTED
        # provider outage degrades gracefully WITH a fallback_reason we surface below, and
        # re-raise a genuinely unexpected error as BackendExecutionError (per base.py's
        # contract) so the search loop falls back to CPU visibly instead of faking success.
        try:
            classifications, classify_metadata = self.classify_with_metadata(
                lines, config=classify_config
            )
        except Exception as exc:
            raise BackendExecutionError(f"CyBERT classification failed: {exc}") from exc

        has_indexed = any("line_index" in classification for classification in classifications)
        if has_indexed and not all(
            "line_index" in classification for classification in classifications
        ):
            raise BackendExecutionError(
                "CyBERT classifications must either all include line_index or all omit it"
            )
        if classifications and not has_indexed and len(classifications) != len(lines):
            raise BackendExecutionError(
                f"CyBERT classification count ({len(classifications)}) does not match "
                f"input line count ({len(lines)})"
            )

        matches: list[MatchLine] = []
        seen_indices: set[int] = set()
        for fallback_idx, classification in enumerate(classifications):
            raw_idx = classification.get("line_index", fallback_idx)
            if (
                isinstance(raw_idx, bool)
                or not isinstance(raw_idx, int)
                or not (0 <= raw_idx < len(lines))
            ):
                raise BackendExecutionError(
                    f"CyBERT classification line_index {raw_idx!r} out of range for "
                    f"{len(lines)} input lines"
                )
            if raw_idx in seen_indices:
                raise BackendExecutionError(
                    f"CyBERT classification contains duplicate line_index {raw_idx}"
                )
            seen_indices.add(raw_idx)
            raw_confidence = classification.get("confidence", 0.0)
            if isinstance(raw_confidence, bool):
                raise BackendExecutionError(
                    f"CyBERT classification confidence must be numeric, got {raw_confidence!r}"
                )
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError) as exc:
                raise BackendExecutionError(
                    f"CyBERT classification confidence must be numeric, got {raw_confidence!r}"
                ) from exc
            if not math.isfinite(confidence):
                raise BackendExecutionError(
                    f"CyBERT classification confidence must be finite, got {confidence!r}"
                )
            if confidence < threshold:
                continue
            label = str(classification.get("label", "info"))
            line = lines[raw_idx]
            matches.append(
                MatchLine(
                    line_number=raw_idx + 1,
                    text=f"[{label} {confidence:.3f}] {line.rstrip()}" if line else line,
                    file=file_path,
                )
            )
            if (
                config is not None
                and config.max_count is not None
                and len(matches) >= config.max_count
            ):
                break

        matched_file_paths = [file_path] if matches else []
        fallback_reason: str | None = None
        routing_reason = "nlp_cybert"
        if classify_metadata.get("provider_status") != "provider":
            # Results came from the keyword heuristic, not the CyBERT model — signal the
            # engine swap so a JSON/CLI consumer never trusts these as model confidences.
            routing_reason = "nlp_cybert_heuristic_fallback"
            fallback_reason = str(
                classify_metadata.get("fallback_reason") or "CyBERT provider unavailable"
            )
        return SearchResult(
            matches=matches,
            matched_file_paths=matched_file_paths,
            match_counts_by_file={file_path: len(matches)} if matches else {},
            total_files=1 if matches else 0,
            total_matches=len(matches),
            routing_backend="CybertBackend",
            routing_reason=routing_reason,
            fallback_reason=fallback_reason,
        )

    def classify_with_metadata(
        self, lines: list[str], config: Any = None
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        return self._classify_impl(lines, config=config, raise_on_provider_error=False)

    def classify(self, lines: list[str], config: Any = None) -> list[dict[str, Any]]:
        results, _metadata = self._classify_impl(
            lines,
            config=config,
            raise_on_provider_error=True,
        )
        return results

    def _classify_impl(
        self,
        lines: list[str],
        config: Any = None,
        *,
        raise_on_provider_error: bool,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        try:
            import numpy as np
            import tritonclient.http as httpclient
        except ImportError:
            return self._heuristic_classify(lines), {
                "provider_used": "heuristic",
                "provider_status": "fallback",
                "fallback_reason": "CyBERT runtime dependencies are not installed",
            }

        try:
            client = _create_triton_http_client(self.url)
        except Exception as exc:
            logger.warning(
                "CyBERT Triton client unavailable; falling back to heuristic classifier (%s: %s)",
                type(exc).__name__,
                exc,
            )
            return self._heuristic_classify(lines), {
                "provider_used": "heuristic",
                "provider_status": "fallback",
                "fallback_reason": f"Triton client unavailable ({type(exc).__name__})",
            }
        if not _triton_model_ready(client, self.model_name):
            return self._heuristic_classify(lines), {
                "provider_used": "heuristic",
                "provider_status": "fallback",
                "fallback_reason": "Triton model is not ready",
            }
        if not lines:
            return [], {
                "provider_used": "cybert",
                "provider_status": "provider",
                "fallback_reason": None,
            }

        # Simplified simulation of triton prepare and request
        span_ctx: Any
        try:
            from opentelemetry import trace

            tracer = trace.get_tracer(__name__)
            span_ctx = tracer.start_as_current_span("cybert_tokenize")
        except ImportError:
            span_ctx = contextlib.nullcontext()

        try:
            with span_ctx:
                tokens = tokenize(lines)
        except Exception as exc:
            if not raise_on_provider_error:
                logger.warning(
                    "CyBERT tokenization failed; falling back to heuristic classifier (%s: %s)",
                    type(exc).__name__,
                    exc,
                )
                return self._heuristic_classify(lines), {
                    "provider_used": "heuristic",
                    "provider_status": "fallback",
                    "fallback_reason": f"CyBERT tokenization failed ({type(exc).__name__})",
                }
            raise RuntimeError(f"CyBERT tokenization failed: {exc}") from exc

        inputs = []

        if "input_ids" in tokens:
            inputs.append(httpclient.InferInput("input_ids", tokens["input_ids"].shape, "INT64"))
            inputs[0].set_data_from_numpy(tokens["input_ids"])

        infer_tracer: Any = None
        try:
            from opentelemetry import trace

            infer_tracer = trace.get_tracer(__name__)
        except ImportError:
            pass

        try:
            span_ctx = (
                infer_tracer.start_as_current_span("cybert_classification_inference")
                if infer_tracer is not None
                else contextlib.nullcontext()
            )
            with span_ctx:
                result = client.infer(model_name=self.model_name, inputs=inputs)
                probs = result.as_numpy("logits")
        except Exception as exc:
            if not raise_on_provider_error:
                logger.warning(
                    "CyBERT inference failed; falling back to heuristic classifier (%s: %s)",
                    type(exc).__name__,
                    exc,
                )
                return self._heuristic_classify(lines), {
                    "provider_used": "heuristic",
                    "provider_status": "fallback",
                    "fallback_reason": f"CyBERT inference failed ({type(exc).__name__})",
                }
            raise RuntimeError(f"CyBERT inference failed: {exc}") from exc

        threshold = getattr(config, "nlp_threshold", 0.0) if config else 0.0

        # Audit HIGH: `self.labels` is a fixed 3-entry list; a Triton model swapped for one
        # with a different class count made `self.labels[idx]` raise an UNCAUGHT IndexError
        # (this loop sits outside every try/except in this method). Validate the shape and
        # degrade to the heuristic (or raise, per the caller's contract) before indexing.
        n_labels = len(self.labels)
        validated_probs, validation_reason = _validate_cybert_logits(
            probs,
            expected_rows=len(lines),
            expected_labels=n_labels,
        )
        if validation_reason is not None or validated_probs is None:
            reason = validation_reason or "CyBERT model returned invalid logits"
            if not raise_on_provider_error:
                return self._heuristic_classify(lines), {
                    "provider_used": "heuristic",
                    "provider_status": "fallback",
                    "fallback_reason": reason,
                }
            raise RuntimeError(reason)

        results: list[dict[str, Any]] = []
        for row_idx, prob in enumerate(validated_probs):
            idx = int(np.argmax(prob))
            confidence = float(prob[idx])

            if confidence >= threshold and idx < n_labels:
                results.append({
                    "label": self.labels[idx],
                    "confidence": confidence,
                    "line_index": row_idx,
                })

        return results, {
            "provider_used": "cybert",
            "provider_status": "provider",
            "fallback_reason": None,
        }

    def _heuristic_classify(self, lines: list[str]) -> list[dict[str, Any]]:
        """
        Deterministic fallback used when Triton/PyTorch stack is unavailable.
        Keeps benchmark quality signals meaningful instead of labeling everything as info.
        """
        from tensor_grep.sidecar import _heuristic_classify_lines

        return _heuristic_classify_lines(lines)


def _validate_cybert_logits(
    probs: Any,
    expected_rows: int,
    expected_labels: int,
) -> tuple[Any | None, str | None]:
    if probs is None:
        return None, "CyBERT model returned None logits"

    import numpy as np

    try:
        arr = np.asarray(probs)
    except (ValueError, TypeError) as exc:
        logger.warning(
            "CyBERT logits array conversion failed (%s: %s)",
            type(exc).__name__,
            exc,
        )
        return None, f"CyBERT model returned invalid logits ({type(exc).__name__})"

    if arr.ndim != 2:
        return None, f"CyBERT model returned {arr.ndim}D logits; expected 2D array"
    if arr.shape[0] != expected_rows:
        return (
            None,
            f"CyBERT model returned {arr.shape[0]} rows for {expected_rows} input lines",
        )
    if arr.shape[1] != expected_labels:
        return (
            None,
            f"CyBERT model returned {arr.shape[1]} classes but "
            f"{expected_labels} labels are configured",
        )
    if arr.dtype == bool or not (
        np.issubdtype(arr.dtype, np.floating) or np.issubdtype(arr.dtype, np.integer)
    ):
        if arr.dtype.names is not None:
            return None, "CyBERT model returned non-real numeric logits dtype"
        return None, f"CyBERT model returned non-real numeric logits dtype {arr.dtype.name}"
    try:
        if not bool(np.all(np.isfinite(arr))):
            return None, "CyBERT model returned non-finite logits"
    except (TypeError, ValueError) as exc:
        logger.warning(
            "CyBERT logits numeric validation failed (%s: %s)",
            type(exc).__name__,
            exc,
        )
        return None, f"CyBERT model returned non-numeric logits ({type(exc).__name__})"
    return arr, None


_CYBERT_MAX_DECOMPRESSED_BYTES = _reader_fallback.DEFAULT_MAX_DECOMPRESSED_BYTES
_CYBERT_MAX_LINES = 200_000


def _read_cybert_lines(file_path: str) -> list[str]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(file_path, flags)
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise IsADirectoryError(f"Is a directory: '{file_path}'")
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"Not a regular file: '{file_path}'")
        with os.fdopen(fd, "rb") as raw_fh:
            fd = -1
            if file_path.lower().endswith(".gz"):
                with gzip.GzipFile(fileobj=raw_fh, mode="rb") as gz_fh:
                    return list(
                        _reader_fallback._iter_bounded_binary_lines(
                            gz_fh,
                            _CYBERT_MAX_DECOMPRESSED_BYTES,
                            max_lines=_CYBERT_MAX_LINES,
                        )
                    )
            return list(
                _reader_fallback._iter_bounded_binary_lines(
                    raw_fh,
                    _CYBERT_MAX_DECOMPRESSED_BYTES,
                    max_lines=_CYBERT_MAX_LINES,
                )
            )
    except PermissionError as exc:
        if os.path.isdir(file_path):
            dir_exc = IsADirectoryError(f"Is a directory: '{file_path}'")
            raise BackendExecutionError(
                f"CyBERT failed to read input '{file_path}': {dir_exc}"
            ) from dir_exc
        raise BackendExecutionError(f"CyBERT failed to read input '{file_path}': {exc}") from exc
    except (gzip.BadGzipFile, zlib.error, EOFError, OSError, ValueError) as exc:
        raise BackendExecutionError(f"CyBERT failed to read input '{file_path}': {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
