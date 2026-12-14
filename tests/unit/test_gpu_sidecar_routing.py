from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]


def _default_tg_binary() -> Path:
    return (
        ROOT_DIR
        / "rust_core"
        / "target"
        / "release"
        / ("tg.exe" if __import__("os").name == "nt" else "tg")
    )


class TestGpuSidecarRouting:
    """Contract tests for explicit --gpu-device-ids routing metadata."""

    def test_tg_search_accepts_gpu_device_ids_flag(self):
        binary = _default_tg_binary()
        if not binary.exists():
            pytest.skip(f"tg binary not found: {binary}")

        result = subprocess.run(
            [str(binary), "search", "--gpu-device-ids", "0", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0
        assert "gpu-device-ids" in result.stdout

    def test_tg_positional_accepts_gpu_device_ids_flag(self):
        binary = _default_tg_binary()
        if not binary.exists():
            pytest.skip(f"tg binary not found: {binary}")

        result = subprocess.run(
            [str(binary), "--gpu-device-ids", "0", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0

    def test_tg_gpu_device_ids_emits_explicit_routing_metadata_with_verbose(self, tmp_path: Path):
        binary = _default_tg_binary()
        if not binary.exists():
            pytest.skip(f"tg binary not found: {binary}")
        (tmp_path / "probe.log").write_text("ERROR gpu probe\n", encoding="utf-8")

        result = subprocess.run(
            [str(binary), "--gpu-device-ids", "0", "--verbose", "ERROR", str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if "routing_backend=NativeGpuBackend" in result.stderr:
            assert "gpu-device-ids-explicit-native" in result.stderr
            assert "sidecar_used=false" in result.stderr
        elif "routing_backend=NativeCpuBackend" in result.stderr:
            assert "gpu-auto-fallback-cpu" in result.stderr
            assert "native GPU unavailable" in result.stderr
            assert "falling back to native CPU search" in result.stderr
            assert "not GPU acceleration proof" in result.stderr
            assert "sidecar_used=false" in result.stderr
        else:
            assert "GpuSidecar" in result.stderr
            assert "gpu-device-ids-explicit" in result.stderr
            assert "sidecar_used=true" in result.stderr


class TestSidecarGpuSearchDispatch:
    """Contract tests for the Python sidecar gpu_search command handler."""

    def test_dispatch_request_routes_gpu_search(self):
        from tensor_grep.sidecar import _dispatch_request

        request: dict[str, Any] = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "ERROR",
                "path": ".",
                "gpu_device_ids": [0],
                "ignore_case": False,
                "fixed_strings": False,
                "invert_match": False,
                "count": False,
                "word_regexp": False,
                "no_ignore": False,
            },
        }
        _stdout, _stderr, exit_code = _dispatch_request(request)
        # On a machine without GPU, Pipeline will raise ConfigurationError.
        # The sidecar should propagate that as a non-zero exit code.
        # We just verify it didn't crash with an unhandled exception type.
        assert isinstance(exit_code, int)

    def test_dispatch_request_rejects_gpu_search_without_payload(self):
        from tensor_grep.sidecar import _dispatch_request

        request: dict[str, Any] = {
            "command": "gpu_search",
            "args": [],
            "payload": None,
        }
        _stdout, stderr, exit_code = _dispatch_request(request)
        assert exit_code == 1
        assert "requires a JSON payload" in stderr

    def test_dispatch_request_rejects_gpu_search_without_device_ids(self):
        from tensor_grep.sidecar import _dispatch_request

        request: dict[str, Any] = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "ERROR",
                "path": ".",
                "gpu_device_ids": [],
            },
        }
        _stdout, stderr, exit_code = _dispatch_request(request)
        assert exit_code == 1
        assert "non-empty gpu_device_ids" in stderr

    def test_dispatch_request_applies_globs_to_search_config(self, tmp_path, monkeypatch):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.core.result import MatchLine, SearchResult

        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "keep.txt").write_text("ERROR keep me\n", encoding="utf-8")
        (corpus_dir / "drop.md").write_text("ERROR drop me\n", encoding="utf-8")

        captured_configs: list[Any] = []

        class FakeBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                return SearchResult(
                    matches=[
                        MatchLine(
                            line_number=1,
                            text="ERROR keep me",
                            file=current_file,
                        )
                    ],
                    total_files=1,
                    total_matches=1,
                )

        class FakePipeline:
            def __init__(self, config):
                captured_configs.append(config)
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]
                self._backend = FakeBackend()

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakePipeline)

        request: dict[str, Any] = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "ERROR",
                "path": str(corpus_dir),
                "gpu_device_ids": [0],
                "globs": ["*.txt"],
                "ignore_case": False,
                "fixed_strings": False,
                "invert_match": False,
                "count": False,
                "word_regexp": False,
                "no_ignore": False,
                "json": True,
            },
        }

        stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)

        assert exit_code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_files"] == 1
        assert payload["total_matches"] == 1
        assert payload["requested_gpu_device_ids"] == [0]
        assert payload["routing_gpu_device_ids"] == [0]
        assert payload["matches"][0]["file"].endswith("keep.txt")
        assert captured_configs[0].glob == ["*.txt"]

    def test_gpu_search_json_reports_runtime_cpu_fallback_and_contract_fields(
        self, tmp_path, monkeypatch
    ):
        """Audit HIGH #1+#2: when the backend falls back to CPU at runtime, the sidecar JSON
        must report the RUNTIME routing (not the selected GPU route) and expose the GPU
        proof/unsupported contract fields (docs/CONTRACTS.md) — not a hand-built subset."""
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.core.result import MatchLine, SearchResult

        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "a.log").write_text("ERROR boom\n", encoding="utf-8")

        class CpuFallbackBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                return SearchResult(
                    matches=[MatchLine(line_number=1, text="ERROR boom", file=current_file)],
                    total_files=1,
                    total_matches=1,
                    routing_backend="NativeCpuBackend",
                    routing_reason="gpu-auto-fallback-cpu",
                )

        class FakePipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]
                self._backend = CpuFallbackBackend()

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakePipeline)

        request: dict[str, Any] = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "ERROR",
                "path": str(corpus_dir),
                "gpu_device_ids": [0],
                "ignore_case": False,
                "fixed_strings": False,
                "invert_match": False,
                "count": False,
                "word_regexp": False,
                "no_ignore": False,
                "json": True,
            },
        }

        stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)

        assert exit_code == 0, stderr
        payload = json.loads(stdout)
        # #1: runtime routing is authoritative over the selected GPU route
        assert payload["routing_backend"] == "NativeCpuBackend"
        assert payload["routing_reason"] == "gpu-auto-fallback-cpu"
        # #2: GPU proof/unsupported contract fields are present and correct
        assert payload["sidecar_used"] is True
        assert payload["gpu_evidence_status"] == "unsupported"
        assert payload["gpu_proof"] is False
        assert payload["native_gpu_unavailable"] is True
        assert payload["not_gpu_proof_reason"]
        assert payload["requested_gpu_device_ids"] == [0]

    def test_gpu_sidecar_search_discloses_scanner_truncation_and_exits_2(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.core.result import MatchLine, SearchResult

        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "a.log").write_text("ERROR keep\n", encoding="utf-8")
        sub_dir = corpus_dir / "nested"
        sub_dir.mkdir()
        (sub_dir / "b.log").write_text("ERROR drop1\n", encoding="utf-8")
        (sub_dir / "c.log").write_text("ERROR drop2\n", encoding="utf-8")

        class FakeBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                return SearchResult(
                    matches=[MatchLine(line_number=1, text="ERROR keep", file=current_file)],
                    total_files=1,
                    total_matches=1,
                    match_counts_by_file={current_file: 1},
                )

        class FakePipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]
                self._backend = FakeBackend()

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakePipeline)

        # Budget of 1 trips immediately at the root walk (0 files scanned).
        monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "1")
        for use_json in (True, False):
            request: dict[str, Any] = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "ERROR",
                    "path": str(corpus_dir),
                    "gpu_device_ids": [0],
                    "json": use_json,
                },
            }
            stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)
            assert exit_code == 2
            assert stderr.startswith("tg: ")
            assert "entry budget" in stderr.lower()
            if use_json:
                payload = json.loads(stdout)
                assert payload["result_incomplete"] is True
                assert payload["incomplete_reason_class"] == "scan_limit"
                assert "entry budget" in payload["incomplete_reason"].lower()

        # Budget of 3 scans root/a.log (1 + 1 dir + 1 file = 3) before tripping in nested/.
        monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "3")
        for use_json in (True, False):
            request = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "ERROR",
                    "path": str(corpus_dir),
                    "gpu_device_ids": [0],
                    "json": use_json,
                },
            }
            stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)
            assert exit_code == 2
            assert stderr.startswith("tg: ")
            assert "entry budget" in stderr.lower()
            if use_json:
                payload = json.loads(stdout)
                assert payload["result_incomplete"] is True
                assert payload["incomplete_reason_class"] == "scan_limit"
                assert "entry budget" in payload["incomplete_reason"].lower()
                assert payload["total_matches"] == 1
                assert payload["matches"][0]["file"].endswith("a.log")
            else:
                assert "a.log:1:ERROR keep" in stdout

    def test_gpu_sidecar_search_discloses_unreadable_path_and_exits_2(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        import os

        import tensor_grep.io.directory_scanner as ds_module
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.core.result import MatchLine, SearchResult

        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "a.log").write_text("ERROR boom\n", encoding="utf-8")

        real_walk = os.walk

        def _fake_walk(top, onerror=None, **kwargs):
            if onerror is not None:
                onerror(PermissionError(13, "Permission denied", str(corpus_dir / "denied")))
            yield from real_walk(top, onerror=onerror, **kwargs)

        class FakeBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                return SearchResult(
                    matches=[MatchLine(line_number=1, text="ERROR boom", file=current_file)],
                    total_files=1,
                    total_matches=1,
                    match_counts_by_file={current_file: 1},
                )

        class FakePipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]
                self._backend = FakeBackend()

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(ds_module.os, "walk", _fake_walk)
        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakePipeline)

        for use_json in (True, False):
            request: dict[str, Any] = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "ERROR",
                    "path": str(corpus_dir),
                    "gpu_device_ids": [0],
                    "json": use_json,
                },
            }
            stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)
            assert exit_code == 2
            assert stderr.startswith("tg: ")
            assert "unreadable" in stderr.lower()
            if use_json:
                payload = json.loads(stdout)
                assert payload["result_incomplete"] is True
                assert payload["incomplete_reason_class"] == "unreadable_path"
                assert "unreadable" in payload["incomplete_reason"].lower()
                assert payload["total_matches"] == 1
                assert payload["matches"][0]["file"].endswith("a.log")
            else:
                assert "a.log:1:ERROR boom" in stdout

    def test_gpu_sidecar_search_unreadable_path_outranks_scan_limit_when_both_fire(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        import os

        import tensor_grep.io.directory_scanner as ds_module
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.core.result import MatchLine, SearchResult

        corpus_dir = tmp_path / "corpus"
        corpus_dir.mkdir()
        (corpus_dir / "a.log").write_text("ERROR keep\n", encoding="utf-8")
        for i in range(5):
            sub_dir = corpus_dir / f"nested_{i}"
            sub_dir.mkdir()
            (sub_dir / "b.log").write_text("ERROR drop\n", encoding="utf-8")

        real_walk = os.walk

        def _fake_walk(top, onerror=None, **kwargs):
            if onerror is not None:
                onerror(PermissionError(13, "Permission denied", str(corpus_dir / "denied")))
            yield from real_walk(top, onerror=onerror, **kwargs)

        class FakeBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                return SearchResult(
                    matches=[MatchLine(line_number=1, text="ERROR keep", file=current_file)],
                    total_files=1,
                    total_matches=1,
                    match_counts_by_file={current_file: 1},
                )

        class FakePipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]
                self._backend = FakeBackend()

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(ds_module.os, "walk", _fake_walk)
        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakePipeline)
        monkeypatch.setenv("TG_DIR_SCAN_MAX_ENTRIES", "3")

        for use_json in (True, False):
            request: dict[str, Any] = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "ERROR",
                    "path": str(corpus_dir),
                    "gpu_device_ids": [0],
                    "json": use_json,
                },
            }
            stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)
            assert exit_code == 2
            assert stderr.startswith("tg: ")
            assert "unreadable" in stderr.lower()
            assert "entry budget" in stderr.lower()
            if use_json:
                payload = json.loads(stdout)
                assert payload["result_incomplete"] is True
                assert payload["incomplete_reason_class"] == "unreadable_path"
                reason_lower = payload["incomplete_reason"].lower()
                assert "unreadable" in reason_lower
                assert str(corpus_dir / "denied") in payload["incomplete_reason"]
                assert "entry budget" in reason_lower
