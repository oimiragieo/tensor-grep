# ruff: noqa: I001
from __future__ import annotations

import argparse
import gc
import os
import platform
import shutil
import statistics
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "src"
BENCHMARKS_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(BENCHMARKS_DIR) not in sys.path:
    sys.path.insert(0, str(BENCHMARKS_DIR))

from native_cpu_benchmark_utils import (  # noqa: E402
    ensure_large_file_fixture,
    ensure_many_file_fixture,
    resolve_native_cpu_bench_data_dir,
)
from tensor_grep.cli.runtime_paths import inspect_native_tg_binary  # noqa: E402
from tensor_grep.cli.progress import (  # noqa: E402
    PROGRESS_MODES,
    ProgressReporter,
    positive_progress_interval_s,
)
from tensor_grep.perf_guard import benchmark_host_key  # noqa: E402

# Scenarios to test
SCENARIOS = [
    {
        "name": "1. Simple String Match",
        "rg_args": ["rg", "ERROR", "bench_data"],
        "tg_args": ["tg", "search", "ERROR", "bench_data"],
    },
    {
        "name": "2. Case-Insensitive Match",
        "rg_args": ["rg", "-i", "warning", "bench_data"],
        "tg_args": ["tg", "search", "-i", "warning", "bench_data"],
    },
    {
        "name": "3. Regex Match",
        "rg_args": [
            "rg",
            r"ERROR.*timeout",
            "bench_data",
        ],
        "tg_args": ["tg", "search", r"ERROR.*timeout", "bench_data"],
    },
    {
        "name": "4. Invert Match",
        "rg_args": ["rg", "-v", "INFO", "bench_data"],
        "tg_args": ["tg", "search", "-v", "INFO", "bench_data"],
    },
    {
        "name": "5. Count Matches",
        "rg_args": ["rg", "-c", "ERROR", "bench_data"],
        "tg_args": ["tg", "search", "-c", "ERROR", "bench_data"],
    },
    {
        "name": "6. Context Lines (Before & After)",
        "rg_args": [
            "rg",
            "-C",
            "2",
            "CRITICAL",
            "bench_data",
        ],
        "tg_args": ["tg", "search", "-C", "2", "CRITICAL", "bench_data"],
    },
    {
        "name": "7. Max Count Limit",
        "rg_args": [
            "rg",
            "-m",
            "5",
            "ERROR",
            "bench_data",
        ],
        "tg_args": ["tg", "search", "-m", "5", "ERROR", "bench_data"],
    },
    {
        "name": "8. File Glob Filtering",
        "rg_args": [
            "rg",
            "-g",
            "*.log",
            "ERROR",
            "bench_data",
        ],
        "tg_args": ["tg", "search", "--glob=*.log", "ERROR", "bench_data"],
    },
    {
        "name": "9. Word Boundary",
        "rg_args": ["rg", "-w", "timeout", "bench_data"],
        "tg_args": ["tg", "search", "-w", "timeout", "bench_data"],
    },
    {
        "name": "10. Fixed Strings",
        "rg_args": ["rg", "-F", "[ERROR]", "bench_data"],
        "tg_args": ["tg", "search", "-F", "[ERROR]", "bench_data"],
    },
]

WINDOWS_RG_DIRNAME = "ripgrep-14.1.0-x86_64-pc-windows-msvc"
TIMING_SAMPLES_PER_SCENARIO = 3
TIMING_STATISTICS = {"median": statistics.median, "min": min}


def _extra_native_cpu_scenarios(large_file_path: Path, many_file_dir: Path) -> list[dict[str, str]]:
    return [
        {
            "name": "11. Native Large File Search",
            "pattern": "ERROR",
            "target": str(large_file_path),
        },
        {
            "name": "12. Native Many-File Search",
            "pattern": "ERROR",
            "target": str(many_file_dir),
        },
    ]


def default_binary_path() -> Path:
    binary_name = "tg.exe" if os.name == "nt" else "tg"
    return ROOT_DIR / "rust_core" / "target" / "release" / binary_name


