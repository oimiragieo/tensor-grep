from __future__ import annotations

from pathlib import Path

from tensor_grep.cli import doctor_payload, doctor_report


def test_mcp_stdio_launcher_warning_strips_windows_extended_length_prefix() -> None:
    warning = doctor_report._doctor_mcp_stdio_launcher_warning(
        native_tg_binary=Path(r"\\?\C:\Users\dev\.tensor-grep\bin\tg.exe"),
        launchers=[
            (
                "current process PATH",
                "powershell-shim",
                r"\\?\C:\Users\dev\AppData\Local\Microsoft\WindowsApps\tg.ps1",
            )
        ],
        path_tg_candidates=[
            {"path": r"\\?\C:\Users\dev\bin\tg.ps1", "version": "1.0.0"},
        ],
    )

    assert warning is not None
    assert "\\\\?\\" not in warning
    assert r"C:\Users\dev\.tensor-grep\bin\tg.exe" in warning
    assert r"C:\Users\dev\AppData\Local\Microsoft\WindowsApps\tg.ps1" in warning
    assert r"C:\Users\dev\bin\tg.ps1" in warning


def test_doctor_session_daemon_stale_metadata_emits_cleanup_hint(
    tmp_path: Path, monkeypatch
) -> None:
    import os
    import shlex
    import subprocess

    root_str = str(tmp_path)
    monkeypatch.setattr(
        "tensor_grep.cli.session_daemon.get_session_daemon_status",
        lambda _path: {
            "running": False,
            "stale_metadata": True,
            "root": rf"\\?\{root_str}" if os.name == "nt" else root_str,
        },
    )
    monkeypatch.setattr(
        "tensor_grep.cli.session_daemon_trust.diagnose_user_secret",
        lambda: None,
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._session_daemon_autostart_enabled",
        lambda: False,
    )

    status = doctor_report._doctor_session_daemon_status(root_str)
    assert status["stale_metadata"] is True
    assert "\\\\?\\" not in status["cleanup_hint"]
    expected_quoted = (
        subprocess.list2cmdline([root_str]) if os.name == "nt" else shlex.quote(root_str)
    )
    assert f"tg session daemon stop {expected_quoted}" in status["cleanup_hint"]

    rendered = doctor_payload._render_doctor_payload({
        "version": "1.0.0",
        "platform": "win32",
        "python_executable": "python.exe",
        "invoked_as": "tg",
        "root": root_str,
        "installed_version": "1.0.0",
        "source_version": "1.0.0",
        "python_package_version_status": "ok",
        "rust_binary": None,
        "rust_binary_version": None,
        "rust_binary_version_status": "missing",
        "native_tg_binary_kind": None,
        "rust_core_extension_available": False,
        "path_tg_candidates": [],
        "fresh_shell_path_tg_candidates": [],
        "python_subprocess_path_tg_first": None,
        "ast_cache": {"exists": False, "file_count": 0},
        "gpu": {"available": False, "devices": []},
        "dense_model": {"available": False},
        "ast_grep": {"available": False},
        "resident_worker": {"port_file_exists": False, "responding": False},
        "env": {},
        "session_daemon": status,
        "lsp": {"enabled": False},
    })
    assert "session_daemon: stale-metadata" in rendered
    assert f"cleanup_hint: Run `tg session daemon stop {expected_quoted}`" in rendered


def test_strip_windows_extended_prefix_handles_unc_and_preserves_device_namespaces() -> None:
    from tensor_grep.cli.doctor_launcher_probe import strip_windows_extended_prefix

    assert strip_windows_extended_prefix(r"\\?\unc\server\share\tg.exe") == r"\\server\share\tg.exe"
    assert strip_windows_extended_prefix(r"\\?\UNC\server\share\tg.exe") == r"\\server\share\tg.exe"
    assert strip_windows_extended_prefix(r"\\?\C:\Users\demo\tg.exe") == r"C:\Users\demo\tg.exe"
    assert strip_windows_extended_prefix(r"\\?\/tmp/demo/tg.exe") == "/tmp/demo/tg.exe"
    assert (
        strip_windows_extended_prefix(r"\\?\GLOBALROOT\Device\Harddisk0")
        == r"\\?\GLOBALROOT\Device\Harddisk0"
    )


def test_mcp_stdio_launcher_warning_prefers_stable_managed_shim_over_hash_runtime(
    tmp_path: Path,
) -> None:
    import os

    tg_root = tmp_path / ".tensor-grep"
    shim_bin = tg_root / "bin" / "tg.exe"
    shim_bin.parent.mkdir(parents=True, exist_ok=True)
    shim_bin.write_text("exe", encoding="utf-8")
    runtime_bin = tg_root / "runtimes" / "0123456789abcdef0123456789abcdef" / "bin" / "tg.exe"
    runtime_bin.parent.mkdir(parents=True, exist_ok=True)
    runtime_bin.write_text("exe", encoding="utf-8")

    native_path = Path(rf"\\?\{runtime_bin}") if os.name == "nt" else runtime_bin
    warning = doctor_report._doctor_mcp_stdio_launcher_warning(
        native_tg_binary=native_path,
        launchers=[
            (
                "PATH",
                "powershell-shim",
                r"\\?\C:\Users\dev\AppData\Local\Microsoft\WindowsApps\tg.ps1",
            )
        ],
    )

    assert warning is not None
    assert "\\\\?\\" not in warning
    assert "runtimes" not in warning
    assert str(shim_bin) in warning


def test_mcp_stdio_launcher_warning_falls_back_when_stable_managed_shim_missing(
    tmp_path: Path,
) -> None:
    import os

    tg_root = tmp_path / ".tensor-grep"
    runtime_bin = tg_root / "runtimes" / "0123456789abcdef0123456789abcdef" / "bin" / "tg.exe"
    runtime_bin.parent.mkdir(parents=True, exist_ok=True)
    runtime_bin.write_text("exe", encoding="utf-8")

    native_path = Path(rf"\\?\{runtime_bin}") if os.name == "nt" else runtime_bin
    warning = doctor_report._doctor_mcp_stdio_launcher_warning(
        native_tg_binary=native_path,
        launchers=[
            (
                "PATH",
                "powershell-shim",
                r"\\?\C:\Users\dev\AppData\Local\Microsoft\WindowsApps\tg.ps1",
            )
        ],
    )

    assert warning is not None
    assert "\\\\?\\" not in warning
    assert str(runtime_bin) in warning


