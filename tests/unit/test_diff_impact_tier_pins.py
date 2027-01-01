"""Compare every existing diff-impact payload scenario with origin/main tier pins."""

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

_CHANGED_TIERS = {
    "tests/unit/test_diff_impact.py::test_diff_impact_scenario_risk_pins#3": ("critical", "medium"),
    "tests/unit/test_diff_impact.py::test_real_repo_spaces_nonascii_and_deleted#1": (
        "critical",
        "critical",
    ),
    "tests/unit/test_diff_impact.py::test_real_repo_unicode_separator_filename#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact.py::test_uncalled_symbol_risk_cap_requires_complete_symbol_data[parsed]#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_autocrlf_crlf_working_tree_is_analysed_with_no_git_process#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_batch_session_is_closed_after_the_run#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_controls_ordinary_file_is_analyzed_and_deleted_file_keeps_its_handling#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_crlf_only_content_is_still_analysed#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_eol_attribute_crlf_working_tree_is_still_analysed#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_identity_clean_filter_is_still_analysed#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_sha256_repository_staged_blob_is_read_and_verified#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_sha256_repository_working_tree_is_bound_with_the_right_algorithm#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_staged_fifty_file_diff_uses_one_batch_process_not_per_file_spawns#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_symlink_replaced_by_a_regular_file_is_analysed_normally#1": (
        "critical",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_unstaged_control_still_uses_and_verifies_the_working_tree#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_unstaged_crlf_working_tree_with_autocrlf_is_not_a_hash_mismatch#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_unstaged_fifty_file_diff_spawns_no_content_process#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_valid_python_file_with_symbols_is_unchanged#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_valid_uppercase_python_file_with_symbols_reports_them[app.PY]#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_valid_uppercase_python_file_with_symbols_reports_them[app.Py]#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_valid_uppercase_python_file_with_symbols_reports_them[app.pY]#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_worktree_extraction_reads_a_snapshot_never_a_second_open_of_the_repo_file#1": (
        "critical",
        "medium",
    ),
    "tests/unit/test_symbol_graph_coverage_gaps.py::test_diff_impact_valid_file_has_no_unparsed_files#1": (
        "critical",
        "medium",
    ),
    # The old function is replaced or deleted, and another part of the change is not analysed.
    "tests/unit/test_diff_impact_hardening.py::test_staged_deleted_binary_and_submodule_paths_keep_their_handling#1": (
        "medium",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_overwrite_during_extraction_analyses_the_diffs_true_content#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_foreign_bytes_around_the_read_are_never_analysed[schedule0]#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_foreign_bytes_around_the_read_are_never_analysed[schedule1]#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_foreign_bytes_around_the_read_are_never_analysed[schedule2]#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_unstable_content_is_content_not_verified_and_stable_is_filter_transformed#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_overwrite_after_the_snapshot_cannot_change_what_is_analysed#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_file_edited_after_the_diff_was_taken_is_not_analysed#1": (
        "low",
        "critical",
    ),
    "tests/unit/test_diff_impact_hardening.py::test_snapshot_swapped_to_an_outside_symlink_with_identical_bytes_is_still_refused#1": (
        "low",
        "critical",
    ),
}
# Top-level assignments previously produced no symbols (falling back to 0.05 * changed_files);
# constant-aware extraction now emits a constant symbol with blast_radius_score 0.0.
_CHANGED_SCORES = {
    "tests/unit/test_diff_impact.py::test_real_merge_revision_is_incomplete_not_no_changes#2": (
        0.05,
        0.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_valid_symbol_free_python_file_stays_analyzed#1": (
        0.05,
        0.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_uppercase_suffix_symbol_free_valid_file_stays_analyzed#1": (
        0.05,
        0.0,
    ),
    # A removed function now counts as a changed symbol.
    "tests/unit/test_diff_impact_hardening.py::test_staged_deleted_binary_and_submodule_paths_keep_their_handling#1": (
        0.15,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_overwrite_during_extraction_analyses_the_diffs_true_content#1": (
        0.0,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_foreign_bytes_around_the_read_are_never_analysed[schedule0]#1": (
        0.05,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_foreign_bytes_around_the_read_are_never_analysed[schedule1]#1": (
        0.05,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_foreign_bytes_around_the_read_are_never_analysed[schedule2]#1": (
        0.05,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_unstable_content_is_content_not_verified_and_stable_is_filter_transformed#1": (
        0.05,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_overwrite_after_the_snapshot_cannot_change_what_is_analysed#1": (
        0.0,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_file_edited_after_the_diff_was_taken_is_not_analysed#1": (
        0.05,
        1.0,
    ),
    "tests/unit/test_diff_impact_hardening.py::test_snapshot_swapped_to_an_outside_symlink_with_identical_bytes_is_still_refused#1": (
        0.05,
        1.0,
    ),
}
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


def test_every_existing_diff_impact_scenario_matches_origin_main_pin(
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
    assert _CHANGED_TIERS.keys() <= expected.keys()
    assert _CHANGED_SCORES.keys() <= expected.keys()
    for scenario_id, pin in expected.items():
        if scenario_id not in actual:
            continue
        old_tier = pin["risk_tier"]
        new_tier = old_tier
        if scenario_id in _CHANGED_TIERS:
            assert _CHANGED_TIERS[scenario_id][0] == old_tier
            new_tier = _CHANGED_TIERS[scenario_id][1]
            if new_tier == "medium":
                assert "capped_uncalled_symbols" in actual[scenario_id]["risk_reasons"]
        old_score = pin["blast_radius_score"]
        new_score = old_score
        if scenario_id in _CHANGED_SCORES:
            assert _CHANGED_SCORES[scenario_id][0] == old_score
            new_score = _CHANGED_SCORES[scenario_id][1]
        assert (actual[scenario_id]["risk_tier"], actual[scenario_id]["blast_radius_score"]) == (
            new_tier,
            new_score,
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
