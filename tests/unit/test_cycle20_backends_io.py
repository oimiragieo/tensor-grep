"""Regression tests for Cycle 20 Slice A: Backends & I/O (F-01 through F-06)."""

from __future__ import annotations

import builtins
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.backends.ast_backend import _RESULT_CACHE_FORMAT, AstBackend
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cybert_backend import CybertBackend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.core.config import SearchConfig

# ---------------------------------------------------------------------------
# F-01: RipgrepBackend._multiline_strategy_probe() clears input-transform flags
# ---------------------------------------------------------------------------


def test_f01_multiline_strategy_probe_clears_input_transform_options() -> None:
    backend = RipgrepBackend()
    cfg = SearchConfig(
        multiline=True,
        only_matching=True,
        encoding="utf-16le",
        no_encoding=False,
        pre="cat",
        pre_glob="*.txt",
        no_pre=False,
        search_zip=True,
        no_search_zip=False,
    )

    captured_configs: list[SearchConfig] = []

    def _fake_build_cmd(
        file_path: str | list[str],
        pattern: str,
        config: SearchConfig | None = None,
        json_mode: bool = True,
    ) -> list[str]:
        assert config is not None
        captured_configs.append(config)
        return ["rg", "--json", pattern, str(file_path)]

    ndjson = (
        json.dumps({"type": "match", "data": {"lines": {"text": "ab\n"}}})
        + "\n"
        + json.dumps({"type": "match", "data": {"lines": {"text": "ab\n"}}})
        + "\n"
    ).encode("utf-8")

    with (
        patch.object(backend, "_build_cmd", side_effect=_fake_build_cmd),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess",
            return_value=subprocess.CompletedProcess(["rg"], 0, stdout=ndjson, stderr=b""),
        ),
    ):
        probe = backend._multiline_strategy_probe("ab", cfg)
        result = probe(b"ab")

    assert result is False
    assert len(captured_configs) == 1
    probe_cfg = captured_configs[0]
    assert probe_cfg.encoding == "none"
    assert probe_cfg.no_encoding is False
    assert probe_cfg.pre is None
    assert probe_cfg.pre_glob is None
    assert probe_cfg.no_pre is True
    assert probe_cfg.search_zip is False
    assert probe_cfg.no_search_zip is True


@pytest.mark.parametrize(
    ("data", "encoding"),
    [
        # Transcoded input: the probe file holds decoded text, so it must not be decoded again.
        ("axxb\ncxd\n".encode("utf-16-le"), "utf-16le"),
        # Raw input that starts with a BOM: the probe file must not be BOM-sniffed either.
        (b"\xff\xfe" + "axxb\ncxd\n".encode("utf-16-le"), "none"),
    ],
    ids=["transcoded", "raw-with-bom"],
)
def test_f01_empty_matching_multiline_count_equals_real_rg(
    tmp_path: Path, data: bytes, encoding: str
) -> None:
    backend = RipgrepBackend()
    if not backend.is_available():
        pytest.skip("rg is not available")
    target = tmp_path / "sample.txt"
    target.write_bytes(data)
    args = ["--no-config", "-a", "-U", "-o", "-I", "-N", "-E", encoding, "-e", "x*", str(target)]
    expected = subprocess.run(
        [str(resolve_ripgrep_binary()), *args], capture_output=True, check=True
    ).stdout.count(b"\n")

    config = SearchConfig(multiline=True, only_matching=True, text=True, encoding=encoding)
    result = backend.search(str(target), "x*", config)

    assert expected > 2
    assert len(result.matches) == expected


# ---------------------------------------------------------------------------
# F-02: AstGrepWrapperBackend._raise_for_nonzero() gates waiver on exit 0/1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("returncode", [0, 1])
def test_f02_raise_for_nonzero_waives_empty_stderr_json_for_exit_0_or_1(returncode: int) -> None:
    backend = AstGrepWrapperBackend()
    proc = subprocess.CompletedProcess(["ast-grep"], returncode, stdout="[]", stderr="")
    assert backend._raise_for_nonzero(proc) is False


@pytest.mark.parametrize("returncode", [2, 8, 127, -9])
def test_f02_raise_for_nonzero_rejects_error_exit_even_with_json_stdout_and_empty_stderr(
    returncode: int,
) -> None:
    backend = AstGrepWrapperBackend()
    proc = subprocess.CompletedProcess(["ast-grep"], returncode, stdout="[]", stderr="")
    with pytest.raises(BackendExecutionError):
        backend._raise_for_nonzero(proc)


# ---------------------------------------------------------------------------
# F-03: AstBackend._load_persistent_cached_result() requires cache keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing_key", ["matches", "total_files", "total_matches"])
def test_f03_ast_backend_result_cache_rejects_missing_required_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_key: str
) -> None:
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))
    target = tmp_path / "sample.py"
    target.write_text("def foo():\n    return 1\n", encoding="utf-8")

    backend = AstBackend()
    sig = list(backend._build_file_signature(str(target)))
    cache_path = backend._get_result_cache_path(str(target), "python", "identifier")
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, object] = {
        "format": _RESULT_CACHE_FORMAT,
        "file_signature": sig,
        "matches": [],
        "total_files": 0,
        "total_matches": 0,
    }
    del payload[missing_key]
    cache_path.write_text(json.dumps(payload), encoding="utf-8")

    assert backend._load_persistent_cached_result(str(target), "python", "identifier") is None


