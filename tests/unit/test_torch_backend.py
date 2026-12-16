import json
import os
import sys
import types
from typing import ClassVar
from unittest.mock import patch

import pytest

from tensor_grep.core.config import SearchConfig


class _FakeScalar:
    def __init__(self, value: bool):
        self._value = value

    def item(self):
        return self._value


class _FakeAny:
    def __init__(self, values: list[bool]):
        self._values = values

    def any(self):
        return _FakeScalar(any(self._values))


class _FakeCompare:
    def __init__(self, windows: list[list[int]], pattern: list[int]):
        self._windows = windows
        self._pattern = pattern

    def all(self, dim=1):
        return _FakeAny([window == self._pattern for window in self._windows])


class _FakeWindows:
    def __init__(self, windows: list[list[int]]):
        self._windows = windows

    def __eq__(self, other):
        return _FakeCompare(self._windows, other.data)


class _FakeTensor:
    def __init__(self, data: list[int]):
        self.data = data

    def unfold(self, dim: int, size: int, step: int):
        windows: list[list[int]] = []
        for i in range(0, max(len(self.data) - size + 1, 0), step):
            windows.append(self.data[i : i + size])
        return _FakeWindows(windows)


class _FakeTorch(types.ModuleType):
    uint8 = "uint8"

    def __init__(self):
        super().__init__("torch")
        self.device_calls: list[str] = []
        self.tensor_device_calls: list[str | None] = []

    def device(self, value: str):
        self.device_calls.append(value)
        return value

    def tensor(self, values, dtype=None, device=None):
        self.tensor_device_calls.append(device)
        return _FakeTensor(list(values))


class _FakeFuture:
    def __init__(self, result):
        self._result = result

    def result(self):
        return self._result


class _FakeExecutor:
    submitted_devices: ClassVar[list[str]] = []

    def __init__(self, *args, **kwargs):
        _ = (args, kwargs)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        _ = (exc_type, exc, tb)
        return False

    def submit(self, fn, **kwargs):
        _FakeExecutor.submitted_devices.append(str(kwargs["device"]))
        return _FakeFuture(fn(**kwargs))


