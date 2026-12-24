from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_TRACKED_FILES = ("rust_core/Cargo.lock",)
RUST_PACKAGE_NAME = "tensor_grep_rs"

# New public documentation and repository configuration require an explicit review.
# Source files remain extensible within the established implementation directories.
APPROVED_ROOT_FILES = frozenset({
    ".dockerignore",
    ".gitattributes",
    ".gitignore",
    ".gitmodules",
    ".tg-registration.toml",
    "AGENTS.md",
    "CLAUDE.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "Dockerfile",
    "LICENSE",
    "NOTICE",
    "README.md",
    "SECURITY.md",
    "SKILL.md",
    "mkdocs.yml",
    "pyproject.toml",
    "uv.lock",
})
APPROVED_ROOT_DIRECTORIES = frozenset({
    ".claude",
    ".github",
    "benchmarks",
    "docs",
    "npm",
    "rust_core",
    "scripts",
    "src",
    "tests",
})
APPROVED_GITHUB_FILES = frozenset({
    ".github/ISSUE_TEMPLATE/bug_report.yml",
    ".github/ISSUE_TEMPLATE/config.yml",
    ".github/ISSUE_TEMPLATE/docs.yml",
    ".github/ISSUE_TEMPLATE/feature_request.yml",
    ".github/ISSUE_TEMPLATE/question.yml",
    ".github/dependabot.yml",
    ".github/workflows/audit.yml",
    ".github/workflows/benchmark.yml",
    ".github/workflows/build-distribution.yml",
    ".github/workflows/ci.yml",
    ".github/workflows/dependabot-automation.yml",
    ".github/workflows/issue-triage.yml",
    ".github/workflows/public-gpu-proof.yml",
    ".github/workflows/scheduled-run-issue.yml",
    ".github/workflows/stacked-pr-guard.yml",
    ".github/workflows/trust-benchmark.yml",
})
APPROVED_AGENT_FILES = frozenset({
    ".claude/skills/tensor-grep/SKILL.md",
    ".claude/skills/tensor-grep/REFERENCE.md",
    ".claude/skills/tensor-grep-build-and-env/SKILL.md",
    ".claude/skills/tensor-grep-architecture-contract/SKILL.md",
    ".claude/skills/tensor-grep-add-language/SKILL.md",
    ".claude/skills/tensor-grep-validation-and-qa/SKILL.md",
    ".claude/skills/tensor-grep-docs-and-writing/SKILL.md",
    ".claude/skills/tensor-grep-security-boundaries/SKILL.md",
})
APPROVED_DOC_FILES = frozenset({
    "docs/CI_PIPELINE.md",
    "docs/CONTRACTS.md",
    "docs/ENGINEER_ONBOARDING.md",
    "docs/EXPERIMENTAL.md",
    "docs/HOTFIX_PROCEDURE.md",
    "docs/ONBOARDING_CI_LOCAL.md",
    "docs/RELEASE_CHECKLIST.md",
    "docs/SUPPORT_MATRIX.md",
    "docs/agent_outcome_join.md",
    "docs/architecture.md",
    "docs/assets/logo.jpg",
    "docs/benchmarks.md",
    "docs/benchmarks_ast.md",
    "docs/cli_environment.md",
    "docs/daemon-probe-test-tracing.md",
    "docs/enterprise_review_bundle_ci.md",
    "docs/examples/ast_run.json",
    "docs/examples/attempt_ledger.json",
    "docs/examples/audit_manifest_verify.json",
    "docs/examples/blast_radius.json",
    "docs/examples/blast_radius_plan.json",
    "docs/examples/blast_radius_render.json",
    "docs/examples/calibrate.json",
    "docs/examples/callers.json",
    "docs/examples/context_pack.json",
    "docs/examples/context_render.json",
    "docs/examples/defs.json",
    "docs/examples/defs_provider_disagreement.json",
    "docs/examples/edit_plan.json",
    "docs/examples/gpu_cpu_fallback_search.json",
    "docs/examples/gpu_sidecar_search.json",
    "docs/examples/impact.json",
    "docs/examples/index_search.json",
    "docs/examples/mcp_rewrite_diff.json",
    "docs/examples/multi_session_attempt_ledger.json",
    "docs/examples/multi_task_attempt_ledger.json",
    "docs/examples/patch_bakeoff.json",
    "docs/examples/patch_bakeoff_incomplete.json",
    "docs/examples/patch_bakeoff_no_patch.json",
    "docs/examples/provider_status_unavailable.json",
    "docs/examples/refs.json",
    "docs/examples/repo_map.json",
    "docs/examples/rewrite_apply_verify.json",
    "docs/examples/rewrite_apply_verify_validation_failed.json",
    "docs/examples/rewrite_plan.json",
    "docs/examples/ruleset_scan.json",
    "docs/examples/rulesets.json",
    "docs/examples/search.json",
    "docs/examples/search.ndjson",
    "docs/examples/session_context.json",
    "docs/examples/session_invalid_request_stale.json",
    "docs/examples/session_open.json",
    "docs/examples/source.json",
    "docs/getting-started.md",
    "docs/gpu_crossover.md",
    "docs/harness_api.md",
    "docs/harness_cookbook.md",
    "docs/index.md",
    "docs/installation.md",
    "docs/investigation.md",
    "docs/managed-runtime-selection.md",
    "docs/migration-v2.md",
    "docs/native-managed-handles.md",
    "docs/multi_agent_context_plane.md",
    "docs/package_manager_publish.md",
    "docs/optional-runtime-security.md",
    "docs/rebuild-guides/README.md",
    "docs/rebuild-guides/cache-and-schema-versioning.md",
    "docs/rebuild-guides/tg-checkpoint.md",
    "docs/rebuild-guides/tg-ledger.md",
    "docs/rebuild-guides/verification-checklist.md",
    "docs/routing_policy.md",
    "docs/runbooks/cache-management.md",
    "docs/runbooks/gpu-troubleshooting.md",
    "docs/runbooks/resident-worker.md",
    "docs/session_daemon_protocol.md",
    "docs/state-storage-limits.md",
    "docs/subprocess-output-policy-inventory.json",
    "docs/subprocess-output-policy-inventory.md",
    "docs/subprocess-output-policy.md",
    "docs/tool_comparison.md",
})
PRIVATE_NOTE_NAMES = frozenset({
    "gates.md",
    "memory.md",
    "session_handoff.md",
    "continuation_plan.md",
    "gemini.md",
    "backlog.md",
    "task_board.md",
})
APPROVED_ASSISTANT_FIXTURES = frozenset({
    "benchmarks/fixtures/gemini/GEMINI.md",
})


