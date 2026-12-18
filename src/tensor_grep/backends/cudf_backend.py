from __future__ import annotations

import dataclasses
import gc
import logging
import os
from concurrent.futures import ProcessPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.core.case_semantics import case_regex_flags
from tensor_grep.core.config import SearchConfig, validate_max_count
from tensor_grep.core.result import MatchLine, SearchResult

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


def _strip_line_ending(text: str) -> str:
    """Strip a single trailing line terminator so cuDF zero-copy line text matches
    ripgrep/CPU parity. The Rust Arrow line offsets include the delimiter byte
    (rust_core/src/mmap_arrow.rs idx+1), unlike the cudf.read_text(strip_delimiters=True)
    paths which already drop it. Idempotent on already-stripped text."""
    return text.removesuffix("\n").removesuffix("\r")


def _resolve_in_process_cuda_device_id(device_id: int) -> int:
    """Resolve a requested physical CUDA device ID to its in-process logical ordinal under
    inherited ``CUDA_VISIBLE_DEVICES``, failing closed if hidden or invalid."""
    raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    if raw is None:
        return device_id

    stripped = raw.strip()
    if not stripped or stripped.lower() == "nodevfiles":
        raise BackendExecutionError(
            f"CUDA device {device_id} is not visible under CUDA_VISIBLE_DEVICES={raw!r}"
        )

    tokens: list[str] = []
    for raw_token in raw.split(","):
        token = raw_token.strip()
        if not token:
            break
        if token.startswith("-") and token[1:].isascii() and token[1:].isdigit():
            break
        if token.lower() == "nodevfiles":
            break
        if (
            tokens
            and tokens[0].isascii()
            and tokens[0].isdigit()
            and not (token.isascii() and token.isdigit())
        ):
            break
        tokens.append(token)

    if not tokens:
        raise BackendExecutionError(
            f"CUDA device {device_id} is not visible under CUDA_VISIBLE_DEVICES={raw!r}"
        )

    if all(token.isascii() and token.isdigit() for token in tokens):
        visible_ids = [int(token) for token in tokens]
        if device_id in visible_ids:
            return visible_ids.index(device_id)
        raise BackendExecutionError(
            f"CUDA device {device_id} is not visible under CUDA_VISIBLE_DEVICES={raw!r}"
        )

    raise BackendExecutionError(
        f"CUDA device {device_id} is not visible under CUDA_VISIBLE_DEVICES={raw!r}"
    )


def _configure_cuda_worker_environment(device_id: int) -> int:
    """
    Pin CUDA visibility before importing cudf/rmm in worker subprocesses.
    After pinning a single physical device via CUDA_VISIBLE_DEVICES, CUDA exposes it
    to the worker as logical device 0.

    This function is called inside *subprocesses* spawned by ProcessPoolExecutor and
    applies on all platforms (Linux and Windows alike).

    Note: in-process cupy.cuda.Device() binding (used by CuDFBackend._device_context)
    is best-effort for single-process paths; setting CUDA_VISIBLE_DEVICES here is the
    strong multi-device guarantee for the distributed process-pool path.
    """
    os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    os.environ["CUDA_VISIBLE_DEVICES"] = str(device_id)
    return 0


def _create_process_pool(max_workers: int) -> ProcessPoolExecutor:
    if os.name == "nt":
        # Fresh child processes avoid reusing an already-imported CUDA context for a
        # different physical GPU when Windows spawn() fans out multi-device work.
        return ProcessPoolExecutor(max_workers=max_workers, max_tasks_per_child=1)
    return ProcessPoolExecutor(max_workers=max_workers)