def test_doctor_payload_and_gpu_probe_strip_windows_extended_prefix(
    monkeypatch, tmp_path: Path
) -> None:
    fake_bin = tmp_path / "tg.exe"
    fake_bin.write_text("exe", encoding="utf-8")
    extended_bin = Path(rf"\\?\{fake_bin}")

    class _FakeCompleted:
        returncode = 0
        stdout = (
            b'{"routing_backend":"NativeCpuBackend","routing_reason":"gpu_unavailable",'
            b'"sidecar_used":false,"routing_gpu_device_ids":[]}'
        )
        stderr = b""

    monkeypatch.setenv("TG_NATIVE_TG_BINARY", str(extended_bin))
    monkeypatch.setattr("tensor_grep.cli.main._doctor_installed_version", lambda: "1.141.0")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: extended_bin)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_binary_version", lambda _b: "tg 1.141.0")
    monkeypatch.setattr(
        "tensor_grep.cli.main.inspect_native_tg_binary",
        lambda _b, **_kw: {"native_frontdoor_flavor": "nvidia"},
    )
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_core_extension_available", lambda: True)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_path_tg_candidates", lambda: [])
    monkeypatch.setattr("tensor_grep.cli.main._doctor_fresh_shell_path_tg_candidates", lambda: [])
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_python_subprocess_path_tg_candidate", lambda: None
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_session_daemon_status", lambda _p: {"running": False}
    )
    monkeypatch.setattr("tensor_grep.cli.main.is_cross_domain_native_binary", lambda _b: False)
    monkeypatch.setattr("tensor_grep.cli.main.subprocess.run", lambda *a, **kw: _FakeCompleted())

    payload = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert payload["native_tg_binary"] == str(fake_bin)
    assert payload["env"]["TG_NATIVE_TG_BINARY"] == str(fake_bin)
    probe_cmd = payload["gpu"]["search_runtime_probe"]["command"]
    assert probe_cmd is not None
    assert "\\\\?\\" not in probe_cmd
    assert probe_cmd.startswith(str(fake_bin))


def test_render_doctor_payload_summarizes_multiline_lsp_last_error_and_venv_drift_hint() -> None:
    multiline_err = (
        "System.InvalidOperationException: csharp-ls failed to load MSBuild\n"
        "   at CSharpLanguageServer.Program.Main(String[] args)\n"
        "   at System.Threading.Tasks.Task.Execute()"
    )
    base_payload: dict[str, object] = {
        "version": "2.1.3",
        "platform": "win32",
        "python_executable": "C:/repo/.venv/Scripts/python.exe",
        "python_version": "3.13.0",
        "invoked_as": "tg",
        "root": "C:/repo",
        "python_package_version_status": "stale_editable",
        "checkout_environment": {"status": "stale_editable", "root": "C:/repo"},
        "session_daemon": {"running": False},
        "lsp": {
            "enabled": True,
            "lsp_proof": False,
            "providers": [
                {
                    "language": "csharp",
                    "available": False,
                    "running": False,
                    "health_status": "unhealthy",
                    "health_check": "failed",
                    "lsp_proof": False,
                    "command_source": "path",
                    "command": ["csharp-ls"],
                    "last_error": multiline_err,
                }
            ],
        },
    }
    rendered = doctor_payload._render_doctor_payload(base_payload)
    assert "System.InvalidOperationException: csharp-ls failed to load MSBuild" in rendered
    assert "run with --json for full error" in rendered
    assert "at CSharpLanguageServer.Program.Main" not in rendered
    assert (
        "uv pip install --python C:/repo/.venv/Scripts/python.exe --no-deps --reinstall C:/repo"
        in rendered
    )
    # JSON payload itself retains full multi-line detail untouched.
    assert base_payload["lsp"]["providers"][0]["last_error"] == multiline_err  # type: ignore[index]

    # version_mismatch with interpreter belonging to the selected checkout emits targeted reinstall hint.
    checkout_mismatch = {
        **base_payload,
        "python_package_version_status": "version_mismatch",
        "checkout_environment": {"status": "current", "root": "C:/repo"},
    }
    rendered_checkout_mismatch = doctor_payload._render_doctor_payload(checkout_mismatch)
    assert (
        "uv pip install --python C:/repo/.venv/Scripts/python.exe --no-deps --reinstall C:/repo"
        in rendered_checkout_mismatch
    )

    # version_mismatch with unrelated_environment defers to checkout_environment guidance.
    unrelated_mismatch = {
        **base_payload,
        "python_executable": "D:/other/.venv/Scripts/python.exe",
        "python_package_version_status": "version_mismatch",
        "checkout_environment": {
            "status": "unrelated_environment",
            "root": "C:/repo",
            "remediation": "Use checkout .venv instead.",
        },
    }
    rendered_unrelated = doctor_payload._render_doctor_payload(unrelated_mismatch)
    assert "python_package_version_status: version_mismatch" in rendered_unrelated
    assert "uv pip install" not in rendered_unrelated
    assert "checkout_environment: unrelated_environment" in rendered_unrelated
    assert "checkout_environment_remediation: Use checkout .venv instead." in rendered_unrelated

    # stale_editable from a DIFFERENT checkout must NOT recommend reinstalling the selected checkout.
    cross_checkout_stale = {
        **base_payload,
        "python_executable": "D:/other-checkout/.venv/Scripts/python.exe",
        "python_package_version_status": "stale_editable",
        "checkout_environment": {
            "status": "unrelated_environment",
            "root": "C:/repo",
            "remediation": "Use checkout .venv instead.",
        },
    }
    rendered_cross = doctor_payload._render_doctor_payload(cross_checkout_stale)
    assert "python_package_version_status: stale_editable" in rendered_cross
    assert "uv pip install" not in rendered_cross


