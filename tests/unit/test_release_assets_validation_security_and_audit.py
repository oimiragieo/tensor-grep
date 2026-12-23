"""CI uv pins, Dependabot, audit.yml, and security-floor contracts."""

import importlib.util
import json
import shlex
import textwrap
import tomllib
from pathlib import Path

import pytest

from tests.unit.test_release_assets_validation_shared import _detag


def test_should_require_ci_pypi_parity_retry_arguments():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    ci_workflow = """
    publish-pypi:
      needs: [release, build-wheels-pypi, build-sdist-pypi, validate-pypi-artifacts]
      steps:
        - uses: astral-sh/setup-uv@v8.0.0
        - uses: astral-sh/setup-uv@v8.0.0
        - run: |
            python scripts/validate_release_version_parity.py
    """
    errors = module.validate_ci_workflow_content(ci_workflow=ci_workflow)
    assert any("--pypi-wait-seconds" in err for err in errors)
    assert any("--pypi-poll-interval-seconds" in err for err in errors)


def test_PublicGpuProof_SetupPythonBeforeUvBootstrap_UsesManagedPython() -> None:
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".github/workflows/public-gpu-proof.yml").read_text(encoding="utf-8")
    setup_python = workflow.index("      - name: Setup Python")
    install_uv = workflow.index("      - name: Install uv")

    assert setup_python < install_uv


def test_should_reject_unpinned_uv_bootstrap_in_ci():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    unpinned = """
    jobs:
      x:
        steps:
          - run: python -m pip install uv
          - run: python -m pip install uv
    """
    assert any(
        "must pin uv" in err for err in module.validate_ci_workflow_content(ci_workflow=unpinned)
    )

    pinned = """
    jobs:
      x:
        steps:
          - run: python -m pip install uv==0.13.4
          - run: python -m pip install uv==0.13.4
    """
    assert not any(
        "must pin uv" in err for err in module.validate_ci_workflow_content(ci_workflow=pinned)
    )