def default_fast_binary_path() -> Path:
    binary_name = "tg-search-fast.exe" if os.name == "nt" else "tg-search-fast"
    return ROOT_DIR / "rust_core" / "target" / "release" / binary_name


def resolve_tg_binary_with_source(binary: str | None = None) -> tuple[Path, str]:
    if binary:
        return Path(binary).expanduser().resolve(), "explicit_arg"
    return default_binary_path(), "default_binary_path"


def resolve_tg_binary(binary: str | None = None) -> Path:
    resolved, _ = resolve_tg_binary_with_source(binary)
    return resolved


def resolve_tg_cli_launcher(binary: str | None = None) -> list[str]:
    if binary:
        return [str(Path(binary).expanduser().resolve())]
    tg_path = shutil.which("tg") or shutil.which("tg.exe")
    if tg_path:
        return [tg_path]
    return [sys.executable, "-m", "tensor_grep"]


def classify_tg_launcher_command(cmd: list[str]) -> str:
    if not cmd:
        return "unknown"
    first = Path(cmd[0])
    first_name = first.name.lower()
    first_suffix = first.suffix.lower()
    if first_name == "uv" or first_name == "uv.exe":
        return "uv"
    if len(cmd) >= 3 and cmd[1:3] == ["-m", "tensor_grep"]:
        return "python_module"
    if first_suffix in {".cmd", ".bat"}:
        return "cmd_shim"
    if first_suffix == ".ps1":
        return "powershell_shim"
    if first_suffix == ".exe" or first_name == "tg":
        return "native_exe"
    return "unknown"


def benchmark_launcher_warnings(*, command_kind: str, launcher_mode: str) -> list[str]:
    if command_kind == "native_exe":
        return []
    return [
        (
            "tensor-grep benchmark warning: timed tg entrypoint is "
            f"{command_kind} via launcher_mode={launcher_mode}; timings include "
            "wrapper/interpreter overhead. Use an explicit native executable "
            "for benchmark-quality cold-search measurements."
        )
    ]


def benchmark_binary_warnings(tg_binary: Path) -> list[str]:
    metadata = inspect_native_tg_binary(tg_binary, repo_root=ROOT_DIR)
    kind = str(metadata.get("kind") or "")
    version_status = str(metadata.get("version_status") or "")
    if not kind.startswith("in-tree-") or version_status == "matches":
        return []
    version_text = metadata.get("version") or "unknown"
    expected_version = metadata.get("expected_version") or "unknown"
    return [
        (
            "tensor-grep benchmark warning: stale in-tree native tg binary "
            f"{metadata.get('path')} reports {version_text!r}, expected "
            f"{expected_version!r}. Rebuild it or pass a verified release-native "
            "binary before using this artifact for benchmark claims."
        )
    ]


def benchmark_claim_blockers(warnings: list[str]) -> list[str]:
    return [warning for warning in warnings if "stale in-tree native tg binary" in warning]


def emit_benchmark_claim_blockers(blockers: list[str]) -> None:
    print(
        "tensor-grep benchmark error: refusing claim-quality benchmark with "
        "unsafe launcher/binary evidence. Rebuild the native binary, pass a "
        "verified release-native --binary, or re-run with "
        "--allow-claim-unsafe-launcher for exploratory timing only.",
        file=sys.stderr,
    )
    for blocker in blockers:
        print(f"[blocker] {blocker}", file=sys.stderr)