def test_normalize_lsp_last_error_flattens_dict_repr_and_multiline_strings() -> None:
    dict_repr = str({
        "code": -32603,
        "message": (
            "System.InvalidOperationException: No instances of MSBuild could be detected.\r\n"
            "   at Microsoft.Build.Locator.MSBuildLocator.RegisterDefaults()\r\n"
            "   at CSharpLanguageServer.Program.Main(String[] args)"
        ),
    })
    normalized_dict = doctor_payload._normalize_lsp_last_error(dict_repr)
    assert normalized_dict is not None
    assert "\r" not in normalized_dict
    assert "\n" not in normalized_dict
    assert len(normalized_dict) <= 240
    assert "-32603" in normalized_dict
    assert (
        "System.InvalidOperationException: No instances of MSBuild could be detected."
        in normalized_dict
    )
    assert "MSBuildLocator.RegisterDefaults" not in normalized_dict

    multiline = (
        "System.InvalidOperationException: No instances of MSBuild could be detected.\r\n"
        "   at CSharpLanguageServer.Program.Main(String[] args)\n"
    )
    normalized_multiline = doctor_payload._normalize_lsp_last_error(multiline)
    assert (
        normalized_multiline
        == "System.InvalidOperationException: No instances of MSBuild could be detected."
    )

    long_err = "E" * 300
    normalized_long = doctor_payload._normalize_lsp_last_error(long_err)
    assert normalized_long is not None
    assert len(normalized_long) <= 240
    assert normalized_long.endswith("...")

    assert doctor_payload._normalize_lsp_last_error(None) is None
    assert doctor_payload._normalize_lsp_last_error("  \r\n ") is None


def test_build_doctor_payload_populates_lsp_provider_items_health_and_normalizes_last_error(
    monkeypatch, tmp_path: Path
) -> None:
    msbuild_dict_repr = str({
        "code": -32603,
        "message": (
            "System.InvalidOperationException: No instances of MSBuild could be detected.\r\n"
            "   at Microsoft.Build.Locator.MSBuildLocator.RegisterDefaults()"
        ),
    })
    fake_statuses = [
        {
            "language": "python",
            "available": True,
            "running": True,
            "health_status": "ready",
            "health_check": "probe",
            "lsp_proof": True,
            "command_source": "managed",
            "command": ["pyright-langserver", "--stdio"],
            "last_error": None,
        },
        {
            "language": "csharp",
            "available": True,
            "running": False,
            "health": "",
            "health_status": "unhealthy",
            "health_check": "probe",
            "lsp_proof": False,
            "command_source": "path",
            "command": ["csharp-ls"],
            "last_error": msbuild_dict_repr,
        },
    ]

    monkeypatch.setattr("tensor_grep.cli.main._doctor_installed_version", lambda: "2.1.4")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_core_extension_available", lambda: True)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_path_tg_candidates", lambda: [])
    monkeypatch.setattr("tensor_grep.cli.main._doctor_fresh_shell_path_tg_candidates", lambda: [])
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_python_subprocess_path_tg_candidate", lambda: None
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_session_daemon_status", lambda _p: {"running": False}
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_gpu_status", lambda: {"available": False, "devices": []}
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_ast_grep_status", lambda: {"available": False}
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_lsp_provider_statuses", lambda _p: fake_statuses
    )

    payload = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=True, fast=False)

    assert payload["lsp_provider_items"] == payload["lsp"]["providers"]
    items_by_lang = {item["language"]: item for item in payload["lsp_provider_items"]}
    assert items_by_lang["python"]["health"] == "ready"
    assert items_by_lang["python"]["health"] == payload["lsp_providers"]["python"]["health"]
    assert items_by_lang["csharp"]["health"] == "unhealthy"
    assert items_by_lang["csharp"]["health"] == payload["lsp_providers"]["csharp"]["health"]

    csharp_err = items_by_lang["csharp"]["last_error"]
    assert isinstance(csharp_err, str)
    assert "\r" not in csharp_err
    assert "\n" not in csharp_err
    assert len(csharp_err) <= 240
    assert "-32603" in csharp_err
    assert (
        "System.InvalidOperationException: No instances of MSBuild could be detected." in csharp_err
    )
    assert payload["lsp_providers"]["csharp"]["last_error"] == csharp_err


def test_normalize_lsp_last_error_bounds_deep_nesting_and_large_strings() -> None:
    from unittest.mock import patch

    deeply_nested = '{"a":' * 1200 + "1" + "}" * 1200
    result = doctor_payload._normalize_lsp_last_error(deeply_nested)
    assert isinstance(result, str)
    assert len(result) <= 240
    assert "\n" not in result

    # Compact <=4096-char payload with 17 nested tuple/dict levels must bypass literal_eval
    nested_tuples = "{'message': " + ("(" * 17) + "'boom'" + (")" * 17) + "}"
    assert len(nested_tuples) <= 4096
    assert not doctor_payload._within_lsp_error_nesting_limit(nested_tuples)

    with patch.object(
        doctor_payload.ast,
        "literal_eval",
        side_effect=AssertionError("ast.literal_eval should not be called past nesting limit"),
    ):
        tuple_result = doctor_payload._normalize_lsp_last_error(nested_tuples)
    assert isinstance(tuple_result, str)
    assert len(tuple_result) <= 240

    huge_flat = "{" + '"k":"' + ("x" * 20000) + '"}'
    flat_result = doctor_payload._normalize_lsp_last_error(huge_flat)
    assert isinstance(flat_result, str)
    assert len(flat_result) <= 240
    assert flat_result.endswith("...")