def test_torch_backend_uses_gpu_literal_matching(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch.log"
    path.write_text("INFO\nERROR timeout\nWARN\n", encoding="utf-8")

    backend = TorchBackend(device_ids=[0])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": _FakeTorch()}),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 1
    assert result.matches[0].line_number == 2
    assert result.routing_backend == "TorchBackend"
    assert result.routing_reason == "torch_single_gpu"
    assert result.routing_gpu_device_ids == [0]
    assert result.routing_gpu_chunk_plan_mb == []
    assert result.routing_distributed is False
    assert result.routing_worker_count == 1


def test_torch_backend_regex_falls_back_to_cpu(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_regex.log"
    path.write_text("ERROR timeout\n", encoding="utf-8")

    backend = TorchBackend()
    with patch.object(TorchBackend, "is_available", return_value=True):
        result = backend.search(str(path), r"ERROR.*timeout", SearchConfig(fixed_strings=False))

    assert result.total_matches == 1
    assert result.routing_backend == "CPUBackend"
    assert result.routing_reason == "torch_regex_cpu_fallback"
    assert result.fallback_reason == "torch_regex_cpu_fallback"
    assert result.routing_gpu_device_ids == []
    assert result.routing_gpu_chunk_plan_mb == []
    assert result.routing_distributed is False
    assert result.routing_worker_count == 1


def test_torch_backend_should_distribute_device_selection_when_ids_provided(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_multi.log"
    path.write_text("ERROR 1\nERROR 2\nERROR 3\nERROR 4\n", encoding="utf-8")

    fake_torch = _FakeTorch()
    backend = TorchBackend(device_ids=[3, 7])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 4
    # Pattern tensor + 4 line tensors are mapped across both configured devices.
    assert "cuda:3" in fake_torch.device_calls
    assert "cuda:7" in fake_torch.device_calls
    # Last four tensor allocations correspond to per-device shard execution.
    assert fake_torch.tensor_device_calls[-4:] == ["cuda:3", "cuda:3", "cuda:7", "cuda:7"]


def test_torch_backend_should_fanout_work_to_executor_when_multi_gpu(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_fanout.log"
    path.write_text("ERROR A\nERROR B\nERROR C\nERROR D\n", encoding="utf-8")

    fake_torch = _FakeTorch()
    _FakeExecutor.submitted_devices = []
    backend = TorchBackend(device_ids=[3, 7])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
        patch("tensor_grep.backends.torch_backend.ThreadPoolExecutor", _FakeExecutor),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 4
    assert _FakeExecutor.submitted_devices == ["cuda:3", "cuda:7"]
    assert result.routing_backend == "TorchBackend"
    assert result.routing_reason == "torch_multi_gpu_fanout"
    assert result.routing_gpu_device_ids == [3, 7]
    assert result.routing_gpu_chunk_plan_mb == []
    assert result.routing_distributed is True
    assert result.routing_worker_count == 2


@pytest.mark.parametrize("device_ids,chunks", [([0], None), ([7, 3], None), ([7, 3], [3, 1])])
@pytest.mark.parametrize("limit,expected", [(0, 0), (None, 3), (1, 1), (2, 2)])
def test_torch_backend_respects_literal_match_limits(tmp_path, device_ids, chunks, limit, expected):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "limited.log"
    path.write_text("ERROR one\nINFO\nERROR two\nERROR three\n", encoding="utf-8")
    backend = TorchBackend(device_ids=device_ids, chunk_sizes_mb=chunks)
    fake_torch = _FakeTorch()
    _FakeExecutor.submitted_devices = []
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
        patch("tensor_grep.backends.torch_backend.ThreadPoolExecutor", _FakeExecutor),
        patch.object(
            backend, "_contains_literal_torch", wraps=backend._contains_literal_torch
        ) as matcher,
    ):
        result = backend.search(
            str(path), "ERROR", SearchConfig(fixed_strings=True, max_count=limit)
        )
    assert result.total_matches == expected
    assert result.total_files == int(expected > 0)
    assert [match.line_number for match in result.matches] == [1, 3, 4][:expected]
    assert result.routing_backend == "TorchBackend"
    assert result.routing_gpu_device_ids == device_ids
    assert result.routing_gpu_chunk_plan_mb == (
        list(zip(device_ids, chunks, strict=True)) if chunks else []
    )
    assert result.routing_worker_count == len(device_ids)
    assert result.routing_distributed is (len(device_ids) > 1)
    assert result.routing_reason == (
        "torch_multi_gpu_fanout" if len(device_ids) > 1 else "torch_single_gpu"
    )
    if limit == 0:
        assert fake_torch.tensor_device_calls == []
        assert _FakeExecutor.submitted_devices == []
        matcher.assert_not_called()


@pytest.mark.parametrize("failure", ["unavailable", "no-devices", "missing-file"])
def test_torch_zero_limit_keeps_validation_failures(tmp_path, failure):
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "ordinary.log"
    if failure != "missing-file":
        path.write_text("ERROR\n", encoding="utf-8")
    backend = TorchBackend(device_ids=[] if failure == "no-devices" else [0])
    expected = {
        "unavailable": "CUDA-enabled PyTorch",
        "no-devices": "concrete CUDA device IDs",
        "missing-file": "TorchBackend compute failed",
    }[failure]
    with (
        patch.object(TorchBackend, "is_available", return_value=failure != "unavailable"),
        patch.dict("sys.modules", {"torch": _FakeTorch()}),
        pytest.raises(BackendExecutionError, match=expected),
    ):
        backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True, max_count=0))


def test_torch_backend_should_prefer_enumerate_device_ids_when_available(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_enumerate.log"
    path.write_text("ERROR A\nERROR B\n", encoding="utf-8")

    fake_torch = _FakeTorch()
    backend = TorchBackend(device_ids=None)

    class _DetectorWithStableApi:
        def enumerate_device_ids(self):
            return [7, 3]

        def get_device_ids(self):
            raise AssertionError(
                "get_device_ids should not be called when enumerate_device_ids exists"
            )

    backend.device_detector = _DetectorWithStableApi()
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 2
    assert "cuda:7" in fake_torch.device_calls
    assert "cuda:3" in fake_torch.device_calls


def test_torch_backend_should_weight_multi_gpu_shards_by_chunk_plan(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_weighted.log"
    path.write_text("ERROR 1\nERROR 2\nERROR 3\nERROR 4\n", encoding="utf-8")

    fake_torch = _FakeTorch()
    backend = TorchBackend(device_ids=[3, 7], chunk_sizes_mb=[3, 1])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
        patch("tensor_grep.backends.torch_backend.ThreadPoolExecutor", _FakeExecutor),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 4
    # Weighted shards (3:1) route 3 lines to cuda:3 and 1 line to cuda:7.
    assert fake_torch.tensor_device_calls[-4:] == ["cuda:3", "cuda:3", "cuda:3", "cuda:7"]
    assert result.routing_backend == "TorchBackend"
    assert result.routing_reason == "torch_multi_gpu_fanout"
    assert result.routing_gpu_device_ids == [3, 7]
    assert result.routing_gpu_chunk_plan_mb == [(3, 3), (7, 1)]
    assert result.routing_distributed is True
    assert result.routing_worker_count == 2


def test_torch_backend_should_deduplicate_duplicate_device_ids_before_fanout(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_duplicate_device_ids.log"
    path.write_text("ERROR A\nERROR B\nERROR C\n", encoding="utf-8")

    fake_torch = _FakeTorch()
    _FakeExecutor.submitted_devices = []
    backend = TorchBackend(device_ids=[3, 3], chunk_sizes_mb=[1, 4])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
        patch("tensor_grep.backends.torch_backend.ThreadPoolExecutor", _FakeExecutor),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 3
    assert _FakeExecutor.submitted_devices == []
    assert result.routing_reason == "torch_single_gpu"
    assert result.routing_gpu_device_ids == [3]
    assert result.routing_gpu_chunk_plan_mb == [(3, 4)]
    assert result.routing_distributed is False
    assert result.routing_worker_count == 1


def test_torch_backend_is_available_should_skip_detector_probe_when_device_ids_provided():
    from tensor_grep.backends.torch_backend import TorchBackend

    class _DetectorProbeGuard:
        def get_device_count(self):
            raise AssertionError("detector probe should not run when explicit device ids are set")

    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)

    backend = TorchBackend(device_ids=[7, 3])
    backend.device_detector = _DetectorProbeGuard()

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        assert backend.is_available() is True


def test_torch_backend_is_available_should_prefer_enumerated_device_ids():
    from tensor_grep.backends.torch_backend import TorchBackend

    class _DetectorWithStableIds:
        def enumerate_device_ids(self):
            return [7, 3]

        def get_device_count(self):
            raise AssertionError(
                "get_device_count should not be used when enumerate_device_ids is available"
            )

    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)

    backend = TorchBackend(device_ids=None)
    backend.device_detector = _DetectorWithStableIds()

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        assert backend.is_available() is True


def test_torch_backend_is_available_should_return_false_when_enumerated_ids_empty():
    from tensor_grep.backends.torch_backend import TorchBackend

    class _DetectorWithNoRoutableIds:
        def enumerate_device_ids(self):
            return []

        def get_device_count(self):
            raise AssertionError(
                "count probing should not run when enumerate_device_ids resolves the route set"
            )

    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)

    backend = TorchBackend(device_ids=None)
    backend.device_detector = _DetectorWithNoRoutableIds()

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        assert backend.is_available() is False


def test_torch_backend_is_available_should_fallback_to_get_device_ids_when_enumeration_raises():
    from tensor_grep.backends.torch_backend import TorchBackend

    class _DetectorWithEnumerationFailure:
        def enumerate_device_ids(self):
            raise RuntimeError("enumeration failed")

        def get_device_ids(self):
            return [5, 2]

        def get_device_count(self):
            raise AssertionError(
                "raw count probing should not run when get_device_ids can recover the route set"
            )

    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)

    backend = TorchBackend(device_ids=None)
    backend.device_detector = _DetectorWithEnumerationFailure()

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        assert backend.is_available() is True


