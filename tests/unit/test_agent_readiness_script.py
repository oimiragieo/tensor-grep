import importlib.util
import io
import json
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest


def _load_script_module():
    root = Path(__file__).resolve().parents[2]
    module_path = root / "scripts" / "agent_readiness.py"
    spec = importlib.util.spec_from_file_location("agent_readiness_script", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_docs_claim_fixture(repo_root: Path, version: str = "1.9.6") -> None:
    required_content = "\n".join([
        f"v{version}",
        "python scripts/agent_readiness.py",
        "context_consistency",
        "tg agent",
        "agent-capsule-hardcases",
        "validated compatibility set",
        "broad generated-root scan",
        "rg` remains",
        "ast-grep",
    ])
    for relative in (
        "AGENTS.md",
        "README.md",
        "SKILL.md",
        "docs/CONTRACTS.md",
    ):
        path = repo_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(required_content, encoding="utf-8")

    gpu_content = "\n".join([
        "native_gpu",
        "sidecar",
        "public_managed_promotion_ready",
        "not_gpu_proof_reason",
    ])
    for relative in (
        "README.md",
        "docs/benchmarks.md",
        "docs/gpu_crossover.md",
    ):
        path = repo_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        prefix = path.read_text(encoding="utf-8") if path.exists() else ""
        taxonomy = ""
        if relative in {"docs/benchmarks.md", "docs/gpu_crossover.md"}:
            taxonomy = "\n".join([
                "rg -F -e ... -e ...",
                "native CUDA",
            ])
        path.write_text("\n".join([prefix, gpu_content, taxonomy]), encoding="utf-8")


def test_docs_claim_validator_accepts_current_repository_docs() -> None:
    root = Path(__file__).resolve().parents[2]
    version = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    _load_script_module().validate_docs_claims("", root, version)


def test_agent_readiness_plan_should_cover_agent_critical_surfaces() -> None:
    module = _load_script_module()

    checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="1.8.22",
        include_shell_probes=True,
        include_wsl_probe=True,
    )

    names = {check.name for check in checks}
    assert "public-version-powershell" in names
    assert "public-version-cmd" in names
    assert "public-version-pwsh-noprofile" in names
    assert "public-version-git-bash" in names
    assert "public-version-wsl" in names
    if module.IS_WINDOWS:
        assert "public-doctor-cmd" in names
        assert "public-doctor-pwsh-noprofile" in names
        assert "public-version-python-subprocess" in names
        git_bash_check = next(check for check in checks if check.name == "public-version-git-bash")
        assert any(
            "Windows Subsystem for Linux" in pattern
            for pattern in git_bash_check.skip_error_patterns
        )
    assert "public-search-advertised-flag-sweep" in names
    assert "repo-cli-build-warmup" in names
    assert "repo-doctor" in names
    assert "context-render-trust" in names
    assert "rg-parity-edges" in names
    assert "broad-generated-scan-guard" in names
    assert "ast-info-json" in names
    assert "ast-run-smoke" in names
    assert "mcp-context-render-smoke" in names
    assert "agent-capsule" in names
    assert "agent-capsule-mixed-language" in names
    assert "agent-capsule-hardcases" in names
    assert "docs-claim-check" in names

    rg_check = next(check for check in checks if check.name == "rg-parity-edges")
    assert rg_check.timeout_s <= 180
    assert rg_check.command[:5] == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/e2e/test_rg_parity_edges.py",
    ]

    broad_scan_check = next(check for check in checks if check.name == "broad-generated-scan-guard")
    assert broad_scan_check.timeout_s <= 120
    assert broad_scan_check.command[:5] == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/unit/test_cli_modes_search_guards.py",
    ]
    assert "tests/unit/test_cli_bootstrap.py" in broad_scan_check.command
    assert (
        "broad_generated_root_scan or normal_search_refuses_broad_generated_root "
        "or unbounded_generated_root_search or unbounded_workspace_root_search"
    ) in broad_scan_check.command

    ast_run_check = next(check for check in checks if check.name == "ast-run-smoke")
    assert ast_run_check.command == [
        "uv",
        "run",
        "--no-sync",
        "tg",
        "run",
        "--pattern",
        "calculateTotal",
        "tests/fixtures/ast_smoke",
        "--lang",
        "js",
        "--json",
    ]
    assert "Explicit AST search requires AST dependencies" in ast_run_check.skip_error_patterns

    warmup_check = next(check for check in checks if check.name == "repo-cli-build-warmup")
    assert warmup_check.command == ["uv", "run", "--no-sync", "tg", "--version"]
    assert warmup_check.timeout_s >= 180
    assert warmup_check.validator is module.validate_repo_cli_warmup_version_output

    mcp_check = next(check for check in checks if check.name == "mcp-context-render-smoke")
    assert "tests/unit/test_mcp_server_context_session.py" in mcp_check.command
    assert "test_tg_context_render_mcp_preserves_invoice_tax_body_and_primary_target" in (
        mcp_check.command
    )

    mcp_stdio_check = next(check for check in checks if check.name == "mcp-stdio-protocol-smoke")
    assert mcp_stdio_check.command == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/integration/test_mcp_stdio_protocol.py",
        "-q",
    ]
    # Two framed subprocesses each have a bounded 60s cold-start phase, followed by
    # separate 10s response checks; keep the outer process budget finite around both.
    assert mcp_stdio_check.timeout_s == 240

    capsule_check = next(check for check in checks if check.name == "agent-capsule")
    assert capsule_check.timeout_s <= 120
    assert capsule_check.command[:7] == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/unit/test_cli_modes_agent_capsule.py",
        "tests/unit/test_cli_modes_navigation.py",
        "tests/unit/test_mcp_server_context_session.py",
    ]
    assert "agent_capsule" in capsule_check.command

    mixed_capsule_check = next(
        check for check in checks if check.name == "agent-capsule-mixed-language"
    )
    assert mixed_capsule_check.timeout_s <= 120
    assert mixed_capsule_check.command[:6] == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/unit/test_cli_modes_agent_capsule.py",
        "tests/unit/test_cli_modes_navigation.py",
    ]
    mixed_capsule_command = " ".join(mixed_capsule_check.command)
    assert "agent_capsule" in mixed_capsule_command
    assert "language" in mixed_capsule_command
    assert "validation" in mixed_capsule_command
    assert "invoice" in mixed_capsule_command
    assert "context_render_filters_pytest_only_validation_for_typescript_primary" in (
        mixed_capsule_command
    )
    assert "edit_plan_filters_pytest_only_validation_for_typescript_primary" in (
        mixed_capsule_command
    )

    hardcase_check = next(check for check in checks if check.name == "agent-capsule-hardcases")
    assert hardcase_check.timeout_s == 240
    assert hardcase_check.command[:5] == [
        "uv",
        "run",
        "--no-sync",
        "pytest",
        "tests/unit/test_agent_capsule_hardcases.py",
    ]

    flag_sweep = next(
        check for check in checks if check.name == "public-search-advertised-flag-sweep"
    )
    assert flag_sweep.command == []
    assert flag_sweep.validator is module.validate_public_search_advertised_flag_sweep
    assert flag_sweep.timeout_s <= 60


def test_agent_readiness_docs_claims_cover_gpu_taxonomy(tmp_path) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path)

    module.validate_docs_claims("", tmp_path, "1.9.6")


def test_agent_readiness_docs_claims_need_only_public_documents(tmp_path) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path)
    for name in ("PAPER.md", "SESSION_HANDOFF.md", "CONTINUATION_PLAN.md"):
        (tmp_path / "docs" / name).unlink(missing_ok=True)
    module.validate_docs_claims("", tmp_path, "1.9.6")

    # Current public GPU documentation must still explain missing proof.
    crossover_path = tmp_path / "docs" / "gpu_crossover.md"
    crossover_path.write_text(
        crossover_path.read_text(encoding="utf-8").replace("not_gpu_proof_reason", ""),
        encoding="utf-8",
    )
    try:
        module.validate_docs_claims("", tmp_path, "1.9.6")
    except module.ReadinessError as exc:
        assert "gpu_crossover.md" in str(exc)
        assert "not_gpu_proof_reason" in str(exc)
    else:
        raise AssertionError("expected gpu_crossover.md to still require GPU proof disclosure")