def test_doctor_stale_managed_bridges_detects_stale_secondary_tg_exe(
    tmp_path: Path, monkeypatch
) -> None:
    import tensor_grep.cli.main as cli_main

    _ = cli_main
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    managed_frontdoor = str(fake_home / ".tensor-grep" / "bin" / "tg.exe")
    local_bin_dir = fake_home / ".local" / "bin"
    local_bin_dir.mkdir(parents=True)
    local_bin_cmd = str(local_bin_dir / "tg.cmd")
    local_bin_exe_path = local_bin_dir / "tg.exe"
    local_bin_exe_path.write_bytes(b"")
    Path(f"{local_bin_exe_path}.tensor-grep-bridge").write_text(
        "tensor-grep managed tg.exe bridge\n", encoding="utf-8"
    )
    local_bin_exe = str(local_bin_exe_path)

    user_bin_dir = fake_home / "bin"
    user_bin_dir.mkdir(parents=True)
    user_bin_exe_path = user_bin_dir / "tg.exe"
    user_bin_exe_path.write_bytes(b"")
    Path(f"{user_bin_exe_path}.tensor-grep-bridge").write_text(
        "tensor-grep managed tg.exe bridge\n", encoding="utf-8"
    )
    user_bin_exe = str(user_bin_exe_path)
    other_tool_exe = str(tmp_path / "OtherTool" / "tg.exe")
    unmanaged_tg_exe = str(tmp_path / "CustomInstall" / "bin" / "tg.exe")

    candidates = [
        {"path": managed_frontdoor, "version": "tg 2.1.6"},
        {"path": local_bin_cmd, "version": "tg 2.1.6"},
        {"path": local_bin_exe, "version": "tg 2.1.5"},
        {"path": user_bin_exe, "version": "tg 2.1.5"},
        {"path": other_tool_exe, "version": "other-tool 0.9.0"},
        {"path": unmanaged_tg_exe, "version": "tg 2.1.5"},
    ]

    stale = doctor_payload._doctor_stale_managed_bridges(candidates, installed_version="2.1.6")
    assert stale == [
        {
            "path": local_bin_exe,
            "version": "tg 2.1.5",
            "expected_version": "2.1.6",
            "kind": "native-exe",
        },
        {
            "path": user_bin_exe,
            "version": "tg 2.1.5",
            "expected_version": "2.1.6",
            "kind": "native-exe",
        },
    ]

    clean_candidates = [
        {"path": managed_frontdoor, "version": "tg 2.1.6"},
        {"path": local_bin_exe, "version": "tg 2.1.6"},
        {"path": user_bin_exe, "version": "tg 2.1.6"},
    ]
    assert (
        doctor_payload._doctor_stale_managed_bridges(clean_candidates, installed_version="2.1.6")
        == []
    )

    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: None)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_installed_version", lambda: "2.1.6")
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_binary_version", lambda _b: None)
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_skipped_native_tg_binaries", lambda _v, _b: []
    )
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_core_extension_available", lambda: False)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_path_tg_candidates", lambda: candidates)
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_tg_candidates", lambda: candidates
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_python_subprocess_path_tg_candidate",
        lambda: candidates[0],
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_session_daemon_status", lambda _p: {"running": False}
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_ast_grep_status", lambda: {"available": False}
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_gpu_search_runtime_probe",
        lambda _b: {"status": "not_run"},
    )

    payload = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert payload["shadow_launchers"] == []
    assert payload["stale_managed_bridges"] == stale

    rendered = doctor_payload._render_doctor_payload(payload)
    assert "stale_managed_bridges:" in rendered
    assert f"{local_bin_exe} version=tg 2.1.5 expected=2.1.6" in rendered


