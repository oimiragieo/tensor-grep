from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import lsp_external_provider as external_provider
from tensor_grep.cli import lsp_provider_setup as provider_setup
from tensor_grep.cli import rustup_proxy
from tensor_grep.cli.navigation import lsp_hints


def _forbid_subprocesses(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("zero-subprocess rustup inspection must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if provider_setup.is_windows() else stem


def _workspace(tmp_path: Path) -> Path:
    """The inspected repository: a sibling of the stand-in installs, never their parent."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return workspace


def _make_executable(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    if not provider_setup.is_windows():
        path.chmod(0o755)
    return path


def _setup_rustup_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    hardlink: bool = False,
    toolchain: str = "stable-x86_64-pc-windows-msvc",
    with_component: bool = False,
    rustup_bytes: bytes = b"RUSTUP-PROXY-PAYLOAD-" * 128,
    proxy_bytes: bytes | None = None,
    extra_path: list[Path] | None = None,
) -> tuple[Path, Path, Path]:
    from tensor_grep.cli import rustup_proxy

    # Tests running in parallel change the folders above tmp_path, which would empty the cache.
    watch, own = rustup_proxy._workspace_toolchain_watch_entries, tmp_path.resolve()

    def watch_own_folders(workspace_root: Path | None) -> tuple[list[Any], list[Any]]:
        files, dirs = watch(workspace_root)
        return files, [entry for entry in dirs if Path(entry[0]).is_relative_to(own)]

    monkeypatch.setattr(rustup_proxy, "_workspace_toolchain_watch_entries", watch_own_folders)

    cargo_home = tmp_path / "cargo"
    cargo_bin = cargo_home / "bin"
    rustup_home = tmp_path / "rustup"
    tc_dir = rustup_home / "toolchains" / toolchain
    (tc_dir / "bin").mkdir(parents=True, exist_ok=True)

    rustup_bin = _make_executable(cargo_bin / _exe_name("rustup"), rustup_bytes)
    ra_proxy = cargo_bin / _exe_name("rust-analyzer")
    if hardlink:
        os.link(rustup_bin, ra_proxy)
    else:
        _make_executable(ra_proxy, rustup_bytes if proxy_bytes is None else proxy_bytes)

    if with_component:
        _make_executable(tc_dir / "bin" / _exe_name("rust-analyzer"), b"REAL-RA-BINARY")

    (rustup_home / "settings.toml").write_text(
        f'default_toolchain = "{toolchain}"\n',
        encoding="utf-8",
    )

    managed_root = tmp_path / "empty_managed"
    managed_root.mkdir(exist_ok=True)
    path_entries = [str(cargo_bin), *(str(p) for p in (extra_path or []))]
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))
    monkeypatch.setenv("RUSTUP_HOME", str(rustup_home))
    monkeypatch.setenv("TG_MANAGED_LSP_ROOT", str(managed_root))
    monkeypatch.setenv("PATH", os.pathsep.join(path_entries))
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    return cargo_bin, rustup_home, ra_proxy


@pytest.mark.parametrize("hardlink", [False, True])
def test_broken_rustup_proxy_detected_without_subprocesses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hardlink: bool,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _setup_rustup_env(monkeypatch, tmp_path, hardlink=hardlink, with_component=False)
    monkeypatch.chdir(_workspace(tmp_path))

    inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert inspection["available"] is False
    assert inspection["command"] is None
    assert inspection["command_source"] == "rustup_proxy_missing_component"
    assert "rustup component add rust-analyzer" in str(inspection["remediation"])

    assert provider_setup.path_provider_command("rust") is None

    resolved = lsp_hints.resolve_lsp_command("rust")
    assert resolved["available"] is False
    assert resolved["command"] is None
    assert resolved["command_source"] == "rustup_proxy_missing_component"

    hint = lsp_hints.build_missing_lsp_hint(["rust"])
    assert hint == (
        "Optional rust LSP not installed (rustup proxy lacks 'rust-analyzer' component; "
        "using tree-sitter fallback). Run 'rustup component add rust-analyzer' or "
        "'tg lsp-setup --include-toolchain-providers', or verify with 'tg doctor --with-lsp'."
    )


def test_install_managed_lsp_providers_reports_broken_rustup_proxy_in_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(_workspace(tmp_path))
    monkeypatch.setattr(provider_setup, "_ensure_node_packages", lambda _root: None)

    managed_root = tmp_path / "managed_out"
    payload = provider_setup.install_managed_lsp_providers(
        python_executable=sys.executable,
        managed_root=managed_root,
        include_toolchain_providers=False,
    )

    rust_entry = payload["providers"]["rust"]
    assert rust_entry["available"] is False
    assert rust_entry["command"] is None
    assert rust_entry["command_source"] == "rustup_proxy_missing_component"
    assert "rustup component add rust-analyzer" in rust_entry["remediation"]
    assert "rust" in payload["summary"]["missing_languages"]
    assert "rust" in payload["summary"]["toolchain_opt_in_languages"]


def test_rustup_proxy_with_component_installed_resolves_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=True)
    monkeypatch.chdir(_workspace(tmp_path))

    inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert inspection["available"] is True
    assert inspection["command"] is not None
    assert os.path.normcase(inspection["command"][0]) == os.path.normcase(str(ra_proxy))
    assert inspection["command_source"] == "path"
    assert lsp_hints.build_missing_lsp_hint(["rust"]) is None


def test_rustup_toolchain_precedence_and_channel_prefix_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="stable-x86_64-pc-windows-msvc",
        with_component=False,
    )
    pinned_tc = rustup_home / "toolchains" / "1.96.0-x86_64-pc-windows-msvc"
    _make_executable(pinned_tc / "bin" / _exe_name("rust-analyzer"), b"PINNED-RA")

    ws = tmp_path / "repo" / "nested"
    ws.mkdir(parents=True)
    (tmp_path / "repo" / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "1.96.0"\n',
        encoding="utf-8",
    )

    # Channel "1.96.0" uniquely matches 1.96.0-x86_64-pc-windows-msvc which HAS rust-analyzer.
    inspection = provider_setup.inspect_provider_command("rust", workspace_root=ws)
    assert inspection["available"] is True
    assert inspection["command"] is not None
    assert os.path.normcase(inspection["command"][0]) == os.path.normcase(str(ra_proxy))

    # RUSTUP_TOOLCHAIN overrides rust-toolchain.toml back to stable (missing component).
    monkeypatch.setenv("RUSTUP_TOOLCHAIN", "stable")
    inspection_env = provider_setup.inspect_provider_command("rust", workspace_root=ws)
    assert inspection_env["available"] is False
    assert inspection_env["command_source"] == "rustup_proxy_missing_component"


def test_rustup_settings_overrides_longest_prefix_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="stable-x86_64-pc-windows-msvc",
        with_component=False,
    )
    nightly_tc = rustup_home / "toolchains" / "nightly-x86_64-pc-windows-msvc"
    _make_executable(nightly_tc / "bin" / _exe_name("rust-analyzer"), b"NIGHTLY-RA")

    parent_dir = tmp_path / "work"
    child_dir = parent_dir / "rust_proj"
    sibling_dir = parent_dir / "rust_proj_other"
    child_dir.mkdir(parents=True)
    sibling_dir.mkdir(parents=True)

    (rustup_home / "settings.toml").write_text(
        "\n".join([
            'default_toolchain = "stable-x86_64-pc-windows-msvc"',
            "[overrides]",
            f'"{parent_dir.as_posix()}" = "stable-x86_64-pc-windows-msvc"',
            f'"{child_dir.as_posix()}" = "nightly-x86_64-pc-windows-msvc"',
        ])
        + "\n",
        encoding="utf-8",
    )

    child_inspection = provider_setup.inspect_provider_command("rust", workspace_root=child_dir)
    assert child_inspection["available"] is True
    assert child_inspection["command"] is not None
    assert os.path.normcase(child_inspection["command"][0]) == os.path.normcase(str(ra_proxy))
    assert child_inspection["command_source"] == "path"
    assert child_inspection["remediation"] is None
    assert (
        provider_setup.inspect_provider_command("rust", workspace_root=sibling_dir)[
            "command_source"
        ]
        == "rustup_proxy_missing_component"
    )


def test_standalone_non_proxy_in_cargo_bin_resolves_available(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    head = b"A" * (64 * 1024)
    rustup_bytes = head + (b"B" * (64 * 1024)) + (b"C" * (64 * 1024))
    # Same size and matching first 64 KiB, but different trailing 64 KiB -> NOT a rustup proxy.
    standalone_bytes = head + (b"B" * (64 * 1024)) + (b"Z" * (64 * 1024))

    _, _, ra_bin = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        with_component=False,
        rustup_bytes=rustup_bytes,
        proxy_bytes=standalone_bytes,
    )
    monkeypatch.chdir(_workspace(tmp_path))

    inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert inspection["available"] is True
    assert inspection["command"] is not None
    assert os.path.normcase(inspection["command"][0]) == os.path.normcase(str(ra_bin))
    assert inspection["command_source"] == "path"


def test_broken_proxy_falls_back_to_alternate_path_rust_analyzer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    alt_dir = tmp_path / "external_bin"
    alt_bin = _make_executable(alt_dir / _exe_name("rust-analyzer"), b"ALT-STANDALONE-RA")
    _setup_rustup_env(monkeypatch, tmp_path, with_component=False, extra_path=[alt_dir])
    monkeypatch.chdir(_workspace(tmp_path))

    inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert inspection["available"] is True
    assert inspection["command"] is not None
    assert os.path.normcase(inspection["command"][0]) == os.path.normcase(str(alt_bin))
    assert inspection["command_source"] == "path"
    path_cmd = provider_setup.path_provider_command("rust")
    assert path_cmd is not None
    assert os.path.normcase(path_cmd[0]) == os.path.normcase(str(alt_bin))


def test_malformed_or_unmatched_rustup_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(_workspace(tmp_path))

    # 1. Malformed settings.toml -> fail-open (do not falsely reject).
    (rustup_home / "settings.toml").write_text("default_toolchain = [unclosed", encoding="utf-8")
    malformed_inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert malformed_inspection["available"] is True
    assert malformed_inspection["command"] is not None
    assert os.path.normcase(malformed_inspection["command"][0]) == os.path.normcase(str(ra_proxy))
    assert malformed_inspection["command_source"] == "path"
    assert malformed_inspection["remediation"] is None

    # 2. Valid settings pointing to custom/missing toolchain dir -> fail-open.
    (rustup_home / "settings.toml").write_text(
        'default_toolchain = "custom-local-tc"\n', encoding="utf-8"
    )
    assert (
        provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))[
            "available"
        ]
        is True
    )

    # 3. Malformed rust-toolchain.toml -> refused: rustup's parser may read what Python's cannot.
    (rustup_home / "settings.toml").write_text(
        'default_toolchain = "stable-x86_64-pc-windows-msvc"\n', encoding="utf-8"
    )
    (tmp_path / "rust-toolchain.toml").write_text("[[[broken", encoding="utf-8")
    assert (
        provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))[
            "available"
        ]
        is False
    )


def test_failed_lsp_startup_probe_preserves_stderr_tail_from_real_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = (
        "import sys; "
        "print('first probe failure line', file=sys.stderr, flush=True); "
        "print('second probe failure line', file=sys.stderr, flush=True); "
        "sys.exit(1)"
    )
    monkeypatch.setattr(
        external_provider,
        "_provider_command",
        lambda _language: [sys.executable, "-c", script],
    )

    status = external_provider.ExternalLSPProviderManager().provider_status(
        language="python",
        workspace_root=_workspace(tmp_path),
        verify_health=True,
        probe_timeout_seconds=5.0,
    )

    assert status["health_status"] == "unhealthy"
    assert status["lsp_proof"] is False
    assert status["stderr_tail"] == [
        "first probe failure line",
        "second probe failure line",
    ]


def test_nested_toml_arrays_recursion_error_does_not_raise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(_workspace(tmp_path))
    deep_toml = "a = " + ("[" * 1200) + "1" + ("]" * 1200) + "\n"

    (rustup_home / "settings.toml").write_text(deep_toml, encoding="utf-8")
    settings_inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert settings_inspection["available"] is True
    assert settings_inspection["command"] is not None
    assert os.path.normcase(settings_inspection["command"][0]) == os.path.normcase(str(ra_proxy))

    (rustup_home / "settings.toml").write_text(
        'default_toolchain = "stable-x86_64-pc-windows-msvc"\n', encoding="utf-8"
    )
    (tmp_path / "rust-toolchain.toml").write_text(deep_toml, encoding="utf-8")
    tc_inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert tc_inspection["available"] is False  # a toolchain file that cannot be parsed
    assert tc_inspection["command"] is None


def test_custom_toolchain_path_and_empty_legacy_file_do_not_fall_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _setup_rustup_env(monkeypatch, tmp_path, with_component=False)

    ws_custom = tmp_path / "custom_ws"
    ws_custom.mkdir()
    custom = tmp_path / "custom_toolchain"
    (custom / "bin").mkdir(parents=True)
    (ws_custom / "rust-toolchain.toml").write_text(
        f"[toolchain]\npath = '{custom}'\n",
        encoding="utf-8",
    )
    custom_inspection = provider_setup.inspect_provider_command("rust", workspace_root=ws_custom)
    assert custom_inspection["available"] is True
    assert custom_inspection["command_source"] == "path"

    ws_empty_legacy = tmp_path / "empty_legacy_ws"
    ws_empty_legacy.mkdir()
    (ws_empty_legacy / "rust-toolchain").write_text("   \n", encoding="utf-8")
    legacy_inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=ws_empty_legacy
    )
    assert legacy_inspection["available"] is True
    assert legacy_inspection["command_source"] == "path"


def test_rustup_settings_rewritten_at_the_same_size_and_time_are_read_again(
    tmp_path: Path,
) -> None:
    settings = tmp_path / "settings.toml"
    settings.write_text('default_toolchain = "one"\n', encoding="utf-8")
    before = settings.stat()
    assert rustup_proxy._load_rustup_settings(settings) == {"default_toolchain": "one"}
    settings.write_text('default_toolchain = "two"\n', encoding="utf-8")
    os.utime(settings, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert rustup_proxy._load_rustup_settings(settings) == {"default_toolchain": "two"}


def test_same_dir_override_beats_rust_toolchain_toml_and_child_file_beats_parent_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, _ = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="broken-tc",
        with_component=False,
    )
    good_tc = rustup_home / "toolchains" / "good-tc"
    _make_executable(good_tc / "bin" / _exe_name("rust-analyzer"), b"GOOD-RA")

    parent_ws = tmp_path / "parent_ws"
    child_ws = parent_ws / "child_ws"
    child_ws.mkdir(parents=True)

    # Same directory: settings.toml override (good-tc) beats rust-toolchain.toml (broken-tc).
    (parent_ws / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "broken-tc"\n', encoding="utf-8"
    )
    # Child directory: child rust-toolchain.toml (good-tc) beats parent override (broken-tc)
    # when child itself has no override; and same-dir override on parent beats parent file.
    (child_ws / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "good-tc"\n', encoding="utf-8"
    )
    (rustup_home / "settings.toml").write_text(
        "\n".join([
            'default_toolchain = "broken-tc"',
            "[overrides]",
            f'"{parent_ws.as_posix()}" = "good-tc"',
        ])
        + "\n",
        encoding="utf-8",
    )
    assert (
        provider_setup.inspect_provider_command("rust", workspace_root=parent_ws)["available"]
        is True
    )

    # Reverse: same-dir override (broken-tc) beats same-dir rust-toolchain.toml (good-tc),
    # while child_ws's own rust-toolchain.toml (good-tc) still beats parent's override!
    (parent_ws / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "good-tc"\n', encoding="utf-8"
    )
    (rustup_home / "settings.toml").write_text(
        "\n".join([
            'default_toolchain = "good-tc"',
            "[overrides]",
            f'"{parent_ws.as_posix()}" = "broken-tc"',
        ])
        + "\n",
        encoding="utf-8",
    )
    parent_res = provider_setup.inspect_provider_command("rust", workspace_root=parent_ws)
    assert parent_res["available"] is False
    assert parent_res["command_source"] == "rustup_proxy_missing_component"
    assert (
        provider_setup.inspect_provider_command("rust", workspace_root=child_ws)["available"]
        is True
    )


def test_drive_relative_and_traversal_toolchain_names_are_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(_workspace(tmp_path))

    for bad_tc in ("D:evil", "../escape", "foo/bar", "foo\\bar", "."):
        monkeypatch.setenv("RUSTUP_TOOLCHAIN", bad_tc)
        assert (
            provider_setup._rustup_proxy_has_component(
                ra_proxy, workspace_root=_workspace(tmp_path)
            )
            is None
        )
        inspection = provider_setup.inspect_provider_command(
            "rust", workspace_root=_workspace(tmp_path)
        )
        assert inspection["available"] is True


def test_component_stat_distinguishes_absent_vs_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    assert (
        provider_setup._rustup_proxy_has_component(ra_proxy, workspace_root=_workspace(tmp_path))
        is False
    )

    real_stat = os.stat

    def _stat_perm_error(path: Any, *args: Any, **kwargs: Any) -> Any:
        if os.path.basename(str(path)) == _exe_name("rust-analyzer") and "toolchains" in str(path):
            raise PermissionError("access denied")
        return real_stat(path, *args, **kwargs)

    from tensor_grep.cli import rustup_proxy

    monkeypatch.setattr(rustup_proxy.os, "stat", _stat_perm_error)
    assert (
        provider_setup._rustup_proxy_has_component(ra_proxy, workspace_root=_workspace(tmp_path))
        is None
    )


def test_relative_path_entry_is_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    cargo_bin, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    rel_dir = tmp_path / "relative-tools"
    rel_bin = _make_executable(rel_dir / _exe_name("rust-analyzer"), b"REL-STANDALONE-RA")
    monkeypatch.chdir(_workspace(tmp_path))
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), "relative-tools"]))

    monkeypatch.chdir(tmp_path)  # "relative-tools" now names the directory holding rel_bin
    assert rel_bin.is_file()
    assert provider_setup._find_alternate_path_rust_analyzer(ra_proxy) is None

    monkeypatch.setenv("PATH", "relative-tools")
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "no_cargo"))
    assert provider_setup.path_provider_command("rust") is None


def test_workspace_root_is_threaded_from_outside_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="broken-tc",
        with_component=False,
    )
    good_tc = rustup_home / "toolchains" / "good-tc"
    _make_executable(good_tc / "bin" / _exe_name("rust-analyzer"), b"GOOD-RA")

    cwd_dir = tmp_path / "cwd_dir"
    outside_repo = tmp_path / "outside_repo"
    cwd_dir.mkdir()
    outside_repo.mkdir()
    (outside_repo / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "good-tc"\n', encoding="utf-8"
    )
    monkeypatch.chdir(cwd_dir)

    # CWD itself lacks the component; outside_repo selects good-tc which has it.
    assert lsp_hints.resolve_lsp_command("rust", workspace_root=cwd_dir)["available"] is False
    resolved_outside = lsp_hints.resolve_lsp_command("rust", workspace_root=outside_repo)
    assert resolved_outside["available"] is True
    assert lsp_hints.build_missing_lsp_hint(["rust"], workspace_root=outside_repo) is None

    payload: dict[str, Any] = {"lsp_hint": "stale"}
    lsp_hints.attach_missing_lsp_hint(payload, languages=["rust"], workspace_root=outside_repo)
    assert "lsp_hint" not in payload

    client = external_provider.ExternalLSPClient(language="rust", workspace_root=outside_repo)
    assert os.path.normcase(client.command[0]) == os.path.normcase(str(ra_proxy))


def test_cooldown_retry_preserves_last_stderr_tail_and_successful_restart_clears_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fail_script = (
        "import sys; print('first failure stderr', file=sys.stderr, flush=True); sys.exit(1)"
    )
    ok_script = (
        "import json, sys; "
        "headers = {}; "
        "\nwhile True:\n"
        "  line = sys.stdin.buffer.readline()\n"
        "  if not line: break\n"
        "  if line in (b'\\r\\n', b'\\n'):\n"
        "    length = int(headers.get('content-length', '0'))\n"
        "    body = json.loads(sys.stdin.buffer.read(length).decode('utf-8'))\n"
        "    if body.get('method') == 'initialize':\n"
        "      resp = json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': {'capabilities': {}}})\n"
        "      raw = resp.encode('utf-8')\n"
        "      sys.stdout.buffer.write(f'Content-Length: {len(raw)}\\r\\n\\r\\n'.encode('ascii') + raw)\n"
        "      sys.stdout.buffer.flush()\n"
        "    elif body.get('method') == 'shutdown':\n"
        "      resp = json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': None})\n"
        "      raw = resp.encode('utf-8')\n"
        "      sys.stdout.buffer.write(f'Content-Length: {len(raw)}\\r\\n\\r\\n'.encode('ascii') + raw)\n"
        "      sys.stdout.buffer.flush()\n"
        "    elif body.get('method') == 'exit':\n"
        "      break\n"
        "    headers = {}\n"
        "  else:\n"
        "    k, _, v = line.decode('ascii').partition(':')\n"
        "    headers[k.strip().lower()] = v.strip()\n"
    )
    monkeypatch.setattr(
        external_provider,
        "_provider_command",
        lambda _language: [sys.executable, "-c", fail_script],
    )
    client = external_provider.ExternalLSPClient(
        language="python",
        workspace_root=_workspace(tmp_path),
        retry_cooldown_seconds=60.0,
        initialize_timeout_seconds=5.0,
        request_timeout_seconds=5.0,
    )
    with pytest.raises(external_provider.LSPTransportError):
        client.start()
    assert client.stderr_tail() == ["first failure stderr"]

    # Retry during cooldown must raise AND preserve _last_stderr_tail.
    with pytest.raises(external_provider.LSPTransportError):
        client.start()
    assert client.stderr_tail() == ["first failure stderr"]
    assert client.status()["stderr_tail"] == ["first failure stderr"]

    # Successful restart clears _last_stderr_tail after the new process is published.
    client.disabled_until_monotonic = 0.0
    client.command = [sys.executable, "-c", ok_script]
    try:
        client.start()
        assert client._last_stderr_tail == []
        assert client.stderr_tail() == []
    finally:
        client.stop()


def test_open_regular_file_rejects_windows_reparse_point_without_following(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy
    from tensor_grep.io import winsec

    target = tmp_path / "real.toml"
    target.write_text('default_toolchain = "stable"\n', encoding="utf-8")
    link = tmp_path / "rust-toolchain.toml"

    # Positive control: opening the regular file succeeds and yields its content.
    fd, st = rustup_proxy._open_regular_file(target)
    try:
        assert rustup_proxy._read_bounded_utf8_from_fd(fd, st, 4096) is not None
    finally:
        os.close(fd)

    # Negative control: if a real symlink can be created, _open_regular_file must reject it;
    # otherwise exercise the exact winsec.open_no_follow(None) refusal path on Windows.
    created_symlink = False
    try:
        link.symlink_to(target)
        created_symlink = True
    except (OSError, NotImplementedError):
        link.write_text("placeholder", encoding="utf-8")
        if sys.platform == "win32":
            monkeypatch.setattr(winsec, "open_no_follow", lambda *_a, **_kw: None)

    if created_symlink or sys.platform == "win32":
        with pytest.raises(OSError):
            rustup_proxy._open_regular_file(link)


def test_find_alternate_path_rust_analyzer_uses_pathext_and_normalizes_drive_relative(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    cargo_bin, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    alt_dir = tmp_path / "alt_pathext"
    alt_dir.mkdir()
    if sys.platform == "win32":
        alt_cmd = _make_executable(alt_dir / "rust-analyzer.cmd", b"@echo off\n")
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    else:
        alt_cmd = _make_executable(alt_dir / "rust-analyzer", b"ALT-RA")
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(alt_dir)]))

    found = rustup_proxy._find_alternate_path_rust_analyzer(ra_proxy)
    assert found is not None
    assert os.path.isabs(found)
    assert os.path.normcase(found) == os.path.normcase(str(alt_cmd))

    # Drive-relative leading slash returned by _which_in_dir must be normalized via os.path.abspath.
    rustup_proxy.clear_rustup_proxy_caches()
    drive_relative = os.path.splitdrive(str(alt_cmd))[1]
    monkeypatch.chdir(_workspace(tmp_path))  # same drive, so drive_relative names alt_cmd
    monkeypatch.setattr(
        rustup_proxy,
        "_which_in_dir",
        lambda _dir, name: drive_relative if name == "rust-analyzer" else None,
    )
    monkeypatch.setattr(rustup_proxy, "_is_rustup_proxy_binary", lambda _p: False)
    normalized = rustup_proxy._find_alternate_path_rust_analyzer(ra_proxy)
    assert normalized == os.path.abspath(drive_relative)
    if os.name == "nt":
        assert os.path.splitdrive(normalized)[0] != ""


def test_is_rustup_proxy_recognizes_sibling_symlink_and_rejects_external_symlink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tensor_grep.cli import rustup_proxy

    cargo_bin, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    rustup_name = "rustup.exe" if sys.platform == "win32" else "rustup"
    rustup_bin = cargo_bin / rustup_name

    # Sibling symlink pointing directly to CARGO_HOME/bin/rustup[.exe] (with Windows \\?\ prefix)
    win_target = f"\\\\?\\{rustup_bin}" if sys.platform == "win32" else str(rustup_bin)
    monkeypatch.setattr(rustup_proxy.os, "readlink", lambda _p: win_target)
    assert rustup_proxy._is_rustup_proxy_binary(ra_proxy) is True

    # External symlink pointing outside CARGO_HOME/bin must be rejected without following.
    outside = tmp_path / "outside" / rustup_name
    outside.parent.mkdir()
    outside.write_bytes(b"EVIL")
    monkeypatch.setattr(rustup_proxy.os, "readlink", lambda _p: str(outside))
    assert rustup_proxy._is_rustup_proxy_binary(ra_proxy) is False


def test_alternate_path_cache_coherency_across_env_cwd_deletion_and_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    cargo_bin, _, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    alt_a = tmp_path / "alt_a"
    alt_b = tmp_path / "alt_b"
    alt_a.mkdir()
    alt_b.mkdir()

    if provider_setup.is_windows():
        monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        bin_a = _make_executable(alt_a / "rust-analyzer.exe", b"ALT-A-EXE")
        cmd_a = _make_executable(alt_a / "rust-analyzer.cmd", b"@echo off\n")
        bin_b = _make_executable(alt_b / "rust-analyzer.exe", b"ALT-B-EXE")
    else:
        bin_a = _make_executable(alt_a / "rust-analyzer", b"ALT-A")
        cmd_a = bin_a
        bin_b = _make_executable(alt_b / "rust-analyzer", b"ALT-B")

    # 1. Warm hit avoids rescanning PATH directories across repeated calls.
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(alt_a)]))
    real_which_in_dir = rustup_proxy._which_in_dir
    scan_calls = 0

    def _counting_which_in_dir(directory: str, stem: str) -> str | None:
        nonlocal scan_calls
        scan_calls += 1
        return real_which_in_dir(directory, stem)

    monkeypatch.setattr(rustup_proxy, "_which_in_dir", _counting_which_in_dir)
    # Frozen: 100 warm calls on a slow host can otherwise outlast the positive TTL.
    monkeypatch.setattr(rustup_proxy.time, "monotonic", lambda: 50.0)
    first, broken = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert broken is False
    assert first is not None and os.path.normcase(first) == os.path.normcase(str(bin_a))
    initial_scans = scan_calls
    assert initial_scans >= 1
    for _ in range(100):
        warm, warm_broken = rustup_proxy._resolve_rust_analyzer_path_state(
            workspace_root=_workspace(tmp_path)
        )
        assert warm_broken is False
        assert warm == first
    assert scan_calls == initial_scans

    # 2. PATH change invalidates cache immediately.
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(alt_b)]))
    second, _ = rustup_proxy._resolve_rust_analyzer_path_state(workspace_root=_workspace(tmp_path))
    assert second is not None and os.path.normcase(second) == os.path.normcase(str(bin_b))
    assert scan_calls > initial_scans

    # 3. PATHEXT change invalidates cache on Windows.
    if provider_setup.is_windows():
        bin_a.unlink()
        monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(alt_a)]))
        monkeypatch.setenv("PATHEXT", ".EXE")
        assert rustup_proxy._resolve_rust_analyzer_path_state(
            workspace_root=_workspace(tmp_path)
        ) == (
            None,
            True,
        )
        monkeypatch.setenv("PATHEXT", ".CMD;.EXE")
        re_enabled, re_broken = rustup_proxy._resolve_rust_analyzer_path_state(
            workspace_root=_workspace(tmp_path)
        )
        assert re_broken is False
        assert re_enabled is not None
        assert os.path.normcase(re_enabled) == os.path.normcase(str(cmd_a))
        bin_a = _make_executable(alt_a / "rust-analyzer.exe", b"ALT-A-EXE")

    # 4. Deleted cached positive binary is evicted and rescanned.
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(alt_a), str(alt_b)]))
    if provider_setup.is_windows():
        monkeypatch.setenv("PATHEXT", ".EXE")
    current_bin, _ = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert os.path.normcase(str(current_bin)) == os.path.normcase(str(bin_a))
    bin_a.unlink()
    rescanned, _ = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert rescanned is not None and os.path.normcase(rescanned) == os.path.normcase(str(bin_b))

    # 5. The cwd is part of the cache key: a program in the cwd itself is refused.
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(alt_b)]))
    monkeypatch.chdir(alt_b)
    inside, _ = rustup_proxy._resolve_rust_analyzer_path_state(workspace_root=_workspace(tmp_path))
    assert inside is None
    monkeypatch.chdir(alt_a)
    outside, _ = rustup_proxy._resolve_rust_analyzer_path_state(workspace_root=_workspace(tmp_path))
    assert outside is not None and os.path.normcase(outside) == os.path.normcase(str(bin_b))

    # 6. Negative alternate cache respects TTL and rescans once expired.
    empty_dir = tmp_path / "empty_alt"
    empty_dir.mkdir()
    now = [100.0]
    monkeypatch.setattr(rustup_proxy.time, "monotonic", lambda: now[0])
    monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(empty_dir)]))
    assert rustup_proxy._resolve_rust_analyzer_path_state(workspace_root=_workspace(tmp_path)) == (
        None,
        True,
    )
    late_bin = _make_executable(empty_dir / _exe_name("rust-analyzer"), b"LATE-ALT")
    now[0] += rustup_proxy._ALTERNATE_NEGATIVE_TTL_SECONDS / 2.0
    assert rustup_proxy._resolve_rust_analyzer_path_state(workspace_root=_workspace(tmp_path)) == (
        None,
        True,
    )
    now[0] += rustup_proxy._ALTERNATE_NEGATIVE_TTL_SECONDS
    after_ttl, after_broken = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert after_broken is False
    assert after_ttl is not None and os.path.normcase(after_ttl) == os.path.normcase(str(late_bin))

    # 7. Cache size stays bounded by _ALTERNATE_CACHE_MAX_ENTRIES.
    for idx in range(rustup_proxy._ALTERNATE_CACHE_MAX_ENTRIES + 6):
        monkeypatch.setenv("PATH", os.pathsep.join([str(cargo_bin), str(tmp_path / f"miss_{idx}")]))
        rustup_proxy._resolve_rust_analyzer_path_state(workspace_root=_workspace(tmp_path))
    assert len(rustup_proxy._RUST_PATH_STATE_CACHE) <= rustup_proxy._ALTERNATE_CACHE_MAX_ENTRIES
    assert ra_proxy.is_file()


def test_rust_provider_inspection_avoids_redundant_scans_and_respects_env_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(_workspace(tmp_path))

    state_calls = 0
    orig_state = rustup_proxy._resolve_rust_analyzer_path_state

    def _counting_state(workspace_root: Path | None = None) -> tuple[str | None, bool]:
        nonlocal state_calls
        state_calls += 1
        return orig_state(workspace_root=workspace_root)

    monkeypatch.setattr(rustup_proxy, "_resolve_rust_analyzer_path_state", _counting_state)

    inspection = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert inspection["command_source"] == "rustup_proxy_missing_component"
    assert state_calls == 1

    resolved = lsp_hints.resolve_lsp_command("rust", workspace_root=_workspace(tmp_path))
    assert resolved["command_source"] == "rustup_proxy_missing_component"
    assert state_calls == 2

    # Changing TENSOR_GREP_LSP_PROVIDER_HOME to a populated managed root switches immediately.
    new_managed = tmp_path / "new_managed"
    managed_bin = new_managed / "bin"
    managed_bin.mkdir(parents=True)
    managed_ra = _make_executable(managed_bin / _exe_name("rust-analyzer"), b"MANAGED-RA")
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(new_managed))

    managed_inspection = provider_setup.inspect_provider_command("rust")
    assert managed_inspection["available"] is True
    assert managed_inspection["command_source"] == "managed"
    assert os.path.normcase(managed_inspection["command"][0]) == os.path.normcase(
        str(managed_ra.resolve())
    )


def test_abbreviated_toolchain_component_install_and_remove_invalidates_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="stable-x86_64-pc-windows-msvc",
        with_component=False,
    )
    (rustup_home / "settings.toml").write_text('default_toolchain = "stable"\n', encoding="utf-8")
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(tmp_path / "empty_managed"))
    monkeypatch.chdir(_workspace(tmp_path))

    initial = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert initial["available"] is False
    assert initial["command_source"] == "rustup_proxy_missing_component"

    comp_bin = _make_executable(
        rustup_home
        / "toolchains"
        / "stable-x86_64-pc-windows-msvc"
        / "bin"
        / _exe_name("rust-analyzer"),
        b"REAL-RA-COMPONENT",
    )
    installed = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert installed["available"] is True
    assert installed["command"] is not None
    assert os.path.normcase(installed["command"][0]) == os.path.normcase(str(ra_proxy))

    comp_bin.unlink()
    removed = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert removed["available"] is False
    assert removed["command_source"] == "rustup_proxy_missing_component"


def test_earlier_path_shadowing_and_executable_permission_invalidate_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    earlier_dir = tmp_path / "earlier_bin"
    later_dir = tmp_path / "later_bin"
    earlier_dir.mkdir()
    later_dir.mkdir()
    later_bin = _make_executable(later_dir / _exe_name("rust-analyzer"), b"LATER-RA")

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setenv("CARGO_HOME", str(empty_home / "cargo"))
    monkeypatch.setenv("RUSTUP_HOME", str(empty_home / "rustup"))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(empty_home / "managed"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(earlier_dir), str(later_dir)]))
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    if provider_setup.is_windows():
        monkeypatch.setenv("PATHEXT", ".EXE;.CMD")

    first = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert first["available"] is True
    assert os.path.normcase(first["command"][0]) == os.path.normcase(str(later_bin))

    earlier_bin = _make_executable(earlier_dir / _exe_name("rust-analyzer"), b"EARLIER-RA")
    shadowed = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert shadowed["available"] is True
    assert os.path.normcase(shadowed["command"][0]) == os.path.normcase(str(earlier_bin))

    if os.name != "nt":
        earlier_bin.chmod(0o644)
        after_chmod = provider_setup.inspect_provider_command(
            "rust", workspace_root=_workspace(tmp_path)
        )
        assert after_chmod["available"] is True
        assert os.path.normcase(after_chmod["command"][0]) == os.path.normcase(str(later_bin))
    else:
        monkeypatch.setattr(
            rustup_proxy,
            "_has_exec_permission",
            lambda path: os.path.normcase(str(path)) != os.path.normcase(str(earlier_bin)),
        )
        real_access = os.access
        monkeypatch.setattr(
            rustup_proxy.os,
            "access",
            lambda path, mode: (
                False
                if os.path.normcase(str(path)) == os.path.normcase(str(earlier_bin))
                else real_access(path, mode)
            ),
        )
        after_access_fail = provider_setup.inspect_provider_command(
            "rust", workspace_root=_workspace(tmp_path)
        )
        assert after_access_fail["available"] is True
        assert os.path.normcase(after_access_fail["command"][0]) == os.path.normcase(str(later_bin))


def test_relative_cargo_and_rustup_home_isolate_across_chdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    ws_broken = tmp_path / "ws_broken"
    ws_healthy = tmp_path / "ws_healthy"
    for ws, with_comp in ((ws_broken, False), (ws_healthy, True)):
        cargo_bin = ws / "cargo" / "bin"
        rustup_home = ws / "rustup"
        tc_dir = rustup_home / "toolchains" / "stable-host"
        (tc_dir / "bin").mkdir(parents=True, exist_ok=True)
        proxy_bytes = b"RUSTUP-PROXY-" * 128
        _make_executable(cargo_bin / _exe_name("rustup"), proxy_bytes)
        _make_executable(cargo_bin / _exe_name("rust-analyzer"), proxy_bytes)
        (rustup_home / "settings.toml").write_text(
            'default_toolchain = "stable-host"\n', encoding="utf-8"
        )
        if with_comp:
            _make_executable(tc_dir / "bin" / _exe_name("rust-analyzer"), b"REAL-RA")

    empty_path = tmp_path / "empty_abs_path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    monkeypatch.setenv("CARGO_HOME", "cargo")
    monkeypatch.setenv("RUSTUP_HOME", "rustup")
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(tmp_path / "empty_managed"))
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)

    monkeypatch.chdir(ws_broken)
    broken_res = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert broken_res["available"] is False
    assert broken_res["command_source"] == "rustup_proxy_missing_component"

    monkeypatch.chdir(ws_healthy)
    healthy_res = provider_setup.inspect_provider_command(
        "rust", workspace_root=_workspace(tmp_path)
    )
    assert healthy_res["available"] is True
    assert healthy_res["command"] is not None
    assert os.path.normcase(healthy_res["command"][0]) == os.path.normcase(
        str(ws_healthy / "cargo" / "bin" / _exe_name("rust-analyzer"))
    )


def test_concurrent_rust_provider_inspection_has_no_cross_thread_contamination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, _ = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="broken-tc",
        with_component=False,
    )
    good_tc = rustup_home / "toolchains" / "good-tc"
    _make_executable(good_tc / "bin" / _exe_name("rust-analyzer"), b"GOOD-RA")

    ws_broken = tmp_path / "ws_broken"
    ws_healthy = tmp_path / "ws_healthy"
    ws_broken.mkdir()
    ws_healthy.mkdir()
    (ws_broken / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "broken-tc"\n', encoding="utf-8"
    )
    (ws_healthy / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "good-tc"\n', encoding="utf-8"
    )
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(tmp_path / "empty_managed"))

    barrier = threading.Barrier(2)
    errors: list[str] = []

    def _worker(ws: Path, expect_available: bool) -> None:
        barrier.wait(timeout=5.0)
        for _ in range(30):
            res = provider_setup.inspect_provider_command("rust", workspace_root=ws)
            if res["available"] is not expect_available:
                errors.append(f"unexpected available={res['available']} for {ws}")
                break
            expected_src = "path" if expect_available else "rustup_proxy_missing_component"
            if res["command_source"] != expected_src:
                errors.append(f"unexpected source={res['command_source']} for {ws}")
                break

    t1 = threading.Thread(target=_worker, args=(ws_broken, False))
    t2 = threading.Thread(target=_worker, args=(ws_healthy, True))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert errors == []


def test_indeterminate_rustup_proxy_watches_config_and_respects_positive_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="stable-x86_64-pc-windows-msvc",
        with_component=False,
    )
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(tmp_path / "empty_managed"))
    monkeypatch.chdir(_workspace(tmp_path))

    # Unknown custom toolchain -> is_proxy=True, has_comp=None (indeterminate fail-open).
    (rustup_home / "settings.toml").write_text(
        'default_toolchain = "custom-unknown-tc"\n', encoding="utf-8"
    )
    now = [200.0]
    monkeypatch.setattr(rustup_proxy.time, "monotonic", lambda: now[0])

    scan_calls = 0
    real_find = rustup_proxy._find_primary_rust_analyzer_with_index

    def _counting_find(path_entries: list[str], **kwargs: Any) -> tuple[str | None, int | None]:
        nonlocal scan_calls
        scan_calls += 1
        return real_find(path_entries, **kwargs)

    monkeypatch.setattr(rustup_proxy, "_find_primary_rust_analyzer_with_index", _counting_find)

    first = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert first["available"] is True
    assert first["command"] is not None
    assert os.path.normcase(first["command"][0]) == os.path.normcase(str(ra_proxy))
    assert scan_calls == 1

    # Warm hit within positive TTL avoids rescanning.
    now[0] += rustup_proxy._POSITIVE_CACHE_TTL_SECONDS / 2.0
    warm = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert warm["available"] is True
    assert scan_calls == 1

    # Advancing past positive TTL expires even positive/indeterminate entries.
    now[0] += rustup_proxy._POSITIVE_CACHE_TTL_SECONDS
    expired = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert expired["available"] is True
    assert scan_calls == 2

    # Mutating settings.toml to a known broken toolchain invalidates immediately before TTL.
    (rustup_home / "settings.toml").write_text(
        'default_toolchain = "stable-x86_64-pc-windows-msvc"\n', encoding="utf-8"
    )
    fixed = provider_setup.inspect_provider_command("rust", workspace_root=_workspace(tmp_path))
    assert fixed["available"] is False
    assert fixed["command_source"] == "rustup_proxy_missing_component"
    assert scan_calls == 3


def test_same_directory_higher_priority_pathext_shadowing_invalidates_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not provider_setup.is_windows():
        pytest.skip("PATHEXT same-directory shadowing applies on Windows")
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    win_dir = tmp_path / "win_bin"
    win_dir.mkdir()
    exe_bin = _make_executable(win_dir / "rust-analyzer.exe", b"WIN-EXE")

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setenv("CARGO_HOME", str(empty_home / "cargo"))
    monkeypatch.setenv("RUSTUP_HOME", str(empty_home / "rustup"))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(empty_home / "managed"))
    monkeypatch.setenv("PATH", str(win_dir))
    monkeypatch.setenv("PATHEXT", ".CMD;.EXE")
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)

    first, broken = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert broken is False
    assert first is not None and os.path.normcase(first) == os.path.normcase(str(exe_bin))

    # Two creations can share a Windows directory timestamp.
    before = win_dir.stat()
    cmd_bin = _make_executable(win_dir / "rust-analyzer.cmd", b"@echo off\n")
    os.utime(win_dir, ns=(before.st_atime_ns, before.st_mtime_ns))
    second, broken2 = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert broken2 is False
    assert second is not None and os.path.normcase(second) == os.path.normcase(str(cmd_bin))


def test_workspace_junction_or_symlink_retarget_misses_cache_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="broken-tc",
        with_component=False,
    )
    good_tc = rustup_home / "toolchains" / "good-tc"
    _make_executable(good_tc / "bin" / _exe_name("rust-analyzer"), b"GOOD-RA")

    ws_good = tmp_path / "ws_good"
    ws_bad = tmp_path / "ws_bad"
    ws_good.mkdir()
    ws_bad.mkdir()
    (ws_good / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "good-tc"\n', encoding="utf-8"
    )
    (ws_bad / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "broken-tc"\n', encoding="utf-8"
    )
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(tmp_path / "empty_managed"))

    ws_link = tmp_path / "ws_link"

    def _create_link(target: Path) -> None:
        if sys.platform == "win32":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(ws_link), str(target)],
                check=True,
                capture_output=True,
            )
        else:
            ws_link.symlink_to(target, target_is_directory=True)

    def _remove_link() -> None:
        if sys.platform == "win32":
            if ws_link.exists() or ws_link.is_symlink():
                subprocess.run(
                    ["cmd", "/c", "rmdir", str(ws_link)],
                    check=True,
                    capture_output=True,
                )
        elif ws_link.is_symlink() or ws_link.exists():
            ws_link.unlink()

    _create_link(ws_good)
    try:
        with monkeypatch.context() as m:
            _forbid_subprocesses(m)
            healthy = provider_setup.inspect_provider_command("rust", workspace_root=ws_link)
            assert healthy["available"] is True
            assert healthy["command"] is not None
            assert os.path.normcase(healthy["command"][0]) == os.path.normcase(str(ra_proxy))

        _remove_link()
        _create_link(ws_bad)
        with monkeypatch.context() as m:
            _forbid_subprocesses(m)
            broken = provider_setup.inspect_provider_command("rust", workspace_root=ws_link)
            assert broken["available"] is False
            assert broken["command_source"] == "rustup_proxy_missing_component"
    finally:
        _remove_link()


def test_concurrent_component_install_during_watch_collection_is_not_cached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    alt_dir = tmp_path / "alt_bin"
    alt_bin = _make_executable(alt_dir / _exe_name("rust-analyzer"), b"ALT-RA")
    _, rustup_home, ra_proxy = _setup_rustup_env(
        monkeypatch,
        tmp_path,
        toolchain="stable-x86_64-pc-windows-msvc",
        with_component=False,
        extra_path=[alt_dir],
    )
    monkeypatch.chdir(_workspace(tmp_path))

    real_collect = rustup_proxy._collect_rustup_watch_paths
    injected = False

    def _mutating_collect(*args: Any, **kwargs: Any) -> Any:
        nonlocal injected
        if not injected:
            injected = True
            _make_executable(
                rustup_home
                / "toolchains"
                / "stable-x86_64-pc-windows-msvc"
                / "bin"
                / _exe_name("rust-analyzer"),
                b"CONCURRENT-COMPONENT",
            )
        return real_collect(*args, **kwargs)

    monkeypatch.setattr(rustup_proxy, "_collect_rustup_watch_paths", _mutating_collect)
    first, broken1 = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert broken1 is False
    assert first is not None and os.path.normcase(first) == os.path.normcase(str(alt_bin))

    # The raced call must NOT have pinned the stale alternate in cache.
    second, broken2 = rustup_proxy._resolve_rust_analyzer_path_state(
        workspace_root=_workspace(tmp_path)
    )
    assert broken2 is False
    assert second is not None and os.path.normcase(second) == os.path.normcase(str(ra_proxy))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows FindFirstFileW/GetLastError test")
def test_win_find_matching_names_falls_back_on_error_and_match_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    from tensor_grep.cli import rustup_proxy

    # 1. Non-ERROR_NO_MORE_FILES from FindNextFileW returns None (fallback to os.path.isfile).
    class _FakeData(ctypes.Structure):
        _fields_ = [("dwFileAttributes", ctypes.c_uint32), ("cFileName", ctypes.c_wchar * 260)]

    def _fake_find_first(_pattern: str, data_ptr: Any) -> int:
        data = ctypes.cast(data_ptr, ctypes.POINTER(_FakeData)).contents
        data.dwFileAttributes = 0
        data.cFileName = "rust-analyzer.cmd"
        return 123

    def _fake_find_next_err(_handle: int, _data_ptr: Any) -> int:
        ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED != 18
        return 0

    monkeypatch.setattr(
        rustup_proxy,
        "_get_win_find_api",
        lambda: (_fake_find_first, _fake_find_next_err, lambda _h: 1, _FakeData, -1),
    )
    assert rustup_proxy._win_find_matching_names(str(tmp_path), "rust-analyzer") is None

    # 2. Exceeding _MAX_WIN_FIND_MATCHES (256) returns None and _which_in_dir falls back cleanly.
    counter = [0]

    def _fake_find_next_many(_handle: int, data_ptr: Any) -> int:
        counter[0] += 1
        data = ctypes.cast(data_ptr, ctypes.POINTER(_FakeData)).contents
        data.dwFileAttributes = 0
        data.cFileName = f"rust-analyzer.ext{counter[0]}"
        return 1

    monkeypatch.setattr(
        rustup_proxy,
        "_get_win_find_api",
        lambda: (_fake_find_first, _fake_find_next_many, lambda _h: 1, _FakeData, -1),
    )
    assert rustup_proxy._win_find_matching_names(str(tmp_path), "rust-analyzer") is None
    if sys.platform == "win32":
        fallback_dir = tmp_path / "fallback_win"
        exe = _make_executable(fallback_dir / "rust-analyzer.exe", b"WIN-EXE")
        monkeypatch.setenv("PATHEXT", ".EXE")
        found = rustup_proxy._which_in_dir(str(fallback_dir), "rust-analyzer")
        assert found is not None and os.path.normcase(found) == os.path.normcase(str(exe))