def test_agent_readiness_docs_claims_reject_missing_gpu_taxonomy(tmp_path) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path)
    benchmarks_path = tmp_path / "docs" / "benchmarks.md"
    benchmarks_path.write_text(
        benchmarks_path.read_text(encoding="utf-8").replace(
            "rg -F -e ... -e ...",
            "",
        ),
        encoding="utf-8",
    )

    try:
        module.validate_docs_claims("", tmp_path, "1.9.6")
    except module.ReadinessError as exc:
        assert "rg -F -e ... -e ..." in str(exc)
    else:
        raise AssertionError("expected docs claim validation to fail")


def test_agent_readiness_docs_claims_reject_stale_current_release_prose(tmp_path) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path, version="1.9.12")
    readme_path = tmp_path / "README.md"
    readme_path.write_text(
        readme_path.read_text(encoding="utf-8")
        + "\nThis checks the current `v1.9.10` shell/version resolution.\n",
        encoding="utf-8",
    )

    try:
        module.validate_docs_claims("", tmp_path, "1.9.12")
    except module.ReadinessError as exc:
        assert "stale current release prose" in str(exc)
        assert "v1.9.10" in str(exc)
    else:
        raise AssertionError("expected stale current release prose to fail")


def test_agent_readiness_docs_claims_reject_stale_latest_release_labels(tmp_path) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path, version="1.9.12")
    readme_path = tmp_path / "README.md"
    readme_path.write_text(
        readme_path.read_text(encoding="utf-8")
        + "\nLatest tagged GitHub release: [`v1.9.10`](https://example.test/v1.9.10).\n"
        + "Latest complete PyPI release: [`v1.9.10`](https://example.test/v1.9.10).\n",
        encoding="utf-8",
    )

    try:
        module.validate_docs_claims("", tmp_path, "1.9.12")
    except module.ReadinessError as exc:
        message = str(exc)
        assert "stale latest tagged GitHub release" in message
        assert "stale latest complete PyPI release" in message
    else:
        raise AssertionError("expected stale latest release labels to fail")


def test_agent_readiness_docs_claims_allow_latest_complete_pypi_lag_when_current_tag_publication_failed(
    tmp_path,
) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path, version="1.11.0")
    readme_path = tmp_path / "README.md"
    readme_path.write_text(
        readme_path.read_text(encoding="utf-8")
        + "\nLatest tagged GitHub release: [`v1.11.0`](https://example.test/v1.11.0).\n"
        + "Latest complete PyPI release: [`v1.10.10`](https://example.test/v1.10.10).\n"
        + "`v1.11.0` asset/PyPI publication did not complete; "
        + "`publish-success-gate` failed and PyPI latest remains `1.10.10`.\n",
        encoding="utf-8",
    )

    module.validate_docs_claims("", tmp_path, "1.11.0")


def test_agent_readiness_docs_claims_reject_missing_gpu_promotion_contract(tmp_path) -> None:
    module = _load_script_module()
    _write_docs_claim_fixture(tmp_path, version="1.9.12")
    # Promotion status must be documented independently of a successful execution.
    gpu_doc_path = tmp_path / "docs" / "benchmarks.md"
    gpu_doc_path.write_text(
        gpu_doc_path.read_text(encoding="utf-8").replace(
            "public_managed_promotion_ready",
            "",
            1,
        ),
        encoding="utf-8",
    )

    try:
        module.validate_docs_claims("", tmp_path, "1.9.12")
    except module.ReadinessError as exc:
        assert "public_managed_promotion_ready" in str(exc)
    else:
        raise AssertionError("expected missing GPU promotion contract to fail")


def test_agent_readiness_only_shell_probes_should_skip_repo_checks() -> None:
    module = _load_script_module()

    checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="1.8.22",
        include_shell_probes=True,
        include_wsl_probe=False,
        only_shell_probes=True,
    )

    names = {check.name for check in checks}
    assert "public-search-advertised-flag-sweep" in names
    assert "repo-doctor" not in names
    assert "docs-claim-check" not in names
    assert "agent-capsule" not in names


def test_agent_readiness_only_shell_probes_should_include_windows_launcher_checks(
    monkeypatch,
) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module, "IS_WINDOWS", True)

    checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="1.8.22",
        include_shell_probes=True,
        include_wsl_probe=False,
        only_shell_probes=True,
    )

    names = {check.name for check in checks}
    assert "public-windows-launcher-quoted-patterns" in names
    assert "public-version-python-subprocess" in names
    assert "public-doctor-cmd" in names
    assert "repo-doctor" not in names


def test_agent_readiness_should_avoid_bare_tg_createprocess_on_windows(monkeypatch) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module, "IS_WINDOWS", True)

    checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="1.8.22",
        include_shell_probes=True,
        include_wsl_probe=False,
    )

    powershell_probe = next(check for check in checks if check.name == "public-version-powershell")
    assert powershell_probe.command[0].lower() == "powershell"
    assert "tg --version" in powershell_probe.command
    public_doctor = next(check for check in checks if check.name == "public-doctor-cmd")
    assert public_doctor.command == ["cmd", "/c", "tg doctor --json --no-lsp"]
    assert public_doctor.validator is module.validate_public_doctor_payload

    quoted_probe = next(
        check for check in checks if check.name == "public-windows-launcher-quoted-patterns"
    )
    assert quoted_probe.command == []
    assert quoted_probe.validator is module.validate_windows_launcher_quoted_patterns
    assert quoted_probe.required is True

    python_subprocess_probe = next(
        check for check in checks if check.name == "public-version-python-subprocess"
    )
    assert python_subprocess_probe.command[:2] == [sys.executable, "-c"]
    assert "subprocess.run(['tg', '--version']" in python_subprocess_probe.command[2]
    assert python_subprocess_probe.validator is module.validate_version_output


def test_agent_readiness_windows_launcher_probe_rejects_split_quoted_patterns(
    monkeypatch, tmp_path
) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module, "IS_WINDOWS", True)
    monkeypatch.setattr(module.shutil, "which", lambda name: "C:/Users/test/bin/tg.cmd")

    def _fake_run(cmd, **_kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="artifacts/agent_readiness_launcher_argv.txt:agent launcher sentinel\n",
            stderr="rg: no-such-phrase: The system cannot find the file specified. (os error 2)\n",
        )

    monkeypatch.setattr(module.subprocess, "run", _fake_run)

    try:
        module.validate_windows_launcher_quoted_patterns("", tmp_path, "1.8.29")
    except module.ReadinessError as exc:
        assert "quoted multi-word no-match pattern" in str(exc)
    else:
        raise AssertionError("expected split quoted pattern probe to fail")


def test_agent_readiness_should_validate_context_render_trust_payload() -> None:
    module = _load_script_module()
    payload = {
        "edit_plan_seed": {"primary_file": "src/payments.py"},
        "navigation_pack": {"primary_target": {"file": "src/payments.py"}},
        "files": [{"path": "src/payments.py"}],
        "sources": [
            {
                "file": "src/payments.py",
                "name": "create_invoice",
                "rendered_source": (
                    "def create_invoice(subtotal):\n"
                    "    tax = subtotal * TAX_RATE\n"
                    "    return {'tax': tax}\n"
                ),
            }
        ],
        "rendered_context": "def create_invoice(subtotal):\n    tax = subtotal * TAX_RATE\n",
        "context_consistency": {"primary_file_represented": True},
    }

    module.validate_context_render_payload(json.dumps(payload), expected_fragment="TAX_RATE")


def test_agent_readiness_should_accept_current_doctor_backend_name() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.8.22",
        "path_tg_first_version_matches": True,
        "path_tg_first_launcher_kind": "managed-native",
        "fresh_shell_path_tg_first_launcher_kind": "managed-native",
        "fresh_shell_path_tg_first_version_matches": True,
        "python_subprocess_path_tg_first_launcher_kind": "managed-native",
        "python_subprocess_path_tg_first_version_matches": True,
        "search_acceleration_backend": "standalone-native-tg",
        "rust_binary_version_matches": True,
        "rust_binary_version_status": "matches",
    }

    module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.8.22")