def test_doctor_stale_managed_bridges_ignores_unmanaged_path_and_flags_prerelease_drift(
    tmp_path: Path, monkeypatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    unmanaged_dir = tmp_path / "custom" / "bin"
    unmanaged_dir.mkdir(parents=True)
    unmanaged_exe = unmanaged_dir / "tg.exe"
    unmanaged_exe.write_bytes(b"")

    unmarked_local_bin = fake_home / ".local" / "bin"
    unmarked_local_bin.mkdir(parents=True)
    unmarked_foreign_exe = unmarked_local_bin / "tg.exe"
    unmarked_foreign_exe.write_bytes(b"")

    prerelease_dir = fake_home / "bin"
    prerelease_dir.mkdir(parents=True)
    prerelease_exe = prerelease_dir / "tg.exe"
    prerelease_exe.write_bytes(b"")
    Path(f"{prerelease_exe}.tensor-grep-bridge").write_text(
        "tensor-grep managed tg.exe bridge\n", encoding="utf-8"
    )
    candidates = [
        {"path": str(unmanaged_exe), "version": "tg 2.1.4"},
        {"path": str(unmarked_foreign_exe), "version": "tg 0.9.0"},
        {"path": str(prerelease_exe), "version": "tg 2.1.6rc1"},
    ]

    stale = doctor_payload._doctor_stale_managed_bridges(candidates, installed_version="2.1.6")
    assert stale == [
        {
            "path": str(prerelease_exe),
            "version": "tg 2.1.6rc1",
            "expected_version": "2.1.6",
            "kind": "native-exe",
        }
    ]
    assert (
        doctor_payload._doctor_stale_managed_bridges(
            [{"path": str(prerelease_exe), "version": "tg 2.1.6rc1"}],
            installed_version="2.1.6rc1",
        )
        == []
    )


def test_doctor_resident_worker_status_parses_json_endpoint_and_hides_private_fields(
    tmp_path: Path,
) -> None:
    import json
    import socket

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    port_file = ast_dir / "worker_port.txt"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        actual_port = srv.getsockname()[1]
        port_file.write_text(
            json.dumps({
                "port": actual_port,
                "token": "supersecret-token-value",
                "pid": 12345,
                "repo_root": "/tmp/x",
            }),
            encoding="utf-8",
        )

        status = doctor_report._doctor_resident_worker_status(str(tmp_path))

    assert status == {"port_file_exists": True, "port": actual_port, "responding": True}
    serialized = json.dumps(status)
    for forbidden in ("supersecret-token-value", "token", "pid", "repo_root"):
        assert forbidden not in serialized


def test_doctor_resident_worker_status_keeps_legacy_integer_port_compat(
    tmp_path: Path,
) -> None:
    import socket

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    port_file = ast_dir / "worker_port.txt"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        actual_port = srv.getsockname()[1]
        port_file.write_text(f"{actual_port}\n", encoding="utf-8")

        status = doctor_report._doctor_resident_worker_status(str(tmp_path))

    assert status == {"port_file_exists": True, "port": actual_port, "responding": True}


def test_doctor_resident_worker_status_rejects_invalid_port_bool_oversized_and_non_integer(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    import socket

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    port_file = ast_dir / "worker_port.txt"

    socket_calls: list[tuple[tuple, dict]] = []

    def _forbid_socket(*args, **kwargs):
        socket_calls.append((args, kwargs))
        raise RuntimeError("socket.socket should not be called for invalid port files")

    monkeypatch.setattr(socket, "socket", _forbid_socket)

    invalid_payloads = [
        json.dumps({"port": True}),
        json.dumps({"port": 0}),
        json.dumps({"port": 70000}),
        json.dumps({"port": "8080"}),
        "0\n",
        "70000\n",
        "1_000\n",
        json.dumps({"port": 8080, "pad": "x" * 4100}),
    ]
    for raw in invalid_payloads:
        port_file.write_text(raw, encoding="utf-8")
        status = doctor_report._doctor_resident_worker_status(str(tmp_path))
        assert status == {"port_file_exists": True, "port": None, "responding": False}
        assert socket_calls == []


def test_doctor_resident_worker_status_rejects_symlink_port_file(
    tmp_path: Path,
) -> None:
    import json
    import os
    import socket

    import pytest

    repo_root = tmp_path / "repo"
    ast_dir = repo_root / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    outside = tmp_path / "outside_port.txt"
    port_file = ast_dir / "worker_port.txt"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        actual_port = srv.getsockname()[1]
        outside.write_text(json.dumps({"port": actual_port}), encoding="utf-8")
        try:
            os.symlink(outside, port_file)
        except OSError as exc:
            pytest.skip(f"symlink creation unavailable on this host: {exc}")

        status = doctor_report._doctor_resident_worker_status(str(repo_root))

    assert status == {"port_file_exists": True, "port": None, "responding": False}


def test_read_resident_worker_port_uses_read_confined_4096_limit(
    tmp_path: Path, monkeypatch
) -> None:
    import json

    from tensor_grep.cli import doctor_ast
    from tensor_grep.io import confined

    repo_root = tmp_path / "repo"
    ast_dir = repo_root / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    port_file = ast_dir / "worker_port.txt"
    port_file.write_text(json.dumps({"port": 9123}), encoding="utf-8")

    calls: list[tuple[Path, Path, int]] = []
    real_read_confined = confined.read_confined

    def _spy_read_confined(root: Path, path: Path, limit: int, **kwargs):
        calls.append((root, path, limit))
        return real_read_confined(root, path, limit, **kwargs)

    monkeypatch.setattr(confined, "read_confined", _spy_read_confined)

    assert doctor_ast.read_resident_worker_port(repo_root, port_file) == 9123
    assert calls == [(repo_root, port_file, 4096)]

    def _refuse_confined(_root: Path, _path: Path, _limit: int, **_kwargs):
        raise OSError("confined path refuses linked leaf")

    monkeypatch.setattr(confined, "read_confined", _refuse_confined)
    status = doctor_report._doctor_resident_worker_status(str(repo_root))
    assert status == {"port_file_exists": True, "port": None, "responding": False}


_TEST_AST_MAC_KEY = b"doctor-test-rust-domain-mac-key1"


def _build_authenticated_v4_cache_payload(
    *,
    config_path: Path,
    config_bytes: bytes,
    rule_dirs: list[str] | None = None,
    test_dirs: list[str] | None = None,
    language: str = "python",
    rule_files: dict[str, int] | None = None,
    test_files: dict[str, int] | None = None,
    tree_dirs: dict[str, int] | None = None,
    rule_file_sha256: dict[str, str] | None = None,
    test_file_sha256: dict[str, str] | None = None,
    mac_key: bytes = _TEST_AST_MAC_KEY,
    sign: bool = True,
    overrides: dict[str, object] | None = None,
) -> dict[str, object]:
    import hashlib
    import hmac
    import json

    from tensor_grep.cli import ast_workflows, doctor_ast

    payload: dict[str, object] = {
        "cache_schema_version": ast_workflows._PROJECT_DATA_CACHE_SCHEMA_VERSION,
        "config_path": doctor_ast.clean_windows_extended_path(
            str(config_path.resolve(strict=False))
        ),
        "config_sha256": hashlib.sha256(config_bytes).hexdigest(),
        "project_cfg": {
            "ruleDirs": rule_dirs if rule_dirs is not None else ["rules"],
            "testDirs": test_dirs if test_dirs is not None else ["tests"],
            "language": language,
        },
        "rule_specs": [],
        "candidate_files": [],
        "test_data": [],
        "orchestration_hints": {},
        "validation_metadata": {
            "rule_files": rule_files if rule_files is not None else {},
            "test_files": test_files if test_files is not None else {},
            "tree_dirs": tree_dirs if tree_dirs is not None else {},
            "rule_file_sha256": rule_file_sha256 if rule_file_sha256 is not None else {},
            "test_file_sha256": test_file_sha256 if test_file_sha256 is not None else {},
        },
    }
    if overrides:
        payload.update(overrides)
    if sign:
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        payload["cache_mac_hex"] = hmac.new(mac_key, canonical, hashlib.sha256).hexdigest()
    return payload


def _canonical_custom_cache_name(config_path: Path) -> str:
    import hashlib

    resolved = str(config_path.resolve(strict=False))
    if resolved[:8].lower() == "\\\\?\\unc\\":
        resolved = "\\\\" + resolved[8:]
    elif resolved.startswith("\\\\?\\") and len(resolved) >= 7 and resolved[5:7] in {":\\", ":/"}:
        resolved = resolved[4:]
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return f"project_data_v6_{digest}.json"


def test_doctor_ast_cache_status_inspects_custom_config_hashed_cache(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    sgconfig = tmp_path / "sgconfig.yml"
    sgconfig.write_text("language: python\n", encoding="utf-8")
    custom_yml = tmp_path / "custom.yml"
    custom_bytes = b"language: python\nruleDirs:\n  - rules\n"
    custom_yml.write_bytes(custom_bytes)

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    cache_file = ast_dir / _canonical_custom_cache_name(custom_yml)
    cache_file.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=custom_yml,
                config_bytes=custom_bytes,
                rule_dirs=["rules"],
                test_dirs=["tests"],
            )
        ),
        encoding="utf-8",
    )
    cache_mtime = cache_file.stat().st_mtime
    os.utime(custom_yml, (cache_mtime - 10, cache_mtime - 10))

    result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(custom_yml))
    assert result["exists"] is True
    assert result["stale"] is False
    assert "stale_check_error" not in result


