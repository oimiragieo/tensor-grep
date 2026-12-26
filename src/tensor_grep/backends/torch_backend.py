import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from tensor_grep.backends.base import BackendExecutionError, ComputeBackend
from tensor_grep.backends.cpu_backend import _open_search_file
from tensor_grep.backends.unicode_fold import ascii_fold_exact, delegate_to_rg
from tensor_grep.core.case_semantics import effective_ignore_case
from tensor_grep.core.config import SearchConfig, validate_max_count
from tensor_grep.core.hardware.device_detect import DeviceDetector
from tensor_grep.core.result import MatchLine, SearchResult, split_source_lines
from tensor_grep.io.confined import expand_system_link

_REGEX_META = set(r".^$*+?()[]{}\|")


class TorchBackend(ComputeBackend):
    """
    CUDA fallback backend for systems without cuDF.
    Uses tensor operations for literal substring matching on GPU.
    """

    def __init__(
        self,
        device_ids: list[int] | None = None,
        chunk_sizes_mb: list[int] | None = None,
    ) -> None:
        self.device_detector = DeviceDetector()
        self.device_ids = device_ids
        self.chunk_sizes_mb = chunk_sizes_mb

    @staticmethod
    def _normalize_device_plan(
        device_ids: list[int],
        chunk_sizes_mb: list[int] | None = None,
    ) -> tuple[list[int], list[int] | None]:
        normalized_ids: list[int] = []
        normalized_chunk_sizes: list[int] = []
        index_by_device: dict[int, int] = {}

        for index, device_id in enumerate(device_ids):
            chunk_mb = None
            if chunk_sizes_mb is not None and index < len(chunk_sizes_mb):
                chunk_mb = int(chunk_sizes_mb[index])
            if device_id not in index_by_device:
                index_by_device[device_id] = len(normalized_ids)
                normalized_ids.append(device_id)
                if chunk_sizes_mb is not None:
                    normalized_chunk_sizes.append(max(0, chunk_mb or 0))
                continue
            if chunk_sizes_mb is None:
                continue
            slot = index_by_device[device_id]
            normalized_chunk_sizes[slot] = max(normalized_chunk_sizes[slot], max(0, chunk_mb or 0))

        if chunk_sizes_mb is None:
            return normalized_ids, None
        return normalized_ids, normalized_chunk_sizes

    @staticmethod
    def _build_round_robin_shards(
        numbered_lines: list[tuple[int, str]], shard_count: int
    ) -> list[list[tuple[int, str]]]:
        shards: list[list[tuple[int, str]]] = [[] for _ in range(shard_count)]
        for index, item in enumerate(numbered_lines):
            shards[index % shard_count].append(item)
        return shards

    @staticmethod
    def _build_weighted_shards(
        numbered_lines: list[tuple[int, str]], weights: list[int]
    ) -> list[list[tuple[int, str]]]:
        shard_count = len(weights)
        shards: list[list[tuple[int, str]]] = [[] for _ in range(shard_count)]
        if not numbered_lines or shard_count == 0:
            return shards

        safe_weights = [max(0, int(weight)) for weight in weights]
        total_weight = sum(safe_weights)
        if total_weight <= 0:
            return TorchBackend._build_round_robin_shards(numbered_lines, shard_count)

        total_lines = len(numbered_lines)
        targets = [(total_lines * weight) // total_weight for weight in safe_weights]
        remainder = total_lines - sum(targets)
        for slot in range(remainder):
            targets[slot % shard_count] += 1

        cursor = 0
        for slot, target in enumerate(targets):
            next_cursor = cursor + target
            shards[slot] = numbered_lines[cursor:next_cursor]
            cursor = next_cursor
        if cursor < total_lines:
            shards[-1].extend(numbered_lines[cursor:])
        return shards

    def is_available(self) -> bool:
        try:
            import importlib.util

            if not importlib.util.find_spec("torch"):
                return False
            import torch

            if not bool(getattr(torch.cuda, "is_available", lambda: False)()):
                return False
        except Exception:
            return False

        if self.device_ids:
            return True

        try:
            if hasattr(self.device_detector, "enumerate_device_ids"):
                enumerated_ids = list(self.device_detector.enumerate_device_ids())
                if enumerated_ids:
                    return True
                if not hasattr(self.device_detector, "get_device_ids"):
                    return False
            if hasattr(self.device_detector, "get_device_ids"):
                return bool(list(self.device_detector.get_device_ids()))
        except Exception:
            try:
                if hasattr(self.device_detector, "get_device_ids"):
                    return bool(list(self.device_detector.get_device_ids()))
            except Exception:
                return False

        return False

    def _contains_literal_torch(
        self, torch: Any, line: str, pattern_tensor: Any, pattern_len: int, device: Any
    ) -> bool:
        line_bytes = line.encode("utf-8", errors="replace")
        if len(line_bytes) < pattern_len:
            return False

        line_tensor = torch.tensor(list(line_bytes), dtype=torch.uint8, device=device)
        windows = line_tensor.unfold(0, pattern_len, 1)
        return bool((windows == pattern_tensor).all(dim=1).any().item())

    def _search_lines_on_device(
        self,
        *,
        torch: Any,
        numbered_lines: list[tuple[int, str]],
        query: str,
        cfg: SearchConfig,
        file_path: str,
        pattern_tensor: Any,
        pattern_len: int,
        device: Any,
    ) -> list[MatchLine]:
        matches: list[MatchLine] = []
        for line_number, line in numbered_lines:
            compare_line = line.lower() if effective_ignore_case(cfg, query) else line
            is_match = self._contains_literal_torch(
                torch=torch,
                line=compare_line,
                pattern_tensor=pattern_tensor,
                pattern_len=pattern_len,
                device=device,
            )
            if cfg.invert_match:
                is_match = not is_match
            if is_match:
                matches.append(MatchLine(line_number=line_number, text=line, file=file_path))
        return matches

    def search(
        self, file_path: str, pattern: str, config: SearchConfig | None = None
    ) -> SearchResult:
        validate_max_count(config)
        if not self.is_available():
            raise BackendExecutionError("TorchBackend requires CUDA-enabled PyTorch.")

        cfg = config or SearchConfig()

        pattern_is_regex = any(char in _REGEX_META for char in pattern)
        if pattern_is_regex and not cfg.fixed_strings:
            # Regex execution is delegated to CPU backend until a true GPU regex kernel exists.
            from tensor_grep.backends.cpu_backend import CPUBackend

            result = CPUBackend().search(file_path, pattern, cfg)
            result.routing_backend = "CPUBackend"
            result.routing_reason = "torch_regex_cpu_fallback"
            result.fallback_reason = "torch_regex_cpu_fallback"
            result.routing_gpu_device_ids = []
            result.routing_gpu_chunk_plan_mb = []
            result.routing_distributed = False
            result.routing_worker_count = 1
            return result

        follow_symlinks = bool(cfg.follow and not cfg.no_follow)
        if (
            pattern
            and cfg.max_count != 0
            and effective_ignore_case(cfg, pattern)
            and not (
                ascii_fold_exact(pattern, file_path, follow_symlinks=True)
                if follow_symlinks
                else ascii_fold_exact(pattern, file_path)
            )
        ):
            line_cfg = replace(
                cfg,
                only_matching=False,
                replace_str=None,
                count=False,
                count_matches=False,
            )
            result = delegate_to_rg(file_path, pattern, line_cfg)
            result.matches = [
                replace(match, rg_kind=None) if match.rg_kind != "context" else match
                for match in result.matches
            ]
            result.routing_reason = "torch_unicode_case_rg_fallback"
            result.fallback_reason = "torch_unicode_case_rg_fallback"
            result.routing_gpu_device_ids = []
            result.routing_gpu_chunk_plan_mb = []
            result.routing_distributed = False
            result.routing_worker_count = 1
            return result

        import torch

        if self.device_ids is not None:
            resolved_device_ids = self.device_ids
        else:
            try:
                if hasattr(self.device_detector, "enumerate_device_ids"):
                    resolved_device_ids = list(self.device_detector.enumerate_device_ids())
                elif hasattr(self.device_detector, "get_device_ids"):
                    resolved_device_ids = self.device_detector.get_device_ids()
                else:
                    resolved_device_ids = []
            except Exception:
                if hasattr(self.device_detector, "get_device_ids"):
                    resolved_device_ids = self.device_detector.get_device_ids()
                else:
                    resolved_device_ids = []
        if not resolved_device_ids:
            raise BackendExecutionError(
                "TorchBackend requires concrete CUDA device IDs for routing; "
                "detector returned no routable devices."
            )
        resolved_device_ids, normalized_chunk_sizes = self._normalize_device_plan(
            list(resolved_device_ids),
            self.chunk_sizes_mb,
        )
        # audit #10: the CUDA/tensor compute region below (device tensor allocation, file
        # read, unfold/compare kernels, and the multi-GPU thread-pool fan-out) is wrapped so a
        # native CUDA fault (OOM, device fault, driver error) or an IO/encoding fault never
        # escapes raw -- it must surface as BackendExecutionError per the Backend Fail-Closed
        # Contract (base.py) so main.py's per-file loop retries on the CPU fallback (`except
        # BackendExecutionError`) instead of an unwrapped error falling into the broad `except
        # Exception` there and re-raising uncaught.
        try:
            devices = [torch.device(f"cuda:{device_id}") for device_id in resolved_device_ids]

            matches: list[MatchLine] = []
            query = pattern.lower() if effective_ignore_case(cfg, pattern) else pattern

            pattern_bytes = query.encode("utf-8", errors="replace")
            routing_chunk_plan_mb: list[tuple[int, int]] = []
            if normalized_chunk_sizes and len(normalized_chunk_sizes) == len(resolved_device_ids):
                routing_chunk_plan_mb = list(
                    zip(resolved_device_ids, normalized_chunk_sizes, strict=False)
                )
            follow_symlinks = bool(cfg.follow and not cfg.no_follow)
            target_path = Path(file_path)
            if not pattern_bytes or cfg.max_count == 0:
                if follow_symlinks:
                    info = os.stat(target_path)
                    if not stat.S_ISREG(info.st_mode):
                        raise BackendExecutionError(
                            f"search target is not a regular file: {file_path}"
                        )
                else:
                    if target_path.is_absolute():
                        resolved = target_path
                    else:
                        anchor = Path(os.path.abspath(target_path.anchor or "."))
                        skip = 1 if target_path.anchor else 0
                        resolved = anchor.joinpath(*target_path.parts[skip:])
                    resolved = expand_system_link(resolved)
                    current = Path(resolved.anchor) if resolved.anchor else Path(".")
                    info = os.lstat(current)
                    for part in resolved.parts[1:] if resolved.anchor else resolved.parts:
                        current = current / part
                        info = os.lstat(current)
                        if stat.S_ISLNK(info.st_mode) or bool(
                            getattr(info, "st_file_attributes", 0) & 0x400
                        ):
                            raise BackendExecutionError(
                                f"refusing symbolic link search target: {current}"
                            )
                    if not stat.S_ISREG(info.st_mode):
                        raise BackendExecutionError(
                            f"search target is not a regular file: {file_path}"
                        )
                return SearchResult(
                    matches=[],
                    total_files=0,
                    total_matches=0,
                    routing_backend="TorchBackend",
                    routing_reason=(
                        "torch_multi_gpu_fanout" if len(devices) > 1 else "torch_single_gpu"
                    ),
                    routing_gpu_device_ids=list(resolved_device_ids),
                    routing_gpu_chunk_plan_mb=routing_chunk_plan_mb,
                    routing_distributed=len(devices) > 1,
                    routing_worker_count=len(devices),
                )
            with (
                _open_search_file(target_path, follow_symlinks=True)
                if follow_symlinks
                else _open_search_file(target_path)
            ) as handle:
                lines = split_source_lines(handle.read().decode("utf-8", errors="replace"))
            pattern_len = len(pattern_bytes)
            pattern_tensors = [
                torch.tensor(list(pattern_bytes), dtype=torch.uint8, device=device)
                for device in devices
            ]

            numbered_lines = list(enumerate(lines, 1))
            if len(devices) > 1:
                if normalized_chunk_sizes and len(normalized_chunk_sizes) == len(devices):
                    shards = self._build_weighted_shards(numbered_lines, normalized_chunk_sizes)
                else:
                    shards = self._build_round_robin_shards(numbered_lines, len(devices))

                with ThreadPoolExecutor(max_workers=len(devices)) as executor:
                    futures = []
                    for slot, device in enumerate(devices):
                        futures.append(
                            executor.submit(
                                self._search_lines_on_device,
                                torch=torch,
                                numbered_lines=shards[slot],
                                query=query,
                                cfg=cfg,
                                file_path=file_path,
                                pattern_tensor=pattern_tensors[slot],
                                pattern_len=pattern_len,
                                device=device,
                            )
                        )
                    for future in futures:
                        matches.extend(future.result())
                matches.sort(key=lambda item: item.line_number)
                if cfg.max_count:
                    matches = matches[: cfg.max_count]
            else:
                for line_number, line in numbered_lines:
                    is_match = self._contains_literal_torch(
                        torch=torch,
                        line=(line.lower() if effective_ignore_case(cfg, query) else line),
                        pattern_tensor=pattern_tensors[0],
                        pattern_len=pattern_len,
                        device=devices[0],
                    )
                    if cfg.invert_match:
                        is_match = not is_match

                    if is_match:
                        matches.append(
                            MatchLine(line_number=line_number, text=line, file=file_path)
                        )
                    if cfg.max_count and len(matches) >= cfg.max_count:
                        break
        except Exception as e:
            raise BackendExecutionError(f"TorchBackend compute failed: {e}") from e

        return SearchResult(
            matches=matches,
            total_files=1 if matches else 0,
            total_matches=len(matches),
            routing_backend="TorchBackend",
            routing_reason="torch_multi_gpu_fanout" if len(devices) > 1 else "torch_single_gpu",
            routing_gpu_device_ids=list(resolved_device_ids),
            routing_gpu_chunk_plan_mb=routing_chunk_plan_mb,
            routing_distributed=len(devices) > 1,
            routing_worker_count=len(devices),
        )
