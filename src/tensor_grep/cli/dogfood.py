from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from tensor_grep.cli._index_lock import atomic_write_bytes
from tensor_grep.cli.diff_impact_git import git_env, git_executable
from tensor_grep.cli.progress import ProgressReporter
from tensor_grep.cli.subprocess_policy import decode_diagnostic_output, decode_protocol_output
from tensor_grep.io.executable_paths import system_executable

_ISOLATED_SUBPROCESS_ENV_STRIP_KEYS = (
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "__PYVENV_LAUNCHER__",
    "TG_FRONTDOOR_HOPS",
)


def _isolated_subprocess_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy base (or os.environ) without inherited Python/venv/hop overrides."""
    env = dict(os.environ if base is None else base)
    for key in _ISOLATED_SUBPROCESS_ENV_STRIP_KEYS:
        env.pop(key, None)
    env.setdefault("PYTHONUTF8", "1")
    return env


ARTIFACT_TAIL_LINE_LIMIT = 20
ARTIFACT_TAIL_LINE_CHAR_LIMIT = 4000
RELEASE_DOCS_GOVERNANCE_PATHS = (
    "AGENTS.md",
    "README.md",
    "SKILL.md",
    "docs/CONTRACTS.md",
    "tests/unit/test_public_docs_governance.py",
)
RELEASE_DOCS_STAMP_COMMAND = "python scripts/stamp_release_assets.py"
DEFAULT_DOGFOOD_TIMEOUT_SECONDS = 170.0
POST_TIMEOUT_COMMUNICATE_SECONDS = 5.0


def _json_from_stdout(stdout: str) -> dict[str, Any]:
    stripped = stdout.strip()
    if not stripped:
        raise ValueError("agent-readiness emitted empty stdout")
    starts = [idx for idx in (stripped.find("{"), stripped.find("[")) if idx >= 0]
    if not starts:
        raise ValueError("agent-readiness stdout did not contain JSON")
    payload, _offset = json.JSONDecoder().raw_decode(stripped[min(starts) :])
    if not isinstance(payload, dict):
        raise ValueError("agent-readiness JSON must be an object")
    return payload


def _bounded_tail_lines(
    text: str,
    *,
    line_limit: int = ARTIFACT_TAIL_LINE_LIMIT,
    char_limit: int = ARTIFACT_TAIL_LINE_CHAR_LIMIT,
) -> list[str]:
    tail: list[str] = []
    for line in text.splitlines()[-line_limit:]:
        if len(line) <= char_limit:
            tail.append(line)
        else:
            tail.append(f"{line[:char_limit]}... <truncated {len(line) - char_limit} chars>")
    return tail


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    # audit C4/#659 residual (task #211): this had no symlink precheck, no fsync, and used a
    # PREDICTABLE (non-random) temp filename -- route through the shared C4 baseline
    # (`_index_lock.atomic_write_bytes`) instead of re-patching a fourth copy of the same gap in
    # place. The exact serialization (sort_keys=True + trailing newline) is preserved
    # byte-for-byte; only the write mechanics (atomicity/symlink-safety) change.
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_bytes(path, data)


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _terminate_process_tree(pid: int) -> list[int]:
    killed: list[int] = []
    try:
        import psutil  # type: ignore[import-not-found]

        root = psutil.Process(pid)
        processes = [*root.children(recursive=True), root]
        killed = [int(process.pid) for process in processes]
        for process in processes:
            try:
                process.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(processes, timeout=3)
        for process in alive:
            try:
                process.kill()
            except psutil.Error:
                pass
        psutil.wait_procs(alive, timeout=2)
        return killed
    except Exception:
        pass

    if os.name == "nt":
        subprocess.run(
            [system_executable("taskkill.exe"), "/PID", str(pid), "/T", "/F"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        return [pid]

    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    try:
        if callable(killpg):
            killpg(pid, signal.SIGTERM)
            killed.append(pid)
            time.sleep(0.2)
            killpg(pid, sigkill)
        else:
            raise AttributeError("os.killpg unavailable")
    except Exception:
        try:
            os.kill(pid, sigkill)
            killed.append(pid)
        except Exception:
            pass
    return killed


def _build_verdict(agent_readiness: dict[str, Any], returncode: int) -> dict[str, Any]:
    summary = agent_readiness.get("summary")
    failed = 1
    if isinstance(summary, dict):
        raw_failed = summary.get("failed", 0)
        raw_timeout = summary.get("timed_out", 0)
        failed = (int(raw_failed) if isinstance(raw_failed, int) else 1) + (
            int(raw_timeout) if isinstance(raw_timeout, int) else 1
        )
    failed_checks = [
        str(result.get("name"))
        for result in agent_readiness.get("results", [])
        if isinstance(result, dict) and result.get("status") in {"failed", "timed_out"}
    ]
    status = "PASS" if returncode == 0 and failed == 0 else "FAIL"
    return {
        "status": status,
        "failed_checks": failed_checks,
        "summary": "agent-readiness passed" if status == "PASS" else "agent-readiness failed",
    }


def _timeout_agent_readiness_report(
    *,
    repo_root: Path,
    expected_version: str | None,
    partial_output: Path,
    timeout_s: float,
    stdout: str,
    stderr: str,
    killed_process_ids: list[int],
) -> dict[str, Any]:
    agent_readiness = _read_json_object(partial_output) or {
        "artifact": "agent_readiness_report",
        "root": str(repo_root),
        "expected_version": expected_version,
        "summary": {"passed": 0, "failed": 0, "skipped": 0},
        "results": [],
    }
    agent_readiness["status"] = "timed_out"
    results = agent_readiness.get("results")
    if not isinstance(results, list):
        results = []
        agent_readiness["results"] = results
    results.append({
        "name": "agent-readiness-timeout",
        "status": "failed",
        "duration_s": round(timeout_s, 3),
        "command": [],
        "message": f"agent-readiness timed out after {timeout_s:g}s",
        "timeout_s": timeout_s,
        "killed_process_ids": killed_process_ids,
        "stdout_tail": _bounded_tail_lines(stdout),
        "stderr_tail": _bounded_tail_lines(stderr),
    })
    nested_skipped = sum(
        result["nested_skipped"]
        for result in results
        if isinstance(result, dict)
        and isinstance(result.get("nested_skipped"), int)
        and not isinstance(result.get("nested_skipped"), bool)
        and result["nested_skipped"] > 0
    )
    summary: dict[str, int] = {
        "passed": sum(
            1 for result in results if isinstance(result, dict) and result.get("status") == "passed"
        ),
        "failed": sum(
            1 for result in results if isinstance(result, dict) and result.get("status") == "failed"
        ),
        "skipped": sum(
            1
            for result in results
            if isinstance(result, dict) and result.get("status") == "skipped"
        ),
    }
    if nested_skipped > 0:
        summary["nested_skipped"] = nested_skipped
    agent_readiness["summary"] = summary
    return agent_readiness


def _has_failed_result(agent_readiness: dict[str, Any]) -> bool:
    results = agent_readiness.get("results")
    if not isinstance(results, list):
        return False
    return any(isinstance(result, dict) and result.get("status") == "failed" for result in results)


def _build_world_class_readiness() -> dict[str, Any]:
    """Describe proof-gated surfaces that a passing dogfood gate does not promote."""
    return {
        "status": "not_claimed",
        "raw_cold_search_baseline": "rg",
        "raw_cold_search_claim_status": "not_claimed",
        "launcher_startup_tax_status": "measured_separately",
        "launcher_startup_tax_note": (
            "Cold search benchmark artifacts must separate native-exe timings "
            "from shim, uv, and Python-module launcher overhead before speed claims."
        ),
        "gpu_promotion_ready": False,
        "gpu_promotion_blockers": (
            "NativeGpuBackend; sidecar_used=false; 1GB/5GB correctness; "
            "speed wins over rg and tg_cpu; public managed NVIDIA release metadata"
        ),
        "summary": (
            "PASS means the fast release-readiness gate passed; it is not proof "
            "that tensor-grep replaces rg, ast-grep, public GPU search, or "
            "production LSP-backed navigation."
        ),
        "limitations": [
            {
                "surface": "raw_cold_text_search",
                "status": "rg_remains_baseline",
                "required_evidence": (
                    "accepted benchmark artifacts showing semantic parity and "
                    "speed wins over rg for the declared workload class"
                ),
            },
            {
                "surface": "full_ast_grep_surface",
                "status": "validated_subset",
                "required_evidence": (
                    "implemented and tested parity for ast-grep run/scan/test/new "
                    "options before replacement claims"
                ),
            },
            {
                "surface": "public_gpu_acceleration",
                "status": "experimental_until_native_gpu_proof",
                "required_evidence": (
                    "declared workload class, NativeGpuBackend with sidecar_used=false, "
                    "1GB/5GB correctness, speed wins over both rg and tg_cpu, and "
                    "fair many-pattern comparison against rg -F -e ... -e ... when "
                    "claiming many-pattern GPU acceleration"
                ),
            },
            {
                "surface": "lsp_semantic_provider",
                "status": "experimental_until_lsp_proof",
                "required_evidence": (
                    "latency-bounded provider initialization and navigation payloads "
                    "with lsp_proof=true on accepted hardcase artifacts"
                ),
            },
            {
                "surface": "agent_target_selection_metrics",
                "status": "missing_enterprise_accuracy_gate",
                "required_evidence": (
                    "accepted target-selection metrics such as top-k hit rate, MRR, "
                    "false-primary rate, validation-command precision, and ambiguity "
                    "handling on mixed-language and noisy-repo hardcases"
                ),
            },
        ],
    }


def _parse_git_status_path(line: str) -> str:
    raw_path = line[3:].strip() if len(line) > 3 else line.strip()
    if " -> " in raw_path:
        raw_path = raw_path.rsplit(" -> ", 1)[1]
    return raw_path.strip('"')


def _build_release_docs_worktree_status(root: Path) -> dict[str, Any]:
    repo_root = root.expanduser().resolve()
    command = [
        "-C",
        str(repo_root),
        "-c",
        "core.fsmonitor=false",
        "--no-optional-locks",
        "status",
        "--porcelain",
        "--",
        *RELEASE_DOCS_GOVERNANCE_PATHS,
    ]
    try:
        completed = subprocess.run(
            [git_executable(repo_root, "status"), *command],
            env=git_env(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        return {
            "status": "unknown",
            "read_only": True,
            "tracked_paths": list(RELEASE_DOCS_GOVERNANCE_PATHS),
            "dirty_paths": [],
            "reason": str(exc),
        }
    if completed.returncode != 0:
        return {
            "status": "unknown",
            "read_only": True,
            "tracked_paths": list(RELEASE_DOCS_GOVERNANCE_PATHS),
            "dirty_paths": [],
            "stderr_tail": _bounded_tail_lines(completed.stderr),
        }
    dirty_paths = [
        _parse_git_status_path(line) for line in completed.stdout.splitlines() if line.strip()
    ]
    return {
        "status": "dirty" if dirty_paths else "clean",
        "read_only": True,
        "tracked_paths": list(RELEASE_DOCS_GOVERNANCE_PATHS),
        "dirty_paths": sorted(dirty_paths),
    }


def _agent_readiness_output_path(repo_root: Path, output: Path | None) -> Path:
    if output is not None:
        return output.expanduser().resolve().with_suffix(".agent-readiness.json")
    return repo_root / "artifacts" / "agent_readiness" / "dogfood-agent-readiness.json"


def _build_write_policy(
    repo_root: Path,
    output: Path | None,
    child_output: Path,
) -> dict[str, Any]:
    allowed_writes = []
    if output is not None:
        allowed_writes.append(str(output.expanduser().resolve()))
    allowed_writes.append(str(child_output.expanduser().resolve()))
    return {
        "mode": "read_only_except_explicit_output_and_readiness_probe_output",
        "allowed_writes": allowed_writes,
        "tracked_release_docs_mutation": "not_performed",
        "release_docs_stamp_command": RELEASE_DOCS_STAMP_COMMAND,
        "summary": (
            "tg dogfood validates readiness and writes the explicit --output artifact "
            "plus a sibling agent-readiness child report when --output is provided; release-doc "
            "stamping is a separate manual or release-workflow step."
        ),
    }


def _installed_tensor_grep_version() -> str | None:
    try:
        return version("tensor-grep")
    except PackageNotFoundError:
        return None


def _build_public_self_check_readiness(
    *,
    repo_root: Path,
    readiness_script: Path,
    expected_version: str | None,
) -> tuple[int, dict[str, Any]]:
    results: list[dict[str, Any]] = []
    results.append({
        "name": "public-package-import",
        "status": "passed",
        "message": "tensor_grep dogfood module is importable and running from the installed package",
    })
    installed_version = _installed_tensor_grep_version()
    if installed_version is None:
        results.append({
            "name": "public-package-metadata",
            "status": "skipped",
            "message": "tensor-grep package metadata is unavailable in this environment",
        })
    elif expected_version is not None and installed_version != expected_version:
        results.append({
            "name": "public-package-metadata",
            "status": "failed",
            "message": (
                f"installed tensor-grep version {installed_version} does not match "
                f"expected version {expected_version}"
            ),
        })
    else:
        results.append({
            "name": "public-package-metadata",
            "status": "passed",
            "message": f"installed tensor-grep package version {installed_version}",
        })

    results.append({
        "name": "repo-agent-readiness-script",
        "status": "skipped",
        "message": (
            f"repo-only checks are unavailable because {readiness_script} does not exist; "
            "point --root at a tensor-grep source checkout to run scripts/agent_readiness.py"
        ),
    })
    summary = {
        "passed": sum(1 for result in results if result["status"] == "passed"),
        "failed": sum(1 for result in results if result["status"] == "failed"),
        "skipped": sum(1 for result in results if result["status"] == "skipped"),
    }
    returncode = 1 if summary["failed"] else 0
    return returncode, {
        "artifact": "agent_readiness_report",
        "mode": "public-self-check",
        "root": str(repo_root),
        "expected_version": expected_version,
        "summary": summary,
        "results": results,
    }


# dogfood v1.122.1 remediation slice 1: the outer timeout must bound the WHOLE invoked
# agent_readiness.py sequence, not an arbitrary fixed number shorter than one of its own
# steps. The budget is computed by running the script itself with `--print-timeout-budget`
# (never by importing it into this process -- Sol R2 finding 4) using the SAME flags the
# real run below will pass, so the derived number always matches the plan that actually runs.
TIMEOUT_BUDGET_CHILD_TIMEOUT_S = 30.0
TIMEOUT_BUDGET_OVERHEAD_S = 60.0


def _timeout_budget_command(
    *,
    readiness_script: Path,
    repo_root: Path,
    expected_version: str | None,
    include_shell_probes: bool,
    include_wsl_probe: bool,
) -> list[str]:
    command = [
        sys.executable,
        str(readiness_script),
        "--root",
        str(repo_root),
        "--print-timeout-budget",
    ]
    if expected_version:
        command.extend(["--expected-version", expected_version])
    if not include_shell_probes:
        command.append("--no-shell-probes")
    if not include_wsl_probe:
        command.append("--no-wsl-probe")
    return command


def _derive_readiness_timeout_s(
    *,
    readiness_script: Path,
    repo_root: Path,
    expected_version: str | None,
    include_shell_probes: bool,
    include_wsl_probe: bool,
) -> tuple[float | None, str | None]:
    """Return (derived_timeout_s, error_message); never imports the readiness script."""
    command = _timeout_budget_command(
        readiness_script=readiness_script,
        repo_root=repo_root,
        expected_version=expected_version,
        include_shell_probes=include_shell_probes,
        include_wsl_probe=include_wsl_probe,
    )
    env = _isolated_subprocess_env()
    try:
        completed = subprocess.run(
            command,
            cwd=repo_root,
            env=env,
            text=False,
            capture_output=True,
            timeout=TIMEOUT_BUDGET_CHILD_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    try:
        stdout_text = decode_protocol_output(completed.stdout)
    except UnicodeDecodeError as exc:
        return None, f"invalid UTF-8 timeout-budget JSON: {exc}"
    stderr_text = decode_diagnostic_output(completed.stderr)
    if completed.returncode != 0:
        return None, f"exit {completed.returncode}: {stderr_text.strip() or '<empty>'}"
    try:
        raw_budget_s = _json_from_stdout(stdout_text)["budget_s"]
    except (ValueError, KeyError, TypeError) as exc:
        return None, str(exc)
    # Codex Sol PR #1176 R1: `budget_s` must be a genuine JSON number, never `bool` (a
    # subclass of `int`), a numeric-looking string, NaN, or +/-inf -- any of those would
    # otherwise pass `float(...)` and either add a garbage overhead or crash later.
    if isinstance(raw_budget_s, bool) or not isinstance(raw_budget_s, (int, float)):
        return None, f"budget_s must be a JSON number, got {raw_budget_s!r}"
    budget_s = float(raw_budget_s)
    if not math.isfinite(budget_s) or budget_s <= 0:
        return None, f"budget_s must be a finite positive number, got {raw_budget_s!r}"
    return budget_s + TIMEOUT_BUDGET_OVERHEAD_S, None


def _timeout_budget_unavailable_report(
    *, repo_root: Path, expected_version: str | None, error: str | None
) -> dict[str, Any]:
    message = (
        f"could not derive an agent-readiness timeout budget: {error or '<unknown>'}; "
        "pass --timeout-s to set one explicitly"
    )
    return {
        "artifact": "agent_readiness_report",
        "status": "error",
        "root": str(repo_root),
        "expected_version": expected_version,
        "summary": {"passed": 0, "failed": 1, "skipped": 0},
        "results": [
            {
                "name": "timeout-budget-unavailable",
                "status": "failed",
                "message": message,
                "reason": "timeout_budget_unavailable",
                "hint": "pass --timeout-s",
            }
        ],
    }


def run_dogfood_readiness(
    *,
    root: Path,
    output: Path | None = None,
    expected_version: str | None = None,
    include_shell_probes: bool = True,
    include_wsl_probe: bool = True,
    progress_mode: str = "auto",
    progress_interval_s: float = 30.0,
    json_output: bool = False,
    timeout_s: float | None = None,
) -> tuple[int, dict[str, Any]]:
    repo_root = root.expanduser().resolve()
    readiness_script = repo_root / "scripts" / "agent_readiness.py"
    child_output = _agent_readiness_output_path(repo_root, output)
    command = [
        sys.executable,
        str(readiness_script),
        "--root",
        str(repo_root),
        "--json",
        "--output",
        str(child_output),
    ]
    if expected_version:
        command.extend(["--expected-version", expected_version])
    if not include_shell_probes:
        command.append("--no-shell-probes")
    if not include_wsl_probe:
        command.append("--no-wsl-probe")

    timeout_source = "public_self_check"
    effective_timeout_s = DEFAULT_DOGFOOD_TIMEOUT_SECONDS
    if readiness_script.exists():
        if timeout_s is not None:
            effective_timeout_s = timeout_s
            timeout_source = "explicit"
        else:
            derived_timeout_s, budget_error = _derive_readiness_timeout_s(
                readiness_script=readiness_script,
                repo_root=repo_root,
                expected_version=expected_version,
                include_shell_probes=include_shell_probes,
                include_wsl_probe=include_wsl_probe,
            )
            if derived_timeout_s is None:
                agent_readiness = _timeout_budget_unavailable_report(
                    repo_root=repo_root, expected_version=expected_version, error=budget_error
                )
                report = {
                    "artifact": "dogfood_readiness_report",
                    "dogfood_version": 1,
                    "root": str(repo_root),
                    "command": [],
                    "agent_readiness": agent_readiness,
                    "verdict": _build_verdict(agent_readiness, 1),
                    "world_class_readiness": _build_world_class_readiness(),
                    "write_policy": _build_write_policy(repo_root, output, child_output),
                    "release_docs_worktree": _build_release_docs_worktree_status(repo_root),
                    "stderr_tail": [],
                    "timeout_source": "derived",
                }
                if output is not None:
                    _write_json_atomic(output, report)
                return 1, report
            effective_timeout_s = derived_timeout_s
            timeout_source = "derived"

    progress = ProgressReporter(
        mode=progress_mode,
        interval_s=progress_interval_s,
        json_output=json_output,
    )
    with progress.phase("agent-readiness"):
        if not readiness_script.exists():
            returncode, agent_readiness = _build_public_self_check_readiness(
                repo_root=repo_root,
                readiness_script=readiness_script,
                expected_version=expected_version,
            )
            command = []
            stdout = ""
            stderr = ""
        else:
            env = _isolated_subprocess_env()
            try:
                child_output.unlink()
            except FileNotFoundError:
                pass
            process = subprocess.Popen(
                command,
                cwd=repo_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                if os.name == "nt"
                else 0,
                start_new_session=os.name != "nt",
            )
            try:
                raw_stdout, raw_stderr = process.communicate(timeout=effective_timeout_s)
                protocol_decode_error: UnicodeDecodeError | None = None
                try:
                    stdout = decode_protocol_output(raw_stdout)
                except UnicodeDecodeError as exc:
                    stdout = ""
                    protocol_decode_error = exc
                stderr = decode_diagnostic_output(raw_stderr)
                returncode = int(process.returncode or 0)
                try:
                    if protocol_decode_error is not None:
                        raise ValueError(
                            f"agent-readiness JSON is not UTF-8: {protocol_decode_error}"
                        )
                    agent_readiness = _json_from_stdout(stdout)
                except ValueError as exc:
                    file_readiness = _read_json_object(child_output)
                    if file_readiness is not None:
                        agent_readiness = file_readiness
                    else:
                        agent_readiness = {
                            "artifact": "agent_readiness_report",
                            "root": str(repo_root),
                            "summary": {"passed": 0, "failed": 1, "skipped": 0},
                            "results": [
                                {
                                    "name": "agent-readiness-json",
                                    "status": "failed",
                                    "message": str(exc),
                                    "stdout_tail": _bounded_tail_lines(stdout),
                                    "stderr_tail": _bounded_tail_lines(stderr),
                                }
                            ],
                        }
                        returncode = 1
            except subprocess.TimeoutExpired as exc:
                stdout = decode_diagnostic_output(exc.stdout)
                stderr = decode_diagnostic_output(exc.stderr)
                killed_process_ids = _terminate_process_tree(int(process.pid))
                try:
                    more_stdout, more_stderr = process.communicate(
                        timeout=POST_TIMEOUT_COMMUNICATE_SECONDS
                    )
                    stdout = stdout or decode_diagnostic_output(more_stdout)
                    stderr = stderr or decode_diagnostic_output(more_stderr)
                except Exception:
                    pass
                agent_readiness = _timeout_agent_readiness_report(
                    repo_root=repo_root,
                    expected_version=expected_version,
                    partial_output=child_output,
                    timeout_s=effective_timeout_s,
                    stdout=stdout,
                    stderr=stderr,
                    killed_process_ids=killed_process_ids,
                )
                returncode = 1
            if returncode != 0 and not _has_failed_result(agent_readiness):
                agent_readiness = {
                    "artifact": "agent_readiness_report",
                    "root": str(repo_root),
                    "summary": {"passed": 0, "failed": 1, "skipped": 0},
                    "results": [
                        {
                            "name": "agent-readiness-json",
                            "status": "failed",
                            "message": f"agent-readiness exited {returncode}",
                            "stdout_tail": _bounded_tail_lines(stdout),
                            "stderr_tail": _bounded_tail_lines(stderr),
                        }
                    ],
                }

    report = {
        "artifact": "dogfood_readiness_report",
        "dogfood_version": 1,
        "root": str(repo_root),
        "command": command,
        "agent_readiness": agent_readiness,
        "verdict": _build_verdict(agent_readiness, returncode),
        "world_class_readiness": _build_world_class_readiness(),
        "write_policy": _build_write_policy(repo_root, output, child_output),
        "release_docs_worktree": _build_release_docs_worktree_status(repo_root),
        "stderr_tail": _bounded_tail_lines(stderr),
        "timeout_source": timeout_source,
    }
    if output is not None:
        _write_json_atomic(output, report)
    return returncode, report