def test_agent_readiness_repo_doctor_should_allow_missing_fresh_shell_when_unprobed() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.13.33",
        "path_tg_first_version_matches": True,
        "path_tg_first_launcher_kind": "python-entrypoint",
        "fresh_shell_path_tg_candidates": [],
        "fresh_shell_path_tg_first_launcher_kind": None,
        "python_subprocess_path_tg_first_launcher_kind": "python-entrypoint",
        "python_subprocess_path_tg_first_version_matches": True,
        "search_acceleration_backend": "rust-core-extension",
        "rust_binary_version_matches": None,
        "rust_binary_version_status": "stale-skipped",
    }

    module.validate_repo_doctor_payload(json.dumps(payload), Path("/repo"), "1.13.33")


def test_agent_readiness_public_doctor_should_allow_missing_self_probe_routes() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.13.33",
        "path_tg_first_version_matches": True,
        "search_acceleration_backend": "standalone-native-tg",
        "rust_binary_version_matches": True,
        "rust_binary_version_status": "matches",
    }

    module.validate_public_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.13.33")

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.13.33")
    except module.ReadinessError as exc:
        assert "launcher route diagnostics" in str(exc)
    else:
        raise AssertionError("expected strict doctor validation to require launcher diagnostics")


def test_agent_readiness_public_doctor_should_allow_extension_backed_missing_native() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.13.33",
        "path_tg_first_version_matches": True,
        "search_acceleration_backend": "rust-core-extension",
        "rust_binary_version_matches": None,
        "rust_binary_version_status": "missing",
    }

    module.validate_public_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.13.33")

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.13.33")
    except module.ReadinessError as exc:
        assert "launcher route diagnostics" in str(exc)
    else:
        raise AssertionError("expected strict doctor validation to require launcher diagnostics")


def test_agent_readiness_repo_doctor_should_allow_missing_native_binary_when_extension_backed() -> (
    None
):
    module = _load_script_module()
    payload = {
        "version": "1.13.33",
        "path_tg_first_version_matches": True,
        "path_tg_first_launcher_kind": "python-entrypoint",
        "fresh_shell_path_tg_candidates": [],
        "python_subprocess_path_tg_first_launcher_kind": "python-entrypoint",
        "python_subprocess_path_tg_first_version_matches": True,
        "search_acceleration_backend": "rust-core-extension",
        "rust_binary_version_matches": None,
        "rust_binary_version_status": "missing",
    }

    module.validate_repo_doctor_payload(json.dumps(payload), Path("/repo"), "1.13.33")

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("/repo"), "1.13.33")
    except module.ReadinessError as exc:
        assert "managed native-upgrade contract" in str(exc)
    else:
        raise AssertionError("expected strict doctor validation to require native version parity")


def test_agent_readiness_should_reject_doctor_without_launcher_diagnostics() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.8.22",
        "path_tg_first_version_matches": True,
        "search_acceleration_backend": "standalone-native-tg",
        "rust_binary_version_matches": True,
        "rust_binary_version_status": "matches",
    }

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.8.22")
    except module.ReadinessError as exc:
        assert "launcher route diagnostics" in str(exc)
    else:
        raise AssertionError("expected missing launcher diagnostics to fail")


def test_agent_readiness_should_reject_doctor_native_version_drift() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.8.22",
        "path_tg_first_version_matches": True,
        "path_tg_first_launcher_kind": "managed-native",
        "fresh_shell_path_tg_first_launcher_kind": "managed-native",
        "fresh_shell_path_tg_first_version_matches": True,
        "python_subprocess_path_tg_first_launcher_kind": "managed-native",
        "python_subprocess_path_tg_first_version_matches": True,
        "search_acceleration_backend": "standalone-native-tg",
        "rust_binary_version_matches": False,
        "rust_binary_version_status": "stale",
    }

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.8.22")
    except module.ReadinessError as exc:
        assert "managed native-upgrade contract" in str(exc)
    else:
        raise AssertionError("expected native version drift to fail")


def test_agent_readiness_should_report_foreign_path_tg_remediation() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.9.4",
        "path_tg_first_version_matches": False,
        "path_tg_first_launcher_kind": "foreign",
        "path_tg_foreign_warning": (
            "first PATH tg is not tensor-grep: C:/Python314/Scripts/tg.exe reports "
            "Together CLI (v2.12.0)"
        ),
        "path_tg_foreign_remediation": (
            "Move C:/Users/example/.tensor-grep/bin earlier in PATH than "
            "C:/Python314/Scripts or rename the foreign tg command outside tensor-grep."
        ),
        "fresh_shell_path_tg_first_launcher_kind": "foreign",
        "fresh_shell_path_tg_first_version_matches": False,
        "fresh_shell_path_tg_foreign_warning": (
            "first fresh-shell PATH tg is not tensor-grep: "
            "C:/Python314/Scripts/tg.exe reports Together CLI (v2.12.0)"
        ),
        "fresh_shell_path_tg_foreign_remediation": (
            "Move C:/Users/example/.tensor-grep/bin earlier in PATH than "
            "C:/Python314/Scripts or rename the foreign tg command outside tensor-grep."
        ),
        "search_acceleration_backend": "standalone-native-tg",
        "rust_binary_version_matches": True,
        "rust_binary_version_status": "matches",
    }

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.9.4")
    except module.ReadinessError as exc:
        message = str(exc)
        assert "not tensor-grep" in message
        assert "Together CLI" in message
        assert "Move C:/Users/example/.tensor-grep/bin earlier in PATH" in message
    else:
        raise AssertionError("expected foreign PATH tg to fail with remediation")


def test_agent_readiness_should_accept_stale_skipped_in_tree_native_binary() -> None:
    module = _load_script_module()
    payload = {
        "version": "1.9.0",
        "path_tg_first_version_matches": True,
        "path_tg_first_launcher_kind": "python-entrypoint",
        "fresh_shell_path_tg_first_launcher_kind": "managed-native",
        "fresh_shell_path_tg_first_version_matches": True,
        "python_subprocess_path_tg_first_launcher_kind": "managed-native",
        "python_subprocess_path_tg_first_version_matches": True,
        "search_acceleration_backend": "rust-core-extension",
        "rust_binary_version_matches": None,
        "rust_binary_version_status": "stale-skipped",
    }

    module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.9.0")


def test_agent_readiness_repo_doctor_should_allow_public_shell_version_lag_when_shell_probes_are_disabled() -> (
    None
):
    module = _load_script_module()
    payload = {
        "version": "1.11.0",
        "path_tg_first_version_matches": True,
        "path_tg_first_launcher_kind": "python-entrypoint",
        "fresh_shell_path_tg_first_launcher_kind": "managed-native",
        "fresh_shell_path_tg_first_version_matches": False,
        "fresh_shell_path_tg_first_is_foreign": False,
        "fresh_shell_path_tg_first_version": "tg 1.10.10",
        "python_subprocess_path_tg_first_launcher_kind": "python-entrypoint",
        "python_subprocess_path_tg_first_version_matches": True,
        "search_acceleration_backend": "standalone-native-tg",
        "rust_binary_version_matches": True,
        "rust_binary_version_status": "matches",
    }

    checks = module.build_check_plan(
        repo_root=Path("C:/repo"),
        expected_version="1.11.0",
        include_shell_probes=False,
        include_wsl_probe=False,
    )
    repo_doctor = next(check for check in checks if check.name == "repo-doctor")

    try:
        module.validate_doctor_payload(json.dumps(payload), Path("C:/repo"), "1.11.0")
    except module.ReadinessError as exc:
        assert "fresh-shell tg version does not match" in str(exc)
    else:
        raise AssertionError("expected public doctor validation to reject stale fresh-shell tg")

    assert repo_doctor.validator is not None
    repo_doctor.validator(json.dumps(payload), Path("C:/repo"), "1.11.0")


def test_agent_readiness_should_accept_native_and_python_version_prefixes() -> None:
    module = _load_script_module()

    module.validate_version_output("tensor-grep 1.8.26\n", Path("C:/repo"), "1.8.26")
    module.validate_version_output("tg 1.8.26\n", Path("C:/repo"), "1.8.26")


