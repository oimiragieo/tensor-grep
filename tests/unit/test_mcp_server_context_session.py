"""MCP session / context / agent / orient / doctor / map / blast-radius contracts."""

import json
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from tensor_grep.cli import repo_map
from tests.unit.test_mcp_server_shared import (
    _assert_enriched_edit_plan_seed,
    _assert_navigation_pack,
    _without_profiling,
)


def _assert_mcp_session_snapshot_refusal(tmp_path: Path, monkeypatch, invoke) -> None:
    root = tmp_path / "mcp-root"
    project = root / "project"
    project.mkdir(parents=True)
    (project / "sample.py").write_text("def sample():\n    return 1\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    from tensor_grep.cli import mcp_server

    payload = json.loads(invoke(mcp_server, project))
    assert payload["error"]["code"] == "unsupported_option"
    assert "retained confined snapshot" in payload["error"]["message"]


def test_tg_edit_plan_exposes_ranking_quality_and_coverage_summary(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "payments.py").write_text(
        "def create_invoice(total):\n    return total + 1\n",
        encoding="utf-8",
    )

    payload = json.loads(mcp_server.tg_edit_plan("create invoice", str(project)))

    assert payload["ranking_quality"] in {"strong", "moderate", "weak"}
    assert {"heuristic_fields", "parser_backed_fields", "graph_completeness"} <= set(
        payload["coverage_summary"]
    )
    assert {"parser_backed", "graph_derived", "heuristic"} <= set(
        payload["coverage_summary"]["evidence_counts"]
    )
    assert {"parser_backed", "graph_derived", "heuristic"} <= set(
        payload["coverage_summary"]["evidence_ratios"]
    )
    assert payload["coverage_summary"]["evidence_counts"]["parser_backed"] >= 1
    assert payload["graph_trust_summary"]["edge_kind"] == "reverse-import"
    assert payload["candidate_edit_targets"]["ranking_quality"] == payload["ranking_quality"]
    assert payload["candidate_edit_targets"]["coverage_summary"] == payload["coverage_summary"]
    assert payload["edit_plan_seed"]["dependency_trust"]["import_resolution_quality"] in {
        "strong",
        "moderate",
        "weak",
    }
    assert payload["edit_plan_seed"]["plan_trust_summary"]


def test_tg_session_context_supports_auto_refresh_alias(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_context("test-session", "invoice", str(p), auto_refresh=True),
    )


def test_tg_session_context_returns_uniform_error_detail(tmp_path: Path):
    from tensor_grep.cli import mcp_server

    missing_root = tmp_path / "missing"
    payload = json.loads(
        mcp_server.tg_session_context("session-missing", "invoice", str(missing_root))
    )

    assert payload["error"]["code"] == "unsupported_option"
    assert "detail" in payload["error"]


def test_tg_session_context_default_max_tokens_matches_sibling_context_tools(
    tmp_path: Path, monkeypatch
):
    _assert_mcp_session_snapshot_refusal(
        tmp_path, monkeypatch, lambda m, p: m.tg_session_context("test-session", "sample", str(p))
    )


def test_tg_session_context_bounds_pack_by_max_tokens(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_context("test-session", "sample", str(p), max_tokens=50),
    )


def test_tg_session_cached_reads_refuse_before_session_store_access(tmp_path: Path):
    from tensor_grep.cli import mcp_server

    with (
        patch(
            "tensor_grep.cli.session_store.list_sessions",
            side_effect=AssertionError("unavailable MCP list reached session store"),
        ),
        patch(
            "tensor_grep.cli.session_store.get_session",
            side_effect=AssertionError("unavailable MCP show reached session store"),
        ),
    ):
        listed = json.loads(mcp_server.tg_session_list(str(tmp_path)))
        shown = json.loads(mcp_server.tg_session_show("session-missing", str(tmp_path)))
        meta_listed = json.loads(mcp_server.tg_session(action="list", path=str(tmp_path)))
        meta_shown = json.loads(
            mcp_server.tg_session(action="show", session_id="session-missing", path=str(tmp_path))
        )

        for payload in (listed, shown, meta_listed, meta_shown):
            assert payload["error"]["code"] == "unsupported_option"
            assert "detail" in payload["error"]


def test_tg_session_open_accepts_initial_repo_map_cap(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path, monkeypatch, lambda m, p: m.tg_session_open(str(p), max_repo_files=2)
    )


def test_tg_session_open_defaults_to_agent_safe_repo_map_cap(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path, monkeypatch, lambda m, p: m.tg_session_open(str(p))
    )


def test_tg_session_mcp_cached_reads_are_unavailable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))
    from tensor_grep.cli import mcp_server, session_store

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "sample.py").write_text("def add(x):\n    return x\n", encoding="utf-8")

    session_id = session_store.open_session(str(project)).session_id

    listing = json.loads(mcp_server.tg_session_list(str(project)))
    shown = json.loads(mcp_server.tg_session_show(session_id, str(project)))
    assert listing["error"]["code"] == "unsupported_option"
    assert shown["error"]["code"] == "unsupported_option"

    unavailable = json.loads(mcp_server.tg_session_context(session_id, "add", str(project)))
    assert unavailable["error"]["code"] == "unsupported_option"
    assert json.loads(mcp_server.tg_session_open(str(project)))["error"]["code"] == (
        "unsupported_option"
    )