def test_doctor_ast_cache_status_isolates_custom_and_default_configs(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    default_rules_dir = tmp_path / "rules_default"
    default_rules_dir.mkdir()
    default_rule = default_rules_dir / "default.yml"
    default_rule_bytes = b"id: default-rule\nlanguage: python\nrule:\n  pattern: foo()\n"
    default_rule.write_bytes(default_rule_bytes)

    custom_rules_dir = tmp_path / "rules_custom"
    custom_rules_dir.mkdir()
    custom_rule = custom_rules_dir / "custom_rule.yml"
    custom_rule_bytes = b"id: custom-rule\nlanguage: python\nrule:\n  pattern: bar()\n"
    custom_rule.write_bytes(custom_rule_bytes)

    sgconfig = tmp_path / "sgconfig.yml"
    sg_bytes = b"language: python\nruleDirs:\n  - rules_default\n"
    sgconfig.write_bytes(sg_bytes)
    custom_yml = tmp_path / "custom.yml"
    custom_bytes = b"language: python\nruleDirs:\n  - rules_custom\n"
    custom_yml.write_bytes(custom_bytes)

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)

    default_cache = ast_dir / "project_data_v6.json"
    default_cache.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=sgconfig,
                config_bytes=sg_bytes,
                rule_dirs=["rules_default"],
                test_dirs=["tests"],
                rule_files={"rules_default/default.yml": default_rule.stat().st_mtime_ns},
                rule_file_sha256={
                    "rules_default/default.yml": hashlib.sha256(default_rule_bytes).hexdigest()
                },
            )
        ),
        encoding="utf-8",
    )

    custom_cache = ast_dir / _canonical_custom_cache_name(custom_yml)
    custom_cache.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=custom_yml,
                config_bytes=custom_bytes,
                rule_dirs=["rules_custom"],
                test_dirs=["tests"],
                rule_files={"rules_custom/custom_rule.yml": custom_rule.stat().st_mtime_ns},
                rule_file_sha256={"rules_custom/custom_rule.yml": "0" * 64},
            )
        ),
        encoding="utf-8",
    )

    default_mtime = default_cache.stat().st_mtime
    custom_mtime = custom_cache.stat().st_mtime
    os.utime(sgconfig, (default_mtime - 10, default_mtime - 10))
    os.utime(custom_yml, (custom_mtime - 10, custom_mtime - 10))

    default_result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))
    custom_result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(custom_yml))
    assert default_result["exists"] is True
    assert default_result["stale"] is False
    assert custom_result["exists"] is True
    assert custom_result["stale"] is True

    # Also verify backdated rule mtime_ns is caught via `!=` on the custom config.
    custom_cache.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=custom_yml,
                config_bytes=custom_bytes,
                rule_dirs=["rules_custom"],
                test_dirs=["tests"],
                rule_files={
                    "rules_custom/custom_rule.yml": custom_rule.stat().st_mtime_ns + 1_000_000_000
                },
                rule_file_sha256={
                    "rules_custom/custom_rule.yml": hashlib.sha256(custom_rule_bytes).hexdigest()
                },
            )
        ),
        encoding="utf-8",
    )
    os.utime(custom_yml, (custom_cache.stat().st_mtime - 10, custom_cache.stat().st_mtime - 10))
    backdated_result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(custom_yml))
    assert backdated_result["exists"] is True
    assert backdated_result["stale"] is True


def test_doctor_ast_cache_status_windows_extended_path_normalization(tmp_path: Path) -> None:
    import hashlib
    import os

    from tensor_grep.cli import doctor_ast

    cases = [
        (r"\\?\C:\repo\custom.yml", r"C:\repo\custom.yml"),
        (r"\\?\UNC\server\share\custom.yml", r"\\server\share\custom.yml"),
        (r"\\?\unc\server\share\custom.yml", r"\\server\share\custom.yml"),
        (r"\\?\GLOBALROOT\Device\Harddisk0", r"\\?\GLOBALROOT\Device\Harddisk0"),
        (r"\\?\/tmp/demo/custom.yml", r"\\?\/tmp/demo/custom.yml"),
    ]
    for raw, expected in cases:
        assert doctor_ast.clean_windows_extended_path(raw) == expected

    if os.name == "nt":
        for raw, cleaned in cases[:4]:
            expected_digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
            assert doctor_ast.ast_cache_filename(raw) == f"project_data_v6_{expected_digest}.json"
        assert doctor_ast.ast_cache_filename(r"\\?\C:\repo\sgconfig.yml") == "project_data_v6.json"
        assert (
            doctor_ast.ast_cache_filename(r"\\?\UNC\server\share\sgconfig.yml")
            == "project_data_v6.json"
        )

    assert doctor_ast.ast_cache_filename("sgconfig.yml", root=tmp_path) == "project_data_v6.json"
    custom_resolved = doctor_ast.clean_windows_extended_path(
        str((tmp_path / "custom.yml").resolve(strict=False))
    )
    custom_digest = hashlib.sha256(custom_resolved.encode("utf-8")).hexdigest()[:16]
    assert (
        doctor_ast.ast_cache_filename("custom.yml", root=tmp_path)
        == f"project_data_v6_{custom_digest}.json"
    )


def test_doctor_ast_cache_status_flags_v3_legacy_schema_as_stale(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    sgconfig = tmp_path / "sgconfig.yml"
    sg_bytes = b"language: python\n"
    sgconfig.write_bytes(sg_bytes)
    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    cache_file = ast_dir / "project_data_v6.json"

    cache_file.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=sgconfig,
                config_bytes=sg_bytes,
                overrides={"cache_schema_version": 3},
            )
        ),
        encoding="utf-8",
    )
    os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
    legacy_result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))
    assert legacy_result["exists"] is True
    assert legacy_result["stale"] is True

    cache_file.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=sgconfig,
                config_bytes=sg_bytes,
            )
        ),
        encoding="utf-8",
    )
    os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
    current_result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))
    assert current_result["exists"] is True
    assert current_result["stale"] is False


