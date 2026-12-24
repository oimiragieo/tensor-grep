"""MCP paths that cannot yet consume private snapshots fail closed."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from pathlib import Path

import pytest


def test_explore_routes_import_and_snapshot_unavailable_routes_refuse(
    tmp_path, monkeypatch
) -> None:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(trusted))
    module = importlib.import_module("tensor_grep.cli.mcp_server")
    module = importlib.reload(module)

    project = trusted / "project"
    project.mkdir()
    (project / "main.py").write_text("print('safe')\n", encoding="utf-8")

    coverage = json.loads(module.tg_coverage(str(project)))
    doctor = json.loads(module.tg_doctor(str(project), with_lsp=False))
    session_open = json.loads(module.tg_session_open(str(project)))
    meta_session_open = json.loads(module.tg_session(action="open", path=str(project)))
    meta_doctor = json.loads(module.tg_explore(action="doctor", path=str(project)))

    assert coverage["error"]["code"] == "unsupported_option"
    assert "confined snapshot" in coverage["error"]["message"]
    assert doctor["error"]["code"] == "unsupported_option"
    assert "confined snapshot" in doctor["error"]["message"]
    assert session_open["error"]["code"] == "unsupported_option"
    assert "retained confined snapshot" in session_open["error"]["message"]
    assert meta_session_open["error"]["code"] == "unsupported_option"
    assert meta_doctor["error"]["code"] == "unsupported_option"


@pytest.mark.parametrize(
    "route",
    [
        "repo_map",
        "orient",
        "context_pack",
        "symbol_defs",
        "symbol_source",
        "symbol_impact",
        "symbol_refs",
        "symbol_callers",
        "symbol_blast_radius",
        "symbol_blast_radius_plan",
        "symbol_blast_radius_render",
        "file_importers",
        "sql",
    ],
)
def test_snapshot_scan_routes_keep_reading_captured_tree_after_source_parent_swap(
    route: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(trusted))
    from tensor_grep.cli import mcp_server

    source = trusted / "project"
    source.mkdir()
    source_file = source / "sample.py"
    source_file.write_text("inside_snapshot_marker = True\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / source_file.name).write_text("outside_snapshot_secret = True\n", encoding="utf-8")

    def replace_source_parent() -> Path:
        parked = source.with_name("project.validated")
        source.replace(parked)
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/d", "/c", "mklink", "/J", str(source), str(outside)],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                parked.replace(source)
                pytest.skip(f"junction swap unavailable: {result.stderr}")
        else:
            try:
                source.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                parked.replace(source)
                pytest.skip(f"directory symlink swap unavailable: {exc}")
        return parked

    captured: dict[str, object] = {}
    parked: Path | None = None

    def fake_builder(*args: object, **_kwargs: object) -> dict[str, object] | str:
        nonlocal parked
        if route == "file_importers":
            scan_path = str(args[1])
            captured_file = str(args[0])
            captured["target"] = captured_file
        else:
            scan_path = str(
                args[1]
                if route
                in {
                    "context_pack",
                    "symbol_defs",
                    "symbol_source",
                    "symbol_impact",
                    "symbol_refs",
                    "symbol_callers",
                    "symbol_blast_radius",
                    "symbol_blast_radius_plan",
                    "symbol_blast_radius_render",
                }
                else args[0]
            )
        private_root = Path(scan_path)
        private_file = private_root / source_file.name
        captured["content"] = private_file.read_text(encoding="utf-8")
        captured["path"] = str(private_file)
        parked = replace_source_parent()
        payload = {"path": str(private_root), "file": str(private_file)}
        return json.dumps(payload) if route == "orient" else payload

    if route == "repo_map":
        monkeypatch.setattr(mcp_server, "build_repo_map", fake_builder)
        output = mcp_server.tg_repo_map(str(source))
    elif route == "orient":
        monkeypatch.setattr(mcp_server, "build_orient_capsule_json", fake_builder)
        output = mcp_server.tg_orient(str(source))
    elif route == "context_pack":
        monkeypatch.setattr(mcp_server, "build_context_pack", fake_builder)
        output = mcp_server.tg_context_pack("sample", str(source))
    elif route == "file_importers":
        monkeypatch.setattr(mcp_server, "build_file_importers", fake_builder)
        output = mcp_server.tg_file_importers(str(source_file), str(source))
    elif route == "sql":
        from tensor_grep.cli import sql_query

        def fake_sql_command(*, arg1: str, **_kwargs: object) -> None:
            print(json.dumps(fake_builder(arg1)))

        monkeypatch.setattr(sql_query, "sql_command", fake_sql_command)
        output = mcp_server.tg_sql("SELECT symbol FROM symbols", path=str(source))
    else:
        builder_name = {
            "symbol_defs": "build_symbol_defs",
            "symbol_source": "build_symbol_source",
            "symbol_impact": "build_symbol_impact",
            "symbol_refs": "build_symbol_refs",
            "symbol_callers": "build_symbol_callers",
            "symbol_blast_radius": "build_symbol_blast_radius",
            "symbol_blast_radius_render": "build_symbol_blast_radius_render",
        }.get(route)
        if route == "symbol_blast_radius_plan":
            from tensor_grep.cli import repo_map

            monkeypatch.setattr(repo_map, "build_symbol_blast_radius_plan", fake_builder)
        else:
            assert builder_name is not None
            monkeypatch.setattr(mcp_server, builder_name, fake_builder)
        tool_name = {
            "symbol_defs": "tg_symbol_defs",
            "symbol_source": "tg_symbol_source",
            "symbol_impact": "tg_symbol_impact",
            "symbol_refs": "tg_symbol_refs",
            "symbol_callers": "tg_symbol_callers",
            "symbol_blast_radius": "tg_symbol_blast_radius",
            "symbol_blast_radius_plan": "tg_symbol_blast_radius_plan",
            "symbol_blast_radius_render": "tg_symbol_blast_radius_render",
        }[route]
        output = getattr(mcp_server, tool_name)("sample", str(source))

    try:
        payload = json.loads(output)
        assert captured["content"] == "inside_snapshot_marker = True\n"
        assert "outside_snapshot_secret" not in output
        assert payload["file"] == str(source_file)
        assert payload["path"] == str(source)
        if route == "file_importers":
            assert Path(str(captured["target"])).is_relative_to(Path(str(captured["path"])))
        assert "tensor-grep-mcp-scan-" not in json.dumps(payload)
    finally:
        if parked is not None:
            if os.name == "nt":
                os.rmdir(source)
            else:
                source.unlink()
            parked.replace(source)


def test_file_importers_refuses_target_replacement_after_identity_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(trusted))
    from tensor_grep.cli import mcp_server, mcp_symbol_tools

    project = trusted / "project"
    project.mkdir()
    target = project / "target.py"
    target.write_text("inside_target_marker = True\n", encoding="utf-8")
    outside = tmp_path / "outside-target.py"
    outside.write_text("outside_target_secret = True\n", encoding="utf-8")
    parked = project / "target.original.py"
    original_confine = mcp_symbol_tools._confine_mcp_path
    builder_called = False

    def capture_then_replace(candidate: str, **kwargs: object):
        result = original_confine(candidate, **kwargs)
        if kwargs.get("label") == "file":
            target.replace(parked)
            outside.replace(target)
        return result

    def unexpected_builder(*_args: object, **_kwargs: object) -> dict[str, object]:
        nonlocal builder_called
        builder_called = True
        pytest.fail("file-importers builder ran after its target identity changed")

    monkeypatch.setattr(mcp_symbol_tools, "_confine_mcp_path", capture_then_replace)
    monkeypatch.setattr(mcp_server, "build_file_importers", unexpected_builder)

    payload = json.loads(mcp_server.tg_file_importers(str(target), str(project)))

    assert payload.get("error")
    assert builder_called is False
    assert "outside_target_secret" not in json.dumps(payload)


def test_session_file_importers_refuses_before_any_caller_path_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    project = root / "project"
    project.mkdir()
    source = project / "safe.py"
    source.write_text("value = 1\n", encoding="utf-8")
    outside_scope = root / "sibling.py"
    outside_scope.write_text("sibling = True\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("outside_secret = True\n", encoding="utf-8")
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    from tensor_grep.cli import mcp_server

    inside = json.loads(
        mcp_server.tg_session_file_importers("test-session", str(source), str(project))
    )
    escaped = json.loads(
        mcp_server.tg_session_file_importers("test-session", str(outside), str(project))
    )
    sibling = json.loads(
        mcp_server.tg_session_file_importers("test-session", str(outside_scope), str(project))
    )

    assert inside["error"]["code"] == "unsupported_option"
    assert escaped["error"]["code"] == "unsupported_option"
    assert sibling["error"]["code"] == "unsupported_option"
    assert "outside_secret" not in json.dumps((inside, escaped, sibling))


def test_session_routes_refuse_without_resolving_caller_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import mcp_server, session_root, session_store
    from tensor_grep.cli.mcp import security

    def forbidden_path_probe(*_args: object, **_kwargs: object) -> None:
        pytest.fail("unavailable session action resolved a caller-named path")

    # _confine_mcp_path looks this up itself, so every import style of it is caught.
    monkeypatch.setattr(security, "_mcp_root", forbidden_path_probe)
    monkeypatch.setattr(session_root, "_resolve_root", forbidden_path_probe)
    # session_store imported the name, so it needs its own patch.
    monkeypatch.setattr(session_store, "_resolve_root", forbidden_path_probe)

    direct_list = json.loads(mcp_server.tg_session_list(str(tmp_path / "missing")))
    direct_show = json.loads(mcp_server.tg_session_show("session-id", str(tmp_path / "missing")))
    meta_list = json.loads(mcp_server.tg_session(action="list", path=str(tmp_path / "missing")))
    meta_show = json.loads(
        mcp_server.tg_session(
            action="show", session_id="session-id", path=str(tmp_path / "missing")
        )
    )

    for payload in (direct_list, direct_show, meta_list, meta_show):
        assert payload["error"]["code"] == "unsupported_option"


def test_tg_sql_preserves_structured_refusal_and_query_error_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    project = root / "project"
    project.mkdir()
    (project / "sample.py").write_text("def sample():\n    return 1\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    from tensor_grep.cli import mcp_server

    refused = json.loads(mcp_server.tg_sql("SELECT symbol FROM symbols", path=str(outside)))
    invalid_query = json.loads(mcp_server.tg_sql("SELECT * FROM missing_table", path=str(project)))

    assert refused["error"]["code"] == "invalid_input"
    assert isinstance(invalid_query.get("error"), dict)


def test_capabilities_match_snapshot_routes_and_fail_closed_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TG_MCP_LEGACY_TOOLS", "1")
    from tensor_grep.cli.mcp.capabilities import _build_mcp_tool_capabilities

    capabilities = _build_mcp_tool_capabilities()
    for name in (
        "tg_coverage",
        "tg_doctor",
        "tg_session_open",
        "tg_session_refresh",
        "tg_session_context",
        "tg_session_file_importers",
    ):
        assert capabilities[name]["mode"] == "unavailable"
        assert capabilities[name]["available"] is False
    for name in ("tg_repo_map", "tg_orient", "tg_context_pack", "tg_symbol_defs"):
        assert capabilities[name]["mode"] == "python-local"
    assert capabilities["tg_explore"]["actions"]["doctor"]["available"] is False
    assert "available" not in capabilities["tg_explore"]["actions"]["repo_map"]
    assert "available" not in capabilities["tg_explore"]["actions"]["fast_context"]
    assert "available" not in capabilities["tg_context"]["actions"]["edit_plan"]
    assert "available" not in capabilities["tg_impact"]["actions"]["blast_radius"]
    assert "tg_sql" not in capabilities