def test_agent_readiness_repo_cli_warmup_reports_stale_uv_entrypoint() -> None:
    module = _load_script_module()

    try:
        module.validate_repo_cli_warmup_version_output(
            "tensor-grep 1.12.32\n",
            Path("C:/repo"),
            "1.12.33",
        )
    except module.ReadinessError as exc:
        message = str(exc)
        assert "repo-local uv/tg entrypoint is stale" in message
        assert "expected one of" in message
        assert "uv run --refresh-package tensor-grep tg --version" in message
    else:
        raise AssertionError("expected stale repo cli warmup to fail")


def test_agent_readiness_public_search_flag_sweep_rejects_native_frontdoor_drift(
    monkeypatch, tmp_path
) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))
    calls: list[list[str]] = []

    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )

    def fake_run(command, **_kwargs):
        calls.append(list(command))
        if command == ["tg", "search", "--help"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout="\n".join([
                    "Usage: tg search [OPTIONS]",
                    "  -H, --with-filename",
                    "  -I, --no-filename",
                    "  -q, --quiet",
                    "  -N, --no-line-number",
                    "      --stats",
                    "      --debug",
                    "      --trace",
                    "      --pcre2-unicode",
                    "      --no-pcre2-unicode",
                    "      --no-auto-hybrid-regex",
                    "      --no-text",
                    "      --no-binary",
                    "      --no-follow",
                    "      --no-glob-case-insensitive",
                    "      --no-ignore-file-case-insensitive",
                    "      --ignore",
                    "      --ignore-dot",
                    "      --ignore-exclude",
                    "      --ignore-files",
                    "      --ignore-global",
                    "      --ignore-messages",
                    "      --ignore-parent",
                    "      --ignore-vcs",
                    "      --messages",
                    "      --require-git",
                    "      --no-hidden",
                    "      --no-one-file-system",
                    "      --no-block-buffered",
                    "      --no-byte-offset",
                    "      --column",
                    "      --no-column",
                    "      --no-crlf",
                    "      --no-encoding",
                    "      --no-fixed-strings",
                    "      --no-invert-match",
                    "      --no-mmap",
                    "      --no-multiline",
                    "      --no-multiline-dotall",
                    "      --no-pcre2",
                    "      --no-pre",
                    "      --no-search-zip",
                    "      --no-context-separator",
                    "      --no-include-zero",
                    "      --no-line-buffered",
                    "      --no-max-columns-preview",
                    "      --no-trim",
                    "      --no-json",
                    "      --no-stats",
                    "      --engine <ENGINE>",
                    "  -s, --case-sensitive",
                    "  -x, --line-regexp",
                    "  -j, --threads <THREADS>",
                    "      --iglob <GLOB>",
                    "  -T, --type-not <TYPE>",
                    "  -u, --unrestricted",
                    "      --sort <SORTBY>",
                    "      --format <FORMAT>",
                    "  -t, --type <TYPE>",
                    "      --count-matches",
                    "  -n, --line-number",
                    "  -F, --fixed-strings",
                    # C1/C3: flags the widened root-option-first sweep cases exercise. Each
                    # is advertised by the REAL `tg search --help` (verified 2026-09-12) --
                    # this fixture models it, so the missing-flag pre-check passes here.
                    "  -g, --glob <GLOB>",
                    "      --files",
                    "  -l, --files-with-matches",
                    "  -U, --multiline",
                    "      --hidden",
                    "  -0, --null",
                    "  -d, --max-depth <DEPTH>",
                    "  -S, --smart-case",
                ]),
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=command,
            returncode=2,
            stdout="",
            stderr="error: unexpected argument '-H' found\n",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    try:
        module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")
    except module.ReadinessError as exc:
        assert "public search advertised flag sweep failed" in str(exc)
        assert "-H" in str(exc)
        assert "unexpected argument" in str(exc)
    else:
        raise AssertionError("expected public search flag sweep to fail")

    assert calls[0] == ["tg", "search", "--help"]


def test_agent_readiness_public_search_flag_sweep_includes_rg_inverse_overrides(
    tmp_path,
) -> None:
    module = _load_script_module()
    cases = module._public_search_flag_sweep_cases(tmp_path)
    commands = {" ".join(command) for _label, command in cases}
    batched_inverse_commands = [
        command for label, command in cases if label == "rg-inverse-config-overrides"
    ]
    column_toggle_commands = [
        command for label, command in cases if label == "column-no-column-last-wins"
    ]

    assert len(batched_inverse_commands) == 1
    batched_inverse_command = batched_inverse_commands[0]

    for flag in (
        "--no-auto-hybrid-regex",
        "--no-pcre2-unicode",
        "--no-text",
        "--no-binary",
        "--no-follow",
        "--no-glob-case-insensitive",
        "--no-ignore-file-case-insensitive",
        "--ignore-dot",
        "--ignore-exclude",
        "--ignore-files",
        "--ignore-global",
        "--ignore-messages",
        "--ignore-parent",
        "--ignore-vcs",
        "--no-one-file-system",
        "--no-block-buffered",
        "--no-byte-offset",
        "--no-column",
        "--no-crlf",
        "--no-encoding",
        "--no-fixed-strings",
        "--no-invert-match",
        "--no-mmap",
        "--no-multiline",
        "--no-multiline-dotall",
        "--no-pcre2",
        "--no-pre",
        "--no-search-zip",
        "--no-context-separator",
        "--no-include-zero",
        "--no-line-buffered",
        "--no-max-columns-preview",
        "--no-trim",
        "--no-json",
        "--no-stats",
    ):
        assert any(f" {flag} " in command for command in commands)
        assert flag in batched_inverse_command
    assert len(column_toggle_commands) == 1
    assert "--column" in column_toggle_commands[0]
    assert "--no-column" in column_toggle_commands[0]


def test_agent_readiness_public_search_flag_sweep_includes_root_option_first_parity_flags(
    tmp_path,
) -> None:
    # C3 (2026-09-12): the sweep's root-option-first coverage was only --sort / -t /
    # --count-matches, so the gate stayed green while the NATIVE root door refused common
    # rg-style search flags (`tg needle --glob '*.py' src` -> "unexpected argument" on
    # shipped tg 1.119.4). The sweep must cover the full C1 flag set (positive spellings the
    # explicit `search` form accepts) plus the attached short-value forms (C2), in ROOT
    # (option-first) position, so the agent-readiness gate cannot stay green while the root
    # door is broken. This is a census of the gate -- if it reds, someone shrank the sweep.
    module = _load_script_module()
    cases = module._public_search_flag_sweep_cases(tmp_path)
    root_cases = [
        (label, command) for label, command in cases if label.startswith("root-option-first-")
    ]

    # Positive control: the pre-existing root cases must still be present (the widening adds,
    # never replaces).
    root_labels = {label for label, _command in root_cases}
    for existing in (
        "root-option-first-sort",
        "root-option-first-type",
        "root-option-first-count-matches",
    ):
        assert existing in root_labels, f"pre-existing sweep case {existing} was dropped"

    commands = [" ".join(command) for _label, command in root_cases]
    for flag in (
        "--glob",
        "-g",
        "--files",
        "-l",
        "--files-with-matches",
        "-U",
        "--multiline",
        "--hidden",
        "-0",
        "--null",
        "-d",
        "--max-depth",
        "-S",
        "--smart-case",
        # Attached short-value forms (C2): the matcher must accept these spellings too.
        "-tpy",
        "-g*.log",
        "-C2",
    ):
        assert any(f" {flag} " in command for command in commands), (
            f"root-option-first sweep is missing coverage for {flag} -- the gate cannot "
            f"detect a root door that refuses it"
        )


def test_agent_readiness_public_search_flag_sweep_accepts_public_frontdoor(
    monkeypatch, tmp_path
) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))
    seen_commands: list[list[str]] = []

    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )

    def fake_run(command, **_kwargs):
        seen_commands.append(list(command))
        if command == ["tg", "search", "--help"]:
            return subprocess.CompletedProcess(
                args=command,
                returncode=0,
                stdout="\n".join([
                    "Usage: tg search [OPTIONS]",
                    "  -H, --with-filename",
                    "  -I, --no-filename",
                    "  -q, --quiet",
                    "  -N, --no-line-number",
                    "      --stats",
                    "      --debug",
                    "      --trace",
                    "      --pcre2-unicode",
                    "      --no-pcre2-unicode",
                    "      --no-auto-hybrid-regex",
                    "      --no-text",
                    "      --no-binary",
                    "      --no-follow",
                    "      --no-glob-case-insensitive",
                    "      --no-ignore-file-case-insensitive",
                    "      --ignore",
                    "      --ignore-dot",
                    "      --ignore-exclude",
                    "      --ignore-files",
                    "      --ignore-global",
                    "      --ignore-messages",
                    "      --ignore-parent",
                    "      --ignore-vcs",
                    "      --messages",
                    "      --require-git",
                    "      --no-hidden",
                    "      --no-one-file-system",
                    "      --no-block-buffered",
                    "      --no-byte-offset",
                    "      --column",
                    "      --no-column",
                    "      --no-crlf",
                    "      --no-encoding",
                    "      --no-fixed-strings",
                    "      --no-invert-match",
                    "      --no-mmap",
                    "      --no-multiline",
                    "      --no-multiline-dotall",
                    "      --no-pcre2",
                    "      --no-pre",
                    "      --no-search-zip",
                    "      --no-context-separator",
                    "      --no-include-zero",
                    "      --no-line-buffered",
                    "      --no-max-columns-preview",
                    "      --no-trim",
                    "      --no-json",
                    "      --no-stats",
                    "      --engine <ENGINE>",
                    "  -s, --case-sensitive",
                    "  -x, --line-regexp",
                    "  -j, --threads <THREADS>",
                    "      --iglob <GLOB>",
                    "  -T, --type-not <TYPE>",
                    "  -u, --unrestricted",
                    "      --sort <SORTBY>",
                    "      --format <FORMAT>",
                    "  -t, --type <TYPE>",
                    "      --count-matches",
                    "  -n, --line-number",
                    "  -F, --fixed-strings",
                    # C1/C3: flags the widened root-option-first sweep cases exercise. Each
                    # is advertised by the REAL `tg search --help` (verified 2026-09-12) --
                    # this fixture models it, so the missing-flag pre-check passes here.
                    "  -g, --glob <GLOB>",
                    "      --files",
                    "  -l, --files-with-matches",
                    "  -U, --multiline",
                    "      --hidden",
                    "  -0, --null",
                    "  -d, --max-depth <DEPTH>",
                    "  -S, --smart-case",
                ]),
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout="accepted\n",
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")

    flattened = [" ".join(command) for command in seen_commands]
    assert seen_commands[0] == ["tg", "search", "--help"]
    assert any("search -H" in command for command in flattened)
    assert any("search --stats" in command for command in flattened)
    assert any(" --no-stats " in command for command in flattened)
    assert any("search --pcre2-unicode" in command for command in flattened)
    assert any(" --no-auto-hybrid-regex " in command for command in flattened)
    assert any("search --no-hidden" in command for command in flattened)
    assert any(command.startswith("tg --sort path") for command in flattened)
    assert any(command.startswith("tg -t rust") for command in flattened)
    assert any(command.startswith("tg --count-matches") for command in flattened)


def _flag_sweep_help_stdout() -> str:
    """The advertised-flag help block the flag sweep validates against (covers every flag
    the sweep probes exercise, so the missing-flag pre-check passes). Shared by the #121
    count-matches refuse-tolerance tests below."""
    return "\n".join([
        "Usage: tg search [OPTIONS]",
        "  -H, --with-filename",
        "  -I, --no-filename",
        "  -q, --quiet",
        "  -N, --no-line-number",
        "      --stats",
        "      --debug",
        "      --trace",
        "      --pcre2-unicode",
        "      --no-pcre2-unicode",
        "      --no-auto-hybrid-regex",
        "      --no-text",
        "      --no-binary",
        "      --no-follow",
        "      --no-glob-case-insensitive",
        "      --no-ignore-file-case-insensitive",
        "      --ignore",
        "      --ignore-dot",
        "      --ignore-exclude",
        "      --ignore-files",
        "      --ignore-global",
        "      --ignore-messages",
        "      --ignore-parent",
        "      --ignore-vcs",
        "      --messages",
        "      --require-git",
        "      --no-hidden",
        "      --no-one-file-system",
        "      --no-block-buffered",
        "      --no-byte-offset",
        "      --column",
        "      --no-column",
        "      --no-crlf",
        "      --no-encoding",
        "      --no-fixed-strings",
        "      --no-invert-match",
        "      --no-mmap",
        "      --no-multiline",
        "      --no-multiline-dotall",
        "      --no-pcre2",
        "      --no-pre",
        "      --no-search-zip",
        "      --no-context-separator",
        "      --no-include-zero",
        "      --no-line-buffered",
        "      --no-max-columns-preview",
        "      --no-trim",
        "      --no-json",
        "      --no-stats",
        "      --engine <ENGINE>",
        "  -s, --case-sensitive",
        "  -x, --line-regexp",
        "  -j, --threads <THREADS>",
        "      --iglob <GLOB>",
        "  -T, --type-not <TYPE>",
        "  -u, --unrestricted",
        "      --sort <SORTBY>",
        "      --format <FORMAT>",
        "  -t, --type <TYPE>",
        "      --count-matches",
        "  -n, --line-number",
        "  -F, --fixed-strings",
        # C1/C3: flags the widened root-option-first sweep cases exercise. Each is advertised
        # by the REAL `tg search --help` (verified 2026-09-12) -- this fixture models it, so
        # the missing-flag pre-check passes in the fake-run tests.
        "  -g, --glob <GLOB>",
        "      --files",
        "  -l, --files-with-matches",
        "  -U, --multiline",
        "      --hidden",
        "  -0, --null",
        "  -d, --max-depth <DEPTH>",
        "  -S, --smart-case",
    ])


def test_agent_readiness_public_search_flag_sweep_fails_when_native_rejects_glob(
    monkeypatch, tmp_path
) -> None:
    module = _load_script_module()
    native_binary = tmp_path / "native-tg.exe"
    monkeypatch.setattr(module.shutil, "which", lambda command: "tg" if command == "tg" else None)
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: native_binary)

    def fake_run(command, **_kwargs):
        if command == ["tg", "search", "--help"]:
            return subprocess.CompletedProcess(
                args=command, returncode=0, stdout=_flag_sweep_help_stdout(), stderr=""
            )
        if command[0] == str(native_binary) and "--glob" in command:
            return subprocess.CompletedProcess(
                args=command,
                returncode=2,
                stdout="",
                stderr="error: unexpected argument '--glob' found\n",
            )
        return subprocess.CompletedProcess(
            args=command, returncode=0, stdout="accepted\n", stderr=""
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    with pytest.raises(module.ReadinessError) as excinfo:
        module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")
    message = str(excinfo.value)
    assert "root-option-first-glob" in message
    assert repr(str(native_binary)) in message
    assert "unexpected argument '--glob'" in message


# The #121 structured refuse the tg CLI emits (plain-text path) when `--count-matches` is
# invoked with rg unresolvable. Matches cli/main.py's `_exit_search_error` detail text.
_COUNT_MATCHES_REFUSE_STDERR = (
    "Error: --count-matches reports ripgrep's per-occurrence match count, which requires "
    "the 'rg' binary; rg was not found (checked TG_RG_PATH, PATH, and the bundled fallback)."
)


def _make_flag_sweep_fake_run(count_matches_returncode: int):
    """Build a fake `subprocess.run` for the flag sweep: real help advertisement, exit 0 for
    every probe EXCEPT the count-matches probe, which returns `count_matches_returncode` with
    the #121 refuse on stderr."""

    def fake_run(command, **_kwargs):
        if command == ["tg", "search", "--help"]:
            return subprocess.CompletedProcess(
                args=command, returncode=0, stdout=_flag_sweep_help_stdout(), stderr=""
            )
        if len(command) >= 2 and command[0] == "tg" and command[1] == "--count-matches":
            return subprocess.CompletedProcess(
                args=command,
                returncode=count_matches_returncode,
                stdout="",
                stderr=_COUNT_MATCHES_REFUSE_STDERR if count_matches_returncode == 2 else "",
            )
        return subprocess.CompletedProcess(
            args=command, returncode=0, stdout="accepted\n", stderr=""
        )

    return fake_run


def test_agent_readiness_count_matches_probe_tolerates_rg_unresolvable_refuse(
    monkeypatch, tmp_path
) -> None:
    # task #121: when rg is unresolvable, the `--count-matches` probe now gets a clean
    # structured exit-2 refuse (it needs rg for its per-occurrence count) -- the sweep must
    # TOLERATE that instead of raising ReadinessError, mirroring the golden-test skip.
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))
    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )
    monkeypatch.setattr(module, "_ripgrep_available", lambda: False)
    monkeypatch.setattr(
        module.subprocess, "run", _make_flag_sweep_fake_run(count_matches_returncode=2)
    )

    # Must NOT raise -- the exit-2 count-matches refuse is expected when rg is absent.
    module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")