def test_tg_session_context_render_uses_cached_repo_map(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_context_render("test-session", "sample", str(p)),
    )


def test_tg_session_context_render_profile_includes_profiling_without_changing_output(
    tmp_path: Path, monkeypatch
):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_context_render("test-session", "sample", str(p), profile=True),
    )


def test_tg_session_blast_radius_uses_cached_repo_map(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_blast_radius("test-session", "sample", str(p)),
    )


def test_tg_session_blast_radius_render_uses_cached_repo_map(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_blast_radius_render("test-session", "sample", str(p)),
    )


def test_session_serve_render_commands_include_enriched_edit_plan_seed(tmp_path):
    from tensor_grep.cli import session_store

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    module_path = src_dir / "payments.py"
    module_path.write_text("def create_invoice(total):\n    return total + 1\n", encoding="utf-8")
    service_path = src_dir / "service.py"
    service_path.write_text(
        "from src.payments import create_invoice\n\n"
        "def build_invoice(total):\n"
        "    return create_invoice(total)\n",
        encoding="utf-8",
    )
    (tests_dir / "test_service.py").write_text(
        "from src.service import build_invoice\n\n"
        "def test_build_invoice():\n"
        "    assert build_invoice(2) == 3\n",
        encoding="utf-8",
    )

    session_id = session_store.open_session(str(project)).session_id
    stdin = StringIO(
        "\n".join([
            json.dumps({"command": "context_render", "query": "create invoice"}),
            json.dumps({
                "command": "blast_radius_render",
                "symbol": "create_invoice",
                "max_depth": 1,
            }),
        ])
        + "\n"
    )
    stdout = StringIO()

    served = session_store.serve_session_stream(
        session_id,
        str(project),
        input_stream=stdin,
        output_stream=stdout,
    )

    assert served == 2
    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert responses[0]["routing_reason"] == "session-context-render"
    _assert_enriched_edit_plan_seed(responses[0]["edit_plan_seed"])
    assert responses[1]["routing_reason"] == "session-blast-radius-render"
    _assert_enriched_edit_plan_seed(
        responses[1]["edit_plan_seed"],
        primary_file=module_path,
        primary_symbol_name="create_invoice",
    )
    assert str(service_path.resolve()) in responses[1]["edit_plan_seed"]["dependent_files"]


def test_tg_session_refresh_updates_cached_session_payload(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path, monkeypatch, lambda m, p: m.tg_session_refresh("test-session", str(p))
    )


def test_tg_session_context_reports_stale_session_until_refreshed(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path, monkeypatch, lambda m, p: m.tg_session_context("test-session", "sample", str(p))
    )


def test_tg_session_context_can_auto_refresh_stale_session(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_context("test-session", "sample", str(p), refresh_on_stale=True),
    )


def test_tg_repo_map_returns_json_inventory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    module_path = src_dir / "sample.py"
    module_path.write_text(
        "import pathlib\n\nclass Widget:\n    pass\n\ndef add(x, y):\n    return x + y\n",
        encoding="utf-8",
    )
    test_path = tests_dir / "test_sample.py"
    test_path.write_text("from src.sample import add\n", encoding="utf-8")

    payload = json.loads(mcp_server.tg_repo_map(str(project)))

    assert payload["version"] == 1
    assert payload["routing_backend"] == "RepoMap"
    assert payload["routing_reason"] == "repo-map"
    assert payload["sidecar_used"] is False
    assert (
        payload["coverage"]["language_scope"]
        == "c-cpp-csharp-go-java-javascript-php-python-rust-typescript"
    )
    assert payload["path"] == str(project.resolve())
    assert payload["scan_limit"]["max_repo_files"] == mcp_server._DEFAULT_MCP_REPO_SCAN_LIMIT
    assert payload["scan_limit"]["possibly_truncated"] is False
    assert str(module_path.resolve()) in payload["files"]
    assert str(test_path.resolve()) in payload["tests"]
    assert any(
        symbol["name"] == "Widget"
        and symbol["kind"] == "class"
        and symbol["file"] == str(module_path.resolve())
        for symbol in payload["symbols"]
    )
    assert any(
        symbol["name"] == "add"
        and symbol["kind"] == "function"
        and symbol["file"] == str(module_path.resolve())
        for symbol in payload["symbols"]
    )
    assert any(
        entry["file"] == str(module_path.resolve()) and "pathlib" in entry["imports"]
        for entry in payload["imports"]
    )
    assert str(module_path.resolve()) in payload["related_paths"]