def test_doctor_ast_cache_status_flags_config_sha256_mismatch_and_backdated_rule_mtime(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule_file = rules_dir / "r1.yml"
    rule_bytes = b"id: r1\nlanguage: python\nrule:\n  pattern: x\n"
    rule_file.write_bytes(rule_bytes)

    sgconfig = tmp_path / "sgconfig.yml"
    sg_bytes = b"language: python\nruleDirs:\n  - rules\n"
    sgconfig.write_bytes(sg_bytes)

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    cache_file = ast_dir / "project_data_v6.json"

    # Case 1: matching mtime with changed config_sha256 -> stale is True.
    cache_file.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=sgconfig,
                config_bytes=sg_bytes,
                overrides={"config_sha256": "f" * 64},
            )
        ),
        encoding="utf-8",
    )
    os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
    sha_mismatch = doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))
    assert sha_mismatch["exists"] is True
    assert sha_mismatch["stale"] is True

    # Case 2: matching config_sha256, backdated rule mtime (actual < recorded) -> stale is True.
    actual_rule_mtime_ns = rule_file.stat().st_mtime_ns
    cache_file.write_text(
        json.dumps(
            _build_authenticated_v4_cache_payload(
                config_path=sgconfig,
                config_bytes=sg_bytes,
                rule_files={"rules/r1.yml": actual_rule_mtime_ns + 5_000_000_000},
                rule_file_sha256={"rules/r1.yml": hashlib.sha256(rule_bytes).hexdigest()},
            )
        ),
        encoding="utf-8",
    )
    os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
    backdated = doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))
    assert backdated["exists"] is True
    assert backdated["stale"] is True


def test_doctor_ast_cache_status_rejects_unauthenticated_incomplete_or_drifted_caches(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule_file = rules_dir / "r1.yml"
    rule_bytes = b"id: r1\nlanguage: python\nrule:\n  pattern: x\n"
    rule_file.write_bytes(rule_bytes)

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "t1.yml"
    test_bytes = b"id: r1\nvalid:\n  - x\n"
    test_file.write_bytes(test_bytes)

    sgconfig = tmp_path / "sgconfig.yml"
    sg_bytes = b"language: python\nruleDirs:\n  - rules\ntestDirs:\n  - tests\n"
    sgconfig.write_bytes(sg_bytes)

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    cache_file = ast_dir / "project_data_v6.json"

    def _base_valid() -> dict[str, object]:
        return _build_authenticated_v4_cache_payload(
            config_path=sgconfig,
            config_bytes=sg_bytes,
            rule_files={"rules/r1.yml": rule_file.stat().st_mtime_ns},
            test_files={"tests/t1.yml": test_file.stat().st_mtime_ns},
            rule_file_sha256={"rules/r1.yml": hashlib.sha256(rule_bytes).hexdigest()},
            test_file_sha256={"tests/t1.yml": hashlib.sha256(test_bytes).hexdigest()},
        )

    def _write_and_check(payload: dict[str, object]) -> dict[str, object]:
        cache_file.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
        return doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))

    # Positive control: genuinely authenticated, complete v4 cache is fresh.
    fresh = _write_and_check(_base_valid())
    assert fresh["exists"] is True
    assert fresh["stale"] is False

    # Missing HMAC
    no_mac = _base_valid()
    no_mac.pop("cache_mac_hex", None)
    assert _write_and_check(no_mac)["stale"] is True

    # Wrong HMAC
    wrong_mac = _base_valid()
    wrong_mac["cache_mac_hex"] = "0" * 64
    assert _write_and_check(wrong_mac)["stale"] is True

    # Missing top-level required fields (re-signed so each field gate is tested directly)
    import hmac

    for missing_key in ("cache_schema_version", "config_path", "config_sha256", "project_cfg"):
        broken_clean = {
            k: v for k, v in _base_valid().items() if k not in {"cache_mac_hex", missing_key}
        }
        canonical = json.dumps(
            broken_clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        broken_clean["cache_mac_hex"] = hmac.new(
            _TEST_AST_MAC_KEY, canonical, hashlib.sha256
        ).hexdigest()
        assert _write_and_check(broken_clean)["stale"] is True, (
            f"missing {missing_key} must be stale"
        )

    # Missing required validation_metadata subfields (rule_file_sha256 / test_file_sha256)
    for missing_meta in ("rule_file_sha256", "test_file_sha256"):
        broken_meta_payload = _base_valid()
        broken_meta_payload.pop("cache_mac_hex", None)
        meta = dict(broken_meta_payload["validation_metadata"])  # type: ignore[arg-type]
        meta.pop(missing_meta, None)
        broken_meta_payload["validation_metadata"] = meta
        canonical = json.dumps(
            broken_meta_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        broken_meta_payload["cache_mac_hex"] = hmac.new(
            _TEST_AST_MAC_KEY, canonical, hashlib.sha256
        ).hexdigest()
        assert _write_and_check(broken_meta_payload)["stale"] is True, (
            f"missing validation_metadata.{missing_meta} must be stale"
        )

    # Newly added untracked rule file on disk must flag stale=True
    _write_and_check(_base_valid())
    (rules_dir / "r2.yml").write_bytes(b"id: r2\nlanguage: python\nrule:\n  pattern: y\n")
    os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
    untracked_result = doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))
    assert untracked_result["exists"] is True
    assert untracked_result["stale"] is True