def test_agent_readiness_count_matches_probe_still_fails_exit2_when_rg_available(
    monkeypatch, tmp_path
) -> None:
    # Bidirectional guard: the #121 tolerance is gated on rg being ABSENT. When rg IS
    # available, an exit-2 from the count-matches probe is a real regression and must still
    # fail the sweep -- otherwise the tolerance would mask a genuinely broken flag.
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))
    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )
    monkeypatch.setattr(module, "_ripgrep_available", lambda: True)
    monkeypatch.setattr(
        module.subprocess, "run", _make_flag_sweep_fake_run(count_matches_returncode=2)
    )

    try:
        module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")
    except module.ReadinessError as exc:
        assert "root-option-first-count-matches" in str(exc)
        assert "exit=2" in str(exc)
    else:
        raise AssertionError("expected exit-2 count-matches probe to fail when rg IS available")


def test_agent_readiness_public_search_flag_sweep_rejects_missing_help_advertisement(
    monkeypatch, tmp_path
) -> None:
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))

    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )

    def fake_run(command, **_kwargs):
        assert command == ["tg", "search", "--help"]
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout="Usage: tg search [OPTIONS]\n  -H, --with-filename\n",
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    try:
        module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")
    except module.ReadinessError as exc:
        assert "search help missing advertised sweep flags" in str(exc)
        assert "--stats" in str(exc)
    else:
        raise AssertionError("expected missing help flag to fail")


