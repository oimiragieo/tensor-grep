from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import lsp_external_provider as external_provider
from tensor_grep.cli import lsp_provider_setup as provider_setup
from tensor_grep.cli.navigation import lsp_hints


def _forbid_subprocesses(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("zero-subprocess rustup inspection must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if provider_setup.is_windows() else stem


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
    monkeypatch.chdir(tmp_path)

    inspection = provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)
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
        "'tg lsp-setup --include-toolchain-providers' to enable semantic LSP."
    )


def test_install_managed_lsp_providers_reports_broken_rustup_proxy_in_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(tmp_path)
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
    monkeypatch.chdir(tmp_path)

    inspection = provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)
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
    monkeypatch.chdir(tmp_path)

    inspection = provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)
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
    monkeypatch.chdir(tmp_path)

    inspection = provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)
    assert inspection["available"] is True
    assert inspection["command"] is not None
    assert os.path.normcase(inspection["command"][0]) == os.path.normcase(str(alt_bin))
    assert inspection["command_source"] == "path"
    path_cmd = provider_setup.path_provider_command("rust")
    assert path_cmd is not None
    assert os.path.normcase(path_cmd[0]) == os.path.normcase(str(alt_bin))


def test_malformed_or_unmatched_rustup_metadata_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _, rustup_home, ra_proxy = _setup_rustup_env(monkeypatch, tmp_path, with_component=False)
    monkeypatch.chdir(tmp_path)

    # 1. Malformed settings.toml -> fail-open (do not falsely reject).
    (rustup_home / "settings.toml").write_text("default_toolchain = [unclosed", encoding="utf-8")
    malformed_inspection = provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)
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
        provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)["available"]
        is True
    )

    # 3. Malformed rust-toolchain.toml -> fail-open.
    (rustup_home / "settings.toml").write_text(
        'default_toolchain = "stable-x86_64-pc-windows-msvc"\n', encoding="utf-8"
    )
    (tmp_path / "rust-toolchain.toml").write_text("[[[broken", encoding="utf-8")
    assert (
        provider_setup.inspect_provider_command("rust", workspace_root=tmp_path)["available"]
        is True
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
        workspace_root=tmp_path,
        verify_health=True,
        probe_timeout_seconds=5.0,
    )

    assert status["health_status"] == "unhealthy"
    assert status["lsp_proof"] is False
    assert status["stderr_tail"] == [
        "first probe failure line",
        "second probe failure line",
    ]