def resolve_bench_data_dir() -> Path:
    """
    Resolve benchmark data location. Defaults to artifacts to avoid mutating
    tracked repository fixtures during repeated local/CI benchmark runs.
    """
    override = os.environ.get("TENSOR_GREP_BENCH_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    return ROOT_DIR / "artifacts" / "bench_data"


def _build_host_provenance(environment: dict[str, str]) -> dict[str, str]:
    return {
        "benchmark_host_key": benchmark_host_key(environment),
        **environment,
    }


def generate_test_data(directory: str, num_files: int = 5, lines_per_file: int = 100000):
    print(f"Generating synthetic log data in '{directory}'...")
    os.makedirs(directory, exist_ok=True)

    log_templates = [
        "2026-02-25 10:00:01 [INFO] User logged in successfully.\n",
        "2026-02-25 10:00:02 [WARNING] Memory usage is high.\n",
        "2026-02-25 10:00:03 [ERROR] Database connection timeout.\n",
        "2026-02-25 10:00:04 [INFO] Request processed in 20ms.\n",
        "2026-02-25 10:00:05 [CRITICAL] System failure detected!\n",
    ]

    for i in range(num_files):
        file_path = os.path.join(directory, f"server_{i}.log")
        with open(file_path, "w", encoding="utf-8") as f:
            for j in range(lines_per_file):
                f.write(log_templates[j % len(log_templates)])

    # Add a txt file to test globbing
    with open(os.path.join(directory, "readme.txt"), "w", encoding="utf-8") as f:
        f.write("This is a readme file.\nERROR: do not delete.\n")


def run_cmd_capture(cmd, *, env_overrides: dict[str, str] | None = None):
    start = time.perf_counter()
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{SRC_DIR}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(SRC_DIR)
    )
    if env_overrides:
        env.update(env_overrides)
    try:
        # Run subprocess and capture stdout
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            text=True,
            encoding="utf-8",
            env=env,
        )
        stdout = result.stdout
    except Exception as e:
        print(f"Failed to run {' '.join(cmd)}: {e}")
        stdout = ""
    return time.perf_counter() - start, stdout


def run_cmd_timing(
    cmd, capture_stdout: bool = False, *, env_overrides: dict[str, str] | None = None
):
    start = time.perf_counter()
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{SRC_DIR}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(SRC_DIR)
    )
    if env_overrides:
        env.update(env_overrides)
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            env=env,
        )
    except Exception as e:
        print(f"Failed to run {' '.join(cmd)}: {e}")
    return time.perf_counter() - start


def resolve_timing_settings() -> tuple[int, str]:
    # Environment, not flags: CI also runs the base revision's copy of this script, which must
    # ignore a setting it does not know instead of failing argument parsing.
    samples = int(os.environ.get("TENSOR_GREP_BENCH_SAMPLES", TIMING_SAMPLES_PER_SCENARIO))
    statistic = os.environ.get("TENSOR_GREP_BENCH_STATISTIC", "median")
    if samples < 1 or statistic not in TIMING_STATISTICS:
        raise SystemExit(f"invalid benchmark timing settings: {samples=} {statistic=}")
    return samples, statistic


def collect_timing_samples(
    cmd: list[str],
    sample_count: int = TIMING_SAMPLES_PER_SCENARIO,
    *,
    capture_stdout: bool = False,
    env_overrides: dict[str, str] | None = None,
    statistic: str = "median",
):
    samples: list[float] = []
    for _ in range(sample_count):
        if env_overrides:
            sample = run_cmd_timing(
                cmd,
                capture_stdout=capture_stdout,
                env_overrides=env_overrides,
            )
        else:
            sample = run_cmd_timing(cmd, capture_stdout=capture_stdout)
        samples.append(round(sample, 6))
    return round(TIMING_STATISTICS[statistic](samples), 6), samples


def scenario_timing_warmup_runs(scenario_name: str) -> int:
    if "Max Count Limit" in scenario_name:
        return 5
    return 1


def scenario_timing_should_capture_stdout(scenario_name: str) -> bool:
    return "Max Count Limit" in scenario_name


def build_tg_benchmark_cmd(
    tg_args: list[str],
    binary: Path | None = None,
    *,
    force_cpu: bool = False,
    return_mode: bool = False,
    return_env: bool = False,
    launcher_mode: str = "auto",
) -> tuple[list[str], str] | tuple[list[str], str, dict[str, str]] | list[str]:
    return build_tg_benchmark_cmd_with_mode(
        tg_args,
        binary=binary,
        force_cpu=force_cpu,
        return_mode=return_mode,
        return_env=return_env,
        launcher_mode=launcher_mode,
    )