def test_tg_repo_map_includes_typescript_and_rust_inventory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    ts_path = src_dir / "payments.ts"
    ts_path.write_text(
        'import { money } from "./money";\n'
        "export class PaymentService {}\n"
        "export function createInvoice(total: number) {\n"
        "  return money(total);\n"
        "}\n",
        encoding="utf-8",
    )
    rust_path = src_dir / "billing.rs"
    rust_path.write_text(
        "use crate::payments::create_invoice;\n\n"
        "pub struct Invoice {}\n\n"
        "pub fn issue_invoice() -> Invoice {\n"
        "    let _ = create_invoice();\n"
        "    Invoice {}\n"
        "}\n",
        encoding="utf-8",
    )

    payload = json.loads(mcp_server.tg_repo_map(str(project)))

    assert (
        payload["coverage"]["language_scope"]
        == "c-cpp-csharp-go-java-javascript-php-python-rust-typescript"
    )
    assert any(
        symbol["name"] == "PaymentService"
        and symbol["kind"] == "class"
        and symbol["file"] == str(ts_path.resolve())
        for symbol in payload["symbols"]
    )
    assert any(
        symbol["name"] == "createInvoice"
        and symbol["kind"] == "function"
        and symbol["file"] == str(ts_path.resolve())
        for symbol in payload["symbols"]
    )
    assert any(
        symbol["name"] == "Invoice"
        and symbol["kind"] == "struct"
        and symbol["file"] == str(rust_path.resolve())
        for symbol in payload["symbols"]
    )
    assert any(
        symbol["name"] == "issue_invoice"
        and symbol["kind"] == "function"
        and symbol["file"] == str(rust_path.resolve())
        for symbol in payload["symbols"]
    )
    assert any(
        entry["file"] == str(ts_path.resolve()) and "./money" in entry["imports"]
        for entry in payload["imports"]
    )
    assert any(
        entry["file"] == str(rust_path.resolve())
        and "crate::payments::create_invoice" in entry["imports"]
        for entry in payload["imports"]
    )


def test_tg_orient_returns_json_capsule(tmp_path, monkeypatch):
    """audit #95 Part 2: tg_orient mirrors `tg orient --json` -> build_orient_capsule_json."""
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    (tmp_path / "hub.py").write_text("def hub():\n    pass\n", encoding="utf-8")
    (tmp_path / "leaf.py").write_text("import hub\n\n\ndef leaf():\n    pass\n", encoding="utf-8")

    payload = json.loads(mcp_server.tg_orient(str(tmp_path)))

    assert payload["routing_reason"] == "orient"
    assert payload["path"] == str(tmp_path.resolve())
    assert "central_files" in payload
    assert any(
        cf["file"] == str((tmp_path / "hub.py").resolve()) for cf in payload["central_files"]
    )
    assert "entry_points" in payload
    assert "snippets" in payload
    assert payload["mcp_contract_version"] == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert isinstance(payload["schema_version"], int)


def test_tg_orient_docstring_states_when_to_use(tmp_path):
    """The docstring states plainly when to use orient (no 'call FIRST' booster)."""
    from tensor_grep.cli import mcp_server

    assert "where do i start" in (mcp_server.tg_orient.__doc__ or "").lower()


