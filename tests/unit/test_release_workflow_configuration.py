import re
import shlex
from pathlib import Path

import yaml


def _job_section(workflow: str, job_name: str) -> str:
    start = workflow.index(f"  {job_name}:")
    match = re.search(r"\n  [A-Za-z0-9_-]+:", workflow[start + 1 :])
    if match is None:
        return workflow[start:]
    return workflow[start : start + 1 + match.start()]


def test_ci_publish_parity_gate_should_validate_package_manager_versions() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "python scripts/validate_release_version_parity.py" in workflow
    assert "--skip-package-managers" not in workflow


def test_ci_jobs_start_together_and_a_release_needs_the_smoke_job() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    smoke_section = _job_section(workflow, "smoke")
    assert "needs: [repo-hygiene, changes]" in smoke_section
    assert "cargo build --no-default-features" in smoke_section
    assert "uv run python -m tensor_grep --version" in smoke_section
    assert "tests/golden/fixture_data" in smoke_section

    for job_name in [
        "release-readiness",
        "agent-readiness",
        "windows-agent-readiness",
        "package-manager-readiness",
        "static-analysis",
        "test-python",
        "test-rust-core",
        "search-golden-parity",
        "native-build-smoke",
        "test-gpu-linux",
        "benchmark-regression",
    ]:
        # They wait for the 30-second hygiene job only: waiting for smoke added about five
        # minutes to every round, and a failed smoke still fails ci-required.
        needs = yaml.safe_load(workflow)["jobs"][job_name]["needs"]
        needs = [needs] if isinstance(needs, str) else needs
        assert "repo-hygiene" in needs and "smoke" not in needs, job_name

    assert "smoke" in yaml.safe_load(workflow)["jobs"]["ci-required"]["needs"]
    assert "needs: [smoke," in _job_section(workflow, "release")


