"""Negative-control and contract tests for scripts/verify_gpu_promotion_gate.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import verify_gpu_promotion_gate as gate  # noqa: E402


def _valid_tg_stdout() -> str:
    return json.dumps({
        "routing_backend": "NativeGpuBackend",
        "sidecar_used": False,
        "gpu_proof": True,
        "total_matches": 3,
        "matches": [
            {"file": "a.log", "line": 202, "text": "ERROR critical path failed"},
            {"file": "b.log", "line": 2, "text": "ERROR crlf match"},
            {"file": "b.log", "line": 3, "bytes": "YmFk/0VSUk9SIHJhdyBieXRlcw=="},
        ],
    })


def _valid_rg_stdout() -> str:
    events = [
        {
            "type": "match",
            "data": {
                "path": {"text": "a.log"},
                "line_number": 202,
                "lines": {"text": "ERROR critical path failed\n"},
            },
        },
        {
            "type": "match",
            "data": {
                "path": {"text": "b.log"},
                "line_number": 2,
                "lines": {"text": "ERROR crlf match\r\n"},
            },
        },
        {
            "type": "match",
            "data": {
                "path": {"text": "b.log"},
                "line_number": 3,
                "lines": {"bytes": "YmFk/0VSUk9SIHJhdyBieXRlcwo="},
            },
        },
    ]
    return "\n".join(json.dumps(event) for event in events)


def test_builtin_fail_closed_contract_passes() -> None:
    ok, cases = gate.verify_fail_closed_contract()
    assert ok is True
    assert len(cases) >= 18
    assert all(case["passed"] for case in cases)


@pytest.mark.parametrize("bad_status", ["FAIL", "ERROR", "SKIP", "UNSUPPORTED", None])
def test_non_pass_cpu_or_rg_status_denied(bad_status: str | None) -> None:
    cpu_bad = gate._make_synthetic_receipt(cpu_status=bad_status or "MISSING")
    if bad_status is None:
        cpu_bad["rows"][0]["tg_cpu"].pop("status")
    verdict_cpu = gate.evaluate_gpu_promotion_gate(cpu_bad)
    assert verdict_cpu["promotion_proof"] is False
    assert "cpu_status_not_pass_1GB" in verdict_cpu["blockers"]

    rg_bad = gate._make_synthetic_receipt(rg_status=bad_status or "MISSING")
    if bad_status is None:
        rg_bad["rows"][1]["rg"].pop("status")
    verdict_rg = gate.evaluate_gpu_promotion_gate(rg_bad)
    assert verdict_rg["promotion_proof"] is False
    assert "rg_status_not_pass_5GB" in verdict_rg["blockers"]


@pytest.mark.parametrize("bad_timing", [True, False, 0, -0.5, float("nan"), float("inf"), "0.1"])
def test_bool_nonfinite_or_nonpositive_timing_denied(bad_timing: object) -> None:
    receipt = gate._make_synthetic_receipt(gpu_1gb_s=bad_timing)
    verdict = gate.evaluate_gpu_promotion_gate(receipt)
    assert verdict["promotion_proof"] is False
    assert "invalid_timing_1GB" in verdict["blockers"]


@pytest.mark.parametrize("bad_literal", ["NaN", "Infinity", "-Infinity", "1e400"])
def test_receipt_json_parser_rejects_nonfinite_literals(tmp_path: Path, bad_literal: str) -> None:
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(
        f'{{"rows": [{{"size_label": "1GB", "tg_gpu": {{"median_s": {bad_literal}}}}}], '
        f'"correctness_checks": []}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Non-finite"):
        gate.load_receipt_file(receipt_path)

    exit_code = gate.main([
        "--no-live-probe",
        "--receipt",
        str(receipt_path),
        "--require-proof",
    ])
    assert exit_code == 1


def test_duplicate_size_label_in_rows_or_checks_denied() -> None:
    receipt = gate._make_synthetic_receipt()
    # Second 1GB row has failing values; duplicate detection must fail closed, not overwrite.
    good_row = dict(receipt["rows"][0])
    receipt["rows"].append(good_row)
    verdict_row = gate.evaluate_gpu_promotion_gate(receipt)
    assert verdict_row["promotion_proof"] is False
    assert "duplicate_size_label_row_1GB" in verdict_row["blockers"]

    receipt2 = gate._make_synthetic_receipt()
    receipt2["correctness_checks"].append(dict(receipt2["correctness_checks"][1]))
    verdict_chk = gate.evaluate_gpu_promotion_gate(receipt2)
    assert verdict_chk["promotion_proof"] is False
    assert "duplicate_size_label_correctness_5GB" in verdict_chk["blockers"]


def test_insufficient_or_missing_corpus_bytes_denied() -> None:
    too_small_1gb = gate._make_synthetic_receipt(corpus_1gb_bytes=1_073_741_823)
    v1 = gate.evaluate_gpu_promotion_gate(too_small_1gb)
    assert v1["promotion_proof"] is False
    assert "insufficient_or_missing_corpus_bytes_1GB" in v1["blockers"]

    missing_5gb = gate._make_synthetic_receipt(corpus_5gb_bytes=None)
    v2 = gate.evaluate_gpu_promotion_gate(missing_5gb)
    assert v2["promotion_proof"] is False
    assert "insufficient_or_missing_corpus_bytes_5GB" in v2["blockers"]

    bool_bytes = gate._make_synthetic_receipt()
    bool_bytes["rows"][0]["corpus_bytes"] = True
    v3 = gate.evaluate_gpu_promotion_gate(bool_bytes)
    assert v3["promotion_proof"] is False
    assert "insufficient_or_missing_corpus_bytes_1GB" in v3["blockers"]


def test_run_id_and_artifact_sha256_linkage_and_gpu_proof_enforced() -> None:
    missing_run = gate._make_synthetic_receipt(run_id=None)
    v1 = gate.evaluate_gpu_promotion_gate(missing_run)
    assert v1["promotion_proof"] is False
    assert "missing_or_mismatched_run_id_1GB" in v1["blockers"]

    bad_sha = gate._make_synthetic_receipt(artifact_sha256="not-a-sha256")
    v2 = gate.evaluate_gpu_promotion_gate(bad_sha)
    assert v2["promotion_proof"] is False
    assert "missing_or_mismatched_artifact_sha256_1GB" in v2["blockers"]

    no_gpu_proof = gate._make_synthetic_receipt(gpu_proof=False)
    v3 = gate.evaluate_gpu_promotion_gate(no_gpu_proof)
    assert v3["promotion_proof"] is False
    assert "gpu_proof_not_true_1GB" in v3["blockers"]


def test_live_parity_outputs_happy_path_and_negative_controls() -> None:
    ok = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=_valid_tg_stdout(),
        cpu_returncode=0,
        cpu_stdout=_valid_tg_stdout(),
        rg_available=True,
        rg_returncode=0,
        rg_stdout=_valid_rg_stdout(),
    )
    assert ok["native_gpu_executed"] is True
    assert ok["parity_verified"] is True
    assert ok["cpu_parity_equal"] is True
    assert ok["rg_parity_equal"] is True

    # Missing or failing rg must NEVER set rg_parity_equal=True or parity_verified=True.
    missing_rg = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=_valid_tg_stdout(),
        cpu_returncode=0,
        cpu_stdout=_valid_tg_stdout(),
        rg_available=False,
        rg_returncode=None,
        rg_stdout="",
    )
    assert missing_rg["rg_parity_equal"] is False
    assert missing_rg["parity_verified"] is False

    failed_rg = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=_valid_tg_stdout(),
        cpu_returncode=0,
        cpu_stdout=_valid_tg_stdout(),
        rg_available=True,
        rg_returncode=2,
        rg_stdout="",
        rg_stderr="rg error",
    )
    assert failed_rg["rg_parity_equal"] is False
    assert failed_rg["parity_verified"] is False

    # Empty matches must be denied even when gpu/cpu/rg all return [].
    empty_tg = json.dumps({
        "routing_backend": "NativeGpuBackend",
        "sidecar_used": False,
        "gpu_proof": True,
        "total_matches": 0,
        "matches": [],
    })
    empty_res = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=empty_tg,
        cpu_returncode=0,
        cpu_stdout=empty_tg,
        rg_available=True,
        rg_returncode=0,
        rg_stdout="",
    )
    assert empty_res["parity_verified"] is False
    assert empty_res["cpu_parity_equal"] is False

    # Malformed CPU JSON must fail closed cleanly (no unhandled JSONDecodeError).
    bad_cpu_json = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=_valid_tg_stdout(),
        cpu_returncode=0,
        cpu_stdout="{not json",
        rg_available=True,
        rg_returncode=0,
        rg_stdout=_valid_rg_stdout(),
    )
    assert bad_cpu_json["parity_verified"] is False
    assert bad_cpu_json["cpu_parity_equal"] is False

    # Malformed matches schema (missing line_number/line or non-dict match) must be denied.
    bad_schema = json.dumps({
        "routing_backend": "NativeGpuBackend",
        "sidecar_used": False,
        "gpu_proof": True,
        "matches": [{"file": "a.log", "text": "ERROR critical path failed"}],
    })
    bad_schema_res = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=bad_schema,
        cpu_returncode=0,
        cpu_stdout=bad_schema,
        rg_available=True,
        rg_returncode=0,
        rg_stdout=_valid_rg_stdout(),
    )
    assert bad_schema_res["parity_verified"] is False


def test_discover_tg_binary_ignores_path_and_confines_to_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / "rust_core" / "target" / "release").mkdir(parents=True)
    path_bin_dir = tmp_path / "on_path"
    path_bin_dir.mkdir(parents=True)
    exe_name = "tg.exe" if gate.os.name == "nt" else "tg"
    rogue_tg = path_bin_dir / exe_name
    rogue_tg.write_text("rogue", encoding="utf-8")

    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    monkeypatch.setenv("PATH", str(path_bin_dir))

    # Without explicit --tg-binary, PATH binary must NOT be discovered.
    assert gate.discover_tg_binary(repo_root=fake_repo) is None

    # Explicit --tg-binary still works.
    assert (
        gate.discover_tg_binary(explicit_path=rogue_tg, repo_root=fake_repo) == rogue_tg.resolve()
    )

    # Repository target binary IS discovered when present.
    repo_tg = fake_repo / "rust_core" / "target" / "release" / exe_name
    repo_tg.write_text("repo", encoding="utf-8")
    monkeypatch.setattr(gate, "_binary_supports_native_gpu", lambda _p: False)
    assert gate.discover_tg_binary(repo_root=fake_repo) == repo_tg.resolve()

    # CARGO_TARGET_DIR outside repo_root must NOT be auto-executed.
    outside_target = tmp_path / "outside_target"
    (outside_target / "release").mkdir(parents=True)
    (outside_target / "release" / exe_name).write_text("outside", encoding="utf-8")
    monkeypatch.setenv("CARGO_TARGET_DIR", str(outside_target))
    assert gate.discover_tg_binary(repo_root=fake_repo) == repo_tg.resolve()

    # Parent symlink/junction at rust_core/target pointing outside repo_root must NOT execute.
    import shutil
    import subprocess

    monkeypatch.delenv("CARGO_TARGET_DIR", raising=False)
    target_dir = fake_repo / "rust_core" / "target"
    shutil.rmtree(target_dir)
    cmd_bin = shutil.which("cmd")
    if gate.os.name == "nt" and cmd_bin is not None:
        proc = subprocess.run(
            [cmd_bin, "/c", "mklink", "/J", str(target_dir), str(outside_target)],
            capture_output=True,
            text=True,
        )
        created = proc.returncode == 0 and target_dir.exists()
    else:
        try:
            target_dir.symlink_to(outside_target, target_is_directory=True)
            created = True
        except OSError:
            created = False
    if created:
        assert gate.discover_tg_binary(repo_root=fake_repo) is None


def test_cross_scale_provenance_corpus_bytes_overflow_and_schema_negative_controls() -> None:
    import copy

    # 1. Cross-scale run_id / artifact_sha256 mismatch without top-level pins.
    receipt_run = copy.deepcopy(gate._make_synthetic_receipt())
    receipt_run.pop("run_id", None)
    receipt_run["rows"][1]["run_id"] = "run-other"
    receipt_run["correctness_checks"][1]["run_id"] = "run-other"
    res_run = gate.evaluate_gpu_promotion_gate(receipt_run)
    assert res_run["promotion_proof"] is False
    assert "cross_scale_run_id_mismatch" in res_run["blockers"]

    # 2. Missing corpus_bytes in correctness check denied.
    receipt_cb = copy.deepcopy(gate._make_synthetic_receipt())
    del receipt_cb["correctness_checks"][0]["corpus_bytes"]
    res_cb = gate.evaluate_gpu_promotion_gate(receipt_cb)
    assert res_cb["promotion_proof"] is False
    assert "correctness_corpus_bytes_mismatch_1GB" in res_cb["blockers"]

    # 3. Oversized integer timing causing float OverflowError rejected cleanly.
    receipt_ov = copy.deepcopy(gate._make_synthetic_receipt())
    receipt_ov["rows"][0]["rg"]["median_s"] = 10**400
    res_ov = gate.evaluate_gpu_promotion_gate(receipt_ov)
    assert res_ov["promotion_proof"] is False
    assert "invalid_timing_1GB" in res_ov["blockers"]

    # 4. Missing total_matches / invalid alt line / missing text+bytes denied cleanly.
    bad_total = json.dumps({"matches": [{"file": "a.py", "line": 1, "text": "x"}]})
    out_total = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=bad_total,
        cpu_returncode=0,
        cpu_stdout=bad_total,
        rg_available=False,
        rg_returncode=None,
        rg_stdout="",
    )
    assert out_total["parity_verified"] is False
    assert "total_matches" in (out_total.get("reason") or "")

    bad_alt = json.dumps({
        "matches": [{"file": "a.py", "line": 1, "line_number": True, "text": "x"}],
        "total_matches": 1,
    })
    out_alt = gate.evaluate_live_parity_outputs(
        gpu_returncode=0,
        gpu_stdout=bad_alt,
        cpu_returncode=0,
        cpu_stdout=bad_alt,
        rg_available=False,
        rg_returncode=None,
        rg_stdout="",
    )
    assert out_alt["parity_verified"] is False