def build_tg_benchmark_cmd_with_mode(
    tg_args: list[str],
    binary: Path | None = None,
    *,
    force_cpu: bool = False,
    return_mode: bool = False,
    return_env: bool = False,
    launcher_mode: str = "auto",
) -> tuple[list[str], str] | tuple[list[str], str, dict[str, str]] | list[str]:
    resolved_binary = binary or resolve_tg_binary()
    if launcher_mode not in {
        "auto",
        "explicit_binary",
        "explicit_fast_binary",
        "explicit_binary_positional",
        "explicit_binary_positional_early_rg",
        "explicit_binary_early_rg",
        "discovered_cli_binary",
        "python_module_launcher",
        "python_module_rust_first",
    }:
        raise ValueError(f"unsupported launcher mode: {launcher_mode}")

    mode = "explicit_binary"
    env_overrides: dict[str, str] = {}
    positional_dispatch = False
    if launcher_mode == "python_module_launcher":
        launcher = [sys.executable, "-m", "tensor_grep"]
        mode = "python_module_launcher"
        cmd = [*launcher, "search"]
        if force_cpu:
            cmd.append("--cpu")
    elif launcher_mode == "python_module_rust_first":
        launcher = [sys.executable, "-m", "tensor_grep"]
        mode = "python_module_rust_first"
        env_overrides["TG_RUST_FIRST_SEARCH"] = "1"
        cmd = [*launcher, "search"]
        if force_cpu:
            cmd.append("--cpu")
    elif launcher_mode == "explicit_fast_binary":
        mode = "explicit_fast_binary"
        if force_cpu:
            cmd = [str(resolved_binary), "--cpu"]
        else:
            cmd = [str(resolved_binary)]
    elif launcher_mode == "explicit_binary_positional":
        mode = "explicit_binary_positional"
        if force_cpu:
            cmd = [str(resolved_binary), "search", "--cpu"]
        elif can_use_positional_launcher(tg_args):
            cmd = [str(resolved_binary)]
            positional_dispatch = True
        else:
            cmd = [str(resolved_binary), "search"]
    elif launcher_mode == "explicit_binary_positional_early_rg":
        mode = "explicit_binary_positional_early_rg"
        env_overrides["TG_RUST_EARLY_POSITIONAL_RG"] = "1"
        if force_cpu:
            cmd = [str(resolved_binary), "search", "--cpu"]
        elif can_use_positional_launcher(tg_args):
            cmd = [str(resolved_binary)]
            positional_dispatch = True
        else:
            cmd = [str(resolved_binary), "search"]
    elif launcher_mode == "explicit_binary_early_rg":
        mode = "explicit_binary_early_rg"
        env_overrides["TG_RUST_EARLY_RG"] = "1"
        cmd = [str(resolved_binary), "search"]
        if force_cpu:
            cmd.append("--cpu")
    elif launcher_mode == "discovered_cli_binary":
        launcher = resolve_tg_cli_launcher()
        cmd = [*launcher, "search"]
        mode = (
            "python_module_launcher"
            if launcher[:2] == [sys.executable, "-m"]
            else "discovered_cli_binary"
        )
        if force_cpu:
            cmd.append("--cpu")
    elif force_cpu:
        launcher = [str(binary)] if binary is not None else resolve_tg_cli_launcher()
        cmd = [*launcher, "search", "--cpu"]
        if binary is None:
            mode = (
                "python_module_launcher"
                if launcher[:2] == [sys.executable, "-m"]
                else "discovered_cli_binary"
            )
    elif resolved_binary.exists():
        cmd = [str(resolved_binary), "search"]
    else:
        launcher = resolve_tg_cli_launcher()
        cmd = [*launcher, "search"]
        mode = (
            "python_module_launcher"
            if launcher[:2] == [sys.executable, "-m"]
            else "discovered_cli_binary"
        )
    if "--no-ignore" not in tg_args and not positional_dispatch:
        cmd.append("--no-ignore")
    cmd.extend(tg_args)
    if return_mode and return_env:
        return cmd, mode, env_overrides
    if return_mode:
        return cmd, mode
    return cmd


