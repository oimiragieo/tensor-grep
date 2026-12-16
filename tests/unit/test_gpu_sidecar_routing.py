from __future__ import annotations

import json
import subprocess
import sys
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
        assert exit_code == 2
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
        assert exit_code == 2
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


class TestSidecarC5SemanticsRegressions:
    """TDD regressions for C5-F14..C5-F17."""

    @staticmethod
    def _patch_cpu_pipeline(monkeypatch):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.backends.cpu_backend import CPUBackend

        class FakeCpuPipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]
                self._backend = CPUBackend()

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakeCpuPipeline)
        return sidecar_mod

    def test_c5_f14_multi_pattern_union_dedupes_matches_and_counts(self, tmp_path, monkeypatch):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        readme = tmp_path / "README.md"
        readme.write_text("intro\n# tensor-grep\noutro\n", encoding="utf-8", newline="\n")

        request = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["^# tensor", "^# tensor-grep"],
                "path": str(readme),
                "gpu_device_ids": [0],
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)
        assert exit_code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 1
        assert payload["total_files"] == 1
        assert len(payload["matches"]) == 1
        assert payload["matches"][0]["line_number"] == 2
        assert payload["matches"][0]["text"] == "# tensor-grep"
        assert payload["matches"][0]["pattern_id"] == 0
        assert payload["matches"][0]["pattern_text"] == "^# tensor"

    def test_c5_f14_multi_pattern_invert_match_excludes_any_hit_and_omits_pattern_attr(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        readme = tmp_path / "README.md"
        readme.write_text("keep one\n# tensor-grep\nkeep two\n", encoding="utf-8", newline="\n")

        request = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["^# tensor", "^NeverHitZZ$"],
                "path": str(readme),
                "gpu_device_ids": [0],
                "invert_match": True,
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(request)
        assert exit_code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 2
        assert [m["line_number"] for m in payload["matches"]] == [1, 3]
        assert [m["text"] for m in payload["matches"]] == ["keep one", "keep two"]
        for match in payload["matches"]:
            assert "pattern_id" not in match
            assert "pattern_text" not in match

    def test_c5_f14_multi_pattern_max_count_and_smart_case(self, tmp_path, monkeypatch):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "sample.txt"
        sample.write_text("alpha\nbeta\nALPHA\n", encoding="utf-8", newline="\n")

        max_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "max_count": 1,
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(max_req)
        assert exit_code == 0, stderr
        max_payload = json.loads(stdout)
        assert max_payload["total_matches"] == 1
        assert [m["line_number"] for m in max_payload["matches"]] == [1]

        # Uppercase in second pattern forces case-sensitive across the combined pattern set.
        case_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "BETA"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "smart_case": True,
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(case_req)
        assert exit_code == 0, stderr
        case_payload = json.loads(stdout)
        assert case_payload["total_matches"] == 1
        assert [m["line_number"] for m in case_payload["matches"]] == [1]

    def test_c5_f15_sidecar_honors_replace_only_matching_and_line_number_false(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        readme = tmp_path / "README.md"
        readme.write_text("intro\n# tensor-grep here\n", encoding="utf-8", newline="\n")

        replace_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "^# tensor-grep.*",
                "path": str(readme),
                "gpu_device_ids": [0],
                "replace": "EDIT",
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(replace_req)
        assert exit_code == 0, stderr
        assert json.loads(stdout)["matches"][0]["text"] == "EDIT"

        no_ln_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "^# tensor-grep",
                "path": str(readme),
                "gpu_device_ids": [0],
                "line_number": False,
                "json": False,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(no_ln_req)
        assert exit_code == 0, stderr
        assert stdout.strip() == f"{readme}:# tensor-grep here"

        only_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "tensor-grep",
                "path": str(readme),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(only_req)
        assert exit_code == 0, stderr
        only_payload = json.loads(stdout)
        assert only_payload["total_matches"] == 1
        assert only_payload["matches"][0]["text"] == "tensor-grep"

    def test_c5_f15_sidecar_rejects_unsupported_color_with_exit_2(self, tmp_path, monkeypatch):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        readme = tmp_path / "README.md"
        readme.write_text("tensor-grep\n", encoding="utf-8")

        bad_color_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "tensor-grep",
                "path": str(readme),
                "gpu_device_ids": [0],
                "color": "always",
                "json": False,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(bad_color_req)
        assert exit_code == 2
        assert stdout == ""
        assert "color" in stderr.lower()

    def test_c5_f16_genuine_no_match_exits_1_in_json_and_plain(self, tmp_path, monkeypatch):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        readme = tmp_path / "README.md"
        readme.write_text("# tensor-grep\n", encoding="utf-8")

        for use_json in (True, False):
            req = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "^NeverHitZZ$",
                    "path": str(readme),
                    "gpu_device_ids": [0],
                    "json": use_json,
                },
            }
            stdout, stderr, exit_code = sidecar_mod._dispatch_request(req)
            assert exit_code == 1
            assert stderr == ""
            if use_json:
                payload = json.loads(stdout)
                assert payload["total_matches"] == 0
                assert payload["matches"] == []
            else:
                assert stdout == ""

    def test_c5_f17_sidecar_propagates_torch_regex_fallback_reason(self, tmp_path, monkeypatch):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.backends.torch_backend import TorchBackend

        log_file = tmp_path / "app.log"
        log_file.write_text("ERROR timeout\n", encoding="utf-8")

        class FakeTorchPipeline:
            def __init__(self, config):
                self.selected_backend_name = "TorchBackend"
                self.selected_backend_reason = "gpu_explicit_ids_torch"
                self.selected_gpu_device_ids = [0]
                self._backend = TorchBackend(device_ids=[0])

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakeTorchPipeline)
        monkeypatch.setattr(TorchBackend, "is_available", lambda self: True)

        class _FakeTorchMod:
            uint8 = "uint8"

            @staticmethod
            def device(value):
                return value

            @staticmethod
            def tensor(values, dtype=None, device=None):
                class _W:
                    def __init__(self, wins, pat):
                        self._wins = wins
                        self._pat = pat

                    def all(self, dim=1):
                        class _A:
                            def __init__(self, vals):
                                self._vals = vals

                            def any(self):
                                class _S:
                                    def __init__(self, v):
                                        self._v = v

                                    def item(self):
                                        return self._v

                                return _S(any(self._vals))

                        return _A([w == self._pat for w in self._wins])

                class _T:
                    def __init__(self, data):
                        self.data = data

                    def unfold(self, dim, size, step):
                        wins = [
                            self.data[i : i + size]
                            for i in range(0, max(len(self.data) - size + 1, 0), step)
                        ]

                        class _WinList:
                            def __eq__(self, other):
                                return _W(wins, other.data)

                        return _WinList()

                return _T(list(values))

        monkeypatch.setitem(sys.modules, "torch", _FakeTorchMod())

        req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": r"ERROR.*timeout",
                "path": str(log_file),
                "gpu_device_ids": [0],
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(req)
        assert exit_code == 0, stderr
        payload = json.loads(stdout)
        assert payload["routing_backend"] == "CPUBackend"
        assert payload["routing_reason"] == "torch_regex_cpu_fallback"
        assert payload["fallback_reason"] == "torch_regex_cpu_fallback"
        assert payload["gpu_proof"] is False

    def test_c5_r1_only_matching_line_counts_repeated_and_capture_groups(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "sample.py"
        sample.write_text(
            "foo x foo\nbar\nall_results.total_matches = 1\n",
            encoding="utf-8",
            newline="\n",
        )

        # Repeated occurrences on one line: 3 spans across 2 matching lines.
        rep_json = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "foo|all_results",
                "path": str(sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        }
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(rep_json)
        assert exit_code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 2
        assert [m["text"] for m in payload["matches"]] == ["foo", "foo", "all_results"]

        rep_plain = dict(rep_json)
        rep_plain["payload"] = {**rep_json["payload"], "json": False}
        stdout, stderr, exit_code = sidecar_mod._dispatch_request(rep_plain)
        assert exit_code == 0, stderr
        assert stdout.splitlines() == [
            f"{sample}:1:foo",
            f"{sample}:1:foo",
            f"{sample}:3:all_results",
        ]

        # Capturing group must still emit full match group(0), not just group(1).
        for use_json in (True, False):
            cap_req = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": r"all_results\.(total_matches)",
                    "path": str(sample),
                    "gpu_device_ids": [0],
                    "only_matching": True,
                    "json": use_json,
                },
            }
            stdout, stderr, exit_code = sidecar_mod._dispatch_request(cap_req)
            assert exit_code == 0, stderr
            if use_json:
                cap_payload = json.loads(stdout)
                assert cap_payload["total_matches"] == 1
                assert [m["text"] for m in cap_payload["matches"]] == ["all_results.total_matches"]
            else:
                assert stdout.splitlines() == [f"{sample}:3:all_results.total_matches"]

    def test_c5_r1_invert_match_with_only_matching_emits_full_inverted_lines(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "invert.txt"
        sample.write_text("keep one\ndrop hit\nkeep two\n", encoding="utf-8", newline="\n")

        for patterns in (["drop"], ["drop", "never"]):
            for use_json in (True, False):
                req = {
                    "command": "gpu_search",
                    "args": [],
                    "payload": {
                        "patterns": patterns,
                        "path": str(sample),
                        "gpu_device_ids": [0],
                        "invert_match": True,
                        "only_matching": True,
                        "json": use_json,
                    },
                }
                stdout, stderr, exit_code = sidecar_mod._dispatch_request(req)
                assert exit_code == 0, stderr
                if use_json:
                    payload = json.loads(stdout)
                    assert payload["total_matches"] == 2
                    assert [m["text"] for m in payload["matches"]] == ["keep one", "keep two"]
                else:
                    assert stdout.splitlines() == [
                        f"{sample}:1:keep one",
                        f"{sample}:3:keep two",
                    ]

    def test_c5_r1_error_paths_exit_2_never_1(self, tmp_path, monkeypatch):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.backends.base import BackendExecutionError

        sample = tmp_path / "sample.txt"
        sample.write_text("alpha\n", encoding="utf-8", newline="\n")

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])

        # Missing pattern
        _, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {"pattern": "", "path": str(sample), "gpu_device_ids": [0]},
        })
        assert code == 2 and stderr

        # Invalid device ID (non-int, bool, float, and negative)
        for bad_ids in (["bad"], [True], [1.5], [-1]):
            _, stderr, code = sidecar_mod._dispatch_request({
                "command": "gpu_search",
                "args": [],
                "payload": {"pattern": "alpha", "path": str(sample), "gpu_device_ids": bad_ids},
            })
            assert code == 2 and stderr

        # Unavailable device ID
        _, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {"pattern": "alpha", "path": str(sample), "gpu_device_ids": [9]},
        })
        assert code == 2 and stderr

        # Invalid configuration option (--max-filesize)
        _, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "alpha",
                "path": str(sample),
                "gpu_device_ids": [0],
                "max_filesize": "not-a-size",
            },
        })
        assert code == 2 and stderr

        # ImportError during GPU backend search
        class ImportErrorBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                raise ImportError("No module named 'torch'")

        class ImportErrorPipeline:
            def __init__(self, config):
                self.selected_backend_name = "TorchBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]

            def get_backend(self):
                return ImportErrorBackend()

        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", ImportErrorPipeline)
        _, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {"pattern": "alpha", "path": str(sample), "gpu_device_ids": [0]},
        })
        assert code == 2 and "No module named 'torch'" in stderr

        # Invalid regex (re.error) during GPU post-processing or search
        import re

        class RegexErrorBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                raise re.error("unterminated character set")

        class RegexErrorPipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]

            def get_backend(self):
                return RegexErrorBackend()

        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", RegexErrorPipeline)
        _, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {"pattern": "[unclosed", "path": str(sample), "gpu_device_ids": [0]},
        })
        assert code == 2 and "invalid regex pattern" in stderr

        # Malformed JSON request through sidecar.main() returns exit_code == 2
        import io

        monkeypatch.setattr(
            sidecar_mod.sys,
            "stdin",
            type("FakeStdin", (), {"buffer": io.BytesIO(b"{not-valid-json")})(),
        )
        captured_stdout = io.StringIO()
        monkeypatch.setattr(sidecar_mod.sys, "stdout", captured_stdout)
        assert sidecar_mod.main() == 0
        main_resp = json.loads(captured_stdout.getvalue())
        assert main_resp["exit_code"] == 2
        assert main_resp["stderr"]

        # BackendExecutionError from backend.search
        class FailingBackend:
            def search(self, current_file: str, current_pattern: str, config=None):
                raise BackendExecutionError("cuda kernel fault")

        class FailingPipeline:
            def __init__(self, config):
                self.selected_backend_name = "FakeGpuBackend"
                self.selected_backend_reason = "gpu-device-ids-explicit"
                self.selected_gpu_device_ids = [0]

            def get_backend(self):
                return FailingBackend()

        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FailingPipeline)
        _, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {"pattern": "alpha", "path": str(sample), "gpu_device_ids": [0]},
        })
        assert code == 2 and "cuda kernel fault" in stderr

    def test_c5_r1_max_filesize_positive_and_stat_failure_marks_incomplete_exit_2(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        corpus = tmp_path / "corpus"
        corpus.mkdir()
        small = corpus / "small.txt"
        large = corpus / "large.txt"
        small.write_text("hit\n", encoding="utf-8", newline="\n")
        large.write_text("hit " + ("x" * 100) + "\n", encoding="utf-8", newline="\n")

        # Positive control: max_filesize=16 keeps small.txt and skips large.txt.
        ok_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "hit",
                "path": str(corpus),
                "gpu_device_ids": [0],
                "max_filesize": "16",
                "json": True,
            },
        }
        stdout, stderr, code = sidecar_mod._dispatch_request(ok_req)
        assert code == 0, stderr
        ok_payload = json.loads(stdout)
        assert ok_payload["total_matches"] == 1
        assert ok_payload["matches"][0]["file"].endswith("small.txt")

        # Stat failure must not be silently swallowed as no-match exit 1.
        orig_stat = Path.stat

        def _failing_stat(self, *args, **kwargs):
            if self.name == "small.txt" and kwargs.get("follow_symlinks", True):
                raise PermissionError(13, "stat denied", str(self))
            return orig_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", _failing_stat)
        stat_fail_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "never_match",
                "path": str(corpus),
                "gpu_device_ids": [0],
                "max_filesize": "16",
                "json": True,
            },
        }
        stdout, stderr, code = sidecar_mod._dispatch_request(stat_fail_req)
        assert code == 2
        assert stderr.startswith("tg: ")
        fail_payload = json.loads(stdout)
        assert fail_payload["result_incomplete"] is True
        assert fail_payload["incomplete_reason_class"] == "unreadable_path"
        assert "small.txt" in fail_payload["incomplete_reason"]

    def test_c5_r1_binary_file_skipped_without_text_and_searched_with_text(
        self, tmp_path, monkeypatch
    ):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.backends.torch_backend import TorchBackend

        bin_file = tmp_path / "blob.bin"
        bin_file.write_bytes(b"\x00\xff\xfe needle_tok \x00\n")

        class FakeTorchPipeline:
            def __init__(self, config):
                self.selected_backend_name = "TorchBackend"
                self.selected_backend_reason = "gpu_explicit_ids_torch"
                self.selected_gpu_device_ids = [0]
                self._backend = TorchBackend(device_ids=[0])

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakeTorchPipeline)
        monkeypatch.setattr(TorchBackend, "is_available", lambda self: True)

        class _FakeTorchMod:
            uint8 = "uint8"

            @staticmethod
            def device(value):
                return value

            @staticmethod
            def tensor(values, dtype=None, device=None):
                class _W:
                    def __init__(self, wins, pat):
                        self._wins = wins
                        self._pat = pat

                    def all(self, dim=1):
                        class _A:
                            def __init__(self, vals):
                                self._vals = vals

                            def any(self):
                                class _S:
                                    def __init__(self, v):
                                        self._v = v

                                    def item(self):
                                        return self._v

                                return _S(any(self._vals))

                        return _A([w == self._pat for w in self._wins])

                class _T:
                    def __init__(self, data):
                        self.data = data

                    def unfold(self, dim, size, step):
                        wins = [
                            self.data[i : i + size]
                            for i in range(0, max(len(self.data) - size + 1, 0), step)
                        ]

                        class _WinList:
                            def __eq__(self, other):
                                return _W(wins, other.data)

                        return _WinList()

                return _T(list(values))

        monkeypatch.setitem(sys.modules, "torch", _FakeTorchMod())

        # Default (text=False): binary file is skipped, not matched via lossy UTF-8.
        for use_json in (True, False):
            default_req = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "needle_tok",
                    "path": str(bin_file),
                    "gpu_device_ids": [0],
                    "json": use_json,
                },
            }
            stdout, stderr, code = sidecar_mod._dispatch_request(default_req)
            assert code == 1, stderr
            if use_json:
                assert json.loads(stdout)["total_matches"] == 0
            else:
                assert stdout == ""

        # Positive control (text=True): binary file IS searched and matches.
        for use_json in (True, False):
            text_req = {
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "needle_tok",
                    "path": str(bin_file),
                    "gpu_device_ids": [0],
                    "text": True,
                    "json": use_json,
                },
            }
            stdout, stderr, code = sidecar_mod._dispatch_request(text_req)
            assert code == 0, stderr
            if use_json:
                payload = json.loads(stdout)
                assert payload["total_matches"] == 1
                assert "needle_tok" in payload["matches"][0]["text"]
            else:
                assert "needle_tok" in stdout

        # Unreadable candidate during binary check marks result_incomplete and exits 2.
        def _failing_binary_probe(file_path: str) -> bool:
            raise PermissionError(13, "binary probe denied", file_path)

        monkeypatch.setattr(sidecar_mod, "_is_binary_candidate_file", _failing_binary_probe)
        unreadable_req = {
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "never_match",
                "path": str(bin_file),
                "gpu_device_ids": [0],
                "json": True,
            },
        }
        stdout, stderr, code = sidecar_mod._dispatch_request(unreadable_req)
        assert code == 2
        assert stderr.startswith("tg: ")
        unreadable_payload = json.loads(stdout)
        assert unreadable_payload["result_incomplete"] is True
        assert unreadable_payload["incomplete_reason_class"] == "unreadable_path"
        assert "blob.bin" in unreadable_payload["incomplete_reason"]

    def test_c5_r2_single_pattern_context_preserves_counts_max_count_and_post_processing(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "context.txt"
        sample.write_text(
            "\nalpha one alpha\ncontext after first\nspacer\nbefore second\nalpha two\nafter second\n",
            encoding="utf-8",
            newline="\n",
        )

        # --context 1 on a single match: 1 match + 2 context lines => total_matches == 1.
        ctx_only = tmp_path / "single_ctx.txt"
        ctx_only.write_text("before\nhit line\nafter\n", encoding="utf-8", newline="\n")
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "hit",
                "path": str(ctx_only),
                "gpu_device_ids": [0],
                "context": 1,
                "json": True,
            },
        })
        assert code == 0, stderr
        ctx_payload = json.loads(stdout)
        assert ctx_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in ctx_payload["matches"]] == [
            (1, "before"),
            (2, "hit line"),
            (3, "after"),
        ]

        # --context 1 --max-count 1: keeps preceding blank context line AND the actual hit.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "alpha",
                "path": str(sample),
                "gpu_device_ids": [0],
                "context": 1,
                "max_count": 1,
                "json": True,
            },
        })
        assert code == 0, stderr
        max_payload = json.loads(stdout)
        assert max_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in max_payload["matches"]] == [
            (1, ""),
            (2, "alpha one alpha"),
            (3, "context after first"),
        ]

        # --context 1 --only-matching: context rows stay intact while hit row extracts spans.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "hit",
                "path": str(ctx_only),
                "gpu_device_ids": [0],
                "context": 1,
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        om_payload = json.loads(stdout)
        assert om_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in om_payload["matches"]] == [
            (1, "before"),
            (2, "hit"),
            (3, "after"),
        ]

        # --context 1 --replace: context rows stay intact while hit row is replaced.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "hit",
                "path": str(ctx_only),
                "gpu_device_ids": [0],
                "context": 1,
                "replace": "HIT",
                "json": True,
            },
        })
        assert code == 0, stderr
        rep_payload = json.loads(stdout)
        assert rep_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in rep_payload["matches"]] == [
            (1, "before"),
            (2, "HIT line"),
            (3, "after"),
        ]

    def test_c5_r2_multi_pattern_context_dedupes_hits_over_context_and_honors_max_count(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "multi_ctx.txt"
        sample.write_text(
            "pre\nbeta hit\nalpha hit\npost\ngap1\ngap2\nbeta far\ntail\n",
            encoding="utf-8",
            newline="\n",
        )

        # Pattern 0 ("alpha") matches line 3 (so line 2 is context for alpha), while Pattern 1
        # ("beta") matches line 2 and line 7. Line 2 must keep its match status (pattern_id=1),
        # context rows must be preserved, and total_matches must count only the 3 actual hits.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "context": 1,
                "json": True,
            },
        })
        assert code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 3
        assert [(m["line_number"], m["text"]) for m in payload["matches"]] == [
            (1, "pre"),
            (2, "beta hit"),
            (3, "alpha hit"),
            (4, "post"),
            (6, "gap2"),
            (7, "beta far"),
            (8, "tail"),
        ]
        by_line = {m["line_number"]: m for m in payload["matches"]}
        assert by_line[2]["pattern_id"] == 1
        assert by_line[3]["pattern_id"] == 0
        assert "pattern_id" not in by_line[1]
        assert "pattern_id" not in by_line[4]

        # Multi-pattern --context 1 --max-count 1: keeps only the first actual hit (line 2,
        # "beta hit") and its +/-1 context window (lines 1 and 3, where line 3 is context),
        # drops far hit line 7 + its context, and reports total_matches == 1.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "context": 1,
                "max_count": 1,
                "json": True,
            },
        })
        assert code == 0, stderr
        max_payload = json.loads(stdout)
        assert max_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in max_payload["matches"]] == [
            (1, "pre"),
            (2, "beta hit"),
            (3, "alpha hit"),
        ]
        max_by_line = {m["line_number"]: m for m in max_payload["matches"]}
        assert max_by_line[2]["pattern_id"] == 1
        assert "pattern_id" not in max_by_line[1]
        assert "pattern_id" not in max_by_line[3]

        # Multi-pattern --context 1 --only-matching: preserves context rows intact.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "context": 1,
                "max_count": 1,
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        om_payload = json.loads(stdout)
        assert om_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in om_payload["matches"]] == [
            (1, "pre"),
            (2, "beta"),
            (3, "alpha hit"),
        ]

    def test_gpu_sidecar_preserves_directional_before_and_after_context(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = self._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "dir_ctx.txt"
        sample.write_text(
            "before1\nbefore2\nneedle hit\nafter1\nafter2\n",
            encoding="utf-8",
            newline="\n",
        )

        # Single-pattern after_context=2 -> lines 3, 4, 5 (never 1, 2)
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "needle",
                "path": str(sample),
                "gpu_device_ids": [0],
                "after_context": 2,
                "json": True,
            },
        })
        assert code == 0, stderr
        after_payload = json.loads(stdout)
        assert after_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in after_payload["matches"]] == [
            (3, "needle hit"),
            (4, "after1"),
            (5, "after2"),
        ]

        # Single-pattern before_context=1 -> lines 2, 3
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "needle",
                "path": str(sample),
                "gpu_device_ids": [0],
                "before_context": 1,
                "json": True,
            },
        })
        assert code == 0, stderr
        before_payload = json.loads(stdout)
        assert before_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in before_payload["matches"]] == [
            (2, "before2"),
            (3, "needle hit"),
        ]

        # Multi-pattern context=2 + before_context=1 -> 1 before, 2 after (lines 2, 3, 4, 5)
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["needle", "absent"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "context": 2,
                "before_context": 1,
                "json": True,
            },
        })
        assert code == 0, stderr
        override_payload = json.loads(stdout)
        assert override_payload["total_matches"] == 1
        assert [(m["line_number"], m["text"]) for m in override_payload["matches"]] == [
            (2, "before2"),
            (3, "needle hit"),
            (4, "after1"),
            (5, "after2"),
        ]

        # Invalid bool / non-int context fields are rejected cleanly with exit code 2.
        for bad_field, bad_val in [
            ("before_context", True),
            ("after_context", "2"),
            ("context", -1),
        ]:
            stdout, stderr, code = sidecar_mod._dispatch_request({
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "needle",
                    "path": str(sample),
                    "gpu_device_ids": [0],
                    bad_field: bad_val,
                    "json": True,
                },
            })
            assert code == 2
            assert bad_field in stderr