def test_agent_readiness_should_reject_signature_only_context_payload() -> None:
    module = _load_script_module()
    payload = {
        "edit_plan_seed": {"primary_file": "src/payments.py"},
        "navigation_pack": {"primary_target": {"file": "src/payments.py"}},
        "files": [{"path": "src/payments.py"}],
        "sources": [
            {
                "file": "src/payments.py",
                "name": "create_invoice",
                "rendered_source": "def create_invoice(subtotal):\n",
            }
        ],
        "rendered_context": "def create_invoice(subtotal):\n",
        "context_consistency": {"primary_file_represented": True},
    }

    try:
        module.validate_context_render_payload(json.dumps(payload), expected_fragment="TAX_RATE")
    except module.ReadinessError as exc:
        assert "missing expected context fragment" in str(exc)
    else:
        raise AssertionError("expected context payload validation to fail")


def test_agent_readiness_main_should_write_json_summary(monkeypatch, tmp_path) -> None:
    module = _load_script_module()

    monkeypatch.setattr(module, "read_project_version", lambda _root: "1.8.22")
    monkeypatch.setattr(
        module,
        "build_check_plan",
        lambda **_kwargs: [
            module.Check(
                name="docs-claim-check",
                command=[],
                description="Validate docs claims.",
                validator=lambda _stdout, _root, _expected: None,
            )
        ],
    )
    output_path = tmp_path / "agent-readiness.json"

    exit_code = module.main(["--output", str(output_path), "--no-shell-probes"])

    payload = json.loads(output_path.read_text(encoding="utf-8"))
    assert exit_code == 0
    assert payload["artifact"] == "agent_readiness_report"
    assert payload["expected_version"] == "1.8.22"
    assert payload["summary"]["passed"] == 1
    assert payload["summary"]["failed"] == 0


def test_agent_readiness_main_writes_incremental_partial_report(monkeypatch, tmp_path) -> None:
    module = _load_script_module()
    output_path = tmp_path / "agent-readiness.json"
    seen_partial: dict[str, object] = {}

    checks = [
        module.Check(
            name="first-check",
            command=[],
            description="first",
            validator=lambda _stdout, _root, _expected: None,
        ),
        module.Check(
            name="second-check",
            command=[],
            description="second",
            validator=lambda _stdout, _root, _expected: None,
        ),
    ]

    monkeypatch.setattr(module, "read_project_version", lambda _root: "1.13.19")
    monkeypatch.setattr(module, "build_check_plan", lambda **_kwargs: checks)

    def fake_run_check(check, *, repo_root, expected_version):
        if check.name == "second-check":
            seen_partial.update(json.loads(output_path.read_text(encoding="utf-8")))
        return {
            "name": check.name,
            "status": "passed",
            "duration_s": 0.001,
            "command": check.command,
            "message": "ok",
            "stdout_tail": [],
            "stderr_tail": [],
        }

    monkeypatch.setattr(module, "run_check", fake_run_check)

    exit_code = module.main([
        "--root",
        str(tmp_path),
        "--output",
        str(output_path),
        "--json",
        "--progress",
        "never",
        "--no-shell-probes",
    ])

    assert exit_code == 0
    assert seen_partial["artifact"] == "agent_readiness_report"
    assert seen_partial["status"] == "running"
    assert seen_partial["current_check"] == {"name": "second-check"}
    assert seen_partial["summary"] == {"passed": 1, "failed": 0, "skipped": 0}
    assert [result["name"] for result in seen_partial["results"]] == ["first-check"]


def test_agent_readiness_json_auto_progress_keeps_stdout_json_and_captured_stderr_quiet(
    monkeypatch, tmp_path, capsys
) -> None:
    module = _load_script_module()

    monkeypatch.setattr(module, "read_project_version", lambda _root: "1.8.22")
    monkeypatch.setattr(
        module,
        "build_check_plan",
        lambda **_kwargs: [
            module.Check(
                name="docs-claim-check",
                command=[],
                description="Validate docs claims.",
                validator=lambda _stdout, _root, _expected: None,
            )
        ],
    )

    exit_code = module.main(["--root", str(tmp_path), "--json", "--no-shell-probes"])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert json.loads(captured.out)["summary"]["passed"] == 1
    assert captured.err == ""

    exit_code = module.main([
        "--root",
        str(tmp_path),
        "--json",
        "--progress",
        "never",
        "--no-shell-probes",
    ])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert json.loads(captured.out)["summary"]["passed"] == 1
    assert captured.err == ""

    exit_code = module.main([
        "--root",
        str(tmp_path),
        "--json",
        "--progress",
        "auto",
        "--no-shell-probes",
    ])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert json.loads(captured.out)["summary"]["passed"] == 1
    assert captured.err == ""


def test_agent_readiness_json_progress_always_uses_stderr_only(
    monkeypatch, tmp_path, capsys
) -> None:
    module = _load_script_module()

    monkeypatch.setattr(module, "read_project_version", lambda _root: "1.8.22")
    monkeypatch.setattr(
        module,
        "build_check_plan",
        lambda **_kwargs: [
            module.Check(
                name="docs-claim-check",
                command=[],
                description="Validate docs claims.",
                validator=lambda _stdout, _root, _expected: None,
            )
        ],
    )

    exit_code = module.main([
        "--root",
        str(tmp_path),
        "--json",
        "--progress",
        "always",
        "--no-shell-probes",
    ])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert json.loads(captured.out)["summary"]["passed"] == 1
    assert "[progress]" in captured.err
    assert "[progress]" not in captured.out