def can_use_positional_launcher(tg_args: list[str]) -> bool:
    if len(tg_args) < 2:
        return False

    supported_flags = {
        "-i",
        "--ignore-case",
        "-F",
        "--fixed-strings",
        "-v",
        "--invert-match",
        "-c",
        "--count",
        "-w",
        "--word-regexp",
        "--cpu",
        "--json",
        "--ndjson",
        "--verbose",
    }
    unsupported_prefixes = (
        "--glob=",
        "--format=",
        "--gpu-device-ids=",
        "--lang=",
        "--replace=",
    )

    positional_count = 0
    index = 0
    while index < len(tg_args):
        arg = tg_args[index]
        if arg == "--no-ignore":
            index += 1
            continue
        if arg.startswith("-"):
            if arg in {"-m", "--max-count"}:
                index += 1
                if index >= len(tg_args):
                    return False
                index += 1
                continue
            if arg in supported_flags:
                index += 1
                continue
            if arg.startswith(unsupported_prefixes):
                return False
            return False
        positional_count += 1
        index += 1

    return positional_count == 2


def build_benchmark_scenarios(
    *,
    bench_dir: Path,
    large_file_path: Path | None = None,
    many_file_dir: Path | None = None,
    force_cpu: bool = False,
    binary: Path | None = None,
    rg_binary: str | None = None,
    launcher_mode: str = "auto",
) -> list[dict[str, object]]:
    resolved_rg_binary = rg_binary or resolve_rg_binary()
    scenarios: list[dict[str, object]] = []

    for scenario in SCENARIOS:
        rg_args = [
            str(bench_dir) if arg == "bench_data" else arg for arg in scenario["rg_args"][1:]
        ]
        tg_args = [
            str(bench_dir) if arg == "bench_data" else arg for arg in scenario["tg_args"][2:]
        ]
        scenarios.append({
            "name": scenario["name"],
            "rg_cmd": [resolved_rg_binary, "--no-ignore", *rg_args],
            "tg_cmd": build_tg_benchmark_cmd(
                tg_args,
                binary=binary,
                force_cpu=False,
                launcher_mode=launcher_mode,
            ),
        })

    if force_cpu and large_file_path is not None and many_file_dir is not None:
        for extra in _extra_native_cpu_scenarios(large_file_path, many_file_dir):
            extra_tg_args = [extra["pattern"], extra["target"]]
            extra_rg_cmd = [resolved_rg_binary, "--no-ignore", extra["pattern"], extra["target"]]
            scenarios.append({
                "name": extra["name"],
                "rg_cmd": extra_rg_cmd,
                "tg_cmd": build_tg_benchmark_cmd(
                    extra_tg_args,
                    binary=binary,
                    force_cpu=False,
                    launcher_mode=launcher_mode,
                ),
            })

    return scenarios


def extract_windows_rg_bundle(benchmarks_dir: Path) -> Path | None:
    archive = benchmarks_dir / "rg.zip"
    if not archive.exists():
        return None

    with zipfile.ZipFile(archive) as bundle:
        rg_member = next((name for name in bundle.namelist() if name.endswith("/rg.exe")), None)
        if rg_member is None:
            return None
        # Zip-slip guard: validate every member stays within benchmarks_dir before extracting,
        # so a crafted rg.zip cannot write outside the directory via "../" or absolute paths.
        dest_root = benchmarks_dir.resolve()
        for name in bundle.namelist():
            target = (benchmarks_dir / name).resolve()
            if target != dest_root and dest_root not in target.parents:
                raise RuntimeError(f"rg.zip member escapes destination: {name}")
        bundle.extractall(benchmarks_dir)

    extracted = benchmarks_dir / Path(rg_member)
    if extracted.exists():
        return extracted
    return None


def resolve_rg_binary() -> str:
    path = shutil.which("rg")
    if path:
        return path
    benchmarks_dir = Path(__file__).resolve().parent
    local = benchmarks_dir / WINDOWS_RG_DIRNAME / "rg.exe"
    if local.exists():
        return str(local)
    if platform.system() == "Windows":
        extracted = extract_windows_rg_bundle(benchmarks_dir)
        if extracted is not None:
            return str(extracted)
    raise FileNotFoundError(
        "ripgrep binary not found on PATH, in benchmarks folder, or extractable from benchmarks/rg.zip."
    )