def _process_chunk_on_device(
    device_id: int,
    file_path: str,
    offset: int,
    size: int,
    pattern: str,
    config: SearchConfig | None = None,
    *,
    configure_env: bool = True,
) -> tuple[list[MatchLine], int]:
    local_device_id = (
        _configure_cuda_worker_environment(device_id)
        if configure_env
        else _resolve_in_process_cuda_device_id(device_id)
    )

    import cudf
    import rmm

    try:
        rmm.reinitialize(devices=[local_device_id])
    except Exception as exc:
        if not configure_env:
            raise BackendExecutionError(
                f"RMM device-specific reinitialize failed for in-process device {local_device_id}: {exc}"
            ) from exc
        logger.debug(
            "RMM device-specific reinitialize failed for device %s, falling back to default: %s",
            local_device_id,
            exc,
        )
        try:
            rmm.reinitialize()
        except Exception as exc2:
            logger.warning("RMM default reinitialize failed: %s", exc2)

    series = cudf.read_text(
        file_path,
        delimiter="\n",
        byte_range=(offset, size),
        strip_delimiters=True,
    )

    flags = case_regex_flags(config, pattern)

    mask = series.str.contains(pattern, regex=True, flags=flags)

    if config and config.invert_match:
        mask = ~mask

    matched = series[mask]

    matches = []
    for idx, text in zip(matched.index.to_pandas(), matched.to_pandas(), strict=False):
        matches.append(
            MatchLine(
                line_number=int(idx) + 1,
                text=_strip_line_ending(str(text)),
                file=file_path,
                citation_matched=True,
            )
        )

    return matches, len(series)