def test_agent_readiness_run_check_caps_single_line_stdout_stderr(monkeypatch, tmp_path) -> None:
    module = _load_script_module()
    huge_stdout = "x" * (module.ARTIFACT_TAIL_LINE_CHAR_LIMIT + 25)
    huge_stderr = "y" * (module.ARTIFACT_TAIL_LINE_CHAR_LIMIT + 10)

    monkeypatch.setattr(module, "_command_available", lambda _command: True)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["demo"],
            returncode=0,
            stdout=huge_stdout,
            stderr=huge_stderr,
        ),
    )

    result = module.run_check(
        module.Check(
            name="giant-json-line",
            command=["demo"],
            description="demo",
        ),
        repo_root=tmp_path,
        expected_version="1.12.28",
    )

    assert result["status"] == "passed"
    assert len(result["stdout_tail"][0]) <= module.ARTIFACT_TAIL_LINE_CHAR_LIMIT + 80
    assert len(result["stderr_tail"][0]) <= module.ARTIFACT_TAIL_LINE_CHAR_LIMIT + 80
    assert "truncated" in result["stdout_tail"][0]
    assert "truncated" in result["stderr_tail"][0]


def test_agent_readiness_run_check_can_skip_known_optional_runtime_error(
    monkeypatch, tmp_path
) -> None:
    module = _load_script_module()

    monkeypatch.setattr(module, "_command_available", lambda _command: True)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["demo"],
            returncode=1,
            stdout="",
            stderr="ConfigurationError: Explicit AST search requires AST dependencies",
        ),
    )

    result = module.run_check(
        module.Check(
            name="ast-run-smoke",
            command=["demo"],
            description="demo",
            skip_error_patterns=("Explicit AST search requires AST dependencies",),
        ),
        repo_root=tmp_path,
        expected_version="1.13.33",
    )

    assert result["status"] == "skipped"
    assert result["returncode"] == 1
    assert "optional runtime unavailable" in result["message"]


def test_agent_readiness_run_check_skip_patterns_ignore_nul_bytes(monkeypatch, tmp_path) -> None:
    module = _load_script_module()

    monkeypatch.setattr(module, "_command_available", lambda _command: True)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["bash"],
            returncode=1,
            stdout=(
                "W\x00i\x00n\x00d\x00o\x00w\x00s\x00 "
                "S\x00u\x00b\x00s\x00y\x00s\x00t\x00e\x00m\x00 "
                "f\x00o\x00r\x00 L\x00i\x00n\x00u\x00x\x00 "
                "h\x00a\x00s\x00 n\x00o\x00 i\x00n\x00s\x00t\x00a\x00l\x00l\x00e\x00d\x00 "
                "d\x00i\x00s\x00t\x00r\x00i\x00b\x00u\x00t\x00i\x00o\x00n\x00s\x00."
            ),
            stderr="",
        ),
    )

    result = module.run_check(
        module.Check(
            name="public-version-git-bash",
            command=["bash", "-lc", "command -v tg && tg --version"],
            description="demo",
            skip_error_patterns=("Windows Subsystem for Linux has no installed distributions",),
        ),
        repo_root=tmp_path,
        expected_version="1.13.33",
    )

    assert result["status"] == "skipped"
    assert "Windows Subsystem for Linux" in result["message"]


def test_progress_reporter_emits_phase_heartbeat_to_configured_stream() -> None:
    from tensor_grep.cli.progress import ProgressReporter

    stream = io.StringIO()
    reporter = ProgressReporter(
        mode="always",
        interval_s=0.001,
        json_output=True,
        stream=stream,
    )

    with reporter.phase("readiness"):
        deadline = time.monotonic() + 1.0
        while "readiness running" not in stream.getvalue() and time.monotonic() < deadline:
            time.sleep(0.005)

    lines = stream.getvalue().splitlines()
    assert lines[0] == "[progress] readiness start"
    assert any(line.startswith("[progress] readiness running ") for line in lines)
    assert lines[-1].startswith("[progress] readiness done ")


def test_progress_reporter_auto_emits_in_ci_without_json(monkeypatch) -> None:
    from tensor_grep.cli.progress import ProgressReporter

    stream = io.StringIO()
    monkeypatch.setenv("CI", "true")
    reporter = ProgressReporter(
        mode="auto",
        interval_s=30.0,
        json_output=False,
        stream=stream,
    )

    with reporter.phase("readiness"):
        pass

    assert stream.getvalue().splitlines() == [
        "[progress] readiness start",
        "[progress] readiness done 0s",
    ]


def test_disclosed_incomplete_tolerates_only_a_disclosed_exit_two() -> None:
    """Task #276 slice C0: the exit-2 tolerance must be an ALLOW-LIST, not a blanket accept.

    Exit 2 is overloaded. It is what an honest incomplete scan will return once #276 lands, but
    it is ALSO what a catastrophic failure returns -- a regex syntax error, an unresolvable
    engine -- exactly as in ripgrep, whose docs call 2 "true for both catastrophic errors ...
    and soft errors". A tolerance keyed on the bare exit code would swallow every one of those
    and turn the readiness sweep into a check that cannot fail.

    So this test is deliberately bidirectional. The CONTROL arm is the point: an exit-2 run that
    did NOT explain itself must still be rejected. If `_disclosed_incomplete` is ever weakened to
    `return True`, the control assertions below fail.
    """
    module = _load_script_module()
    disclosed = module._disclosed_incomplete

    # TREATMENT -- the run disclosed why it was incomplete, on either stream.
    assert disclosed('{"matches": [], "result_incomplete": true}', "")
    assert disclosed("", 'tg: incomplete_reason_class="unreadable_path"')
    assert disclosed('{"incomplete_reason_class": "deadline"}', "")

    # CONTROL -- exit 2 with no disclosure is a REAL error and must not be tolerated.
    assert not disclosed("", "regex parse error: unclosed group")
    assert not disclosed("", "tg: ripgrep is not resolvable on PATH")
    assert not disclosed("", "")
    # Near-miss: names a path but never claims incompleteness. Still not a disclosure.
    assert not disclosed("", "tg: /srv/locked: Permission denied")


def _make_incomplete_scan_fake_run(stderr_text: str):
    """Fake `subprocess.run` where every probe reports exit 2 with `stderr_text`.

    Drives the REAL `validate_public_search_advertised_flag_sweep`, unlike the helper-only test
    above -- an independent audit showed that deleting the call-site guard entirely still left
    the suite green, because nothing pinned that the sweep actually consults the helper.
    """

    def fake_run(command, **_kwargs):
        if command == ["tg", "search", "--help"]:
            return subprocess.CompletedProcess(
                args=command, returncode=0, stdout=_flag_sweep_help_stdout(), stderr=""
            )
        return subprocess.CompletedProcess(
            args=command, returncode=2, stdout="", stderr=stderr_text
        )

    return fake_run


def test_flag_sweep_tolerates_a_disclosed_incomplete_exit_two(monkeypatch, tmp_path) -> None:
    """Task #276 slice C0, TREATMENT arm at the call site (not just the helper).

    `_ripgrep_available` is forced True so the #121 carve-out cannot fire -- otherwise this would
    pass for the wrong reason and prove nothing about the new guard.
    """
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))
    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )
    monkeypatch.setattr(module, "_ripgrep_available", lambda: True)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        # the sentinel the plain-text route really emits (ripgrep_backend.py:143)
        _make_incomplete_scan_fake_run("tg: rg exited 2, keeping partial results: unreadable path"),
    )
    module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")


def test_flag_sweep_still_fails_an_undisclosed_exit_two(monkeypatch, tmp_path) -> None:
    """CONTROL arm -- the one that makes the pair mean something.

    Exit 2 with no disclosure is a REAL error (regex syntax, unresolvable engine). If this ever
    passes, the guard has become a blanket `== 2` tolerance and the sweep can no longer fail.
    """
    module = _load_script_module()
    monkeypatch.setattr(module, "resolve_native_tg_binary", lambda: Path("tg"))
    monkeypatch.setattr(
        module.shutil, "which", lambda command: command if command == "tg" else None
    )
    monkeypatch.setattr(module, "_ripgrep_available", lambda: True)
    monkeypatch.setattr(
        module.subprocess,
        "run",
        _make_incomplete_scan_fake_run("regex parse error: unclosed group"),
    )
    with pytest.raises(module.ReadinessError) as excinfo:
        module.validate_public_search_advertised_flag_sweep("", tmp_path, "1.12.28")
    assert "exit=2" in str(excinfo.value)