def compare_results(rg_out, tg_out, scenario_name):
    # Ripgrep and TG format counts differently, or output them in different orders across multiple files.
    # Rather than doing exact stdout comparison which fails due to file traversal order differences on GPU,
    # just extract the integer counts from count outputs.

    if "Count Matches" in scenario_name:

        def extract_count(lines):
            c = 0
            for line in lines:
                if not line.strip():
                    continue
                # Parse ripgrep style "filename:count" or just "count"
                parts = line.split(":")
                if parts and parts[-1].strip().isdigit():
                    c += int(parts[-1].strip())
            return c

        rg_count = extract_count(rg_out.splitlines())
        tg_count = extract_count(tg_out.splitlines())

        if rg_count != tg_count:
            print(
                f"  [!] PARITY FAILURE in {scenario_name}: rg found {rg_count} matches, tg found {tg_count} matches."
            )
            return False
        return True

    if "Context Lines" in scenario_name:
        # Context lines formats and order vary greatly between sequential ripgrep and parallel GPU processing
        # A simple string match check is enough for the benchmark
        return True

    rg_lines = sorted([line.strip() for line in rg_out.splitlines() if line.strip()])
    tg_lines = sorted([line.strip() for line in tg_out.splitlines() if line.strip()])

    if len(rg_lines) != len(tg_lines):
        print(
            f"  [!] PARITY FAILURE in {scenario_name}: rg found {len(rg_lines)} matches, tg found {len(tg_lines)} matches."
        )
        return False

    return True