def test_torch_backend_is_available_should_return_false_without_concrete_device_ids():
    from tensor_grep.backends.torch_backend import TorchBackend

    class _CountOnlyDetector:
        def get_device_count(self):
            return 2

    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)

    backend = TorchBackend(device_ids=None)
    backend.device_detector = _CountOnlyDetector()

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        assert backend.is_available() is False


def test_torch_backend_search_should_fail_without_concrete_device_ids(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_no_ids.log"
    path.write_text("ERROR A\n", encoding="utf-8")

    class _CountOnlyDetector:
        def get_device_count(self):
            return 2

    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)

    backend = TorchBackend(device_ids=None)
    backend.device_detector = _CountOnlyDetector()

    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        try:
            backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))
        except RuntimeError as exc:
            assert "concrete CUDA device IDs" in str(exc)
        else:
            raise AssertionError(
                "search should fail when no concrete CUDA device IDs are available"
            )


def test_torch_backend_search_should_fallback_to_get_device_ids_when_enumeration_raises(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_enumeration_fallback.log"
    path.write_text("ERROR A\nERROR B\n", encoding="utf-8")

    class _DetectorWithEnumerationFailure:
        def enumerate_device_ids(self):
            raise RuntimeError("enumeration failed")

        def get_device_ids(self):
            return [5, 2]

    fake_torch = _FakeTorch()
    backend = TorchBackend(device_ids=None)
    backend.device_detector = _DetectorWithEnumerationFailure()

    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        result = backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))

    assert result.total_matches == 2
    assert result.routing_gpu_device_ids == [5, 2]
    assert "cuda:5" in fake_torch.device_calls
    assert "cuda:2" in fake_torch.device_calls