def test_run_check_retries_a_timed_out_probe_before_failing(monkeypatch, tmp_path) -> None:
    """A101: the public-version-powershell probe flaked 3x in 3 runs at a 30s timeout.

    A single transient timeout must not fail the readiness gate when a retry succeeds.
    PRE-FIX this fails with AssertionError: assert 'failed' == 'passed', because run_check
    calls subprocess.run exactly once and its TimeoutExpired handler has no retry.
    """
    module = _load_script_module()
    calls = {"n": 0}

    def fake_run(command, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout", 0))
        return subprocess.CompletedProcess(
            args=command, returncode=0, stdout="tensor-grep 1.110.14\n", stderr=""
        )

    monkeypatch.setattr(module, "_command_available", lambda command: True)
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    check = module.Check(
        name="probe-under-test",
        command=["powershell", "-NoProfile", "-Command", "tg --version"],
        description="retry probe",
        timeout_s=90,
        retry_on_timeout=1,
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="1.110.14")

    assert result["status"] == "passed", result
    assert result["attempts"] == 2, result
    assert calls["n"] == 2


def test_run_check_does_not_retry_when_retry_on_timeout_is_zero(monkeypatch, tmp_path) -> None:
    """Control arm for the A101 retry: the retry must be OPT-IN and bounded.

    A blanket retry would double the wall-clock of every genuine hang and mask real
    regressions. Mutation control: make the loop retry unconditionally and this test
    must go RED. If it stays green, the retry is not actually bounded.
    """
    module = _load_script_module()
    calls = {"n": 0}

    def always_timeout(command, **kwargs):
        calls["n"] += 1
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout", 0))

    monkeypatch.setattr(module, "_command_available", lambda command: True)
    monkeypatch.setattr(module.subprocess, "run", always_timeout)

    check = module.Check(
        name="no-retry-control",
        command=["powershell", "-NoProfile", "-Command", "tg --version"],
        description="no-retry control",
        timeout_s=5,
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="1.110.14")

    assert result["status"] == "failed", result
    assert result["attempts"] == 1, result
    assert calls["n"] == 1


def test_run_check_reports_zero_attempts_when_the_command_is_unavailable(
    monkeypatch, tmp_path
) -> None:
    """The early return runs NO subprocess, so attempts must be 0, not 1.

    attempts exists so a retried pass stays distinguishable from a first-attempt pass. A path
    that never launched the command must be distinguishable from both -- otherwise the field
    silently means "at least one attempt" and A101's recurrence signal is lost.
    """
    module = _load_script_module()

    def must_not_run(command, **kwargs):  # pragma: no cover - the assertion is that it is unreached
        raise AssertionError(f"subprocess.run must not be called, got {command!r}")

    monkeypatch.setattr(module, "_command_available", lambda command: False)
    monkeypatch.setattr(module.subprocess, "run", must_not_run)

    check = module.Check(
        name="unavailable-probe",
        command=["definitely-not-on-path", "--version"],
        description="early-return probe",
        timeout_s=5,
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="1.110.14")

    assert result["attempts"] == 0, result
    assert result["status"] != "passed", result


def test_shell_version_probes_carry_a101_timeout_budget_and_retry(tmp_path) -> None:
    """A101: record the structural fix on the four shell version probes.

    PRE-FIX this fails with AssertionError on public-version-powershell timeout_s=30
    (expected >= 90). The probe flaked 3x in 3 runs; the third sighting is a
    structural-fix signal, not a rerun signal.
    """
    module = _load_script_module()
    checks = module.build_check_plan(
        repo_root=tmp_path,
        expected_version="1.110.14",
        include_shell_probes=True,
        include_wsl_probe=False,
        only_shell_probes=True,
    )
    by_name = {check.name: check for check in checks}
    expected = (
        "public-version-powershell",
        "public-version-cmd",
        "public-version-pwsh-noprofile",
        "public-version-git-bash",
    )
    assert set(expected) <= set(by_name), sorted(by_name)
    for name in expected:
        check = by_name[name]
        assert check.timeout_s >= 90, f"{name} timeout_s={check.timeout_s}, expected >= 90"
        assert check.retry_on_timeout >= 1, f"{name} retry_on_timeout={check.retry_on_timeout}"


def test_run_check_clamps_oversized_retry_on_timeout(monkeypatch, tmp_path) -> None:
    """The retry is OPT-IN but must stay STRUCTURALLY bounded (codex W2A-01).

    retry_on_timeout is caller-controlled: an oversized value would otherwise multiply
    the probe timeout into an effectively infinite readiness hang. The runner clamps
    at _MAX_TIMEOUT_RETRIES. PRE-FIX (unclamped) this fails with
    AssertionError: assert 4 == 1001.
    """
    module = _load_script_module()
    calls = {"n": 0}

    def always_timeout(command, **kwargs):
        calls["n"] += 1
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout", 0))

    monkeypatch.setattr(module, "_command_available", lambda command: True)
    monkeypatch.setattr(module.subprocess, "run", always_timeout)

    check = module.Check(
        name="oversized-retry",
        command=["powershell", "-NoProfile", "-Command", "tg --version"],
        description="oversized retry clamp",
        timeout_s=5,
        retry_on_timeout=1000,
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="1.110.14")

    assert result["status"] == "failed", result
    assert result["attempts"] == 1 + module._MAX_TIMEOUT_RETRIES, result
    assert calls["n"] == 1 + module._MAX_TIMEOUT_RETRIES


def test_run_check_treats_negative_retry_on_timeout_as_zero(monkeypatch, tmp_path) -> None:
    """Negative retry values must degrade to zero retries, never wrap into huge loops."""
    module = _load_script_module()
    calls = {"n": 0}

    def always_timeout(command, **kwargs):
        calls["n"] += 1
        raise subprocess.TimeoutExpired(cmd=command, timeout=kwargs.get("timeout", 0))

    monkeypatch.setattr(module, "_command_available", lambda command: True)
    monkeypatch.setattr(module.subprocess, "run", always_timeout)

    check = module.Check(
        name="negative-retry",
        command=["powershell", "-NoProfile", "-Command", "tg --version"],
        description="negative retry degrades to zero",
        timeout_s=5,
        retry_on_timeout=-5,
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="1.110.14")

    assert result["status"] == "failed", result
    assert result["attempts"] == 1, result
    assert calls["n"] == 1


def test_python_subprocess_tg_version_probe_strips_python_runtime_env_vars(
    monkeypatch, capsys
) -> None:
    """Cross-version tg subprocess probe must strip Python runtime env vars case-insensitively."""
    import os

    module = _load_script_module()
    captured: dict[str, object] = {}

    fake_environ = {
        "Path": r"C:\Tools;C:\Windows\System32",
        "CUSTOM_KEEP": "keep-me",
        "PYTHONHOME": r"C:\py312",
        "PythonPath": r"C:\other\site-packages",
        "virtual_env": r"C:\repo\.venv",
        "__PyVenv_Launcher__": r"C:\py312\python.exe",
    }
    monkeypatch.setattr(os, "environ", fake_environ)

    def _fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["env"] = dict(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 0, stdout="tg 2.1.4\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    with pytest.raises(SystemExit) as exc_info:
        exec(compile(module._PYTHON_SUBPROCESS_TG_VERSION_PROBE, "<probe>", "exec"), {})

    assert exc_info.value.code == 0
    assert captured["cmd"] == ["tg", "--version"]
    child_env = captured["env"]
    assert isinstance(child_env, dict)
    assert child_env.get("Path") == r"C:\Tools;C:\Windows\System32"
    assert child_env.get("CUSTOM_KEEP") == "keep-me"
    upper_keys = {k.upper() for k in child_env}
    for stripped in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"):
        assert stripped not in upper_keys
    assert capsys.readouterr().out == "tg 2.1.4\n"