def publication_boundary_reason(path: str) -> str | None:
    parts = path.split("/")
    if any(part == ".env" or part.startswith(".env.") for part in parts):
        return "environment configuration is private"
    if parts[-1].lower() in PRIVATE_NOTE_NAMES and path not in APPROVED_ASSISTANT_FIXTURES:
        return "private operating notes do not belong in the public repository"
    if len(parts) == 1 and path not in APPROVED_ROOT_FILES:
        return "root file has not been approved for publication"
    if len(parts) > 1 and parts[0] not in APPROVED_ROOT_DIRECTORIES:
        return "root directory has not been approved for publication"
    if parts[0] == ".github" and path not in APPROVED_GITHUB_FILES:
        return "GitHub configuration has not been approved for publication"
    if parts[0] == ".claude" and path not in APPROVED_AGENT_FILES:
        return "agent configuration has not been approved for publication"
    if parts[0] == "docs" and path not in APPROVED_DOC_FILES:
        return "documentation has not been approved for publication"
    if (
        any(part.startswith(".") for part in parts[1:])
        and path != "scripts/release-templates/.release_notes.md.j2"
    ):
        return "nested local configuration has not been approved for publication"
    return None


EXPLICIT_FORBIDDEN_TRACKED_PATHS = {
    ".coverage",
    ".env",
    "agent_out.json",
    "dummy.py",
    "src/tensor_grep/cli/commands.txt",
    "src/tensor_grep/core/import_trace.txt",
    "stream_test.py",
    "test_group2.py",
}

ROOT_GENERATED_DIR_PREFIXES = (
    ".tensor-grep/",
    ".tmp",
    "bench_ast_data/",
    "bench_data/",
    "benchmarks/corpus/",
    "benchmarks/dummy_replace_data/",
    "gpu_bench_data/",
    "group2_many_files/",
    "many_files/",
    "rg-temp/",
    "ripgrep-",
    "scripts/ci_logs/",
    "tg_rg_probe_",
    "tmp_rg_probe/",
    "tmp_rg_tg_probe/",
)

NESTED_ROOT_SCRATCH_FILE_RE = re.compile(r"^(\.factory|_archive)/[^/]+\.(log|patch|txt)$")
ROOT_SCRATCH_FILE_RE = re.compile(r"^[^/]+\.(log|patch|txt)$")
GENERATED_ARTIFACT_RE = re.compile(
    r"(^|/)(__pycache__/|.*\.pyc$|.*\.pyd$|artifacts/|src/tensor_grep/core/profile_stats$)"
)
BROAD_GITIGNORE_RE = re.compile(r"^(rust_core/Cargo\.lock|\*\.(log|patch|txt))$")