def test_doctor_ast_cache_status_flags_missing_or_unconfined_project_data_sections(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import hmac
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule_file = rules_dir / "r1.yml"
    rule_bytes = b"id: r1\nlanguage: python\nrule:\n  pattern: x\n"
    rule_file.write_bytes(rule_bytes)

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "t1.yml"
    test_bytes = b"id: r1\nvalid:\n  - x\n"
    test_file.write_bytes(test_bytes)

    sgconfig = tmp_path / "sgconfig.yml"
    sg_bytes = b"language: python\nruleDirs:\n  - rules\ntestDirs:\n  - tests\n"
    sgconfig.write_bytes(sg_bytes)

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    cache_file = ast_dir / "project_data_v6.json"

    def _sign_and_check(payload: dict[str, object]) -> dict[str, object]:
        unsigned = {k: v for k, v in payload.items() if k != "cache_mac_hex"}
        canonical = json.dumps(
            unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        signed = dict(unsigned)
        signed["cache_mac_hex"] = hmac.new(_TEST_AST_MAC_KEY, canonical, hashlib.sha256).hexdigest()
        cache_file.write_text(json.dumps(signed), encoding="utf-8")
        os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
        return doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))

    def _complete_valid() -> dict[str, object]:
        return _build_authenticated_v4_cache_payload(
            config_path=sgconfig,
            config_bytes=sg_bytes,
            rule_files={"rules/r1.yml": rule_file.stat().st_mtime_ns},
            test_files={"tests/t1.yml": test_file.stat().st_mtime_ns},
            rule_file_sha256={"rules/r1.yml": hashlib.sha256(rule_bytes).hexdigest()},
            test_file_sha256={"tests/t1.yml": hashlib.sha256(test_bytes).hexdigest()},
            overrides={
                "rule_specs": [
                    {
                        "id": "r1",
                        "pattern": "x",
                        "patterns": [],
                        "severity": "warning",
                        "message": "",
                        "language": "python",
                    }
                ],
                "candidate_files": ["src/app.py"],
                "test_data": [{"file": "tests/t1.yml", "id": "r1"}],
                "orchestration_hints": {"language": "python"},
            },
        )

    fresh = _sign_and_check(_complete_valid())
    assert fresh["exists"] is True
    assert fresh["stale"] is False

    for missing_section in ("rule_specs", "candidate_files", "test_data", "orchestration_hints"):
        broken = _complete_valid()
        broken.pop(missing_section, None)
        res = _sign_and_check(broken)
        assert res["exists"] is True
        assert res["stale"] is True, f"omitting {missing_section} must be stale"

    invalid_typed_cases: list[tuple[str, object]] = [
        ("rule_specs", {}),
        ("rule_specs", ["not-a-dict"]),
        ("rule_specs", [{"id": 123, "language": "python"}]),
        ("rule_specs", [{"id": "r1", "language": 456}]),
        ("candidate_files", "src/app.py"),
        ("candidate_files", [123]),
        ("test_data", {}),
        ("test_data", ["not-a-dict"]),
        ("orchestration_hints", []),
    ]
    for field_name, bad_val in invalid_typed_cases:
        broken = _complete_valid()
        broken[field_name] = bad_val
        res = _sign_and_check(broken)
        assert res["exists"] is True
        assert res["stale"] is True, f"invalid {field_name}={bad_val!r} must be stale"

    unconfined_candidate = _complete_valid()
    unconfined_candidate["candidate_files"] = ["../outside.py"]
    res_cand = _sign_and_check(unconfined_candidate)
    assert res_cand["exists"] is True
    assert res_cand["stale"] is True

    unconfined_test = _complete_valid()
    unconfined_test["test_data"] = [{"file": "../outside.yml"}]
    res_test = _sign_and_check(unconfined_test)
    assert res_test["exists"] is True
    assert res_test["stale"] is True


def test_doctor_ast_cache_status_flags_invalid_rule_spec_and_backend_hints(
    tmp_path: Path, monkeypatch
) -> None:
    import hashlib
    import hmac
    import json
    import os

    monkeypatch.setattr(
        "tensor_grep.cli.symbols_cache_auth.load_rust_domain_mac_key",
        lambda _root, _domain: _TEST_AST_MAC_KEY,
    )

    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    rule_file = rules_dir / "r1.yml"
    rule_bytes = b"id: r1\nlanguage: python\nrule:\n  pattern: x\n"
    rule_file.write_bytes(rule_bytes)

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_file = tests_dir / "t1.yml"
    test_bytes = b"id: r1\nvalid:\n  - x\n"
    test_file.write_bytes(test_bytes)

    sgconfig = tmp_path / "sgconfig.yml"
    sg_bytes = b"language: python\nruleDirs:\n  - rules\ntestDirs:\n  - tests\n"
    sgconfig.write_bytes(sg_bytes)

    ast_dir = tmp_path / ".tg_cache" / "ast"
    ast_dir.mkdir(parents=True)
    cache_file = ast_dir / "project_data_v6.json"

    def _sign_and_check(overrides: dict[str, object]) -> dict[str, object]:
        payload = _build_authenticated_v4_cache_payload(
            config_path=sgconfig,
            config_bytes=sg_bytes,
            rule_files={"rules/r1.yml": rule_file.stat().st_mtime_ns},
            test_files={"tests/t1.yml": test_file.stat().st_mtime_ns},
            rule_file_sha256={"rules/r1.yml": hashlib.sha256(rule_bytes).hexdigest()},
            test_file_sha256={"tests/t1.yml": hashlib.sha256(test_bytes).hexdigest()},
            sign=False,
            overrides=overrides,
        )
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        payload["cache_mac_hex"] = hmac.new(
            _TEST_AST_MAC_KEY, canonical, hashlib.sha256
        ).hexdigest()
        cache_file.write_text(json.dumps(payload), encoding="utf-8")
        os.utime(sgconfig, (cache_file.stat().st_mtime - 10, cache_file.stat().st_mtime - 10))
        return doctor_report._doctor_ast_cache_status(str(tmp_path), str(sgconfig))

    valid_res = _sign_and_check({
        "rule_specs": [
            {
                "id": "r1",
                "pattern": "x",
                "patterns": ["x", "y"],
                "severity": "warning",
                "message": "found x",
                "language": "python",
            }
        ],
        "orchestration_hints": {"backend_hints": {"r1": "AstBackend"}},
    })
    assert valid_res["exists"] is True
    assert valid_res["stale"] is False

    invalid_cases: list[tuple[str, dict[str, object]]] = [
        ("missing pattern", {"rule_specs": [{"id": "r1", "language": "python"}]}),
        (
            "non-str patterns element",
            {"rule_specs": [{"id": "r1", "language": "python", "pattern": "x", "patterns": [123]}]},
        ),
        (
            "non-str severity",
            {"rule_specs": [{"id": "r1", "language": "python", "pattern": "x", "severity": 1}]},
        ),
        (
            "non-str message",
            {"rule_specs": [{"id": "r1", "language": "python", "pattern": "x", "message": 1}]},
        ),
        ("non-dict backend_hints", {"orchestration_hints": {"backend_hints": []}}),
        ("non-str backend_hints value", {"orchestration_hints": {"backend_hints": {"r1": 123}}}),
    ]
    for label, overrides in invalid_cases:
        res = _sign_and_check(overrides)
        assert res["exists"] is True
        assert res["stale"] is True, f"{label} must be stale"