class CuDFBackend(ComputeBackend):
    def __init__(
        self, chunk_sizes_mb: list[int] | None = None, device_ids: list[int] | None = None
    ):
        self.chunk_sizes_mb = chunk_sizes_mb or [512]
        self.device_ids = device_ids or list(range(len(self.chunk_sizes_mb)))
        # Do NOT set CUDA_VISIBLE_DEVICES here: once any CUDA context exists in the
        # parent process the env-var is a no-op.  Use _device_context() for in-process
        # GPU binding, and _configure_cuda_worker_environment() for subprocess workers.

    def _device_context(self, device_id: int | None = None, *, strict: bool = False) -> Any:
        """
        Return a cupy.cuda.Device context manager for the requested device ID (or the
        first configured device, falling back to device 0 when no device IDs are set).
        Importing cupy lazily avoids a hard dependency on CUDA.

        Note: in-process cupy.cuda.Device is best-effort for single-process paths.
        The subprocess pin via CUDA_VISIBLE_DEVICES in _configure_cuda_worker_environment
        is the strong multi-device guarantee for the distributed process-pool path.
        """
        target_device_id = (
            device_id if device_id is not None else (self.device_ids[0] if self.device_ids else 0)
        )
        logical_device_id = _resolve_in_process_cuda_device_id(target_device_id)

        try:
            import cupy
        except ImportError as exc:
            if strict:
                raise BackendExecutionError(
                    f"CuPy is required to bind CUDA device {target_device_id} in-process: {exc}"
                ) from exc
            # No cupy/CUDA in this environment (CPU-only or availability probe).
            # Non-strict availability checks degrade to a no-op rather than forcing cupy.
            import contextlib

            return contextlib.nullcontext()

        try:
            device = cupy.cuda.Device(logical_device_id)
            # Probe usability: with cupy installed but no usable GPU (e.g. a CI runner reporting
            # cudaErrorInsufficientDriver) creating the Device succeeds, but querying it raises a
            # CUDARuntimeError. Degrade to a no-op rather than crashing every search unless strict.
            _ = device.compute_capability
            return device
        except Exception as exc:
            if strict:
                raise BackendExecutionError(
                    f"CuPy device capability probe failed for device {logical_device_id}: {exc}"
                ) from exc
            logger.debug("CuPy device capability probe failed, using nullcontext: %s", exc)
            import contextlib

            return contextlib.nullcontext()

    @staticmethod
    def _read_text_series(file_path: str) -> Any:
        try:
            from tensor_grep.io.reader_cudf import CuDFReader

            return CuDFReader().read_to_gpu(file_path)
        except ImportError:
            import cudf

            return cudf.read_text(file_path, delimiter="\n", strip_delimiters=True)

    @staticmethod
    def _normalize_device_chunks(
        device_chunks_mb: list[tuple[int, int]],
    ) -> list[tuple[int, int]]:
        """
        Deduplicate device entries while preserving first-seen order.
        If a device appears multiple times, keep the largest configured chunk size.
        """
        normalized: list[tuple[int, int]] = []
        index_by_device: dict[int, int] = {}
        for device_id, chunk_mb in device_chunks_mb:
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
    def _multi_worker_routing_reason(*, worker_count: int, fallback: bool = False) -> str:
        if worker_count <= 1:
            return "cudf_single_worker_plan" if not fallback else "cudf_chunked_single_worker_plan"
        return "cudf_distributed_fanout" if not fallback else "cudf_chunked_process_pool_fallback"

    @staticmethod
    def _build_execution_plan(
        *,
        file_size: int,
        device_chunks_mb: list[tuple[int, int]],
    ) -> list[tuple[int, int, int]]:
        """
        Build a (device_id, offset, size) plan for chunked execution.
        Chunks are assigned round-robin across concrete device IDs.
        """
        if file_size <= 0 or not device_chunks_mb:
            return []

        plan: list[tuple[int, int, int]] = []
        offset = 0
        slot = 0
        while offset < file_size:
            device_id, chunk_mb = device_chunks_mb[slot % len(device_chunks_mb)]
            chunk_bytes = max(chunk_mb * 1024 * 1024, 1024 * 1024)
            size = min(chunk_bytes, file_size - offset)
            plan.append((device_id, offset, size))
            offset += size
            slot += 1
        return plan

    def is_available(self) -> bool:
        try:
            import importlib.util

            if not importlib.util.find_spec("cudf"):
                return False

            with self._device_context():
                # Attempt a physical import to catch cudaErrorInsufficientDriver on systems
                # where the library is installed but the physical GPU drivers are missing.
                import cudf

                # Actually allocate a GPU tensor to force the RMM initialization hook.
                # If the driver is missing, this will throw CUDARuntimeError.
                cudf.Series([1])
                return True
        except Exception:
            return False

    def _search_distributed(
        self,
        *,
        file_path: str,
        pattern: str,
        file_size: int,
        device_chunks_mb: list[tuple[int, int]],
        config: SearchConfig | None,
    ) -> tuple[list[MatchLine], int]:
        matches: list[MatchLine] = []
        normalized_device_chunks = self._normalize_device_chunks([
            (device_id, chunk_mb) for device_id, chunk_mb in device_chunks_mb
        ])
        execution_plan = self._build_execution_plan(
            file_size=file_size,
            device_chunks_mb=normalized_device_chunks,
        )
        if len(execution_plan) == 1:
            device_id, chunk_offset, chunk_size = execution_plan[0]
            with self._device_context(device_id=device_id, strict=True):
                single_matches, _ = _process_chunk_on_device(
                    device_id,
                    file_path,
                    chunk_offset,
                    chunk_size,
                    pattern,
                    config,
                    configure_env=False,
                )
            return sorted(single_matches, key=lambda m: m.line_number), 1

        max_workers = min(len(normalized_device_chunks), len(execution_plan))
        if max_workers <= 1:
            # Avoid process-pool startup overhead when all planned chunks map to one worker.
            cumulative_line_offset = 0
            for device_id, chunk_offset, chunk_size in execution_plan:
                with self._device_context(device_id=device_id, strict=True):
                    chunk_matches, chunk_line_count = _process_chunk_on_device(
                        device_id,
                        file_path,
                        chunk_offset,
                        chunk_size,
                        pattern,
                        config,
                        configure_env=False,
                    )
                for match in chunk_matches:
                    object.__setattr__(
                        match, "line_number", match.line_number + cumulative_line_offset
                    )
                    matches.append(match)
                cumulative_line_offset += chunk_line_count

            matches.sort(key=lambda m: m.line_number)
            return matches, 1

        with _create_process_pool(max_workers) as executor:
            futures = []
            for task_index, (device_id, chunk_offset, chunk_size) in enumerate(execution_plan):
                future = executor.submit(
                    _process_chunk_on_device,
                    device_id,
                    file_path,
                    chunk_offset,
                    chunk_size,
                    pattern,
                    config,
                )
                future._task_index = task_index  # type: ignore[attr-defined]
                futures.append(future)

            ordered_chunk_results: dict[int, tuple[list[MatchLine], int]] = {}
            for future in as_completed(futures):
                chunk_matches, chunk_line_count = future.result()
                task_index = getattr(future, "_task_index", 0)
                ordered_chunk_results[task_index] = (chunk_matches, chunk_line_count)

            cumulative_line_offset = 0
            for task_index in sorted(ordered_chunk_results):
                chunk_matches, chunk_line_count = ordered_chunk_results[task_index]
                for match in chunk_matches:
                    object.__setattr__(
                        match, "line_number", match.line_number + cumulative_line_offset
                    )
                    matches.append(match)
                cumulative_line_offset += chunk_line_count

        matches.sort(key=lambda m: m.line_number)
        return matches, max_workers

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        # H6 audit (Backend Fail-Closed Contract): CuDFBackend was the only backend with ZERO
        # BackendExecutionError raises -- a GPU OOM / driver / regex fault escaped raw, so the
        # per-file CPU-fallback retry (`except BackendExecutionError`, cli/main.py) never fired
        # and the user got an uncaught traceback instead of a visible CPU fallback. Wrap the
        # engine entry so any real failure becomes BackendExecutionError (re-raising an already
        # normalized one verbatim); the internal degrade ladder (zero-copy -> read_text ->
        # chunked -> distributed) stays untouched.
        try:
            result = self._search_uncapped(file_path, pattern, config)
        except BackendExecutionError:
            raise
        except Exception as exc:
            raise BackendExecutionError(f"CuDFBackend failed: {exc}") from exc
        return self._cap_to_max_count(result, config)

    @staticmethod
    def _cap_to_max_count(result: SearchResult, config: SearchConfig | None) -> SearchResult:
        """Honor ``--max-count``: every other backend caps to N matches, but the GPU
        paths returned ALL matches, silently inflating totals and breaking ripgrep
        parity (audit B1). Cap by line order, matching ripgrep ``-m`` (first N per file).
        """
        if config is None or config.max_count is None:
            return result
        if config.max_count == 0:
            return dataclasses.replace(result, matches=[], total_files=0, total_matches=0)
        if len(result.matches) <= config.max_count:
            return result
        kept = sorted(result.matches, key=lambda match: match.line_number)[: config.max_count]
        return dataclasses.replace(
            result, matches=kept, total_files=int(bool(kept)), total_matches=len(kept)
        )

    def _search_uncapped(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        import os

        # Routing setup does not allocate GPU memory — keep outside any device context
        # so that _search_distributed (which forks via ProcessPoolExecutor) can be called
        # without a live CUDA context in the parent process.
        file_size = os.path.getsize(file_path)
        matches: list[MatchLine] = []
        device_chunks_mb = list(zip(self.device_ids, self.chunk_sizes_mb, strict=False))
        if not device_chunks_mb:
            _fallback_device_id = self.device_ids[0] if self.device_ids else 0
            device_chunks_mb = [(_fallback_device_id, 512)]
        normalized_device_chunks = self._normalize_device_chunks(device_chunks_mb)
        routing_gpu_device_ids = [device_id for device_id, _ in normalized_device_chunks]

        total_capacity_bytes = sum(self.chunk_sizes_mb) * 1024 * 1024

        flags = case_regex_flags(config, pattern)

        if file_size <= total_capacity_bytes and len(self.chunk_sizes_mb) == 1:
            # PHASE 3: Zero-Copy ingestion via PyCapsule if tensor-grep rust core is available.
            # Scoped device context: covers only in-process cuDF allocations; no fork happens here.
            with self._device_context(strict=True):
                import cudf

                try:
                    import pyarrow as pa

                    from tensor_grep.rust_core import read_mmap_to_arrow

                    # 1. Rust memory maps the file and returns an Arrow PyCapsule
                    pycapsule = read_mmap_to_arrow(file_path)
                    zero_copy_array = pa.array(pycapsule)

                    # 2. cuDF ingests the Arrow memory directly into VRAM
                    series = cudf.Series.from_arrow(zero_copy_array)

                    if config and config.use_jit:
                        try:
                            # Attempt to use JIT compilation for complex string patterns
                            compiled_pattern = cudf.core.column.string.compile_regex_jit(
                                pattern, flags=flags
                            )
                            mask = series.str.contains(compiled_pattern, regex=True)
                        except AttributeError:
                            mask = series.str.contains(pattern, regex=True, flags=flags)
                    else:
                        mask = series.str.contains(pattern, regex=True, flags=flags)

                    if config and config.invert_match:
                        mask = ~mask
                    matched = series[mask]
                    for idx, text in zip(
                        matched.index.to_pandas(), matched.to_pandas(), strict=False
                    ):
                        matches.append(
                            MatchLine(
                                line_number=int(idx) + 1,
                                text=_strip_line_ending(str(text)),
                                file=file_path,
                                citation_matched=True,
                            )
                        )
                except ImportError:
                    # Fallback to cuDF's native text reader if the rust bridge isn't compiled
                    # or if the PyCapsule conversion fails during testing environments
                    series = self._read_text_series(file_path)
                    mask = series.str.contains(pattern, regex=True, flags=flags)
                    if config and config.invert_match:
                        mask = ~mask
                    matched = series[mask]
                    for idx, text in zip(
                        matched.index.to_pandas(), matched.to_pandas(), strict=False
                    ):
                        matches.append(
                            MatchLine(
                                line_number=int(idx) + 1,
                                text=_strip_line_ending(str(text)),
                                file=file_path,
                                citation_matched=True,
                            )
                        )
                except Exception as exc:
                    logger.warning(
                        "Zero-copy Rust bridge failed for %s, using native cudf.read_text fallback: %s",
                        file_path,
                        exc,
                    )
                    series = self._read_text_series(file_path)
                    mask = series.str.contains(pattern, regex=True, flags=flags)
                    if config and config.invert_match:
                        mask = ~mask
                    matched = series[mask]
                    for idx, text in zip(
                        matched.index.to_pandas(), matched.to_pandas(), strict=False
                    ):
                        matches.append(
                            MatchLine(
                                line_number=int(idx) + 1,
                                text=_strip_line_ending(str(text)),
                                file=file_path,
                                citation_matched=True,
                            )
                        )

            return SearchResult(
                matches=matches,
                total_files=1 if matches else 0,
                total_matches=len(matches),
                routing_backend="CuDFBackend",
                routing_reason="cudf_single_gpu_read_text",
                routing_gpu_device_ids=routing_gpu_device_ids,
                routing_gpu_chunk_plan_mb=normalized_device_chunks,
                routing_distributed=False,
                routing_worker_count=1,
            )

        else:
            # PHASE 3.1: VRAM Chunking for Large Files

            # For multi-GPU configurations, distributed fanout is the primary runtime path.
            # _search_distributed forks via ProcessPoolExecutor; run it OUTSIDE any device
            # context to avoid CUDA-fork hazards in child processes.
            if len(device_chunks_mb) > 1:
                matches, worker_count = self._search_distributed(
                    file_path=file_path,
                    pattern=pattern,
                    file_size=file_size,
                    device_chunks_mb=device_chunks_mb,
                    config=config,
                )
                return SearchResult(
                    matches=matches,
                    total_files=1 if matches else 0,
                    total_matches=len(matches),
                    routing_backend="CuDFBackend",
                    routing_reason=self._multi_worker_routing_reason(worker_count=worker_count),
                    routing_gpu_device_ids=routing_gpu_device_ids,
                    routing_gpu_chunk_plan_mb=normalized_device_chunks,
                    routing_distributed=worker_count > 1,
                    routing_worker_count=worker_count,
                )

            chunked_processing_succeeded = False
            try:
                import pyarrow as pa

                from tensor_grep.core.hardware.memory_manager import MemoryManager
                from tensor_grep.rust_core import read_mmap_to_arrow_chunked

                # Dynamically calculate VRAM chunk sizes to prevent CUDA Out-Of-Memory exceptions
                memory_manager = MemoryManager()
                # Default to 80% of free VRAM if NVML is available, otherwise fallback to configured size
                vram_budget = memory_manager.get_vram_budget_mb()

                if vram_budget > 0:
                    chunk_bytes = vram_budget * 1024 * 1024
                else:
                    chunk_bytes = self.chunk_sizes_mb[0] * 1024 * 1024

                if chunk_bytes == 0:
                    chunk_bytes = 1024 * 1024

                try:
                    from opentelemetry import trace

                    tracer = trace.get_tracer(__name__)
                    with tracer.start_as_current_span("read_mmap_to_arrow_chunked"):
                        pycapsule_chunks = read_mmap_to_arrow_chunked(file_path, chunk_bytes)
                except ImportError:
                    pycapsule_chunks = read_mmap_to_arrow_chunked(file_path, chunk_bytes)

                # Scoped device context: covers only in-process cuDF chunk allocations.
                # The fallback _search_distributed call below runs OUTSIDE this context
                # to avoid the CUDA-fork hazard.
                with self._device_context(strict=True):
                    import cudf

                    line_offset = 0
                    for capsule in pycapsule_chunks:
                        try:
                            from opentelemetry import trace

                            tracer = trace.get_tracer(__name__)
                            with tracer.start_as_current_span("cudf.Series.from_arrow"):
                                zero_copy_array = pa.array(capsule)
                                series = cudf.Series.from_arrow(zero_copy_array)

                                mask = series.str.contains(pattern, regex=True, flags=flags)
                        except ImportError:
                            zero_copy_array = pa.array(capsule)
                            series = cudf.Series.from_arrow(zero_copy_array)

                            mask = series.str.contains(pattern, regex=True, flags=flags)

                        if config and config.invert_match:
                            mask = ~mask
                        matched = series[mask]

                        chunk_lines_count = len(series)
                        for idx, text in zip(
                            matched.index.to_pandas(), matched.to_pandas(), strict=False
                        ):
                            matches.append(
                                MatchLine(
                                    line_number=int(idx) + 1 + line_offset,
                                    text=_strip_line_ending(str(text)),
                                    file=file_path,
                                    citation_matched=True,
                                )
                            )

                        line_offset += chunk_lines_count

                        # audit B6: the old bare acquire-spill-lock call was a no-op (it is a
                        # context-manager factory whose return value was discarded). Explicit
                        # del + gc actually releases Python references so cuDF/RMM can reclaim
                        # VRAM before loading the next chunk.
                        del series
                        del matched
                        del mask
                        gc.collect()

                chunked_processing_succeeded = True

            except BackendExecutionError:
                raise
            except ImportError:
                # Fallback to pure Python multi-processing CPU mapping
                logger.debug(
                    "Chunked PyArrow/cudf path unavailable for %s, falling back", file_path
                )
            except Exception as exc:
                logger.warning(
                    "Chunked PyArrow/cudf path failed for %s, falling back to process pool: %s",
                    file_path,
                    exc,
                )

            if chunked_processing_succeeded:
                matches.sort(key=lambda m: m.line_number)
                return SearchResult(
                    matches=matches,
                    total_files=1 if matches else 0,
                    total_matches=len(matches),
                    routing_backend="CuDFBackend",
                    routing_reason="cudf_chunked_zero_copy",
                    routing_gpu_device_ids=routing_gpu_device_ids,
                    routing_gpu_chunk_plan_mb=normalized_device_chunks,
                    routing_distributed=False,
                    routing_worker_count=1,
                )
            # _search_distributed forks via ProcessPoolExecutor; run OUTSIDE any device
            # context to avoid the CUDA-fork hazard.
            matches, worker_count = self._search_distributed(
                file_path=file_path,
                pattern=pattern,
                file_size=file_size,
                device_chunks_mb=device_chunks_mb,
                config=config,
            )
            return SearchResult(
                matches=matches,
                total_files=1 if matches else 0,
                total_matches=len(matches),
                routing_backend="CuDFBackend",
                routing_reason=self._multi_worker_routing_reason(
                    worker_count=worker_count, fallback=True
                ),
                routing_gpu_device_ids=routing_gpu_device_ids,
                routing_gpu_chunk_plan_mb=normalized_device_chunks,
                routing_distributed=worker_count > 1,
                routing_worker_count=worker_count,
            )