def test_torch_backend_unavailable_raises_backend_execution_error(tmp_path):
    """audit #79: search() previously raised a bare RuntimeError when CUDA/PyTorch is
    unavailable. It must raise BackendExecutionError so a caller's `except
    BackendExecutionError` handler (main.py's per-file CPU-fallback retry) catches it
    instead of the search crashing with an uncaught traceback."""
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_unavailable.log"
    path.write_text("ERROR A\n", encoding="utf-8")

    backend = TorchBackend()
    with patch.object(TorchBackend, "is_available", return_value=False):
        with pytest.raises(BackendExecutionError):
            backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))


def test_torch_backend_no_concrete_device_ids_raises_backend_execution_error(tmp_path):
    """audit #79: the 'no routable devices' guard also raised a bare RuntimeError."""
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_no_ids.log"
    path.write_text("ERROR A\n", encoding="utf-8")

    class _CountOnlyDetector:
        def get_device_count(self):
            return 2

    fake_torch = _FakeTorch()
    backend = TorchBackend(device_ids=None)
    backend.device_detector = _CountOnlyDetector()

    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        with pytest.raises(BackendExecutionError, match="concrete CUDA device IDs"):
            backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))


class _FailingTensorTorch(types.ModuleType):
    """A fake ``torch`` module whose tensor allocation raises, simulating a native
    CUDA/tensor compute fault (e.g. a CUDA-OOM or device fault) inside the compute
    region."""

    uint8 = "uint8"

    def __init__(self):
        super().__init__("torch")

    def device(self, value: str):
        return value

    def tensor(self, values, dtype=None, device=None):
        raise RuntimeError("CUDA error: out of memory")


def test_torch_backend_compute_fault_raises_backend_execution_error(tmp_path):
    """audit #10: the CUDA compute region (device tensor allocation, unfold/compare
    kernels, multi-GPU fan-out) previously had no try/except, so a native CUDA/tensor
    fault escaped raw. It must surface as BackendExecutionError per the Backend
    Fail-Closed Contract (base.py), caught by `except BackendExecutionError` (not just a
    bare `except RuntimeError` that happens to also match), so main.py's per-file loop
    retries on the CPU fallback instead of the search crashing outright."""
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_fault.log"
    path.write_text("ERROR A\n", encoding="utf-8")

    backend = TorchBackend(device_ids=[0])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": _FailingTensorTorch()}),
    ):
        try:
            backend.search(str(path), "ERROR", SearchConfig(fixed_strings=True))
        except BackendExecutionError as exc:
            assert isinstance(exc, RuntimeError)  # broader `except RuntimeError` still works
            assert "CUDA error" in str(exc)
        else:
            pytest.fail("expected BackendExecutionError")


