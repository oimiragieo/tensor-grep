"""Verify the CUDA NativeGpuBackend GPU promotion gate with fail-closed invariants.

Probes local GPU hardware/toolchain (`nvidia-smi`, `nvcc`, CUDA-enabled `tg` binary),
optionally runs a bounded live parity probe (`tg --gpu-device-ids` vs `tg --cpu` vs `rg`),
evaluates any supplied 1GB/5GB benchmark receipt, and enforces that `promotion_proof` is
True ONLY when:
  1. `sidecar_used is False`, `routing_backend == "NativeGpuBackend"`, and `gpu_proof is True`,
  2. `parity_verified is True` across all required scales (`1GB` and `5GB`), with unique
     `size_label` rows/checks, verified `corpus_bytes` thresholds, and matching `run_id` +
     `artifact_sha256` linkage, AND
  3. All three engines (`tg_gpu`, `tg_cpu`, `rg`) report `status == "PASS"` with valid positive
     finite non-boolean timings where `tg_gpu.median_s < rg.median_s` and `< tg_cpu.median_s`
     on both `1GB` and `5GB` corpora.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
REQUIRED_SCALES: tuple[str, ...] = ("1GB", "5GB")
REQUIRED_SCALE_MIN_BYTES: dict[str, int] = {
    "1GB": 1_073_741_824,
    "5GB": 5_368_709_120,
}
EXPECTED_LIVE_PROBE_MATCH_COUNT = 3
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _reject_non_finite_json_constant(value: str) -> Any:
    raise ValueError(f"Non-finite JSON constant is forbidden: {value}")


def _parse_finite_json_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"Non-finite JSON float literal is forbidden: {raw}")
    return value


def _loads_strict_json(raw: str) -> Any:
    return json.loads(
        raw,
        parse_constant=_reject_non_finite_json_constant,
        parse_float=_parse_finite_json_float,
    )


def _parse_positive_timing(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        fval = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    if not math.isfinite(fval) or fval <= 0.0:
        return None
    return fval


def _is_valid_positive_timing(value: Any) -> bool:
    return _parse_positive_timing(value) is not None


def _is_valid_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.fullmatch(value.strip()))


def _run_subprocess(
    command: list[str],
    *,
    timeout_s: int = 30,
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            command,
            cwd=ROOT_DIR,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def probe_nvidia_smi() -> dict[str, Any]:
    binary = shutil.which("nvidia-smi")
    if binary is None:
        return {
            "available": False,
            "binary": None,
            "gpus": [],
            "error": "nvidia-smi not found on PATH",
        }
    result = _run_subprocess([
        binary,
        "--query-gpu=index,name,driver_version,memory.total",
        "--format=csv,noheader",
    ])
    if result is None or result.returncode != 0:
        return {
            "available": False,
            "binary": binary,
            "gpus": [],
            "error": (result.stderr.strip() if result is not None else "nvidia-smi failed"),
        }
    gpus: list[dict[str, str]] = []
    for raw_line in result.stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) >= 4:
            gpus.append({
                "index": parts[0],
                "name": parts[1],
                "driver_version": parts[2],
                "memory_total": parts[3],
            })
        else:
            gpus.append({"raw": line})
    return {
        "available": bool(gpus),
        "binary": binary,
        "gpus": gpus,
        "error": None if gpus else "nvidia-smi returned no GPU entries",
    }


def probe_nvcc() -> dict[str, Any]:
    binary = shutil.which("nvcc")
    if binary is None:
        return {
            "available": False,
            "binary": None,
            "version": None,
            "error": "nvcc not found on PATH",
        }
    result = _run_subprocess([binary, "--version"])
    if result is None or result.returncode != 0:
        return {
            "available": False,
            "binary": binary,
            "version": None,
            "error": (result.stderr.strip() if result is not None else "nvcc --version failed"),
        }
    match = re.search(r"release\s+([0-9]+\.[0-9]+)", result.stdout)
    return {
        "available": True,
        "binary": binary,
        "version": match.group(1) if match else result.stdout.strip().splitlines()[-1],
        "error": None,
    }


def _binary_supports_native_gpu(binary: Path) -> bool:
    with tempfile.TemporaryDirectory(prefix="tg_cuda_probe_") as tmp_dir:
        probe_file = Path(tmp_dir) / "probe.log"
        probe_file.write_text("ERROR probe\n", encoding="utf-8")
        result = _run_subprocess(
            [
                str(binary),
                "search",
                "--fixed-strings",
                "--gpu-device-ids",
                "0",
                "--json",
                "ERROR",
                str(probe_file),
            ],
            timeout_s=15,
        )
        if result is None or result.returncode != 0:
            return False
        try:
            payload = _loads_strict_json(result.stdout)
        except (json.JSONDecodeError, ValueError):
            return False
        return (
            isinstance(payload, dict)
            and payload.get("routing_backend") == "NativeGpuBackend"
            and payload.get("sidecar_used") is False
            and payload.get("gpu_proof") is True
        )


def discover_tg_binary(
    explicit_path: Path | None = None,
    *,
    repo_root: Path | None = None,
) -> Path | None:
    if explicit_path is not None:
        resolved = explicit_path.expanduser().resolve()
        return resolved if resolved.is_file() else None

    base_root = (repo_root or ROOT_DIR).resolve()
    exe_name = "tg.exe" if os.name == "nt" else "tg"
    candidates: list[Path] = [
        base_root / "rust_core" / "target" / "release" / exe_name,
        base_root / "rust_core" / "target" / "debug" / exe_name,
    ]
    cargo_target = os.environ.get("CARGO_TARGET_DIR")
    if cargo_target:
        raw_target = Path(cargo_target).expanduser()
        target_root = (
            raw_target if raw_target.is_absolute() else (base_root / raw_target)
        ).resolve()
        if target_root.is_relative_to(base_root):
            candidates = [
                target_root / "release" / exe_name,
                target_root / "debug" / exe_name,
                *candidates,
            ]

    existing: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate.is_symlink():
            continue
        if candidate.is_file():
            resolved = candidate.resolve()
            if not resolved.is_relative_to(base_root):
                continue
            if resolved not in seen:
                seen.add(resolved)
                existing.append(resolved)

    for candidate in existing:
        if _binary_supports_native_gpu(candidate):
            return candidate
    return existing[0] if existing else None


def _extract_tg_signatures(
    payload: dict[str, Any],
) -> list[tuple[str, int, str, str]]:
    if not isinstance(payload, dict):
        raise ValueError("tg JSON payload must be an object")
    matches = payload.get("matches")
    if not isinstance(matches, list):
        raise ValueError("tg JSON payload 'matches' must be a list")

    signatures: list[tuple[str, int, str, str]] = []
    for index, item in enumerate(matches):
        if not isinstance(item, dict):
            raise ValueError(f"tg match entry at index {index} must be an object")
        file_raw = item.get("file")
        if not _is_valid_nonempty_str(file_raw):
            raise ValueError(f"tg match entry at index {index} missing valid 'file'")

        has_line = "line" in item
        has_line_number = "line_number" in item
        if not has_line and not has_line_number:
            raise ValueError(f"tg match entry at index {index} missing 'line' / 'line_number'")
        if has_line:
            line_v = item["line"]
            if isinstance(line_v, bool) or not isinstance(line_v, int) or line_v <= 0:
                raise ValueError(f"tg match entry at index {index} has invalid 'line'")
        if has_line_number:
            ln_v = item["line_number"]
            if isinstance(ln_v, bool) or not isinstance(ln_v, int) or ln_v <= 0:
                raise ValueError(f"tg match entry at index {index} has invalid 'line_number'")
        if has_line and has_line_number and item["line"] != item["line_number"]:
            raise ValueError(f"tg match entry at index {index} has conflicting line fields")
        raw_line: int = item["line"] if has_line else item["line_number"]

        text_val = item.get("text")
        bytes_val = item.get("bytes")
        has_text = "text" in item and text_val is not None
        has_bytes = "bytes" in item and bytes_val is not None
        if not has_text and not has_bytes:
            raise ValueError(f"tg match entry at index {index} missing both 'text' and 'bytes'")
        if has_text and not isinstance(text_val, str):
            raise ValueError(f"tg match entry at index {index} has non-string 'text'")
        normalized_text = (
            text_val.removesuffix("\r\n").removesuffix("\n").removesuffix("\r")
            if isinstance(text_val, str)
            else ""
        )
        normalized_bytes = ""
        if has_bytes:
            if not isinstance(bytes_val, str) or not bytes_val:
                raise ValueError(f"tg match entry at index {index} has invalid 'bytes'")
            try:
                raw_bytes = base64.b64decode(bytes_val, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(
                    f"tg match entry at index {index} has invalid base64 'bytes'"
                ) from exc
            raw_bytes = raw_bytes.removesuffix(b"\r\n").removesuffix(b"\n").removesuffix(b"\r")
            normalized_bytes = base64.b64encode(raw_bytes).decode("ascii")

        signatures.append((
            str(file_raw).replace("\\", "/"),
            raw_line,
            normalized_text,
            normalized_bytes,
        ))

    if "total_matches" not in payload or payload.get("total_matches") is None:
        raise ValueError("tg JSON payload missing required 'total_matches'")
    total_matches = payload.get("total_matches")
    if (
        isinstance(total_matches, bool)
        or not isinstance(total_matches, int)
        or total_matches != len(signatures)
    ):
        raise ValueError(
            f"tg JSON payload total_matches ({total_matches!r}) != len(matches) ({len(signatures)})"
        )

    signatures.sort()
    return signatures


def _extract_rg_signatures(stdout: str) -> list[tuple[str, int, str, str]]:
    signatures: list[tuple[str, int, str, str]] = []
    for raw_line in stdout.splitlines():
        if not raw_line.strip():
            continue
        event = _loads_strict_json(raw_line)
        if not isinstance(event, dict):
            raise ValueError("rg JSON line must decode to an object")
        if event.get("type") != "match":
            continue
        data = event.get("data")
        if not isinstance(data, dict):
            raise ValueError("rg match event 'data' must be an object")
        path_obj = data.get("path")
        path_text = path_obj.get("text") if isinstance(path_obj, dict) else None
        if not _is_valid_nonempty_str(path_text):
            raise ValueError("rg match event missing valid data.path.text")
        line_number = data.get("line_number")
        if isinstance(line_number, bool) or not isinstance(line_number, int) or line_number <= 0:
            raise ValueError("rg match event missing positive integer data.line_number")
        lines_obj = data.get("lines")
        if not isinstance(lines_obj, dict):
            raise ValueError("rg match event missing object data.lines")
        text_val = lines_obj.get("text")
        bytes_val = lines_obj.get("bytes")
        has_text = "text" in lines_obj and text_val is not None
        has_bytes = "bytes" in lines_obj and bytes_val is not None
        if not has_text and not has_bytes:
            raise ValueError("rg match event missing both lines.text and lines.bytes")
        if has_text:
            if not isinstance(text_val, str):
                raise ValueError("rg match event lines.text must be a string")
            text_val = text_val.removesuffix("\r\n").removesuffix("\n").removesuffix("\r")
        if has_bytes:
            if not isinstance(bytes_val, str) or not bytes_val:
                raise ValueError("rg match event lines.bytes must be a non-empty string")
            try:
                raw_bytes = base64.b64decode(bytes_val, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("rg match event lines.bytes is invalid base64") from exc
            raw_bytes = raw_bytes.removesuffix(b"\r\n").removesuffix(b"\n").removesuffix(b"\r")
            bytes_val = base64.b64encode(raw_bytes).decode("ascii")
        signatures.append((
            str(path_text).replace("\\", "/"),
            line_number,
            text_val if isinstance(text_val, str) else "",
            bytes_val if isinstance(bytes_val, str) else "",
        ))
    signatures.sort()
    return signatures


def evaluate_live_parity_outputs(
    *,
    gpu_returncode: int | None,
    gpu_stdout: str,
    gpu_stderr: str = "",
    cpu_returncode: int | None,
    cpu_stdout: str,
    cpu_stderr: str = "",
    rg_available: bool,
    rg_returncode: int | None,
    rg_stdout: str,
    rg_stderr: str = "",
    tg_gpu_ms: float | None = None,
    tg_cpu_ms: float | None = None,
    rg_ms: float | None = None,
    expected_match_count: int = EXPECTED_LIVE_PROBE_MATCH_COUNT,
) -> dict[str, Any]:
    if gpu_returncode is None or gpu_returncode != 0:
        reason = gpu_stderr.strip() or "execution failed"
        return {
            "executed": False,
            "native_gpu_executed": False,
            "sidecar_used": None,
            "routing_backend": None,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "tg_gpu_ms": tg_gpu_ms,
            "tg_cpu_ms": tg_cpu_ms,
            "rg_ms": rg_ms,
            "reason": f"tg GPU probe failed: {reason}",
        }

    try:
        gpu_payload = _loads_strict_json(gpu_stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "executed": False,
            "native_gpu_executed": False,
            "sidecar_used": None,
            "routing_backend": None,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "tg_gpu_ms": tg_gpu_ms,
            "tg_cpu_ms": tg_cpu_ms,
            "rg_ms": rg_ms,
            "reason": f"invalid JSON from tg GPU probe: {exc}",
        }

    if not isinstance(gpu_payload, dict):
        return {
            "executed": False,
            "native_gpu_executed": False,
            "sidecar_used": None,
            "routing_backend": None,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "tg_gpu_ms": tg_gpu_ms,
            "tg_cpu_ms": tg_cpu_ms,
            "rg_ms": rg_ms,
            "reason": "tg GPU probe JSON root must be an object",
        }

    routing_backend = gpu_payload.get("routing_backend")
    sidecar_used = gpu_payload.get("sidecar_used")
    gpu_proof_field = gpu_payload.get("gpu_proof")
    native_gpu_executed = (
        routing_backend == "NativeGpuBackend" and sidecar_used is False and gpu_proof_field is True
    )

    try:
        gpu_sigs = _extract_tg_signatures(gpu_payload)
    except ValueError as exc:
        return {
            "executed": True,
            "native_gpu_executed": native_gpu_executed,
            "sidecar_used": sidecar_used,
            "routing_backend": routing_backend,
            "gpu_proof_field": gpu_proof_field,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "tg_gpu_ms": tg_gpu_ms,
            "tg_cpu_ms": tg_cpu_ms,
            "rg_ms": rg_ms,
            "reason": f"invalid tg GPU match schema: {exc}",
        }

    if cpu_returncode is None or cpu_returncode != 0:
        reason = cpu_stderr.strip() or "tg CPU parity probe failed"
        return {
            "executed": True,
            "native_gpu_executed": native_gpu_executed,
            "sidecar_used": sidecar_used,
            "routing_backend": routing_backend,
            "gpu_proof_field": gpu_proof_field,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "tg_gpu_ms": tg_gpu_ms,
            "tg_cpu_ms": tg_cpu_ms,
            "rg_ms": rg_ms,
            "reason": reason,
        }

    try:
        cpu_payload = _loads_strict_json(cpu_stdout)
        cpu_sigs = _extract_tg_signatures(cpu_payload)
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "executed": True,
            "native_gpu_executed": native_gpu_executed,
            "sidecar_used": sidecar_used,
            "routing_backend": routing_backend,
            "gpu_proof_field": gpu_proof_field,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "tg_gpu_ms": tg_gpu_ms,
            "tg_cpu_ms": tg_cpu_ms,
            "rg_ms": rg_ms,
            "reason": f"invalid JSON/schema from tg CPU probe: {exc}",
        }

    rg_sigs: list[tuple[str, int, str, str]] | None = None
    rg_error: str | None = None
    if not rg_available:
        rg_error = "rg binary not available for parity verification"
    elif rg_returncode is None or rg_returncode != 0:
        detail = rg_stderr.strip() or f"exit={rg_returncode}"
        rg_error = f"rg parity probe failed: {detail}"
    else:
        try:
            rg_sigs = _extract_rg_signatures(rg_stdout)
        except (json.JSONDecodeError, ValueError) as exc:
            rg_error = f"invalid JSON/schema from rg parity probe: {exc}"

    count_ok = len(gpu_sigs) == expected_match_count and len(cpu_sigs) == expected_match_count
    cpu_parity = count_ok and (gpu_sigs == cpu_sigs)
    rg_parity = (
        rg_sigs is not None
        and len(rg_sigs) == expected_match_count
        and count_ok
        and (gpu_sigs == rg_sigs)
    )
    parity_verified = cpu_parity and rg_parity

    if native_gpu_executed and parity_verified:
        reason = (
            "live NativeGpuBackend parity verified (micro-corpus only; not 1GB/5GB scale proof)"
        )
    elif rg_error is not None:
        reason = f"live GPU probe did not establish rg parity: {rg_error}"
    elif not count_ok:
        reason = (
            f"live GPU probe match count mismatch: expected {expected_match_count}, "
            f"got gpu={len(gpu_sigs)} cpu={len(cpu_sigs)}"
        )
    else:
        reason = (
            "live GPU probe did not establish native parity "
            f"(routing_backend={routing_backend}, sidecar_used={sidecar_used}, "
            f"gpu_proof={gpu_proof_field}, parity_verified={parity_verified})"
        )

    return {
        "executed": True,
        "native_gpu_executed": native_gpu_executed,
        "sidecar_used": sidecar_used,
        "routing_backend": routing_backend,
        "gpu_proof_field": gpu_proof_field,
        "parity_verified": parity_verified,
        "cpu_parity_equal": cpu_parity,
        "rg_parity_equal": rg_parity,
        "total_matches": len(gpu_sigs),
        "tg_gpu_ms": tg_gpu_ms,
        "tg_cpu_ms": tg_cpu_ms,
        "rg_ms": rg_ms,
        "reason": reason,
    }


def run_live_parity_probe(
    *,
    tg_binary: Path | None,
    rg_binary: str | None,
    device_id: int,
) -> dict[str, Any]:
    if tg_binary is None:
        return {
            "executed": False,
            "native_gpu_executed": False,
            "sidecar_used": None,
            "routing_backend": None,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "reason": "no compiled tg binary found to probe NativeGpuBackend",
        }

    with tempfile.TemporaryDirectory(prefix="tg_gpu_gate_probe_") as tmp_dir:
        corpus_dir = Path(tmp_dir)
        sample_a = corpus_dir / "a.log"
        sample_b = corpus_dir / "b.log"
        filler = "INFO steady state service ok\n" * 200
        sample_a.write_text(
            f"{filler}\nERROR critical path failed\n{filler}",
            encoding="utf-8",
        )
        sample_b.write_bytes(
            b"INFO crlf line\r\nERROR crlf match\r\n" + b"bad\xffERROR raw bytes\n"
        )
        pattern = "ERROR"

        t0 = time.perf_counter()
        gpu_proc = _run_subprocess([
            str(tg_binary),
            "search",
            "--fixed-strings",
            "--gpu-device-ids",
            str(device_id),
            "--json",
            pattern,
            str(corpus_dir),
        ])
        gpu_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        t1 = time.perf_counter()
        cpu_proc = _run_subprocess([
            str(tg_binary),
            "search",
            "--fixed-strings",
            "--cpu",
            "--json",
            pattern,
            str(corpus_dir),
        ])
        cpu_ms = round((time.perf_counter() - t1) * 1000.0, 3)

        rg_ms: float | None = None
        rg_proc: subprocess.CompletedProcess[str] | None = None
        if rg_binary is not None:
            t2 = time.perf_counter()
            rg_proc = _run_subprocess([
                rg_binary,
                "--json",
                "--fixed-strings",
                pattern,
                str(corpus_dir),
            ])
            rg_ms = round((time.perf_counter() - t2) * 1000.0, 3)

        return evaluate_live_parity_outputs(
            gpu_returncode=gpu_proc.returncode if gpu_proc is not None else None,
            gpu_stdout=gpu_proc.stdout if gpu_proc is not None else "",
            gpu_stderr=gpu_proc.stderr if gpu_proc is not None else "execution failed",
            cpu_returncode=cpu_proc.returncode if cpu_proc is not None else None,
            cpu_stdout=cpu_proc.stdout if cpu_proc is not None else "",
            cpu_stderr=cpu_proc.stderr if cpu_proc is not None else "execution failed",
            rg_available=rg_binary is not None,
            rg_returncode=rg_proc.returncode if rg_proc is not None else None,
            rg_stdout=rg_proc.stdout if rg_proc is not None else "",
            rg_stderr=rg_proc.stderr if rg_proc is not None else "rg execution failed",
            tg_gpu_ms=gpu_ms,
            tg_cpu_ms=cpu_ms,
            rg_ms=rg_ms,
            expected_match_count=EXPECTED_LIVE_PROBE_MATCH_COUNT,
        )


def parse_receipt_json(raw: str) -> dict[str, Any]:
    loaded = _loads_strict_json(raw)
    if not isinstance(loaded, dict):
        raise ValueError("receipt JSON root must be an object")
    return loaded


def load_receipt_file(path: Path) -> dict[str, Any]:
    return parse_receipt_json(path.read_text(encoding="utf-8"))


def evaluate_gpu_promotion_gate(
    receipt: dict[str, Any] | None,
    *,
    required_scales: tuple[str, ...] = REQUIRED_SCALES,
) -> dict[str, Any]:
    """Evaluate strict fail-closed invariants for GPU promotion proof.

    `promotion_proof` is True ONLY when:
      1. A benchmark receipt is provided with unique `size_label` rows and correctness checks
         for every required scale (`1GB`, `5GB`),
      2. Each row satisfies the measured `corpus_bytes` threshold (`>= 1 GiB` / `>= 5 GiB`) and
         carries matching `run_id` + `artifact_sha256` linkage with its correctness check,
      3. Every GPU row used `routing_backend == "NativeGpuBackend"`, `sidecar_used is False`, and
         `gpu_proof is True`,
      4. `parity_verified is True` at every required scale (`status == "PASS"` and all five
         parity equality booleans `is True`), AND
      5. All three engines (`tg_gpu`, `tg_cpu`, `rg`) report `status == "PASS"` with valid
         positive finite non-boolean `median_s` where GPU beats BOTH `rg` and `tg_cpu` at every
         required scale.
    """
    if receipt is None:
        return {
            "promotion_proof": False,
            "sidecar_used": None,
            "parity_verified": False,
            "speedup_verified": False,
            "required_scales": list(required_scales),
            "passing_scales": [],
            "blockers": ["missing_scale_benchmark_receipt"],
            "reason": (
                "1GB and 5GB benchmark receipt not provided; promotion_proof remains false "
                "until real CUDA NativeGpuBackend (sidecar_used=false) proves byte parity and "
                "beats both rg and tg_cpu on 1GB and 5GB corpora"
            ),
        }

    if not isinstance(receipt, dict):
        return {
            "promotion_proof": False,
            "sidecar_used": None,
            "parity_verified": False,
            "speedup_verified": False,
            "required_scales": list(required_scales),
            "passing_scales": [],
            "blockers": ["invalid_receipt_root"],
            "reason": "GPU promotion gate blocked: invalid_receipt_root",
        }

    blockers: list[str] = []
    top_run_id = receipt.get("run_id")
    if top_run_id is not None and not _is_valid_nonempty_str(top_run_id):
        blockers.append("invalid_top_level_run_id")
    top_sha256 = receipt.get("artifact_sha256")
    if top_sha256 is not None and not _is_valid_sha256(top_sha256):
        blockers.append("invalid_top_level_artifact_sha256")

    rows_raw = receipt["rows"] if "rows" in receipt else receipt.get("results")
    checks_raw = receipt.get("correctness_checks")

    rows_by_size: dict[str, dict[str, Any]] = {}
    duplicate_row_scales: set[str] = set()
    scale_run_ids: set[str] = set()
    scale_shas: set[str] = set()
    if not isinstance(rows_raw, list):
        blockers.append("invalid_rows_container")
    else:
        for row in rows_raw:
            if not isinstance(row, dict) or not _is_valid_nonempty_str(row.get("size_label")):
                blockers.append("invalid_row_entry")
                continue
            label = row["size_label"]
            if label in rows_by_size:
                duplicate_row_scales.add(label)
                blockers.append(f"duplicate_size_label_row_{label}")
                continue
            rows_by_size[label] = row

    checks_by_size: dict[str, dict[str, Any]] = {}
    duplicate_check_scales: set[str] = set()
    if not isinstance(checks_raw, list):
        blockers.append("invalid_correctness_container")
    else:
        for check in checks_raw:
            if not isinstance(check, dict) or not _is_valid_nonempty_str(check.get("size_label")):
                blockers.append("invalid_correctness_entry")
                continue
            label = check["size_label"]
            if label in checks_by_size:
                duplicate_check_scales.add(label)
                blockers.append(f"duplicate_size_label_correctness_{label}")
                continue
            checks_by_size[label] = check

    observed_sidecar_used: bool | None = False
    parity_scales: list[str] = []
    speed_scales: list[str] = []
    scale_details: dict[str, dict[str, Any]] = {}

    for scale in required_scales:
        row = rows_by_size.get(scale)
        check = checks_by_size.get(scale)
        if row is None:
            blockers.append(f"missing_row_{scale}")
            scale_details[scale] = {"present": False}
            continue
        if scale in duplicate_row_scales:
            scale_details[scale] = {"present": True, "duplicate_row": True}
            continue

        min_bytes = REQUIRED_SCALE_MIN_BYTES.get(scale, 1)
        corpus_bytes = row.get("corpus_bytes")
        corpus_bytes_ok = (
            not isinstance(corpus_bytes, bool)
            and isinstance(corpus_bytes, int)
            and corpus_bytes >= min_bytes
        )
        if not corpus_bytes_ok:
            blockers.append(f"insufficient_or_missing_corpus_bytes_{scale}")

        tg_gpu_raw = row.get("tg_gpu")
        tg_cpu_raw = row.get("tg_cpu")
        rg_raw = row.get("rg")
        tg_gpu: dict[str, Any] = tg_gpu_raw if isinstance(tg_gpu_raw, dict) else {}
        tg_cpu: dict[str, Any] = tg_cpu_raw if isinstance(tg_cpu_raw, dict) else {}
        rg: dict[str, Any] = rg_raw if isinstance(rg_raw, dict) else {}

        backend = tg_gpu.get("routing_backend")
        row_sidecar = tg_gpu.get("sidecar_used")
        gpu_proof_val = tg_gpu.get("gpu_proof")
        if row_sidecar is True:
            observed_sidecar_used = True
            blockers.append(f"sidecar_used_true_{scale}")
        elif row_sidecar is not False:
            observed_sidecar_used = None
            blockers.append(f"sidecar_used_unknown_{scale}")

        if backend != "NativeGpuBackend":
            blockers.append(f"non_native_backend_{scale}")
        if gpu_proof_val is not True:
            blockers.append(f"gpu_proof_not_true_{scale}")

        gpu_status_ok = tg_gpu.get("status") == "PASS"
        cpu_status_ok = tg_cpu.get("status") == "PASS"
        rg_status_ok = rg.get("status") == "PASS"
        if not gpu_status_ok:
            blockers.append(f"gpu_status_not_pass_{scale}")
        if not cpu_status_ok:
            blockers.append(f"cpu_status_not_pass_{scale}")
        if not rg_status_ok:
            blockers.append(f"rg_status_not_pass_{scale}")

        parity_ok = False
        if check is None:
            blockers.append(f"missing_correctness_{scale}")
        elif scale in duplicate_check_scales:
            blockers.append(f"duplicate_size_label_correctness_{scale}")
        else:
            check_provenance_ok = (
                (
                    "routing_backend" not in check
                    or check.get("routing_backend") == "NativeGpuBackend"
                )
                and ("sidecar_used" not in check or check.get("sidecar_used") is False)
                and ("gpu_proof" not in check or check.get("gpu_proof") is True)
            )
            if not check_provenance_ok:
                blockers.append(f"correctness_provenance_mismatch_{scale}")

            check_bytes = check.get("corpus_bytes")
            if (
                isinstance(check_bytes, bool)
                or not isinstance(check_bytes, int)
                or not corpus_bytes_ok
                or check_bytes != corpus_bytes
            ):
                blockers.append(f"correctness_corpus_bytes_mismatch_{scale}")

            row_run_id = row.get("run_id")
            check_run_id = check.get("run_id")
            run_id_ok = (
                _is_valid_nonempty_str(row_run_id)
                and _is_valid_nonempty_str(check_run_id)
                and row_run_id == check_run_id
                and (top_run_id is None or row_run_id == top_run_id)
            )
            if not run_id_ok:
                blockers.append(f"missing_or_mismatched_run_id_{scale}")
            else:
                scale_run_ids.add(str(row_run_id))

            row_sha = row.get("artifact_sha256")
            check_sha = check.get("artifact_sha256")
            sha_ok = (
                _is_valid_sha256(row_sha)
                and _is_valid_sha256(check_sha)
                and str(row_sha).lower() == str(check_sha).lower()
                and (top_sha256 is None or str(row_sha).lower() == str(top_sha256).lower())
            )
            if not sha_ok:
                blockers.append(f"missing_or_mismatched_artifact_sha256_{scale}")
            else:
                scale_shas.add(str(row_sha).lower())

            parity_ok = (
                check.get("status") == "PASS"
                and check.get("matches_equal") is True
                and check.get("files_equal") is True
                and check.get("rg_matches_equal") is True
                and check.get("rg_files_equal") is True
                and check.get("rg_match_identity_equal") is True
                and check_provenance_ok
            )
            if parity_ok:
                parity_scales.append(scale)
            else:
                blockers.append(f"parity_not_verified_{scale}")

        gpu_s = tg_gpu.get("median_s")
        cpu_s = tg_cpu.get("median_s")
        rg_s = rg.get("median_s")
        gpu_s_val = _parse_positive_timing(gpu_s)
        cpu_s_val = _parse_positive_timing(cpu_s)
        rg_s_val = _parse_positive_timing(rg_s)
        timings_valid = gpu_s_val is not None and cpu_s_val is not None and rg_s_val is not None
        if not timings_valid:
            blockers.append(f"invalid_timing_{scale}")

        beats_both = (
            gpu_s_val is not None
            and cpu_s_val is not None
            and rg_s_val is not None
            and gpu_status_ok
            and cpu_status_ok
            and rg_status_ok
            and gpu_s_val < rg_s_val
            and gpu_s_val < cpu_s_val
        )
        if beats_both:
            speed_scales.append(scale)
        else:
            blockers.append(f"gpu_did_not_beat_rg_and_tg_cpu_{scale}")

        scale_details[scale] = {
            "present": True,
            "corpus_bytes": corpus_bytes,
            "corpus_bytes_verified": corpus_bytes_ok,
            "routing_backend": backend,
            "sidecar_used": row_sidecar,
            "gpu_proof": gpu_proof_val,
            "parity_verified": parity_ok,
            "gpu_median_s": gpu_s,
            "tg_cpu_median_s": cpu_s,
            "rg_median_s": rg_s,
            "beats_rg_and_tg_cpu": beats_both,
        }

    if len(scale_run_ids) > 1:
        blockers.append("cross_scale_run_id_mismatch")
    if len(scale_shas) > 1:
        blockers.append("cross_scale_artifact_sha256_mismatch")

    blockers = list(dict.fromkeys(blockers))
    parity_verified = parity_scales == list(required_scales)
    speedup_verified = speed_scales == list(required_scales)
    passing_scales = [s for s in required_scales if s in parity_scales and s in speed_scales]
    promotion_proof = (
        observed_sidecar_used is False
        and parity_verified
        and speedup_verified
        and len(blockers) == 0
    )

    if promotion_proof:
        reason = (
            "NativeGpuBackend (sidecar_used=false) verified byte-identical parity and "
            "outperformed both rg and tg_cpu across 1GB and 5GB corpora"
        )
    else:
        reason = "GPU promotion gate blocked: " + ", ".join(blockers)

    return {
        "promotion_proof": promotion_proof,
        "sidecar_used": observed_sidecar_used,
        "parity_verified": parity_verified,
        "speedup_verified": speedup_verified,
        "required_scales": list(required_scales),
        "passing_scales": passing_scales,
        "scales": scale_details,
        "blockers": blockers,
        "reason": reason,
    }


def _make_synthetic_receipt(
    *,
    sidecar_used: bool = False,
    routing_backend: str = "NativeGpuBackend",
    gpu_proof: bool = True,
    parity_ok: bool = True,
    gpu_1gb_s: Any = 0.25,
    gpu_5gb_s: Any = 1.10,
    cpu_status: str = "PASS",
    rg_status: str = "PASS",
    run_id: str | None = "run-w14-synthetic-001",
    artifact_sha256: str | None = "a" * 64,
    corpus_1gb_bytes: int | None = 1_073_741_824,
    corpus_5gb_bytes: int | None = 5_368_709_120,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    specs = [
        ("1GB", gpu_1gb_s, 0.60, 0.50, corpus_1gb_bytes),
        ("5GB", gpu_5gb_s, 2.80, 2.40, corpus_5gb_bytes),
    ]
    for label, gpu_s, cpu_s, rg_s, c_bytes in specs:
        row: dict[str, Any] = {
            "size_label": label,
            "rg": {"status": rg_status, "median_s": rg_s},
            "tg_cpu": {"status": cpu_status, "median_s": cpu_s},
            "tg_gpu": {
                "status": "PASS",
                "median_s": gpu_s,
                "routing_backend": routing_backend,
                "sidecar_used": sidecar_used,
                "gpu_proof": gpu_proof,
            },
        }
        check: dict[str, Any] = {
            "size_label": label,
            "status": "PASS" if parity_ok else "FAIL",
            "matches_equal": parity_ok,
            "files_equal": parity_ok,
            "rg_matches_equal": parity_ok,
            "rg_files_equal": parity_ok,
            "rg_match_identity_equal": parity_ok,
        }
        if c_bytes is not None:
            row["corpus_bytes"] = c_bytes
            check["corpus_bytes"] = c_bytes
        if run_id is not None:
            row["run_id"] = run_id
            check["run_id"] = run_id
        if artifact_sha256 is not None:
            row["artifact_sha256"] = artifact_sha256
            check["artifact_sha256"] = artifact_sha256
        rows.append(row)
        checks.append(check)
    return {"rows": rows, "correctness_checks": checks}


def verify_fail_closed_contract() -> tuple[bool, list[dict[str, Any]]]:
    dup_rows = _make_synthetic_receipt()
    dup_rows["rows"].append(dict(dup_rows["rows"][0]))

    dup_checks = _make_synthetic_receipt()
    dup_checks["correctness_checks"].append(dict(dup_checks["correctness_checks"][0]))

    mismatched_run_id = _make_synthetic_receipt()
    mismatched_run_id["correctness_checks"][0]["run_id"] = "other-run"

    cases: list[tuple[str, dict[str, Any] | None, bool]] = [
        ("missing_receipt_denies_proof", None, False),
        (
            "sidecar_used_true_denies_proof",
            _make_synthetic_receipt(sidecar_used=True),
            False,
        ),
        (
            "gpu_proof_false_denies_proof",
            _make_synthetic_receipt(gpu_proof=False),
            False,
        ),
        (
            "parity_false_denies_proof",
            _make_synthetic_receipt(parity_ok=False),
            False,
        ),
        (
            "slower_5gb_denies_proof",
            _make_synthetic_receipt(gpu_5gb_s=2.90),
            False,
        ),
        (
            "cpu_status_fail_denies_proof",
            _make_synthetic_receipt(cpu_status="FAIL"),
            False,
        ),
        (
            "rg_status_fail_denies_proof",
            _make_synthetic_receipt(rg_status="FAIL"),
            False,
        ),
        (
            "bool_timing_denies_proof",
            _make_synthetic_receipt(gpu_1gb_s=True),
            False,
        ),
        (
            "duplicate_row_size_label_denies_proof",
            dup_rows,
            False,
        ),
        (
            "duplicate_check_size_label_denies_proof",
            dup_checks,
            False,
        ),
        (
            "insufficient_corpus_bytes_denies_proof",
            _make_synthetic_receipt(corpus_5gb_bytes=1_073_741_824),
            False,
        ),
        (
            "missing_run_id_denies_proof",
            _make_synthetic_receipt(run_id=None),
            False,
        ),
        (
            "mismatched_run_id_denies_proof",
            mismatched_run_id,
            False,
        ),
        (
            "native_parity_and_1gb_5gb_speedup_grants_proof",
            _make_synthetic_receipt(),
            True,
        ),
    ]
    results: list[dict[str, Any]] = []
    all_ok = True
    for name, receipt, expected in cases:
        verdict = evaluate_gpu_promotion_gate(receipt)
        passed = verdict["promotion_proof"] is expected
        all_ok = all_ok and passed
        results.append({
            "case": name,
            "expected_promotion_proof": expected,
            "observed_promotion_proof": verdict["promotion_proof"],
            "passed": passed,
        })

    # Verify strict JSON parser rejects NaN/Infinity literals fail-closed.
    for bad_literal in ("NaN", "Infinity", "-Infinity", "1e400"):
        rejected = False
        try:
            parse_receipt_json(f'{{"val": {bad_literal}}}')
        except ValueError:
            rejected = True
        all_ok = all_ok and rejected
        results.append({
            "case": f"reject_nonfinite_json_{bad_literal}",
            "expected_promotion_proof": False,
            "observed_promotion_proof": not rejected,
            "passed": rejected,
        })

    return all_ok, results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify the NativeGpuBackend CUDA GPU promotion gate (fail-closed)."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON gate output.",
    )
    parser.add_argument(
        "--receipt",
        type=Path,
        default=None,
        help="Optional path to a run_gpu_native_benchmarks.py JSON receipt.",
    )
    parser.add_argument(
        "--tg-binary",
        type=Path,
        default=None,
        help="Optional path to a compiled tg binary to probe.",
    )
    parser.add_argument(
        "--device-id",
        type=int,
        default=0,
        help="CUDA device id for the live parity probe (default: 0).",
    )
    parser.add_argument(
        "--no-live-probe",
        action="store_true",
        help="Skip executing the bounded live NativeGpuBackend parity probe.",
    )
    parser.add_argument(
        "--require-proof",
        action="store_true",
        help="Exit non-zero unless promotion_proof is true.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    nvidia_smi = probe_nvidia_smi()
    nvcc = probe_nvcc()
    tg_binary = discover_tg_binary(args.tg_binary)
    rg_binary = shutil.which("rg")

    live_probe = (
        {
            "executed": False,
            "native_gpu_executed": False,
            "sidecar_used": None,
            "routing_backend": None,
            "parity_verified": False,
            "cpu_parity_equal": False,
            "rg_parity_equal": False,
            "reason": "skipped via --no-live-probe",
        }
        if args.no_live_probe
        else run_live_parity_probe(
            tg_binary=tg_binary,
            rg_binary=rg_binary,
            device_id=args.device_id,
        )
    )

    receipt_data: dict[str, Any] | None = None
    receipt_error: str | None = None
    if args.receipt is not None:
        try:
            receipt_data = load_receipt_file(args.receipt)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            receipt_error = f"failed to load receipt {args.receipt}: {exc}"

    gate = evaluate_gpu_promotion_gate(receipt_data)
    if receipt_error is not None:
        gate["promotion_proof"] = False
        gate["blockers"].append("invalid_receipt")
        gate["reason"] = receipt_error

    contract_ok, contract_cases = verify_fail_closed_contract()

    payload: dict[str, Any] = {
        "gate": "W14-G1-gpu-promotion-gate",
        "promotion_proof": gate["promotion_proof"],
        "sidecar_used": gate["sidecar_used"],
        "parity_verified": gate["parity_verified"],
        "speedup_verified": gate["speedup_verified"],
        "reason": gate["reason"],
        "blockers": gate["blockers"],
        "required_scales": gate["required_scales"],
        "passing_scales": gate["passing_scales"],
        "scales": gate.get("scales", {}),
        "hardware_probe": {
            "nvidia_smi": nvidia_smi,
            "nvcc": nvcc,
            "tg_binary": str(tg_binary) if tg_binary is not None else None,
            "rg_binary": rg_binary,
        },
        "live_probe": live_probe,
        "contract_checks_passed": contract_ok,
        "contract_checks": contract_cases,
    }

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"promotion_proof={payload['promotion_proof']} "
            f"contract_checks_passed={contract_ok} "
            f"reason={payload['reason']}"
        )

    if not contract_ok:
        return 1
    if args.require_proof and not payload["promotion_proof"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