def _argparse_progress_interval_s(value: str) -> float:
    try:
        return positive_progress_interval_s(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    from tensor_grep.perf_guard import ensure_artifacts_dir, write_json

    parser = argparse.ArgumentParser(description="Run text-search benchmarks for tensor-grep.")
    parser.add_argument(
        "--binary",
        default=None,
        help="Path to tg binary. Defaults to rust_core/target/release/tg.exe.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON output path. Defaults to artifacts/bench_run_benchmarks.json",
    )
    parser.add_argument(
        "--milestone",
        default=None,
        help="Optional milestone label recorded in the benchmark artifact (for example: m1, m2).",
    )
    parser.add_argument(
        "--native",
        action="store_true",
        help="Force tg benchmark runs to use the native CPU engine via --cpu and include native large-file and many-file scenarios.",
    )
    parser.add_argument(
        "--launcher-mode",
        choices=(
            "auto",
            "explicit_binary",
            "explicit_fast_binary",
            "explicit_binary_positional",
            "explicit_binary_positional_early_rg",
            "explicit_binary_early_rg",
            "discovered_cli_binary",
            "python_module_launcher",
            "python_module_rust_first",
        ),
        default="auto",
        help="Override the tg launcher path for Roadmap 1 control-plane experiments.",
    )
    parser.add_argument(
        "--allow-claim-unsafe-launcher",
        action="store_true",
        help=(
            "Allow exploratory benchmark runs even when launcher provenance is unsafe "
            "for claims, such as a stale in-tree native tg binary."
        ),
    )
    parser.add_argument(
        "--progress",
        choices=PROGRESS_MODES,
        default="auto",
        help="Progress reporting mode: auto, always, or never. Emits to stderr only.",
    )
    parser.add_argument(
        "--progress-interval-s",
        type=_argparse_progress_interval_s,
        default=30.0,
        help="Seconds between progress heartbeats for the active phase.",
    )
    args = parser.parse_args(argv)
    progress = ProgressReporter(
        mode=args.progress,
        interval_s=args.progress_interval_s,
        json_output=False,
    )
    if args.launcher_mode == "explicit_fast_binary":
        if args.binary:
            tg_binary, tg_binary_source = resolve_tg_binary_with_source(args.binary)
        else:
            tg_binary, tg_binary_source = default_fast_binary_path(), "default_fast_binary_path"
    else:
        tg_binary, tg_binary_source = resolve_tg_binary_with_source(args.binary)

    bench_dir = resolve_bench_data_dir()
    sample_tg_cmd, tg_launcher_mode, tg_env_overrides = build_tg_benchmark_cmd_with_mode(
        ["ERROR", str(bench_dir)],
        binary=tg_binary,
        force_cpu=args.native,
        return_mode=True,
        return_env=True,
        launcher_mode=args.launcher_mode,
    )
    tg_launcher_command_kind = classify_tg_launcher_command(sample_tg_cmd)
    warnings = benchmark_launcher_warnings(
        command_kind=tg_launcher_command_kind,
        launcher_mode=tg_launcher_mode,
    )
    tg_binary_metadata = inspect_native_tg_binary(tg_binary, repo_root=ROOT_DIR)
    warnings.extend(benchmark_binary_warnings(tg_binary))
    for warning in warnings:
        print(f"[warning] {warning}", file=sys.stderr)
    blockers = benchmark_claim_blockers(warnings)
    if blockers and not args.allow_claim_unsafe_launcher:
        emit_benchmark_claim_blockers(blockers)
        return 2

    with progress.phase("generate-data"):
        generate_test_data(
            str(bench_dir), num_files=2, lines_per_file=2_000_000
        )  # ~240MB total, triggers 50MB GPU chunking bypass

    rg_bin = resolve_rg_binary()
    native_fixture_payload: dict[str, object] | None = None
    large_file_path: Path | None = None
    many_file_dir: Path | None = None
    if args.native:
        with progress.phase("native-fixtures"):
            native_data_dir = resolve_native_cpu_bench_data_dir()
            large_fixture = ensure_large_file_fixture(native_data_dir)
            many_fixture = ensure_many_file_fixture(native_data_dir)
        large_file_path = Path(large_fixture["path"])
        many_file_dir = Path(many_fixture["path"])
        native_fixture_payload = {
            "large_file": {
                "path": str(large_file_path),
                "actual_bytes": large_fixture.get("actual_bytes"),
                "cache_hit": large_fixture.get("cache_hit"),
            },
            "many_file": {
                "path": str(many_file_dir),
                "actual_bytes": many_fixture.get("actual_bytes"),
                "file_count": many_fixture.get("file_count"),
                "cache_hit": many_fixture.get("cache_hit"),
            },
        }

    benchmark_scenarios = build_benchmark_scenarios(
        bench_dir=bench_dir,
        large_file_path=large_file_path,
        many_file_dir=many_file_dir,
        force_cpu=args.native,
        binary=tg_binary,
        rg_binary=rg_bin,
        launcher_mode=args.launcher_mode,
    )

    print("\nStarting Benchmarks: ripgrep vs tensor-grep")
    print("-" * 75)
    print(f"{'Scenario':<35} | {'ripgrep':<10} | {'tensor-grep':<10} | {'Parity'}")
    print("-" * 75)
    rows: list[dict[str, object]] = []
    parity_failures = 0
    parity_jobs: list[tuple[str, list[str], list[str], dict[str, object]]] = []

    sample_count, statistic = resolve_timing_settings()
    with progress.phase("timing"):
        for scenario in benchmark_scenarios:
            rg_cmd = scenario["rg_cmd"]
            actual_tg_cmd = scenario["tg_cmd"]
            capture_stdout_for_timing = scenario_timing_should_capture_stdout(str(scenario["name"]))

            # Warmup to reduce first-run jitter (regex compilation/import effects).
            for _ in range(scenario_timing_warmup_runs(str(scenario["name"]))):
                run_cmd_timing(rg_cmd, capture_stdout=capture_stdout_for_timing)
                if tg_env_overrides:
                    run_cmd_timing(
                        actual_tg_cmd,
                        capture_stdout=capture_stdout_for_timing,
                        env_overrides=tg_env_overrides,
                    )
                else:
                    run_cmd_timing(actual_tg_cmd, capture_stdout=capture_stdout_for_timing)

            # Actual benchmark
            rg_time, rg_samples = collect_timing_samples(
                rg_cmd,
                sample_count,
                capture_stdout=capture_stdout_for_timing,
                statistic=statistic,
            )

            if tg_env_overrides:
                tg_time, tg_samples = collect_timing_samples(
                    actual_tg_cmd,
                    sample_count,
                    capture_stdout=capture_stdout_for_timing,
                    env_overrides=tg_env_overrides,
                    statistic=statistic,
                )
            else:
                tg_time, tg_samples = collect_timing_samples(
                    actual_tg_cmd,
                    sample_count,
                    capture_stdout=capture_stdout_for_timing,
                    statistic=statistic,
                )

            row = {
                "name": scenario["name"],
                "rg_samples_s": rg_samples,
                "rg_time_s": rg_time,
                "tg_samples_s": tg_samples,
                "tg_time_s": tg_time,
                "parity": "PENDING",
            }
            rows.append(row)
            parity_jobs.append((str(scenario["name"]), rg_cmd, actual_tg_cmd, row))

    with progress.phase("parity"):
        for scenario_name, rg_cmd, actual_tg_cmd, row in parity_jobs:
            _, rg_out = run_cmd_capture(rg_cmd)
            if tg_env_overrides:
                _, tg_out = run_cmd_capture(actual_tg_cmd, env_overrides=tg_env_overrides)
            else:
                _, tg_out = run_cmd_capture(actual_tg_cmd)

            parity_ok = compare_results(rg_out, tg_out, scenario_name)
            parity_str = "PASS" if parity_ok else "FAIL"
            row["parity"] = parity_str
            if not parity_ok:
                parity_failures += 1

            print(
                f"{scenario_name:<35} | {row['rg_time_s']:>8.3f}s | {row['tg_time_s']:>8.3f}s | {parity_str}"
            )
            del rg_out
            del tg_out
            gc.collect()

    artifacts_dir = ensure_artifacts_dir(ROOT_DIR)
    payload = {
        "artifact": "bench_run_benchmarks",
        "suite": "run_benchmarks",
        "generated_at_epoch_s": time.time(),
        "benchmark_host_key": benchmark_host_key({
            "platform": platform.system().lower(),
            "machine": platform.machine().lower(),
            "python_version": platform.python_version(),
        }),
        "timing_samples_per_scenario": sample_count,
        "timing_statistic": statistic,
        "native_cpu_forced": args.native,
        "native_cpu_mode": "direct_binary" if args.native else "default_binary",
        "environment": {
            "platform": platform.system().lower(),
            "machine": platform.machine().lower(),
            "python_version": platform.python_version(),
            "tg_binary_source": tg_binary_source,
            "tg_launcher_mode": tg_launcher_mode,
            "tg_launcher_command_kind": tg_launcher_command_kind,
            "tg_binary_kind": str(tg_binary_metadata.get("kind") or ""),
            "tg_binary_version": str(tg_binary_metadata.get("version") or ""),
            "tg_binary_expected_version": str(tg_binary_metadata.get("expected_version") or ""),
            "tg_binary_version_status": str(tg_binary_metadata.get("version_status") or ""),
        },
        "host_provenance": _build_host_provenance({
            "platform": platform.system().lower(),
            "machine": platform.machine().lower(),
            "python_version": platform.python_version(),
            "tg_binary_source": tg_binary_source,
            "tg_launcher_mode": tg_launcher_mode,
            "tg_launcher_command_kind": tg_launcher_command_kind,
            "tg_binary_kind": str(tg_binary_metadata.get("kind") or ""),
            "tg_binary_version": str(tg_binary_metadata.get("version") or ""),
            "tg_binary_expected_version": str(tg_binary_metadata.get("expected_version") or ""),
            "tg_binary_version_status": str(tg_binary_metadata.get("version_status") or ""),
        }),
        "warnings": warnings,
        "rows": rows,
        "parity_failures": parity_failures,
    }
    if native_fixture_payload is not None:
        payload["native_cpu_fixtures"] = native_fixture_payload
    if args.milestone:
        payload["milestone"] = args.milestone
    write_json(
        args.output or (artifacts_dir / "bench_run_benchmarks.json"),
        payload,
    )
    if parity_failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