def test_ActionsShaPin_RustToolchainMovingRef_IsRejected(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    workflow = tmp_path / "ci.yml"
    workflow.write_text(
        "steps:\n  - uses: dtolnay/rust-toolchain@stable\n",
        encoding="utf-8",
    )

    errors = module.validate_actions_sha_pinned(workflows_dir=tmp_path)

    assert errors == [
        "ci.yml: third-party action `dtolnay/rust-toolchain@stable` must be pinned to a "
        "full 40-hex commit SHA (add `# vX` so Dependabot keeps it updated)"
    ]


def test_ActionsShaPin_RustToolchainCommit_IsAccepted(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    workflow = tmp_path / "ci.yml"
    workflow.write_text(
        "steps:\n"
        "  - uses: "
        "dtolnay/rust-toolchain@39008827e6b4319a349e9a42dfc90579dd25f1ca # stable\n",
        encoding="utf-8",
    )

    assert module.validate_actions_sha_pinned(workflows_dir=tmp_path) == []


@pytest.mark.parametrize("name", ["x.yaml", "x.yml"])
def test_c20_e13_unpinned_action_in_yaml_workflow_is_reported(tmp_path: Path, name: str) -> None:
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / name).write_text("steps:\n  - uses: actions/checkout@v4\n", encoding="utf-8")

    errors = module.validate_actions_sha_pinned(workflows_dir=tmp_path)

    assert len(errors) == 1 and errors[0].startswith(f"{name}: third-party action")


def test_should_reject_unpinned_uv_in_public_gpu_proof_workflow():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    unpinned = "steps:\n  - run: python -m pip install uv\n"
    assert any(
        "pin uv" in err
        for err in module.validate_public_gpu_proof_workflow_content(workflow_content=unpinned)
    )
    pinned = "steps:\n  - run: python -m pip install uv==0.13.4\n"
    assert not any(
        "pin uv" in err
        for err in module.validate_public_gpu_proof_workflow_content(workflow_content=pinned)
    )


_UV_VALIDATOR_CASES = (
    (
        "validate_ci_workflow_content",
        "ci_workflow",
        "jobs:\n  x:\n    steps:\n      - run: python -m pip install uv=={version}\n      - run: python -m pip install uv=={version}\n",
    ),
    (
        "validate_public_gpu_proof_workflow_content",
        "workflow_content",
        "steps:\n  - run: python -m pip install uv=={version}\n",
    ),
    (
        "validate_semantic_release_config",
        "pyproject_content",
        '[tool.semantic_release]\nbuild_command = "python -m pip install uv=={version}"\n',
    ),
)


def _validate_uv_surface(validator_name: str, argument_name: str, version: str) -> list[str]:
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    template = next(
        body
        for name, argument, body in _UV_VALIDATOR_CASES
        if name == validator_name and argument == argument_name
    )
    validator = getattr(module, validator_name)
    return validator(**{argument_name: template.format(version=version)})


@pytest.mark.parametrize(("validator_name", "argument_name", "_template"), _UV_VALIDATOR_CASES)
@pytest.mark.parametrize(
    ("version", "expected_error"),
    [
        ("0.11.25", "uv bootstrap requires stable uv>=0.13.4; found 0.11.25"),
        ("0.13.3", "uv bootstrap requires stable uv>=0.13.4; found 0.13.3"),
    ],
)
def test_ValidateUvBootstrap_AffectedPin_ReportsSecurityError(
    validator_name: str, argument_name: str, _template: str, version: str, expected_error: str
) -> None:
    errors = _validate_uv_surface(validator_name, argument_name, version)

    assert expected_error in errors


@pytest.mark.parametrize(("validator_name", "argument_name", "_template"), _UV_VALIDATOR_CASES)
@pytest.mark.parametrize(
    ("version", "unexpected_error"),
    [
        ("0.13.4", "uv bootstrap requires stable uv>=0.13.4; found 0.13.4"),
        ("0.14.0", "uv bootstrap requires stable uv>=0.13.4; found 0.14.0"),
    ],
)
def test_ValidateUvBootstrap_FixedStablePin_AcceptsSecurityFloor(
    validator_name: str, argument_name: str, _template: str, version: str, unexpected_error: str
) -> None:
    errors = _validate_uv_surface(validator_name, argument_name, version)

    assert unexpected_error not in errors


@pytest.mark.parametrize(("validator_name", "argument_name", "_template"), _UV_VALIDATOR_CASES)
@pytest.mark.parametrize(
    ("version", "expected_error"),
    [
        ("0.13.4rc1", "uv bootstrap requires stable uv>=0.13.4; found 0.13.4rc1"),
        ("broken", "uv bootstrap requires stable uv>=0.13.4; found broken"),
    ],
)
def test_ValidateUvBootstrap_PrereleaseOrMalformedPin_ReportsSecurityError(
    validator_name: str, argument_name: str, _template: str, version: str, expected_error: str
) -> None:
    errors = _validate_uv_surface(validator_name, argument_name, version)

    assert expected_error in errors


def test_ReleaseBootstrap_NetworkInstall_UsesFixedPipBeforeTools() -> None:
    root = Path(__file__).resolve().parents[2]
    fixed_pip = (
        'python -m pip install --no-deps "pip @ '
        "https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/"
        "pip-26.2.2-py3-none-any.whl#sha256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70"
        '"'
    )
    ci_workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    native_e2e = ci_workflow.split("- name: Run native binary-dependent e2e suites", 1)[1].split(
        "      - name:", 1
    )[0]
    gpu_workflow = (root / ".github" / "workflows" / "public-gpu-proof.yml").read_text(
        encoding="utf-8"
    )
    dockerfile = (root / "scripts" / "ci-local" / "Dockerfile").read_text(encoding="utf-8")
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    audit_workflow = (root / ".github" / "workflows" / "audit.yml").read_text(encoding="utf-8")
    rust_core_job = ci_workflow.split("  test-rust-core:", 1)[1].split("  cuda-feature-check:", 1)[
        0
    ]

    build_command = tomllib.loads(pyproject)["tool"]["semantic_release"]["build_command"]
    build_tokens = shlex.split(build_command)
    uv_checksums = json.loads((root / "scripts" / "uv_checksums.json").read_text(encoding="utf-8"))
    uv_linux_sha = uv_checksums["0.13.4/x86_64-unknown-linux-gnu"]
    uv_tarball_url = (
        "https://github.com/astral-sh/uv/releases/download/0.13.4/"
        "uv-x86_64-unknown-linux-gnu.tar.gz"
    )

    assert "sh.rustup.rs" not in pyproject
    assert (
        "https://static.rust-lang.org/rustup/archive/1.28.2/x86_64-unknown-linux-gnu/rustup-init"
        in build_tokens
    )
    assert "20a06e644b0d9bd2fbdbfd52d42540bdde820ea7df86e92e533c073da0cdd43c" in pyproject
    assert "sha256sum --check --strict" in pyproject
    assert 'RUSTUP_TMP_DIR="$(mktemp -d)"' in build_command
    assert 'RUSTUP_INIT="$RUSTUP_TMP_DIR/rustup-init"' in build_command
    assert 'trap \'rm -f "$RUSTUP_INIT"; rmdir "$RUSTUP_TMP_DIR"\' 0' in build_command
    assert "/tmp/tg-rustup-init" not in build_command
    curl_index = build_command.index("curl --proto")
    checksum_index = build_command.index("sha256sum --check --strict")
    chmod_index = build_command.index('chmod +x "$RUSTUP_INIT"')
    execute_index = build_command.index('"$RUSTUP_INIT" -y')
    assert build_command.index("mktemp -d") < curl_index
    assert curl_index < checksum_index < chmod_index < execute_index
    assert ci_workflow.count(fixed_pip) == 14
    assert ci_workflow.replace(native_e2e, "").count(fixed_pip) == 13
    assert native_e2e.index(fixed_pip) < native_e2e.index(
        "pip install --disable-pip-version-check pytest"
    )
    assert fixed_pip in rust_core_job
    assert "uv sync --locked --no-dev --no-install-project --extra scan" in rust_core_job
    assert "tg-runtime-deps.txt" not in rust_core_job
    assert dockerfile.index(
        "python3.12 -m pip install --break-system-packages --no-deps"
    ) < dockerfile.index("python3.12 -m pip install --break-system-packages uv==0.13.4")
    for surface_name, surface_text in (
        ("pyproject.toml semantic_release.build_command", build_command),
        ("public-gpu-proof.yml", gpu_workflow),
    ):
        assert "pip install uv" not in surface_text, surface_name
        assert uv_tarball_url in surface_text, surface_name
        assert uv_linux_sha in surface_text, surface_name
        assert "curl --proto '=https' --tlsv1.2" in surface_text, surface_name
        assert "sha256sum --check --strict" in surface_text, surface_name
        assert surface_text.index(uv_tarball_url) < surface_text.rindex(
            "sha256sum --check --strict"
        ), surface_name
    assert "--with 'certifi>=2026.10.19'" in audit_workflow


def test_should_require_dependabot_config_targets_and_branch_separator():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    dependabot = """
    version: 2
    updates:
      - package-ecosystem: "uv"
        directory: "/"
        schedule:
          interval: "daily"
    """
    errors = module.validate_dependabot_config(dependabot_content=textwrap.dedent(dependabot))
    joined_errors = "\n".join(errors)
    assert "pull-request-branch-name.separator" in joined_errors
    assert "missing required update target `github-actions`" in joined_errors
    assert "schedule weekly checks" in joined_errors


def test_should_require_dependabot_automation_automerge_contract():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = """
    name: Dependabot Automation
    on:
      pull_request_target:
        types: [opened]
    permissions:
      contents: write
      pull-requests: write
      issues: write
    jobs:
      dependabot-triage:
        if: github.event.pull_request.user.login == 'dependabot[bot]'
        runs-on: ubuntu-latest
        steps:
          - name: Fetch Dependabot metadata
            uses: dependabot/fetch-metadata@d7267f607e9d3fb96fc2fbe83e0af444713e90b7
          - name: Enable auto-merge for safe updates
            run: gh pr merge --squash "$PR_URL"
    """
    errors = module.validate_dependabot_automation_workflow_content(
        workflow_content=textwrap.dedent(workflow)
    )
    joined_errors = "\n".join(errors)
    assert "Ensure dependency labels exist" in joined_errors
    assert "Approve safe updates" in joined_errors
    assert "gh pr merge" in joined_errors


def test_should_reject_dependabot_actor_without_dependabot_pr_author():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow_path = root / ".github" / "workflows" / "dependabot-automation.yml"
    safe_workflow = workflow_path.read_text(encoding="utf-8")
    workflow = safe_workflow.replace(
        "github.event.pull_request.user.login == 'dependabot[bot]'",
        "github.actor == 'dependabot[bot]'",
    )
    errors = module.validate_dependabot_automation_workflow_content(workflow_content=workflow)
    assert any("must only run for dependabot[bot]" in error for error in errors)

    workflow = safe_workflow.replace(
        "  dependabot-triage:\n",
        "  unguarded:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo unsafe\n"
        "  dependabot-triage:\n",
        1,
    )
    errors = module.validate_dependabot_automation_workflow_content(workflow_content=workflow)
    assert any("must define only `dependabot-triage` job" in error for error in errors)


def test_should_require_dependabot_automation_explicit_repo_targeting():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = """
    name: Dependabot Automation
    on:
      pull_request_target:
        types: [opened]
    permissions:
      contents: write
      pull-requests: write
      issues: write
    jobs:
      dependabot-triage:
        if: github.event.pull_request.user.login == 'dependabot[bot]'
        runs-on: ubuntu-latest
        steps:
          - name: Fetch Dependabot metadata
            uses: dependabot/fetch-metadata@d7267f607e9d3fb96fc2fbe83e0af444713e90b7
          - name: Ensure dependency labels exist
            run: gh label create dependencies --color 0366d6 --description "Dependency maintenance" --force
          - name: Apply dependency labels
            run: gh pr edit "$PR_URL" --add-label "dependencies"
          - name: Determine automerge policy
            run: echo "safe=false" >> "$GITHUB_OUTPUT"
          - name: Mark safe updates
            run: gh pr edit "$PR_URL" --add-label "automerge:eligible"
          - name: Mark manual review updates
            run: gh pr edit "$PR_URL" --add-label "manual-review"
          - name: Approve safe updates
            run: gh pr review "$PR_URL" --approve
          - name: Enable auto-merge for safe updates
            run: gh pr merge --auto --squash "$PR_URL"
    """
    errors = module.validate_dependabot_automation_workflow_content(
        workflow_content=textwrap.dedent(workflow)
    )
    joined_errors = "\n".join(errors)
    assert "must define `GH_REPO: ${{ github.repository }}`" in joined_errors
    assert 'must pass `--repo "$GH_REPO"` to every `gh` command' in joined_errors


def test_should_require_audit_workflow_issue_remediation_contract():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = """
    name: Security Audit
    on:
      schedule:
        - cron: '0 0 * * *'
      pull_request:
        branches: [main]
      workflow_dispatch:
    jobs:
      audit:
        name: Dependency & License Audit
        runs-on: ubuntu-latest
        steps:
          - run: '"$RUNNER_TEMP/tg-audit-tools/bin/cargo-audit" audit'
          - run: '"$RUNNER_TEMP/tg-audit-tools/bin/cargo-deny" deny check'
          - run: uv run pip-audit
      report-audit-status:
        if: github.event_name == 'schedule'
        needs: audit
        runs-on: ubuntu-latest
        permissions:
          contents: read
        steps:
          - name: Create or update scheduled audit issue on failure
            uses: actions/github-script@v7
          - name: Close scheduled audit issue on success
            uses: actions/github-script@v7
    """
    errors = module.validate_audit_workflow_content(workflow_content=textwrap.dedent(workflow))
    joined_errors = "\n".join(errors)
    assert "if: always()" in joined_errors
    assert "issues: write" in joined_errors
    assert "actions/github-script@v8" in joined_errors


def test_should_require_audit_workflow_managed_issue_title_contract():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = """
    name: Security Audit
    jobs:
      audit:
        name: Dependency & License Audit
        runs-on: ubuntu-latest
        steps:
          - run: '"$RUNNER_TEMP/tg-audit-tools/bin/cargo-audit" audit'
          - run: '"$RUNNER_TEMP/tg-audit-tools/bin/cargo-deny" deny check'
          - run: uv run pip-audit
      report-audit-status:
        if: always() && github.event_name == 'schedule'
        needs: audit
        runs-on: ubuntu-latest
        permissions:
          contents: read
          issues: write
        steps:
          - name: Create or update scheduled audit issue on failure
            uses: actions/github-script@v8
            with:
              script: |
                const title = "audit failed";
          - name: Close scheduled audit issue on success
            uses: actions/github-script@v8
            with:
              script: |
                const title = "audit failed";
    """
    errors = module.validate_audit_workflow_content(workflow_content=textwrap.dedent(workflow))
    joined_errors = "\n".join(errors)
    assert "[Security Audit] Scheduled dependency audit failure" in joined_errors


def test_should_require_audit_workflow_isolated_pip_audit_tool_run():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = """
    name: Security Audit
    jobs:
      audit:
        name: Dependency & License Audit
        runs-on: ubuntu-latest
        steps:
          - name: Install uv
            uses: astral-sh/setup-uv@v8.0.0
          - name: Setup Python
            run: uv python install 3.12
          - name: Export Python audit requirements
            run: uv export --format requirements.txt --all-extras --no-emit-project --output-file "$RUNNER_TEMP/python-audit-requirements.txt" --locked
          - name: Run pip-audit
            run: uv run pip-audit -r "$RUNNER_TEMP/python-audit-requirements.txt"
      report-audit-status:
        if: always() && github.event_name == 'schedule'
        needs: audit
        runs-on: ubuntu-latest
        permissions:
          contents: read
          issues: write
        steps:
          - name: Create or update scheduled audit issue on failure
            uses: actions/github-script@v8
            with:
              script: |
                const title = "[Security Audit] Scheduled dependency audit failure";
                github.rest.issues.create({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  title,
                });
                github.rest.issues.update({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                });
                github.rest.issues.createComment({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                  body: title,
                });
          - name: Close scheduled audit issue on success
            uses: actions/github-script@v8
            with:
              script: |
                const title = "[Security Audit] Scheduled dependency audit failure";
                github.rest.issues.createComment({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                  body: title,
                });
                github.rest.issues.update({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                  state: "closed",
                });
    """
    errors = module.validate_audit_workflow_content(workflow_content=textwrap.dedent(workflow))
    joined_errors = "\n".join(errors)
    assert "uv run --no-project" in joined_errors
    assert "--with pip-audit" in joined_errors
    assert "certifi>=2026.10.19" in joined_errors
    assert "--progress-spinner off" in joined_errors


def test_should_require_audit_workflow_checkout_to_use_pr_head_ref():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = _detag((root / ".github" / "workflows" / "audit.yml").read_text(encoding="utf-8"))
    workflow = workflow.replace(
        "      - uses: actions/checkout@v6\n"
        "        with:\n"
        "          repository: ${{ github.event_name == 'pull_request' && "
        "github.event.pull_request.head.repo.full_name || github.repository }}\n"
        "          ref: ${{ github.event_name == 'pull_request' && "
        "github.event.pull_request.head.sha || github.sha }}\n",
        "      - uses: actions/checkout@v6\n",
        1,
    )

    errors = module.validate_audit_workflow_content(workflow_content=workflow)
    joined_errors = "\n".join(errors)
    assert "pull request head repository/ref" in joined_errors


def test_should_require_audit_workflow_locked_requirements_export_before_pip_audit():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = """
    name: Security Audit
    on:
      schedule:
        - cron: '0 0 * * *'
      pull_request:
        branches: [main]
      workflow_dispatch:
    jobs:
      audit:
        name: Dependency & License Audit
        runs-on: ubuntu-latest
        steps:
          - name: Run cargo audit
            run: '"$RUNNER_TEMP/tg-audit-tools/bin/cargo-audit" audit'
          - name: Run cargo deny
            run: '"$RUNNER_TEMP/tg-audit-tools/bin/cargo-deny" deny check'
          - name: Install uv
            uses: astral-sh/setup-uv@v8.0.0
          - name: Setup Python
            run: uv python install 3.12
          - name: Run pip-audit
            run: uv run pip-audit
      report-audit-status:
        if: always() && github.event_name == 'schedule'
        needs: audit
        runs-on: ubuntu-latest
        permissions:
          contents: read
          issues: write
        steps:
          - name: Create or update scheduled audit issue on failure
            uses: actions/github-script@v8
            with:
              script: |
                const title = "[Security Audit] Scheduled dependency audit failure";
                github.rest.issues.create({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  title,
                });
                github.rest.issues.update({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                });
                github.rest.issues.createComment({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                  body: title,
                });
          - name: Close scheduled audit issue on success
            uses: actions/github-script@v8
            with:
              script: |
                const title = "[Security Audit] Scheduled dependency audit failure";
                github.rest.issues.createComment({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                  body: title,
                });
                github.rest.issues.update({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  issue_number: 1,
                  state: "closed",
                });
    """
    errors = module.validate_audit_workflow_content(workflow_content=textwrap.dedent(workflow))
    joined_errors = "\n".join(errors)
    assert "Export Python audit requirements" in joined_errors
    assert "uv export --format requirements.txt" in joined_errors
    assert "$RUNNER_TEMP/python-audit-requirements.txt" in joined_errors
    assert "--disable-pip" in joined_errors


def test_should_reject_audit_workflow_legacy_scanner_environment_steps():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    workflow = _detag((root / ".github" / "workflows" / "audit.yml").read_text(encoding="utf-8"))
    workflow = workflow.replace(
        "      - name: Export Python audit requirements\n",
        "      - name: Create Python audit environment\n"
        "        run: uv venv --python 3.12\n\n"
        "      - name: Install pip-audit\n"
        "        run: uv pip install pip-audit\n\n"
        "      - name: Legacy Run pip-audit\n"
        "        run: uv run pip-audit\n\n"
        "      - name: Export Python audit requirements\n",
        1,
    )

    errors = module.validate_audit_workflow_content(workflow_content=workflow)
    joined_errors = "\n".join(errors)
    assert "must not create a project audit environment" in joined_errors
    assert "must not install pip-audit into the project environment" in joined_errors
    assert "must not run legacy project-environment `uv run pip-audit`" in joined_errors


def test_should_require_uv_security_floor_constraints_for_audited_transitive_dependencies():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"

    [tool.uv]
    constraint-dependencies = ["requests>=2.33.0"]
    """
    errors = module.validate_uv_security_constraints(pyproject_content=textwrap.dedent(pyproject))
    joined_errors = "\n".join(errors)
    assert "cryptography>=50.0.0" in joined_errors
    assert "pygments>=2.20.0" in joined_errors
    assert "python-multipart>=0.0.31" in joined_errors
    assert "python-dotenv>=1.2.2" in joined_errors
    assert "aiohttp>=3.14.4" in joined_errors
    assert "pyjwt>=2.15.0" in joined_errors
    assert "starlette>=1.3.1" in joined_errors
    assert "pydantic-settings>=2.14.2" in joined_errors
    assert "urllib3>=2.8.0" in joined_errors
    assert "certifi>=2026.10.19" in joined_errors
    assert "missing direct security floor: certifi>=2026.10.19" in joined_errors


def test_should_accept_uv_security_floor_constraints_when_all_required_entries_present():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"
    dependencies = ["certifi>=2026.10.19", "cryptography>=50.0.0", "pyjwt>=2.15.0"]

    [project.optional-dependencies]
    nlp = ["tritonclient[http]", "aiohttp>=3.14.4", "urllib3>=2.8.0"]

    [tool.uv]
    constraint-dependencies = [
      "cryptography>=50.0.0",
      "pygments>=2.20.0",
      "python-multipart>=0.0.31",
      "python-dotenv>=1.2.2",
      "requests>=2.33.0",
      "aiohttp>=3.14.4",
      "certifi>=2026.10.19",
      "pyjwt>=2.15.0",
      "starlette>=1.3.1",
      "pydantic-settings>=2.14.2",
      "urllib3>=2.8.0",
    ]
    """
    errors = module.validate_uv_security_constraints(pyproject_content=textwrap.dedent(pyproject))
    assert errors == []


def test_ValidateSecurityFloors_StaleDirectRequirements_RejectsDespiteSecureConstraints() -> None:
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"
    dependencies = ["certifi>=2026.2.25", "cryptography>=48.0.1", "pyjwt>=2.15.0"]

    [project.optional-dependencies]
    nlp = ["tritonclient[http]", "aiohttp>=3.14.4", "urllib3>=2.8.0"]

    [tool.uv]
    constraint-dependencies = [
      "cryptography>=50.0.0",
      "pygments>=2.20.0",
      "python-multipart>=0.0.31",
      "python-dotenv>=1.2.2",
      "requests>=2.33.0",
      "aiohttp>=3.14.4",
      "certifi>=2026.10.19",
      "pyjwt>=2.15.0",
      "starlette>=1.3.1",
      "pydantic-settings>=2.14.2",
      "urllib3>=2.8.0",
    ]
    """
    errors = module.validate_uv_security_constraints(pyproject_content=textwrap.dedent(pyproject))
    assert errors == [
        "pyproject.toml [project].dependencies missing direct security floor: certifi>=2026.10.19",
        "pyproject.toml [project].dependencies missing direct security floor: cryptography>=50.0.0",
    ]


def test_should_reject_lock_only_aiohttp_floor_absent_from_the_published_nlp_extra():
    """A `[tool.uv]` constraint is lock-only; it never reaches `pip install tensor-grep[nlp]`.

    This is the exact shape that shipped green before 2026-08-03: every constraint entry present,
    `cryptography` correctly declared directly, and the aiohttp advisory floor STILL unreachable by
    a PyPI installer because `nlp` only declares `tritonclient[http]` (which itself permits
    `aiohttp>=3.8.1,<4`). Both audit gates passed on that state, so the validator is the only thing
    that can tell the two apart.
    """
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"
    dependencies = ["certifi>=2026.10.19", "cryptography>=50.0.0", "pyjwt>=2.15.0"]

    [project.optional-dependencies]
    nlp = ["tritonclient[http]", "urllib3>=2.8.0"]

    [tool.uv]
    constraint-dependencies = [
      "cryptography>=50.0.0",
      "pygments>=2.20.0",
      "python-multipart>=0.0.31",
      "python-dotenv>=1.2.2",
      "requests>=2.33.0",
      "aiohttp>=3.14.4",
      "certifi>=2026.10.19",
      "pyjwt>=2.15.0",
      "starlette>=1.3.1",
      "pydantic-settings>=2.14.2",
      "urllib3>=2.8.0",
    ]
    """
    errors = module.validate_uv_security_constraints(pyproject_content=textwrap.dedent(pyproject))
    assert errors == [
        "pyproject.toml [project.optional-dependencies].nlp missing published security floor: "
        "aiohttp>=3.14.4 (a [tool.uv] constraint is lock-only and does not reach a PyPI installer)"
    ]


def test_should_reject_lock_only_pyjwt_floor_absent_from_the_published_base_dependencies():
    """PyJWT is reachable from the BASE install (mcp[crypto] -> pyjwt). A `[tool.uv]` constraint
    is lock-only, so without a direct floor an environment already holding PyJWT 2.13.0 keeps it
    (16 pip-audit findings were red on main for days with every other gate green).
    """
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"
    dependencies = ["certifi>=2026.10.19", "cryptography>=50.0.0"]

    [project.optional-dependencies]
    nlp = ["tritonclient[http]", "aiohttp>=3.14.4", "urllib3>=2.8.0"]

    [tool.uv]
    constraint-dependencies = [
      "cryptography>=50.0.0",
      "pygments>=2.20.0",
      "python-multipart>=0.0.31",
      "python-dotenv>=1.2.2",
      "requests>=2.33.0",
      "aiohttp>=3.14.4",
      "certifi>=2026.10.19",
      "pyjwt>=2.15.0",
      "starlette>=1.3.1",
      "pydantic-settings>=2.14.2",
      "urllib3>=2.8.0",
    ]
    """
    errors = module.validate_uv_security_constraints(pyproject_content=textwrap.dedent(pyproject))
    assert errors == [
        "pyproject.toml [project].dependencies missing direct security floor: pyjwt>=2.15.0"
    ]


def test_should_reject_lock_only_urllib3_floor_absent_from_the_published_nlp_extra():
    """urllib3 is reachable only through nlp (tritonclient[http] -> geventhttpclient)."""
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"
    dependencies = ["certifi>=2026.10.19", "cryptography>=50.0.0", "pyjwt>=2.15.0"]

    [project.optional-dependencies]
    nlp = ["tritonclient[http]", "aiohttp>=3.14.4"]

    [tool.uv]
    constraint-dependencies = [
      "cryptography>=50.0.0",
      "pygments>=2.20.0",
      "python-multipart>=0.0.31",
      "python-dotenv>=1.2.2",
      "requests>=2.33.0",
      "aiohttp>=3.14.4",
      "certifi>=2026.10.19",
      "pyjwt>=2.15.0",
      "starlette>=1.3.1",
      "pydantic-settings>=2.14.2",
      "urllib3>=2.8.0",
    ]
    """
    errors = module.validate_uv_security_constraints(pyproject_content=textwrap.dedent(pyproject))
    assert errors == [
        "pyproject.toml [project.optional-dependencies].nlp missing published security floor: "
        "urllib3>=2.8.0 (a [tool.uv] constraint is lock-only and does not reach a PyPI installer)"
    ]


def test_should_require_dev_tooling_security_floors_for_ci_format_parity():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"

    [project.optional-dependencies]
    dev = ["ruff>=0.6"]
    bench = ["pytest>=8.0"]
    """
    errors = module.validate_dev_tooling_constraints(pyproject_content=textwrap.dedent(pyproject))
    joined_errors = "\n".join(errors)
    assert "ruff==0.15.20" in joined_errors
    assert "mypy==1.19.1" in joined_errors
    assert "pytest>=9.0.3" in joined_errors


def test_should_accept_dev_tooling_security_floors_for_ci_format_parity():
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"

    [project.optional-dependencies]
    dev = ["ruff==0.15.20", "mypy==1.19.1", "pytest>=9.0.3"]
    bench = ["pytest>=9.0.3"]
    """
    errors = module.validate_dev_tooling_constraints(pyproject_content=textwrap.dedent(pyproject))
    assert errors == []


def test_should_require_exact_mypy_pin_not_a_floor_constraint():
    # Regression guard for #446 (a loosened mypy dependency merged green, then the next mypy
    # release turned main red). A floor like `mypy>=1.11` must NOT satisfy the pin -- only the
    # exact `mypy==1.19.1` pin does.
    root = Path(__file__).resolve().parents[2]
    script_path = root / "scripts" / "validate_release_assets.py"
    spec = importlib.util.spec_from_file_location("validate_release_assets", script_path)
    assert spec is not None and spec.loader is not None

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    pyproject = """
    [project]
    name = "tensor-grep"
    version = "1.3.2"

    [project.optional-dependencies]
    dev = ["ruff==0.15.20", "mypy>=1.11", "pytest>=9.0.3"]
    bench = ["pytest>=9.0.3"]
    """
    errors = module.validate_dev_tooling_constraints(pyproject_content=textwrap.dedent(pyproject))
    joined_errors = "\n".join(errors)
    assert "mypy==1.19.1" in joined_errors
