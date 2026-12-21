"""Active ``--pre`` / ``--pre-glob`` must fail closed when ``rg`` is unavailable."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.backends.cpu_backend import CPUBackend
from tensor_grep.backends.rust_backend import RustCoreBackend
from tensor_grep.core.config import ConfigurationError, SearchConfig
from tensor_grep.core.pipeline import Pipeline


@patch("tensor_grep.core.pipeline.RipgrepBackend")
@patch("tensor_grep.core.pipeline.RustCoreBackend")
def test_pipeline_pre_raises_when_rg_is_missing(mock_rust, mock_rg) -> None:
    mock_rg.return_value.is_available.return_value = False
    mock_rust.return_value.is_available.return_value = True

    with pytest.raises(ConfigurationError, match="--pre"):
        Pipeline(
            force_cpu=True,
            config=SearchConfig(pre="replace.cmd", pre_glob=["*.txt"], query_pattern="transformed"),
        )


@patch("tensor_grep.core.pipeline.RipgrepBackend")
@patch("tensor_grep.core.pipeline.RustCoreBackend")
def test_pipeline_pre_selects_rg_when_available(mock_rust, mock_rg) -> None:
    mock_rg.return_value.is_available.return_value = True
    mock_rust.return_value.is_available.return_value = True

    pipeline = Pipeline(
        force_cpu=True,
        config=SearchConfig(pre="replace.cmd", pre_glob=["*.txt"], query_pattern="transformed"),
    )
    assert pipeline.backend is mock_rg.return_value


def test_rust_backend_refuses_active_pre_when_rg_missing(tmp_path: Path) -> None:
    from contextlib import nullcontext

    from tensor_grep.backends import cpu_backend

    sample = tmp_path / "a.txt"
    sample.write_text("rawtoken\n", encoding="utf-8")
    backend = RustCoreBackend()
    if backend.inner is None:
        backend.inner = object()

    open_ctx = (
        patch.object(cpu_backend, "_open_search_file", lambda p: open(p, "rb"))
        if cpu_backend._native_open_search_file_handle is None
        else nullcontext()
    )
    with open_ctx, patch("tensor_grep.backends.ripgrep_backend.RipgrepBackend") as mock_rg:
        mock_rg.return_value.is_available.return_value = False
        with pytest.raises(BackendExecutionError, match="preprocessor"):
            backend.search(
                str(sample),
                "rawtoken",
                config=SearchConfig(pre="replace.cmd", pre_glob=["*.txt"]),
            )


def test_cpu_backend_refuses_active_pre_and_allows_no_pre(tmp_path: Path) -> None:
    from tensor_grep.backends import cpu_backend

    sample = tmp_path / "a.txt"
    sample.write_text("rawtoken\n", encoding="utf-8")
    backend = CPUBackend()

    with pytest.raises(ConfigurationError, match="--pre"):
        backend.search(str(sample), "rawtoken", config=SearchConfig(pre="replace.cmd"))

    if cpu_backend._native_open_search_file_handle is None:
        with patch.object(cpu_backend, "_open_search_file", lambda p: open(p, "rb")):
            res = backend.search(
                str(sample),
                "rawtoken",
                config=SearchConfig(pre="replace.cmd", no_pre=True),
            )
    else:
        res = backend.search(
            str(sample),
            "rawtoken",
            config=SearchConfig(pre="replace.cmd", no_pre=True),
        )
    assert res.total_matches == 1


@patch("tensor_grep.core.pipeline.RipgrepBackend")
@patch("tensor_grep.core.pipeline.RustCoreBackend")
def test_pipeline_ast_with_pre_raises_configuration_error(mock_rust, mock_rg) -> None:
    mock_rg.return_value.is_available.return_value = True
    mock_rust.return_value.is_available.return_value = True

    with pytest.raises(ConfigurationError, match="--pre is not supported with --ast"):
        Pipeline(
            force_cpu=True,
            config=SearchConfig(
                ast=True,
                pre="replace.cmd",
                query_pattern="def $F(): $$$",
            ),
        )