# ---------------------------------------------------------------------------
# F-04: AstBackend._load_persistent_cached_result() returns requested file_path
# ---------------------------------------------------------------------------


def test_f04_ast_backend_result_cache_uses_requested_file_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE", "1")
    monkeypatch.setenv("TENSOR_GREP_AST_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)

    target = tmp_path / "sample.py"
    target.write_text("def foo():\n    return 1\n", encoding="utf-8")

    backend = AstBackend()
    sig = list(backend._build_file_signature(str(target)))
    cache_path = backend._get_result_cache_path(str(target), "python", "identifier")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps({
            "format": _RESULT_CACHE_FORMAT,
            "file_signature": sig,
            "matches": [
                {
                    "line_number": 1,
                    "text": "def foo():",
                    "file": "sample.py",
                    "start_byte": 4,
                    "end_byte": 7,
                }
            ],
            "total_files": 1,
            "total_matches": 1,
        }),
        encoding="utf-8",
    )

    loaded = backend._load_persistent_cached_result(str(target), "python", "identifier")
    assert loaded is not None
    assert loaded.matches[0].file == str(target)


# ---------------------------------------------------------------------------
# F-05: CybertBackend._classify_impl() handles tokenize() errors without otel
# ---------------------------------------------------------------------------


def test_f05_cybert_classify_falls_back_when_the_tracer_itself_fails() -> None:
    broken_trace = MagicMock()
    broken_trace.get_tracer.side_effect = StopIteration
    backend = CybertBackend()
    with (
        patch.dict(
            sys.modules,
            {
                "numpy": MagicMock(),
                "tritonclient": MagicMock(),
                "tritonclient.http": MagicMock(),
                "opentelemetry": MagicMock(trace=broken_trace),
                "opentelemetry.trace": broken_trace,
            },
        ),
        patch("tensor_grep.backends.cybert_backend._create_triton_http_client"),
        patch("tensor_grep.backends.cybert_backend._triton_model_ready", return_value=True),
    ):
        preds, meta = backend._classify_impl(["error line"], raise_on_provider_error=False)

    assert len(preds) == 1
    assert meta["provider_status"] == "fallback"
    assert "CyBERT tokenization failed (StopIteration)" in str(meta["fallback_reason"])


def test_f05_cybert_classify_handles_tokenization_error_without_opentelemetry() -> None:
    mock_client = MagicMock()
    mock_httpclient = MagicMock()
    mock_np = MagicMock()

    def _boom_tokenize(_lines: list[str]) -> dict[str, object]:
        raise ValueError("tokenizer crashed")

    real_import = builtins.__import__

    def _no_otel_import(
        name: str,
        globals: dict[str, object] | None = None,
        locals: dict[str, object] | None = None,
        fromlist: tuple[str, ...] = (),
        level: int = 0,
    ) -> object:
        if name == "opentelemetry" or name.startswith("opentelemetry."):
            raise ImportError("No module named 'opentelemetry'")
        return real_import(name, globals, locals, fromlist, level)

    backend = CybertBackend()
    with (
        patch.dict(
            sys.modules,
            {
                "numpy": mock_np,
                "tritonclient": MagicMock(),
                "tritonclient.http": mock_httpclient,
                "opentelemetry": None,
                "opentelemetry.trace": None,
            },
        ),
        patch.object(builtins, "__import__", side_effect=_no_otel_import),
        patch(
            "tensor_grep.backends.cybert_backend._create_triton_http_client",
            return_value=mock_client,
        ),
        patch("tensor_grep.backends.cybert_backend._triton_model_ready", return_value=True),
        patch("tensor_grep.backends.cybert_backend.tokenize", side_effect=_boom_tokenize),
    ):
        preds, meta = backend._classify_impl(["error line"], raise_on_provider_error=False)

    assert len(preds) == 1
    assert meta["provider_used"] == "heuristic"
    assert meta["provider_status"] == "fallback"
    assert "CyBERT tokenization failed (ValueError)" in str(meta["fallback_reason"])


# ---------------------------------------------------------------------------
# F-06: AstGrepWrapperBackend._run_ast_grep_command() wraps OSError
# ---------------------------------------------------------------------------


def test_f06_run_ast_grep_command_wraps_oserror_as_backend_execution_error() -> None:
    backend = AstGrepWrapperBackend()
    with (
        patch(
            "tensor_grep.backends.ast_wrapper_backend.subprocess.run",
            side_effect=FileNotFoundError("ast-grep not found"),
        ),
        pytest.raises(BackendExecutionError, match="ast-grep command failed to run"),
    ):
        backend._run_ast_grep_command(["ast-grep", "--version"])