class TestSidecarC6Regressions:
    """TDD regressions for C6-07, C6-20, and C6-19 rg_kind preservation."""

    def test_c6_07_multi_pattern_smart_case_only_matching_and_replace(self, tmp_path, monkeypatch):
        sidecar_mod = TestSidecarC5SemanticsRegressions._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "smart_case.txt"
        sample.write_text("ALPHA BETA\nalpha beta\nAlpha\n", encoding="utf-8", newline="\n")

        # All-lowercase multi-pattern + -S + -o must stay case-insensitive across extraction.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "smart_case": True,
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 3
        assert [
            (m["line_number"], m["text"], m["pattern_id"], m["pattern_text"])
            for m in payload["matches"]
        ] == [
            (1, "ALPHA", 0, "alpha"),
            (1, "BETA", 1, "beta"),
            (2, "alpha", 0, "alpha"),
            (2, "beta", 1, "beta"),
            (3, "Alpha", 0, "alpha"),
        ]

        # All-lowercase multi-pattern + -S + -r (without -o) must also stay case-insensitive.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "smart_case": True,
                "replace": "R",
                "json": True,
            },
        })
        assert code == 0, stderr
        rep_payload = json.loads(stdout)
        assert rep_payload["total_matches"] == 3
        assert [m["text"] for m in rep_payload["matches"]] == ["R R", "R R", "R"]

        # Negative control: uppercase in any multi-pattern keeps smart-case case-sensitive.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["Alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "smart_case": True,
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        neg_payload = json.loads(stdout)
        assert neg_payload["total_matches"] == 2
        assert [(m["line_number"], m["text"], m["pattern_id"]) for m in neg_payload["matches"]] == [
            (2, "beta", 1),
            (3, "Alpha", 0),
        ]

    def test_c6_20_multi_pattern_only_matching_replace_preserves_pattern_attribution(
        self, tmp_path, monkeypatch
    ):
        sidecar_mod = TestSidecarC5SemanticsRegressions._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "replace_attr.txt"
        sample.write_text("alpha beta\n", encoding="utf-8", newline="\n")

        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["alpha", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "replace": "R",
                "json": True,
            },
        })
        assert code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 1
        assert [(m["text"], m["pattern_id"], m["pattern_text"]) for m in payload["matches"]] == [
            ("R", 0, "alpha"),
            ("R", 1, "beta"),
        ]

        # Capture-group numbering follows rg's combined alternation: ($1) is pattern 0, ($2) is pattern 1.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": [r"a(lpha)", r"b(eta)"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "replace": "[$1]",
                "json": True,
            },
        })
        assert code == 0, stderr
        cap_payload = json.loads(stdout)
        assert cap_payload["total_matches"] == 1
        assert [
            (m["text"], m["pattern_id"], m["pattern_text"]) for m in cap_payload["matches"]
        ] == [
            ("[lpha]", 0, r"a(lpha)"),
            ("[]", 1, r"b(eta)"),
        ]

        # Leftmost non-overlapping alternation matches rg across overlapping patterns (^ab + ab.*?c).
        overlap = tmp_path / "overlap.txt"
        overlap.write_text("ababc\n", encoding="utf-8", newline="\n")
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": [r"^ab", r"ab.*?c"],
                "path": str(overlap),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        overlap_payload = json.loads(stdout)
        assert overlap_payload["total_matches"] == 1
        assert [
            (m["text"], m["pattern_id"], m["pattern_text"]) for m in overlap_payload["matches"]
        ] == [
            ("ab", 0, r"^ab"),
            ("abc", 1, r"ab.*?c"),
        ]

    def test_c6_19_sidecar_preserves_rg_kind_matches_without_re_extracting(self, tmp_path):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.core.config import SearchConfig
        from tensor_grep.core.result import MatchLine

        sample = tmp_path / "sigma.txt"
        rendered = MatchLine(line_number=1, text="R", file=str(sample), rg_kind="match")
        cfg = SearchConfig(
            ignore_case=True,
            only_matching=True,
            replace_str="R",
            query_pattern="\u03c3",
        )
        processed = sidecar_mod._post_process_gpu_matches([rendered], ["\u03c3"], cfg)
        assert len(processed) == 1
        assert processed[0][0].text == "R"
        assert processed[0][0].rg_kind == "match"

        # Multi-pattern rg-rendered rows must also pass through without duplicate extraction.
        multi_processed = sidecar_mod._post_process_gpu_matches(
            [rendered],
            ["\u03c3", "beta"],
            cfg,
            pattern_attribution=[(0, "\u03c3")],
        )
        assert len(multi_processed) == 1
        assert multi_processed[0][0].text == "R"
        assert multi_processed[0][1] == 0
        assert multi_processed[0][2] == "\u03c3"

    def test_c6_19_sidecar_torch_unicode_only_matching_and_replace_single_and_multi(
        self, tmp_path, monkeypatch
    ):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.backends.ripgrep_backend import RipgrepBackend
        from tensor_grep.backends.torch_backend import TorchBackend

        if not RipgrepBackend().is_available():
            pytest.skip("rg not installed")

        class FakeTorchPipeline:
            def __init__(self, config):
                self.selected_backend_name = "TorchBackend"
                self.selected_backend_reason = "gpu_explicit_ids_torch"
                self.selected_gpu_device_ids = [0]
                self._backend = TorchBackend(device_ids=[0])

            def get_backend(self):
                return self._backend

        monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0])
        monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakeTorchPipeline)
        monkeypatch.setattr(TorchBackend, "is_available", lambda self: True)

        sample = tmp_path / "unicode_spans.txt"
        sample.write_text("\u03c2 \u03c2 beta\nother\n", encoding="utf-8", newline="\n")

        # Single-pattern Unicode -i -o -r: 1 matching line, 2 replaced spans preserved.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "\u03c3",
                "path": str(sample),
                "gpu_device_ids": [0],
                "ignore_case": True,
                "fixed_strings": True,
                "only_matching": True,
                "replace": "R",
                "json": True,
            },
        })
        assert code == 0, stderr
        single_payload = json.loads(stdout)
        assert single_payload["total_matches"] == 1
        assert single_payload["total_files"] == 1
        assert [(m["line_number"], m["text"]) for m in single_payload["matches"]] == [
            (1, "R"),
            (1, "R"),
        ]
        assert single_payload["fallback_reason"] == "torch_unicode_case_rg_fallback"

        # Multi-pattern Unicode -i -o -r: 1 matching line, all 3 spans across both patterns preserved.
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["\u03c3", "beta"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "ignore_case": True,
                "fixed_strings": True,
                "only_matching": True,
                "replace": "R",
                "json": True,
            },
        })
        assert code == 0, stderr
        multi_payload = json.loads(stdout)
        assert multi_payload["total_matches"] == 1
        assert multi_payload["total_files"] == 1
        assert [
            (m["line_number"], m["text"], m["pattern_id"], m["pattern_text"])
            for m in multi_payload["matches"]
        ] == [
            (1, "R", 0, "\u03c3"),
            (1, "R", 0, "\u03c3"),
            (1, "R", 1, "beta"),
        ]
        assert multi_payload["fallback_reason"] == "torch_unicode_case_rg_fallback"

    def test_c6_r2_unicode_dotless_i_only_matching_and_replace_match_rg(
        self, tmp_path, monkeypatch
    ):
        from tensor_grep import sidecar as sidecar_mod
        from tensor_grep.backends.ripgrep_backend import RipgrepBackend
        from tensor_grep.backends.torch_backend import TorchBackend
        from tensor_grep.core.config import SearchConfig

        rg = RipgrepBackend()
        if not rg.is_available():
            pytest.skip("rg not installed")

        sample = tmp_path / "dotless_i.txt"
        sample.write_text("i \u0131 beta\n", encoding="utf-8", newline="\n")

        class FakeTorchPipeline:
            def __init__(self, config):
                self.selected_backend_name = "TorchBackend"
                self.selected_backend_reason = "gpu_explicit_ids_torch"
                self.selected_gpu_device_ids = [0]
                self._backend = TorchBackend(device_ids=[0])

            def get_backend(self):
                return self._backend

        # Compare both TorchBackend fallback and CPUBackend against rg.
        for patch_fn in (
            lambda: (
                monkeypatch.setattr(sidecar_mod, "_detect_available_gpu_device_ids", lambda: [0]),
                monkeypatch.setattr("tensor_grep.core.pipeline.Pipeline", FakeTorchPipeline),
                monkeypatch.setattr(TorchBackend, "is_available", lambda self: True),
            ),
            lambda: TestSidecarC5SemanticsRegressions._patch_cpu_pipeline(monkeypatch),
        ):
            patch_fn()
            rg_only = rg.search(
                str(sample),
                "i",
                SearchConfig(
                    query_pattern="i",
                    regexp=["i", "beta"],
                    ignore_case=True,
                    fixed_strings=True,
                    only_matching=True,
                ),
            )
            stdout, stderr, code = sidecar_mod._dispatch_request({
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "patterns": ["i", "beta"],
                    "path": str(sample),
                    "gpu_device_ids": [0],
                    "ignore_case": True,
                    "fixed_strings": True,
                    "only_matching": True,
                    "json": True,
                },
            })
            assert code == 0, stderr
            only_payload = json.loads(stdout)
            assert (
                [m["text"] for m in only_payload["matches"]]
                == [m.text for m in rg_only.matches]
                == ["i", "beta"]
            )
            assert [
                (m["line_number"], m["text"], m["pattern_id"], m["pattern_text"])
                for m in only_payload["matches"]
            ] == [
                (1, "i", 0, "i"),
                (1, "beta", 1, "beta"),
            ]

            rg_repl = rg.search(
                str(sample),
                "i",
                SearchConfig(
                    query_pattern="i",
                    regexp=["i", "beta"],
                    ignore_case=True,
                    fixed_strings=True,
                    replace_str="R",
                ),
            )
            stdout, stderr, code = sidecar_mod._dispatch_request({
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "patterns": ["i", "beta"],
                    "path": str(sample),
                    "gpu_device_ids": [0],
                    "ignore_case": True,
                    "fixed_strings": True,
                    "replace": "R",
                    "json": True,
                },
            })
            assert code == 0, stderr
            repl_payload = json.loads(stdout)
            assert (
                [m["text"] for m in repl_payload["matches"]]
                == [m.text for m in rg_repl.matches]
                == ["R \u0131 R"]
            )

            # Single-pattern `-F -i -o` on "i \u0131 beta" must also exclude \u0131.
            stdout, stderr, code = sidecar_mod._dispatch_request({
                "command": "gpu_search",
                "args": [],
                "payload": {
                    "pattern": "i",
                    "path": str(sample),
                    "gpu_device_ids": [0],
                    "ignore_case": True,
                    "fixed_strings": True,
                    "only_matching": True,
                    "json": True,
                },
            })
            assert code == 0, stderr
            single_only = json.loads(stdout)
            assert [m["text"] for m in single_only["matches"]] == ["i"]

    def test_c6_r2_zero_width_leftmost_alternation_matches_rg(self, tmp_path, monkeypatch):
        from tensor_grep.backends.ripgrep_backend import RipgrepBackend
        from tensor_grep.core.config import SearchConfig

        sidecar_mod = TestSidecarC5SemanticsRegressions._patch_cpu_pipeline(monkeypatch)
        sample = tmp_path / "zero_width.txt"
        sample.write_text("a\n", encoding="utf-8", newline="\n")

        rg = RipgrepBackend()
        if rg.is_available():
            rg_res = rg.search(
                str(sample),
                "^",
                SearchConfig(query_pattern="^", regexp=["^", "a"], only_matching=True),
            )
            assert [m.text for m in rg_res.matches] == [""]

        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["^", "a"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        payload = json.loads(stdout)
        assert payload["total_matches"] == 1
        assert [
            (m["line_number"], m["text"], m["pattern_id"], m["pattern_text"])
            for m in payload["matches"]
        ] == [(1, "", 0, "^")]

        # Single-pattern zero-width match is also retained, and trailing zero-width after
        # a non-empty match ending at the same offset is skipped (Rust regex parity).
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "pattern": "^",
                "path": str(sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        single_payload = json.loads(stdout)
        assert [m["text"] for m in single_payload["matches"]] == [""]

        ab_sample = tmp_path / "ab.txt"
        ab_sample.write_text("ab\n", encoding="utf-8", newline="\n")
        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["a", "$"],
                "path": str(ab_sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        ab_payload = json.loads(stdout)
        assert [
            (m["line_number"], m["text"], m["pattern_id"], m["pattern_text"])
            for m in ab_payload["matches"]
        ] == [(1, "a", 0, "a"), (1, "", 1, "$")]

        stdout, stderr, code = sidecar_mod._dispatch_request({
            "command": "gpu_search",
            "args": [],
            "payload": {
                "patterns": ["a", "$"],
                "path": str(sample),
                "gpu_device_ids": [0],
                "only_matching": True,
                "json": True,
            },
        })
        assert code == 0, stderr
        a_dollar_payload = json.loads(stdout)
        assert [
            (m["line_number"], m["text"], m["pattern_id"], m["pattern_text"])
            for m in a_dollar_payload["matches"]
        ] == [(1, "a", 0, "a")]