def test_torch_backend_empty_pattern_should_preserve_routing_metadata(tmp_path):
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "torch_empty_pattern.log"
    path.write_text("ERROR A\n", encoding="utf-8")

    fake_torch = _FakeTorch()
    backend = TorchBackend(device_ids=[7, 3], chunk_sizes_mb=[3, 1])

    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": fake_torch}),
    ):
        result = backend.search(str(path), "", SearchConfig(fixed_strings=True))

    assert result.total_matches == 0
    assert result.routing_backend == "TorchBackend"
    assert result.routing_reason == "torch_multi_gpu_fanout"
    assert result.routing_gpu_device_ids == [7, 3]
    assert result.routing_gpu_chunk_plan_mb == [(7, 3), (3, 1)]
    assert result.routing_distributed is True
    assert result.routing_worker_count == 2


@pytest.mark.parametrize("limit,expected,exit_code", [(0, 0, 1), (2, 2, 0)])
def test_python_bootstrap_torch_literal_limit(
    tmp_path, monkeypatch, capsys, limit, expected, exit_code
):
    from tensor_grep.backends.torch_backend import TorchBackend
    from tensor_grep.cli import bootstrap

    path = tmp_path / "bootstrap.log"
    path.write_text("ERROR one\nERROR two\nERROR three\n", encoding="utf-8")
    fake_torch = _FakeTorch()
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: True)
    clean_env = {key: value for key, value in os.environ.items() if not key.startswith("TG_")}
    clean_env["TG_REEXEC_GUARD"] = "1"
    observed = []
    original_search = TorchBackend.search

    def search(self, file_path, pattern, config=None):
        observed.append((file_path, pattern, config.max_count, self.device_ids))
        return original_search(self, file_path, pattern, config)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "tg",
            "search",
            "ERROR",
            str(path),
            "--gpu-device-ids",
            "0",
            "--max-count",
            str(limit),
            "--json",
        ],
    )
    with (
        patch.dict(os.environ, clean_env, clear=True),
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch("tensor_grep.core.pipeline.RipgrepBackend.is_available", return_value=False),
        patch("tensor_grep.core.pipeline.RustCoreBackend.is_available", return_value=False),
        patch("tensor_grep.core.pipeline.CuDFBackend.is_available", return_value=False),
        patch("tensor_grep.core.pipeline.StringZillaBackend.is_available", return_value=False),
        patch(
            "tensor_grep.core.hardware.device_detect.DeviceDetector.enumerate_device_ids",
            return_value=[0],
        ),
        patch(
            "tensor_grep.core.hardware.memory_manager.MemoryManager.get_device_chunk_plan_mb",
            return_value=[(0, 1)],
        ),
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.object(TorchBackend, "search", search),
    ):
        try:
            bootstrap.main_entry()
        except SystemExit as error:
            actual_exit = error.code
        else:
            actual_exit = 0
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert observed == [(str(path), "ERROR", limit, [0])]
    assert payload["routing_backend"] == "TorchBackend"
    assert payload["total_matches"] == expected
    assert len(payload["matches"]) == expected
    assert payload["total_files"] == int(expected > 0)
    assert payload.get("fallback_reason") is None
    assert not payload.get("result_incomplete", False)
    assert actual_exit == exit_code, output.err


def test_torch_backend_preserves_line_numbers_across_unicode_separators_and_crlf(tmp_path):
    from tensor_grep.backends.cpu_backend import CPUBackend
    from tensor_grep.backends.torch_backend import TorchBackend

    path = tmp_path / "unicode_and_crlf.log"
    raw_text = "before\u2028needle\r\nmid\u2029needle\rinside\ntail needle"
    path.write_bytes(raw_text.encode("utf-8"))

    cfg = SearchConfig(fixed_strings=True)
    cpu_result = CPUBackend().search(str(path), "needle", cfg)

    backend = TorchBackend(device_ids=[0])
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.dict("sys.modules", {"torch": _FakeTorch()}),
    ):
        torch_result = backend.search(str(path), "needle", cfg)

    expected_matches = [
        (1, "before\u2028needle\r"),
        (2, "mid\u2029needle\rinside"),
        (3, "tail needle"),
    ]
    assert [(m.line_number, m.text) for m in cpu_result.matches] == expected_matches
    assert [(m.line_number, m.text) for m in torch_result.matches] == expected_matches
    assert [(m.line_number, m.text) for m in torch_result.matches] == [
        (m.line_number, m.text) for m in cpu_result.matches
    ]


