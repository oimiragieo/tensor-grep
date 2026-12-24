"""Best-of-N timing for the CI benchmark regression gate (benchmarks/run_benchmarks.py)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "benchmarks" / "run_benchmarks.py"


@pytest.fixture
def module(monkeypatch):
    monkeypatch.delenv("TENSOR_GREP_BENCH_SAMPLES", raising=False)
    monkeypatch.delenv("TENSOR_GREP_BENCH_STATISTIC", raising=False)
    spec = importlib.util.spec_from_file_location("run_benchmarks_timing_settings", _SCRIPT)
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded


def _fake_timings(monkeypatch, module, values):
    remaining = iter(values)
    monkeypatch.setattr(module, "run_cmd_timing", lambda *_a, **_k: next(remaining))


def test_defaults_are_median_of_three(module):
    assert module.resolve_timing_settings() == (3, "median")


def test_min_of_five_picks_the_min(module, monkeypatch):
    monkeypatch.setenv("TENSOR_GREP_BENCH_SAMPLES", "5")
    monkeypatch.setenv("TENSOR_GREP_BENCH_STATISTIC", "min")
    _fake_timings(monkeypatch, module, [0.5, 0.3, 0.2, 0.9, 0.4])
    samples, statistic = module.resolve_timing_settings()

    best, taken = module.collect_timing_samples(["x"], samples, statistic=statistic)

    assert (best, taken) == (0.2, [0.5, 0.3, 0.2, 0.9, 0.4])


@pytest.mark.parametrize("statistic", ["median", "min"])
def test_a_single_sample_is_reported_unchanged(module, monkeypatch, statistic):
    _fake_timings(monkeypatch, module, [0.7])
    assert module.collect_timing_samples(["x"], 1, statistic=statistic) == (0.7, [0.7])


@pytest.mark.parametrize(("name", "value"), [("SAMPLES", "0"), ("STATISTIC", "max")])
def test_invalid_settings_are_refused(module, monkeypatch, name, value):
    monkeypatch.setenv(f"TENSOR_GREP_BENCH_{name}", value)
    with pytest.raises(SystemExit):
        module.resolve_timing_settings()
