"""Compare every existing diff-impact payload scenario with its tier and score pin."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

# Scenarios emitted only on non-Windows runners (see matching skipif in the test module).
_LINUX_ONLY_SCENARIO_IDS = frozenset({
    "tests/unit/test_diff_impact.py::test_real_repo_binary_named_like_the_deletion_suffix#1",
})

_CAPTURED: list[dict[str, Any]] = []
_COUNTS: dict[str, int] = defaultdict(int)


def pytest_sessionstart() -> None:
    import tensor_grep.cli.diff_impact as di

    original = di.build_diff_blast_radius

    def capture(*args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = original(*args, **kwargs)
        node = os.environ.get("PYTEST_CURRENT_TEST", "").split(" (")[0]
        if node.startswith("tests/"):
            _COUNTS[node] += 1
            _CAPTURED.append({
                "scenario_id": f"{node}#{_COUNTS[node]}",
                "risk_tier": payload["risk_tier"],
                "blast_radius_score": payload["blast_radius_score"],
                "risk_reasons": payload.get("risk_reasons", []),
            })
        return payload

    di.build_diff_blast_radius = capture


def pytest_sessionfinish() -> None:
    output = os.environ.get("TG_DIFF_IMPACT_PIN_OUTPUT")
    if output:
        Path(output).write_text(json.dumps(_CAPTURED, indent=2) + "\n", encoding="utf-8")


def test_every_existing_diff_impact_scenario_matches_its_pin(
    tmp_path: Path, ci_hotspot_rows: list[tuple[str, float, float, str]]
) -> None:
    outer_started = time.perf_counter()
    root = Path(__file__).resolve().parents[2]
    expected_rows = json.loads(
        (Path(__file__).parent / "fixtures" / "diff_impact_tier_pins.json").read_text(
            encoding="utf-8"
        )
    )
    expected = {row["scenario_id"]: row for row in expected_rows}
    assert len(expected) == len(expected_rows)
    output = tmp_path / "captured.json"
    environment = os.environ.copy()
    environment["TG_DIFF_IMPACT_PIN_OUTPUT"] = str(output)
    environment["PYTHONPATH"] = os.pathsep.join([
        environment.get("PYTHONPATH", ""),
        str(Path(__file__).parent),
    ])
    command = [
        sys.executable,
        "-m",
        "pytest",
        "tests/unit/test_diff_impact.py",
        "tests/unit/test_diff_impact_hardening.py",
        "tests/unit/test_symbol_graph_coverage_gaps.py",
        "-q",
        "-o",
        "addopts=--import-mode=importlib --strict-markers --tb=short",
        "-p",
        "no:cacheprovider",
        "-p",
        "test_diff_impact_tier_pins",
        "--basetemp",
        str(tmp_path / "nested"),
    ]
    if pytest.version_tuple[:2] >= (9, 2):
        command.extend(["-o", "parametrize_long_str_id_strategy=legacy"])
    child_started = time.perf_counter()
    result = subprocess.run(
        command,
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=260,
        check=False,
    )
    child_seconds = time.perf_counter() - child_started
    actual_rows = json.loads(output.read_text(encoding="utf-8"))
    actual = {row["scenario_id"]: row for row in actual_rows}
    assert len(actual) == len(actual_rows)
    for scenario_id, pin in expected.items():
        if scenario_id not in actual:
            continue
        assert (actual[scenario_id]["risk_tier"], actual[scenario_id]["blast_radius_score"]) == (
            pin["risk_tier"],
            pin["blast_radius_score"],
        ), scenario_id
    missing = expected.keys() - actual.keys()
    extra = actual.keys() - expected.keys()
    assert not missing, f"missing captured scenarios: {sorted(missing)[:8]}"
    if sys.platform == "win32":
        assert not extra, f"unexpected extra scenarios on Windows: {sorted(extra)[:8]}"
    else:
        assert extra <= _LINUX_ONLY_SCENARIO_IDS, (
            f"unexpected extra scenarios on Linux: {sorted(extra - _LINUX_ONLY_SCENARIO_IDS)[:8]}"
        )
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
    parent_seconds = time.perf_counter() - outer_started - child_seconds
    ci_hotspot_rows.append(("tier-pin", child_seconds, parent_seconds, "none"))