def test_gitignore_should_track_rust_cargo_lock_and_scope_root_text_artifacts() -> None:
    gitignore = Path(".gitignore").read_text(encoding="utf-8")
    ignore_lines = {
        line.strip()
        for line in gitignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert "rust_core/Cargo.lock" not in ignore_lines
    assert "*.txt" not in ignore_lines
    assert "*.log" not in ignore_lines
    assert "/*.txt" in ignore_lines
    assert "/*.log" in ignore_lines


def test_ci_repo_hygiene_guard_should_block_scratch_artifacts_and_missing_lockfile() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    repo_hygiene = _job_section(workflow, "repo-hygiene")
    assert "Repo Hygiene Guard" in repo_hygiene
    assert "python scripts/check_repo_hygiene.py" in repo_hygiene


def test_ci_workflow_should_keep_dependency_install_retry_guards() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "Install Dependencies (Unix with retry)" in workflow
    assert "Install Dependencies (Windows with retry)" in workflow
    assert "Dependency install failed after 5 attempts." in workflow


def test_ci_python_matrix_should_be_timeout_bounded() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    python_section = workflow.split("  test-python:", 1)[1].split("  test-rust-core:", 1)[0]
    # The full Windows suite grew past 15,200 tests (90m) and the Linux py3.12 coverage + eval
    # lane reached 45m00s as the suite grew past 16,000 tests (75m); py3.11 comes close to it.
    assert "timeout-minutes: ${{ matrix.os == 'windows-latest' && 90 || 75 }}" in python_section


def test_one_python_job_should_have_ripgrep() -> None:
    # Without this step, the tests that compare tg with ripgrep are skipped and CI stays green.
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    python_section = workflow.split("  test-python:", 1)[1].split("  test-rust-core:", 1)[0]
    step = python_section.split("- name: Install ripgrep (one Linux job)", 1)[1]
    step = step.split("- name: Run Pytest", 1)[0]
    assert "if: runner.os == 'Linux' && matrix.python-version == '3.12'" in step
    assert "sha256sum -c -" in step
    assert '>> "$GITHUB_PATH"' in step


def test_ci_gpu_workflow_should_keep_dependency_retry_guards() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "Verify cuDF / RAPIDS Configuration (with retry)" in workflow
    assert "GPU dependency install failed (attempt ${attempt}/5)" in workflow
    assert "GPU dependency install failed after 5 attempts." in workflow


def test_ci_benchmark_regression_jobs_should_use_auto_baseline_resolution() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "benchmarks/check_regression.py" in workflow
    assert "benchmarks/summarize_benchmarks.py" in workflow
    assert "--baseline auto" in workflow


def test_ci_workflow_should_run_windows_search_golden_parity_job() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "search-golden-parity" in workflow
    assert "cargo test --test test_search_golden" in workflow


def test_ci_workflow_should_run_on_a_schedule() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "schedule:" in workflow
    assert "cron:" in workflow


def test_ci_workflow_should_include_native_build_smoke_matrix() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "native-build-smoke" in workflow
    assert "cargo build --release" in workflow
    assert "--version" in workflow
    assert "--help" in workflow
    assert "sample.log" in workflow
    assert "target/release/tg" in workflow or "target\\release\\tg.exe" in workflow
    native_smoke_section = _job_section(workflow, "native-build-smoke")
    assert "macos-latest" in native_smoke_section
    assert "macos-15-intel" in native_smoke_section
    package_manager_section = _job_section(workflow, "package-manager-readiness")
    assert "winget-pkgs" in package_manager_section


def test_benchmark_workflow_should_prepare_ast_benchmark_tools_before_running() -> None:
    workflow = Path(".github/workflows/benchmark.yml").read_text(encoding="utf-8")
    setup_rust = workflow.index("Setup Rust stable")
    install_tools = workflow.index("Install ripgrep and hyperfine")
    install_ast_grep = workflow.index("Install ast-grep comparator")
    build_binary = workflow.index("Build native release binary")
    run_benchmarks = workflow.index("Run benchmark suites")

    assert install_tools < run_benchmarks
    assert install_ast_grep < run_benchmarks
    assert setup_rust < build_binary
    assert build_binary < run_benchmarks
    assert "dtolnay/rust-toolchain@39008827e6b4319a349e9a42dfc90579dd25f1ca" in workflow
    assert "sudo apt-get install -y ripgrep hyperfine" in workflow
    assert "cargo install ast-grep --version 0.41.1 --locked" in workflow
    assert "cargo build --release --no-default-features" in workflow


def test_ci_workflow_should_run_agent_readiness_gate() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    agent_section = _job_section(workflow, "agent-readiness")
    assert "scripts/agent_readiness.py" in agent_section
    assert "--no-shell-probes" in agent_section
    assert "--no-wsl-probe" in agent_section
    assert "agent-readiness" in _job_section(workflow, "release")


def test_ci_workflow_should_run_windows_agent_readiness_shell_probes() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    windows_section = _job_section(workflow, "windows-agent-readiness")
    assert "runs-on: windows-latest" in windows_section
    assert "scripts/agent_readiness.py" in windows_section
    assert "--only-shell-probes" in windows_section
    assert "--no-wsl-probe" in windows_section
    assert "scripts/stage_windows_ci_launchers.ps1" in windows_section
    assert "windows-agent-readiness" in _job_section(workflow, "release")


def test_ci_workflow_should_validate_release_tag_after_publish_success_gate() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    release_tag_section = _job_section(workflow, "release-tag-smoke")
    assert "needs: [release, publish-success-gate]" in release_tag_section
    assert "validate_release_assets.py" in release_tag_section
    assert "scripts/agent_readiness.py" in release_tag_section


def test_ci_workflow_should_not_cancel_in_progress_main_pushes() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "cancel-in-progress: ${{ github.ref != 'refs/heads/main' }}" in workflow


def test_ci_package_manager_readiness_should_require_direct_winget_validate() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    package_manager_section = _job_section(workflow, "package-manager-readiness")
    # The manifest path is built from the project version under the winget-pkgs tree and
    # validated directly with winget.
    assert "winget-pkgs\\manifests\\o\\oimiragieo\\tensor-grep" in package_manager_section
    assert "Join-Path $manifestRoot $version" in package_manager_section
    assert "winget validate --manifest $manifestPath" in package_manager_section
    # A missing current-version manifest must NOT hard-fail the release: a valid manifest
    # needs the published artifact URL + SHA256, which only exist post-release, so the gate
    # warns and validates the latest committed manifest for syntax instead of throwing
    # "Winget manifest directory not found" (which froze every release after a version bump).
    assert "Winget manifest directory not found" not in package_manager_section
    assert "validating the latest committed manifest" in package_manager_section
    assert "Python release asset validator fallback" not in package_manager_section


def test_ci_workflow_should_gate_hot_query_benchmark_regressions() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    benchmark_section = _job_section(workflow, "benchmark-regression")
    assert "run_hot_query_benchmarks.py" in benchmark_section
    assert "Enforce hot-query benchmark regression gate" in benchmark_section


def test_ci_workflow_should_gate_agent_workflow_benchmark_regressions() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    benchmark_section = _job_section(workflow, "benchmark-regression")
    assert "run_agent_workflow_benchmarks.py" in benchmark_section
    assert "run_agent_success_harness.py" in benchmark_section
    assert "Enforce agent workflow benchmark regression gate" in benchmark_section
    assert "bench_agent_workflow.head.json" in benchmark_section
    assert "bench_agent_success_harness.head.json" in benchmark_section
    assert "TENSOR_GREP_AGENT_WORKFLOW_BENCH_DIR" in benchmark_section
    assert "uv run python ../benchmarks/run_agent_workflow_benchmarks.py" in benchmark_section
    assert "--binary rust_core/target/release/tg" in benchmark_section
    assert "--iterations 1" in benchmark_section
    assert "--files 50" in benchmark_section
    assert "--loc 2500" in benchmark_section


def test_native_publisher_uses_minimal_script_dependencies() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["publish-github-release-assets"]["steps"]
    expected = {
        "generate_release_rust_sbom.py": [],
        "validate_release_sbom_identity.py": [],
        "validate_release_binary_artifacts.py": [],
        "prepare_package_manager_release.py": ["--with", "pyyaml==6.0.3"],
        "verify_package_manager_bundle_checksums.py": [],
        "smoke_test_package_manager_bundle.py": ["--with", "pyyaml==6.0.3"],
        "prepare_release_asset_paths.py": [],
        "verify_release_subject_attestations.py": [],
        "verify_github_release_assets.py": [],
    }
    copy_installers = "cp scripts/install.ps1 scripts/install.sh artifacts/\n"
    runs = [step.get("run", "").removeprefix(copy_installers) for step in steps]
    commands = [shlex.split(run) for run in runs if run.lstrip().startswith("uv run ")]
    assert len(commands) == len(expected)
    for command in commands:
        script_index = command.index("python") + 1
        script = Path(command[script_index]).name
        assert script in expected
        assert command[:script_index] == [
            "uv",
            "run",
            "--no-project",
            "--python",
            "3.12",
            *expected.pop(script),
            "--",
            "python",
        ]
    assert not expected


def test_readiness_validators_use_minimal_script_dependencies() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    python = "uv run --no-project --python 3.12 -- python"
    with_yaml = "uv run --no-project --python 3.12 --with pyyaml==6.0.3 -- python"
    expected = {
        "release-readiness": [f"{with_yaml} scripts/validate_release_assets.py"],
        "package-manager-readiness": [
            f"{with_yaml} scripts/prepare_package_manager_release.py --check",
            f"{with_yaml} scripts/prepare_package_manager_release.py"
            " --output-dir artifacts/package-manager-bundle",
            f"{python} scripts/verify_package_manager_bundle_checksums.py"
            " --bundle-dir artifacts/package-manager-bundle",
            f"{with_yaml} scripts/smoke_test_package_manager_bundle.py"
            " --bundle-dir artifacts/package-manager-bundle",
        ],
    }
    for job, commands in expected.items():
        actual = [
            shlex.split(step["run"])
            for step in workflow["jobs"][job]["steps"]
            if step.get("run", "").lstrip().startswith("uv run ")
        ]
        assert actual == [shlex.split(command) for command in commands], (
            f"{job} validators must avoid project builds and preserve arguments"
        )


def test_downstream_release_jobs_guard_against_skipped_pr_ancestors() -> None:
    """Every job downstream of `release` must use explicit `always() && !cancelled()` +
    per-need `.result == 'success'` checks so skipped PR-only ancestors (e.g. `release-intent`)
    never cause GitHub Actions' implicit `success()` wrapper to skip publication (run 49425200185).
    """
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    downstream_jobs = (
        "build-wheels-pypi",
        "build-sdist-pypi",
        "validate-pypi-artifacts",
        "build-release-native-assets",
        "publish-github-release-assets",
        "publish-pypi",
        "finalize-release",
        "release-tag-smoke",
    )
    for job_name in downstream_jobs:
        job = workflow["jobs"][job_name]
        condition = str(job.get("if", ""))
        assert condition.startswith("always() && !cancelled() && "), (
            f"{job_name} must start with `always() && !cancelled() && `: {condition!r}"
        )
        needs = job.get("needs", [])
        needs_list = [needs] if isinstance(needs, str) else list(needs)
        for dep in needs_list:
            assert f"needs.{dep}.result == 'success'" in condition, (
                f"{job_name} must explicitly require needs.{dep}.result == 'success': {condition!r}"
            )


def test_c20_e14_mkdocs_material_is_version_pinned() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = {step.get("name"): step for step in workflow["jobs"]["release-readiness"]["steps"]}
    assert re.search(r"pip install mkdocs-material==\d", steps["Build docs site (strict)"]["run"])


def test_c20_e17_native_build_smoke_has_a_timeout() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))
    assert workflow["jobs"]["native-build-smoke"].get("timeout-minutes", 0) >= 30


def test_only_jobs_that_check_behavior_use_the_quick_build() -> None:
    jobs = yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    level = "CARGO_PROFILE_RELEASE_OPT_LEVEL"
    quick = {name for name, job in jobs.items() if job.get("env", {}).get(level) == "0"}

    assert quick == {
        "agent-readiness",
        "docs-governance",
        "smoke",
        "static-analysis",
        "windows-agent-readiness",
    }
    for name in ("build-release-native-assets", "build-wheels-pypi", "benchmark-regression"):
        assert "CARGO_PROFILE" not in str(jobs[name]), name