def test_c6_19_torch_unicode_case_insensitive_delegates_to_rg_or_fails_closed(tmp_path):
    from tensor_grep.backends.base import BackendExecutionError
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.backends.torch_backend import TorchBackend

    sigma_file = tmp_path / "sigma.txt"
    sigma_file.write_text("\u03c2\n", encoding="utf-8", newline="\n")

    long_s_file = tmp_path / "long_s.txt"
    long_s_file.write_text("\u017f\n", encoding="utf-8", newline="\n")

    ascii_file = tmp_path / "ascii.txt"
    ascii_file.write_text("ERROR one\n", encoding="utf-8", newline="\n")

    backend = TorchBackend(device_ids=[0])
    cfg_sigma = SearchConfig(fixed_strings=True, ignore_case=True)

    # Negative control: non-ASCII case-insensitive search without rg must fail closed.
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.object(RipgrepBackend, "is_available", return_value=False),
        patch.dict("sys.modules", {"torch": _FakeTorch()}),
    ):
        with pytest.raises(BackendExecutionError):
            backend.search(str(sigma_file), "\u03c3", cfg_sigma)
        with pytest.raises(BackendExecutionError):
            backend.search(str(long_s_file), "s", cfg_sigma)

    # Positive control (pure ASCII pattern + pure ASCII file) stays on TorchBackend without rg.
    with (
        patch.object(TorchBackend, "is_available", return_value=True),
        patch.object(RipgrepBackend, "search", side_effect=AssertionError("must not use rg")),
        patch.dict("sys.modules", {"torch": _FakeTorch()}),
    ):
        ascii_result = backend.search(
            str(ascii_file), "error", SearchConfig(fixed_strings=True, ignore_case=True)
        )
    assert ascii_result.total_matches == 1
    assert ascii_result.routing_backend == "TorchBackend"
    assert ascii_result.routing_reason == "torch_single_gpu"
    assert ascii_result.fallback_reason is None

    # Disclosed rg delegation when rg is available.
    if RipgrepBackend().is_available():
        with (
            patch.object(TorchBackend, "is_available", return_value=True),
            patch.dict("sys.modules", {"torch": _FakeTorch()}),
        ):
            sigma_result = backend.search(str(sigma_file), "\u03c3", cfg_sigma)
            long_s_result = backend.search(str(long_s_file), "s", cfg_sigma)

        assert sigma_result.total_matches == 1
        assert sigma_result.matches[0].text == "\u03c2"
        assert sigma_result.routing_backend == "RipgrepBackend"
        assert sigma_result.routing_reason == "torch_unicode_case_rg_fallback"
        assert sigma_result.fallback_reason == "torch_unicode_case_rg_fallback"
        assert sigma_result.routing_gpu_device_ids == []
        assert sigma_result.routing_gpu_chunk_plan_mb == []
        assert sigma_result.routing_distributed is False
        assert sigma_result.routing_worker_count == 1

        assert long_s_result.total_matches == 1
        assert long_s_result.matches[0].text == "\u017f"
        assert long_s_result.fallback_reason == "torch_unicode_case_rg_fallback"

        # Line-level contract: -o/-r flags on direct TorchBackend.search still yield full lines with rg_kind=None.
        multi_sigma = tmp_path / "multi_sigma.txt"
        multi_sigma.write_text("\u03c2 \u03c2\n", encoding="utf-8", newline="\n")
        with (
            patch.object(TorchBackend, "is_available", return_value=True),
            patch.dict("sys.modules", {"torch": _FakeTorch()}),
        ):
            line_result = backend.search(
                str(multi_sigma),
                "\u03c3",
                SearchConfig(
                    fixed_strings=True,
                    ignore_case=True,
                    only_matching=True,
                    replace_str="R",
                ),
            )
        assert line_result.total_matches == 1
        assert len(line_result.matches) == 1
        assert line_result.matches[0].text == "\u03c2 \u03c2"
        assert line_result.matches[0].rg_kind is None
        assert line_result.fallback_reason == "torch_unicode_case_rg_fallback"