def _git_ls_files(repo_root: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    return [
        path.replace("\\", "/")
        for path in completed.stdout.decode("utf-8", errors="replace").split("\0")
        if path
    ]


def _gitignore_lines(repo_root: Path) -> list[str]:
    return (repo_root / ".gitignore").read_text(encoding="utf-8").splitlines()


def _cargo_toml_package_version(content: str) -> str:
    data = tomllib.loads(content)
    package = data.get("package")
    if not isinstance(package, dict) or not package.get("version"):
        raise ValueError("rust_core/Cargo.toml is missing package.version")
    return str(package["version"])


def _cargo_lock_package_version(content: str) -> str:
    data = tomllib.loads(content)
    packages = data.get("package")
    if not isinstance(packages, list):
        raise ValueError("rust_core/Cargo.lock is missing package entries")
    for package in packages:
        if isinstance(package, dict) and package.get("name") == RUST_PACKAGE_NAME:
            version = package.get("version")
            if not version:
                raise ValueError(f"rust_core/Cargo.lock package {RUST_PACKAGE_NAME} has no version")
            return str(version)
    raise ValueError(f"rust_core/Cargo.lock is missing package {RUST_PACKAGE_NAME}")


def _forbidden_tracked_reason(path: str) -> str | None:
    if reason := publication_boundary_reason(path):
        return reason
    if path in EXPLICIT_FORBIDDEN_TRACKED_PATHS:
        return "tracked scratch/debug artifact"
    if NESTED_ROOT_SCRATCH_FILE_RE.fullmatch(path):
        return "tracked scratch output in local artifact directory"
    if ROOT_SCRATCH_FILE_RE.fullmatch(path):
        return "tracked root scratch output"
    if GENERATED_ARTIFACT_RE.search(path):
        return "tracked generated artifact"
    if any(path.startswith(prefix) for prefix in ROOT_GENERATED_DIR_PREFIXES):
        return "tracked generated or debug directory"
    return None


def check_repo_hygiene(
    *,
    tracked_paths: list[str],
    gitignore_lines: list[str],
    cargo_toml_text: str | None = None,
    cargo_lock_text: str | None = None,
) -> list[str]:
    normalized_paths = [path.replace("\\", "/") for path in tracked_paths]
    tracked_set = set(normalized_paths)
    errors: list[str] = []

    forbidden = [
        f"{path} ({reason})"
        for path in sorted(normalized_paths)
        if (reason := _forbidden_tracked_reason(path)) is not None
    ]
    if forbidden:
        errors.append("Tracked generated or scratch artifacts detected:\n" + "\n".join(forbidden))

    missing_required = [path for path in REQUIRED_TRACKED_FILES if path not in tracked_set]
    if missing_required:
        errors.append(
            "Required reproducibility files are not tracked:\n" + "\n".join(missing_required)
        )

    broad_ignores = [
        f"{line_number}:{line.strip()}"
        for line_number, line in enumerate(gitignore_lines, start=1)
        if BROAD_GITIGNORE_RE.fullmatch(line.strip())
    ]
    if broad_ignores:
        errors.append(
            ".gitignore contains broad generated-artifact ignores that can hide fixtures "
            "or lockfiles:\n" + "\n".join(broad_ignores)
        )

    if cargo_toml_text is not None and cargo_lock_text is not None:
        try:
            cargo_version = _cargo_toml_package_version(cargo_toml_text)
            lock_version = _cargo_lock_package_version(cargo_lock_text)
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            errors.append(f"Unable to validate rust_core/Cargo.lock version: {exc}")
        else:
            if lock_version != cargo_version:
                errors.append(
                    "rust_core/Cargo.lock tensor_grep_rs version "
                    f"{lock_version} != rust_core/Cargo.toml package version {cargo_version}"
                )

    return errors


def main(argv: list[str] | None = None) -> int:
    _ = argv
    try:
        cargo_toml_path = ROOT / "rust_core" / "Cargo.toml"
        cargo_lock_path = ROOT / "rust_core" / "Cargo.lock"
        errors = check_repo_hygiene(
            tracked_paths=_git_ls_files(ROOT),
            gitignore_lines=_gitignore_lines(ROOT),
            cargo_toml_text=(
                cargo_toml_path.read_text(encoding="utf-8") if cargo_toml_path.exists() else None
            ),
            cargo_lock_text=(
                cargo_lock_path.read_text(encoding="utf-8") if cargo_lock_path.exists() else None
            ),
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"repo hygiene check failed to inspect tracked files: {exc}", file=sys.stderr)
        return 2

    if errors:
        print("\n\n".join(errors), file=sys.stderr)
        return 1
    print("Repo hygiene guard passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