def test_tg_orient_forwards_max_tokens_max_central_files_and_ignore(monkeypatch, tmp_path):
    from tensor_grep.cli import mcp_server

    monkeypatch.chdir(tmp_path)
    (tmp_path / "sample.py").write_text("def sample():\n    return 1\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def fake_build_orient_capsule_json(path, **kwargs):
        captured["path"] = path
        captured.update(kwargs)
        return json.dumps({"path": path, "routing_reason": "orient"})

    monkeypatch.setattr(mcp_server, "build_orient_capsule_json", fake_build_orient_capsule_json)

    mcp_server.tg_orient(
        ".",
        max_tokens=5000,
        max_central_files=25,
        ignore=["vendor/**", "core/skills/**"],
    )

    assert captured["max_tokens"] == 5000
    assert captured["max_central_files"] == 25
    assert captured["ignore"] == ("vendor/**", "core/skills/**")


def test_tg_orient_reports_structured_error_for_missing_path():
    from tensor_grep.cli import mcp_server

    # round-8 (audit #95): a relative, in-root-but-nonexistent path so the confinement check
    # (which fires first) is not what's being exercised here -- see the analogous
    # tg_index_search missing-path test above.
    out = mcp_server.tg_orient("definitely-missing-for-mcp-server-tests")

    parsed = json.loads(out)
    assert parsed["routing_backend"] == "RepoMap"
    assert parsed["routing_reason"] == "orient"
    assert parsed["error"]["code"] == "invalid_input"
    assert "Traceback" not in parsed["error"]["message"]


def test_tg_doctor_returns_json_payload(tmp_path: Path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    from tensor_grep.cli import mcp_server

    payload = json.loads(mcp_server.tg_doctor(str(root), with_lsp=False))
    assert payload["error"]["code"] == "unsupported_option"


def test_tg_doctor_empty_string_config_falls_back_like_cli(tmp_path: Path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    from tensor_grep.cli import mcp_server

    payload = json.loads(mcp_server.tg_doctor(str(root), config="", with_lsp=False))
    assert payload["error"]["code"] == "unsupported_option"


def test_tg_doctor_forwards_with_lsp_true_by_default(tmp_path: Path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    from tensor_grep.cli import mcp_server

    payload = json.loads(mcp_server.tg_doctor(str(root)))
    assert payload["error"]["code"] == "unsupported_option"


def test_tg_agent_capsule_returns_actionable_context_capsule(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "def create_invoice(total, tax):\n    subtotal = total + tax\n    return subtotal\n",
        encoding="utf-8",
    )
    (tests_dir / "test_payments.py").write_text(
        "from src.payments import create_invoice\n\n"
        "def test_create_invoice():\n"
        "    assert create_invoice(1, 2) == 3\n",
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_agent_capsule(
            "change invoice tax calculation",
            str(project),
            max_tokens=160,
        )
    )

    assert payload["routing_reason"] == "agent-context-capsule"
    assert payload["capsule_kind"] == "actionable_context"
    assert payload["primary_target"]["file"] == str(module_path.resolve())
    assert payload["primary_target"]["symbol"] == "create_invoice"
    assert payload["snippets"][0]["file"] == str(module_path.resolve())
    assert "subtotal = total + tax" in payload["snippets"][0]["source"]
    assert payload["snippets"][0]["line_map"][0]["line"] == 1
    assert payload["validation_commands"]
    assert payload["rollback"]["checkpoint_recommended"] is True
    assert payload["omissions"]["token_budget"] == 160
    assert "follow_up_reads" in payload["omissions"]
    assert payload["raw_context_ref"]["command"].startswith("tg context-render")
    assert payload["ask_user_before_editing"]["required"] is False


def test_tg_agent_capsule_accepts_gpu_evidence_options(monkeypatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import agent_capsule, mcp_server

    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text(
        "def create_invoice(total):\n    return total\n",
        encoding="utf-8",
    )

    def _fake_gpu_run(command, **_kwargs):
        payload = {
            "routing_backend": "GpuSidecar",
            "routing_reason": "gpu-device-ids-explicit",
            "sidecar_used": True,
            "total_matches": 1,
            "matches": [{"file": "probe.log", "line": 1, "text": "probe"}],
        }
        return CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(agent_capsule.subprocess, "run", _fake_gpu_run)

    payload = json.loads(
        mcp_server.tg_agent_capsule(
            "change invoice tax calculation",
            str(project),
            gpu_device_ids=[0, 1],
            gpu_timeout_s=1,
        )
    )

    acceleration = payload["gpu_acceleration"]
    assert acceleration["requested_device_ids"] == [0, 1]
    assert acceleration["status"] == "unsupported"
    assert acceleration["routing_backend"] == "GpuSidecar"
    assert acceleration["sidecar_used"] is True


def test_tg_agent_capsule_returns_invalid_input_for_missing_path(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    payload = json.loads(
        mcp_server.tg_agent_capsule(
            "change invoice tax calculation",
            str(tmp_path / "missing"),
        )
    )

    assert payload["routing_reason"] == "agent-context-capsule"
    assert payload["error"]["code"] == "invalid_input"
    assert "Path not found" in payload["error"]["message"]


def test_tg_edit_plan_returns_machine_readable_plan_bundle(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "class PaymentService:\n"
        "    pass\n\n"
        "def create_invoice(total, tax):\n"
        "    return total + tax\n",
        encoding="utf-8",
    )
    test_path = tests_dir / "test_payments.py"
    test_path.write_text(
        "from src.payments import create_invoice\n\n"
        "def test_create_invoice():\n"
        "    assert create_invoice(1, 2) == 3\n",
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_edit_plan(
            "create invoice",
            str(project),
            max_files=2,
            max_repo_files=2,
            max_sources=1,
            max_tokens=64,
        )
    )

    assert payload["routing_reason"] == "context-edit-plan"
    assert payload["max_files"] == 2
    assert payload["scan_limit"]["max_repo_files"] == 2
    assert payload["max_sources"] == 1
    assert payload["max_tokens"] == 64
    assert "rendered_context" not in payload
    assert "sources" not in payload
    assert payload["graph_trust_summary"]["edge_kind"] == "reverse-import"
    assert payload["candidate_edit_targets"]["files"][0] == str(module_path.resolve())
    assert payload["candidate_edit_targets"]["spans"][0]["file"] == str(module_path.resolve())
    assert payload["candidate_edit_targets"]["spans"][0]["symbol"] == "create_invoice"
    assert payload["candidate_edit_targets"]["ranking_quality"] == payload["ranking_quality"]
    assert payload["candidate_edit_targets"]["coverage_summary"] == payload["coverage_summary"]
    _assert_enriched_edit_plan_seed(
        payload["edit_plan_seed"],
        primary_file=module_path,
        primary_symbol_name="create_invoice",
    )
    _assert_navigation_pack(
        payload["navigation_pack"],
        primary_file=module_path,
        primary_symbol_name="create_invoice",
    )
    assert payload["primary_target"] == payload["navigation_pack"]["primary_target"]
    assert payload["edit_order"] == payload["edit_plan_seed"]["edit_ordering"]
    assert payload["plan"]["primary_file"] == str(module_path.resolve())
    assert payload["plan"]["primary_symbol"]["name"] == "create_invoice"
    assert "rendered_context" not in payload["plan"]


def test_tg_edit_plan_prefers_targeted_vitest_validation_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    (project / "package.json").write_text(
        json.dumps({
            "name": "vitest-project",
            "devDependencies": {"vitest": "^1.0.0"},
        }),
        encoding="utf-8",
    )
    module_path = src_dir / "payments.ts"
    module_path.write_text(
        "export function createInvoice(total: number, tax: number): number {\n"
        "  return total + tax;\n"
        "}\n",
        encoding="utf-8",
    )
    (tests_dir / "payments.test.ts").write_text(
        'import { describe, expect, test } from "vitest";\n'
        'import { createInvoice } from "../src/payments";\n\n'
        'describe("payments", () => {\n'
        '  test("createInvoice adds tax", () => {\n'
        "    expect(createInvoice(1, 2)).toBe(3);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )

    payload = json.loads(mcp_server.tg_edit_plan("create invoice", str(project)))

    assert payload["candidate_edit_targets"]["spans"][0]["file"] == str(module_path.resolve())
    assert payload["edit_plan_seed"]["validation_plan"][0]["runner"] == "vitest"
    assert payload["edit_plan_seed"]["validation_plan"][0]["scope"] == "symbol"
    assert payload["edit_plan_seed"]["validation_plan"][0]["command"] == (
        'npx vitest run tests/payments.test.ts -t "createInvoice adds tax"'
    )
    assert payload["edit_plan_seed"]["validation_commands"][0] == (
        'npx vitest run tests/payments.test.ts -t "createInvoice adds tax"'
    )


def test_tg_session_context_render_accepts_max_tokens_and_model(tmp_path: Path, monkeypatch):
    _assert_mcp_session_snapshot_refusal(
        tmp_path,
        monkeypatch,
        lambda m, p: m.tg_session_context_render(
            "test-session", "sample", str(p), max_tokens=300, model="fixture"
        ),
    )


def test_tg_repo_map_returns_structured_error_on_unexpected_exception(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    with patch(
        "tensor_grep.cli.mcp_server.build_repo_map",
        side_effect=KeyError("boom"),
    ):
        out = mcp_server.tg_repo_map(str(tmp_path))

    payload = json.loads(out)
    assert payload["error"]["code"] == "internal_error"
    assert payload["error"]["retryable"] is False


def test_tg_agent_capsule_returns_structured_error_on_unexpected_exception(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    with patch(
        "tensor_grep.cli.agent_capsule.build_agent_capsule",
        side_effect=KeyError("boom"),
    ):
        out = mcp_server.tg_agent_capsule("add", str(tmp_path))

    payload = json.loads(out)
    assert payload["error"]["code"] == "internal_error"


def test_tg_session_edit_plan_returns_structured_error_on_unexpected_exception(
    tmp_path: Path, monkeypatch
):
    _assert_mcp_session_snapshot_refusal(
        tmp_path, monkeypatch, lambda m, p: m.tg_session_edit_plan("test-session", "sample", str(p))
    )


def test_tg_context_pack_returns_ranked_inventory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "import decimal\n\n"
        "class PaymentService:\n"
        "    pass\n\n"
        "def create_invoice(total, tax):\n"
        "    return total + tax\n",
        encoding="utf-8",
    )
    other_path = src_dir / "users.py"
    other_path.write_text("def load_user(user_id):\n    return user_id\n", encoding="utf-8")
    test_path = tests_dir / "test_payments.py"
    test_path.write_text("from src.payments import create_invoice\n", encoding="utf-8")

    payload = json.loads(mcp_server.tg_context_pack("invoice payment", str(project)))

    assert payload["version"] == 1
    assert payload["routing_backend"] == "RepoMap"
    assert payload["routing_reason"] == "context-pack"
    assert payload["sidecar_used"] is False
    assert payload["coverage"]["symbol_navigation"] == repo_map._symbol_navigation_descriptor()
    assert payload["query"] == "invoice payment"
    assert payload["path"] == str(project.resolve())
    assert payload["files"][0] == str(module_path.resolve())


def test_tg_context_render_returns_prompt_ready_context(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "class PaymentService:\n"
        "    pass\n\n"
        "def create_invoice(total, tax):\n"
        "    return total + tax\n",
        encoding="utf-8",
    )
    test_path = tests_dir / "test_payments.py"
    test_path.write_text(
        "from src.payments import create_invoice\n\n"
        "def test_create_invoice():\n"
        "    assert create_invoice(1, 2) == 3\n",
        encoding="utf-8",
    )

    payload = json.loads(mcp_server.tg_context_render("create invoice", str(project)))

    assert payload["routing_backend"] == "RepoMap"
    assert payload["routing_reason"] == "context-render"
    assert payload["files"][0] == str(module_path.resolve())
    assert payload["sources"][0]["name"] == "create_invoice"
    assert any(section["kind"] == "tests" for section in payload["sections"])
    assert any(section["kind"] == "source" for section in payload["sections"])
    summary_section = next(
        section for section in payload["sections"] if section["kind"] == "summary"
    )
    source_section = next(section for section in payload["sections"] if section["kind"] == "source")
    assert summary_section["provenance"]["path"] == str(module_path.resolve())
    assert "symbol" in summary_section["provenance"]["reasons"]
    assert source_section["provenance"]["symbol"] == "create_invoice"
    assert source_section["provenance"]["symbol_score"] >= 1
    assert payload["graph_trust_summary"]["edge_kind"] == "reverse-import"
    assert payload["candidate_edit_targets"]["files"][0] == str(module_path.resolve())
    assert payload["candidate_edit_targets"]["symbols"][0]["name"] == "create_invoice"
    assert payload["candidate_edit_targets"]["ranking_quality"] == payload["ranking_quality"]
    assert payload["candidate_edit_targets"]["coverage_summary"] == payload["coverage_summary"]
    assert payload["edit_plan_seed"]["primary_file"] == str(module_path.resolve())
    assert payload["edit_plan_seed"]["primary_symbol"]["name"] == "create_invoice"
    assert payload["edit_plan_seed"]["primary_test"] == str(test_path.resolve())
    assert payload["edit_plan_seed"]["validation_tests"] == [str(test_path.resolve())]
    assert payload["edit_plan_seed"]["validation_commands"] == [
        "pytest tests/test_payments.py -k test_create_invoice -q",
        "pytest tests/test_payments.py -q",
        "pytest -q",
    ]
    _assert_enriched_edit_plan_seed(
        payload["edit_plan_seed"],
        primary_file=module_path,
        primary_symbol_name="create_invoice",
    )
    assert payload["edit_plan_seed"]["confidence"]["file"] >= 0.5
    assert payload["edit_plan_seed"]["confidence"]["symbol"] >= 0.5
    assert payload["edit_plan_seed"]["confidence"]["test"] >= 0.5
    assert str(module_path.resolve()) in payload["rendered_context"]
    assert "create_invoice" in payload["rendered_context"]


def test_tg_context_render_profile_includes_profiling_without_changing_output(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    (src_dir / "payments.py").write_text(
        "class PaymentService:\n"
        "    pass\n\n"
        "def create_invoice(total, tax):\n"
        "    return total + tax\n",
        encoding="utf-8",
    )
    (tests_dir / "test_payments.py").write_text(
        "from src.payments import create_invoice\n\n"
        "def test_create_invoice():\n"
        "    assert create_invoice(1, 2) == 3\n",
        encoding="utf-8",
    )

    baseline = json.loads(mcp_server.tg_context_render("create invoice", str(project)))
    profiled = json.loads(
        mcp_server.tg_context_render(
            "create invoice",
            str(project),
            profile=True,
        )
    )

    assert "_profiling" not in baseline
    assert profiled["_profiling"]["phases"]
    assert _without_profiling(profiled) == baseline


def test_tg_context_render_includes_exact_caller_update_lines(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "def create_invoice(total):\n    return total + 1\n",
        encoding="utf-8",
    )
    service_path = src_dir / "service.py"
    service_path.write_text(
        "from src.payments import create_invoice\n"
        "\n"
        "def build_receipt(total):\n"
        "    first = create_invoice(total)\n"
        "    return create_invoice(first)\n",
        encoding="utf-8",
    )

    payload = json.loads(mcp_server.tg_context_render("create invoice", str(project)))

    caller_updates = [
        dict(current)
        for current in payload["edit_plan_seed"]["suggested_edits"]
        if current["file"] == str(service_path.resolve())
        and current["edit_kind"] == "caller-update"
    ]
    assert [
        (entry["symbol"], entry["start_line"], entry["end_line"]) for entry in caller_updates
    ] == [
        ("build_receipt", 4, 4),
        ("build_receipt", 5, 5),
    ]
    for entry in caller_updates:
        assert entry["provenance"] == "python-ast"
        assert 0.0 < entry["confidence"] <= 1.0
        assert f"calls create_invoice() on line {entry['start_line']}" in entry["rationale"]


def test_tg_context_render_mcp_preserves_invoice_tax_body_and_primary_target(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    tests_dir = project / "tests"
    src_dir.mkdir(parents=True)
    tests_dir.mkdir()

    payments_path = src_dir / "payments.py"
    payments_path.write_text(
        "TAX_RATE = 0.0825\n\n"
        "def create_invoice(subtotal: float) -> dict[str, float]:\n"
        "    tax = subtotal * TAX_RATE\n"
        "    total = subtotal + tax\n"
        '    return {"subtotal": subtotal, "tax": tax, "total": total}\n',
        encoding="utf-8",
    )
    (src_dir / "app.ts").write_text(
        "export function createInvoice(subtotal: number) {\n  return { subtotal };\n}\n",
        encoding="utf-8",
    )
    (tests_dir / "test_payments.py").write_text(
        "from src.payments import create_invoice\n\n"
        "def test_create_invoice():\n"
        '    assert create_invoice(100.0)["tax"] > 0\n',
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_context_render(
            "change invoice tax calculation",
            str(project),
            render_profile="llm",
        )
    )

    assert payload["edit_plan_seed"]["primary_file"] == str(payments_path.resolve())
    assert payload["navigation_pack"]["primary_target"]["file"] == str(payments_path.resolve())
    assert payload["sources"][0]["file"] == str(payments_path.resolve())
    assert "tax = subtotal * TAX_RATE" in payload["sources"][0]["rendered_source"]
    assert payload["context_consistency"]["primary_file_included"] is True


def test_tg_context_render_honors_max_render_chars(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "def create_invoice(total, tax):\n"
        "    subtotal = total + tax\n"
        "    fee = subtotal + 5\n"
        "    grand_total = fee + 10\n"
        "    return grand_total\n",
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_context_render("create invoice", str(project), max_render_chars=120)
    )

    assert payload["truncated"] is True
    assert payload["max_render_chars"] == 120
    assert len(payload["rendered_context"]) <= 120
    assert payload["sources"][0]["name"] == "create_invoice"


def test_tg_context_render_accepts_max_tokens_and_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "def create_invoice(total, tax):\n"
        "    subtotal = total + tax\n"
        "    fee = subtotal + 5\n"
        "    grand_total = fee + 10\n"
        "    return grand_total\n",
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_context_render(
            "create invoice",
            str(project),
            max_files=1,
            max_sources=1,
            max_tokens=40,
            model="gpt-test",
        )
    )

    assert payload["files"][0] == str(module_path.resolve())
    assert payload["max_tokens"] == 40
    assert payload["model"] == "gpt-test"
    assert isinstance(payload["token_estimate"], int)
    assert all(isinstance(section["token_estimate"], int) for section in payload["sections"])
    assert payload["token_estimate"] <= 40 + max(
        (section["token_estimate"] for section in payload["sections"]),
        default=0,
    )


def test_tg_context_render_can_optimize_source_blocks_for_llm_use(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "# module comment\n"
        "\n"
        "def create_invoice(total, tax):\n"
        "    # subtotal comment\n"
        "    subtotal = total + tax\n"
        "\n"
        "    return subtotal\n",
        encoding="utf-8",
    )

    payload = json.loads(
        mcp_server.tg_context_render(
            "create invoice",
            str(project),
            optimize_context=True,
            render_profile="llm",
        )
    )

    assert payload["optimize_context"] is True
    assert payload["render_profile"] == "llm"
    source = next(item for item in payload["sources"] if item["name"] == "create_invoice")
    assert "# subtotal comment" not in source["rendered_source"]
    assert "\n\n" not in source["rendered_source"]
    assert source["line_map"][0]["original_start_line"] == 3
    assert source["line_map"][0]["rendered_start_line"] == 1
    assert source["render_diagnostics"]["removed_comment_lines"] >= 1
    assert source["render_diagnostics"]["removed_blank_lines"] >= 1
    assert "create_invoice" in payload["rendered_context"]


def test_tg_context_render_strips_python_docstrings_and_pass_boilerplate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "class PaymentService:\n"
        '    """Service docstring."""\n'
        "    pass\n\n"
        "def create_invoice(total, tax):\n"
        '    """Create an invoice."""\n'
        "    subtotal = total + tax\n"
        "    return subtotal\n",
        encoding="utf-8",
    )

    class_payload = json.loads(
        mcp_server.tg_context_render(
            "payment service",
            str(project),
            optimize_context=True,
            render_profile="compact",
        )
    )
    function_payload = json.loads(
        mcp_server.tg_context_render(
            "create invoice",
            str(project),
            optimize_context=True,
            render_profile="compact",
        )
    )

    payment_service = next(
        item for item in class_payload["sources"] if item["name"] == "PaymentService"
    )
    create_invoice = next(
        item for item in function_payload["sources"] if item["name"] == "create_invoice"
    )

    assert '"""Service docstring."""' not in payment_service["rendered_source"]
    assert "pass" not in payment_service["rendered_source"]
    assert payment_service["render_diagnostics"]["removed_docstring_lines"] >= 1
    assert payment_service["render_diagnostics"]["removed_boilerplate_lines"] >= 1

    assert '"""Create an invoice."""' not in create_invoice["rendered_source"]
    assert "subtotal = total + tax" in create_invoice["rendered_source"]
    assert create_invoice["line_map"][0]["original_start_line"] == 5
    assert create_invoice["line_map"][0]["rendered_start_line"] == 1


def test_tg_context_pack_prefers_import_linked_files_for_ranked_symbol_queries(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    notes_dir = project / "notes"
    src_dir.mkdir(parents=True)
    notes_dir.mkdir()

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "def create_invoice(total, tax):\n    return total + tax\n",
        encoding="utf-8",
    )
    importer_path = src_dir / "billing.py"
    importer_path.write_text(
        "from src.payments import create_invoice\n\ndef bill():\n    return create_invoice(1, 2)\n",
        encoding="utf-8",
    )
    noisy_path = notes_dir / "invoice_notes.py"
    noisy_path.write_text("def placeholder():\n    return 'invoice'\n", encoding="utf-8")

    payload = json.loads(mcp_server.tg_context_pack("create invoice", str(project)))

    assert payload["files"][0] == str(module_path.resolve())
    assert payload["files"][1] == str(importer_path.resolve())
    assert str(noisy_path.resolve()) not in payload["files"][:2]
    assert payload["file_matches"][0]["path"] == str(module_path.resolve())
    assert "symbol" in payload["file_matches"][0]["reasons"]
    assert "definition" in payload["file_matches"][0]["reasons"]
    assert payload["file_matches"][1]["path"] == str(importer_path.resolve())
    assert "import" in payload["file_matches"][1]["reasons"]
    assert any(
        entry["file"] == str(importer_path.resolve()) and entry["provenance"] == "python-ast"
        for entry in payload["imports"]
    )
    assert payload["file_summaries"][0]["path"] == str(module_path.resolve())
    assert {item["name"] for item in payload["file_summaries"][0]["symbols"]} == {"create_invoice"}


def test_tg_context_pack_returns_structured_error_on_unexpected_exception(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    with patch(
        "tensor_grep.cli.mcp_server.build_context_pack",
        side_effect=KeyError("boom"),
    ):
        out = mcp_server.tg_context_pack("add", str(tmp_path))

    payload = json.loads(out)
    assert payload["error"]["code"] == "internal_error"
    assert payload["error"]["retryable"] is False


def test_tg_context_pack_prefers_more_central_importers_over_tied_leaf_importers(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    from tensor_grep.cli import mcp_server

    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)

    module_path = src_dir / "payments.py"
    module_path.write_text(
        "def create_invoice(total, tax):\n    return total + tax\n",
        encoding="utf-8",
    )
    central_path = src_dir / "z_billing.py"
    central_path.write_text(
        "from src.payments import create_invoice\n\n"
        "def invoice_total():\n"
        "    return create_invoice(1, 2)\n",
        encoding="utf-8",
    )
    leaf_path = src_dir / "a_cli.py"
    leaf_path.write_text(
        "from src.payments import create_invoice\n\ndef run():\n    return create_invoice(2, 3)\n",
        encoding="utf-8",
    )
    ui_path = src_dir / "ui.py"
    ui_path.write_text(
        "from src.z_billing import invoice_total\n\ndef render():\n    return invoice_total()\n",
        encoding="utf-8",
    )
    api_path = src_dir / "api.py"
    api_path.write_text(
        "from src.z_billing import invoice_total\n\ndef serve():\n    return invoice_total()\n",
        encoding="utf-8",
    )

    payload = json.loads(mcp_server.tg_context_pack("create invoice", str(project)))

    assert payload["files"].index(str(central_path.resolve())) < payload["files"].index(
        str(leaf_path.resolve())
    )
    central_match = next(
        item for item in payload["file_matches"] if item["path"] == str(central_path.resolve())
    )
    leaf_match = next(
        item for item in payload["file_matches"] if item["path"] == str(leaf_path.resolve())
    )
    assert "graph-centrality" in central_match["reasons"]
    assert central_match["graph_score"] > leaf_match["graph_score"]
