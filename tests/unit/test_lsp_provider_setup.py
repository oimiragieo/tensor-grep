from __future__ import annotations

import os
from pathlib import Path

import pytest

import tensor_grep.cli.lsp_provider_setup as provider_setup


def test_find_go_binary_name_preserves_trailing_space_in_bytes_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider_setup.is_windows()  # Warm platform.uname() cache before patching subprocess.run.
    monkeypatch.setattr(provider_setup.shutil, "which", lambda _name: "go")
    monkeypatch.setattr(
        provider_setup.subprocess,
        "run",
        lambda *_args, **_kwargs: type(
            "Result", (), {"stdout": b"C:\\Go Path \n", "returncode": 0}
        )(),
    )
    monkeypatch.setattr(Path, "is_file", lambda _self: True)

    found = provider_setup._find_go_binary_name(tmp_path, "gopls")

    assert (
        found == Path("C:\\Go Path ") / provider_setup._managed_bin_binary(tmp_path, "gopls").name
    )


def test_wrap_windows_batch_command_routes_cmd_through_cmd_exe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On Windows a .cmd/.bat shim cannot be launched directly (WinError 193); it must go
    # through cmd.exe. npm/pyright-langserver/intelephense all ship as .cmd shims.
    monkeypatch.setattr(provider_setup, "is_windows", lambda: True)
    cmd_exe = provider_setup.wrap_windows_batch_command(["x.cmd"])[0]
    assert Path(cmd_exe).name.lower() == "cmd.exe"
    assert os.name != "nt" or Path(cmd_exe).is_absolute()
    assert provider_setup.wrap_windows_batch_command(["C:\\p\\npm.cmd", "install"]) == [
        cmd_exe,
        "/C",
        "C:\\p\\npm.cmd",
        "install",
    ]
    assert provider_setup.wrap_windows_batch_command(["C:\\p\\run.BAT"]) == [
        cmd_exe,
        "/C",
        "C:\\p\\run.BAT",
    ]


def test_wrap_windows_batch_command_leaves_real_exe_and_posix_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provider_setup, "is_windows", lambda: True)
    # A real .exe on Windows launches directly — no wrapping.
    assert provider_setup.wrap_windows_batch_command(["C:\\p\\node.exe", "x"]) == [
        "C:\\p\\node.exe",
        "x",
    ]
    # Non-Windows: a .cmd-suffixed path is never wrapped.
    monkeypatch.setattr(provider_setup, "is_windows", lambda: False)
    assert provider_setup.wrap_windows_batch_command(["/usr/bin/npm.cmd", "install"]) == [
        "/usr/bin/npm.cmd",
        "install",
    ]
    assert provider_setup.wrap_windows_batch_command([]) == []


def test_gopls_install_pins_exact_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "providers"
    captured: dict[str, list[str]] = {}
    monkeypatch.setattr(
        provider_setup.shutil, "which", lambda c: None if c == "gopls" else "/usr/bin/go"
    )
    monkeypatch.setattr(provider_setup, "_run_checked", lambda cmd, **kw: captured.update(cmd=cmd))
    built = tmp_path / "gopls"
    built.write_text("", encoding="utf-8")
    monkeypatch.setattr(provider_setup, "_find_go_binary_name", lambda *a: built)
    monkeypatch.setattr(provider_setup, "_copy_binary_to_managed", lambda _b, dest: dest)

    provider_setup._ensure_gopls(root)

    assert f"golang.org/x/tools/gopls@{provider_setup._GOPLS_VERSION}" in captured["cmd"]
    assert "golang.org/x/tools/gopls@latest" not in captured["cmd"]


def test_csharp_ls_install_pins_exact_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "providers"
    captured: dict[str, list[str]] = {}
    monkeypatch.setattr(
        provider_setup.shutil, "which", lambda c: None if c == "csharp-ls" else "/usr/bin/dotnet"
    )

    def _fake_run(cmd, **_kw):
        captured["cmd"] = cmd
        dest = provider_setup._managed_bin_binary(root, "csharp-ls")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("", encoding="utf-8")
        return type("R", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr(provider_setup.subprocess, "run", _fake_run)

    provider_setup._ensure_csharp_ls(root)

    assert "--version" in captured["cmd"]
    assert provider_setup._CSHARP_LS_VERSION in captured["cmd"]


def test_csharp_ls_already_installed_converges_to_pinned_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "providers"
    update: dict[str, list[str]] = {}
    monkeypatch.setattr(
        provider_setup.shutil, "which", lambda c: None if c == "csharp-ls" else "/usr/bin/dotnet"
    )
    monkeypatch.setattr(
        provider_setup.subprocess,
        "run",
        lambda cmd, **_kw: type(
            "R", (), {"returncode": 1, "stderr": "Tool 'csharp-ls' is already installed."}
        )(),
    )

    def _fake_run_checked(cmd, **_kw):
        update["cmd"] = cmd
        dest = provider_setup._managed_bin_binary(root, "csharp-ls")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("", encoding="utf-8")

    monkeypatch.setattr(provider_setup, "_run_checked", _fake_run_checked)

    provider_setup._ensure_csharp_ls(root)

    assert "update" in update["cmd"]
    assert provider_setup._CSHARP_LS_VERSION in update["cmd"]


def test_csharp_ls_install_failure_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "providers"
    monkeypatch.setattr(
        provider_setup.shutil, "which", lambda c: None if c == "csharp-ls" else "/usr/bin/dotnet"
    )
    monkeypatch.setattr(
        provider_setup.subprocess,
        "run",
        lambda cmd, **_kw: type("R", (), {"returncode": 1, "stderr": "network error"})(),
    )
    with pytest.raises(RuntimeError, match="csharp-ls failed"):
        provider_setup._ensure_csharp_ls(root)


def test_ensure_gopls_ignores_path_binary_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A PATH gopls must NOT be copied as the managed provider by default (could be stale/shadowed);
    # tg installs the pinned version instead.
    root = tmp_path / "providers"
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    monkeypatch.setattr(
        provider_setup.shutil,
        "which",
        lambda c: {"gopls": "/usr/bin/gopls", "go": "/usr/bin/go"}.get(c),
    )
    copied: list[str] = []
    monkeypatch.setattr(
        provider_setup, "_copy_binary_to_managed", lambda b, dest: (copied.append(str(b)), dest)[1]
    )
    ran: dict[str, list[str]] = {}
    monkeypatch.setattr(provider_setup, "_run_checked", lambda cmd, **_k: ran.update(cmd=cmd))
    built = tmp_path / "gopls"
    built.write_text("", encoding="utf-8")
    monkeypatch.setattr(provider_setup, "_find_go_binary_name", lambda *_a: built)

    provider_setup._ensure_gopls(root)

    assert f"golang.org/x/tools/gopls@{provider_setup._GOPLS_VERSION}" in ran["cmd"]
    assert "/usr/bin/gopls" not in copied  # the PATH binary was rejected


def test_ensure_gopls_accepts_path_binary_with_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "providers"
    monkeypatch.setenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", "1")
    monkeypatch.setattr(
        provider_setup.shutil, "which", lambda c: "/usr/bin/gopls" if c == "gopls" else None
    )
    copied: list[str] = []
    monkeypatch.setattr(
        provider_setup, "_copy_binary_to_managed", lambda b, dest: (copied.append(str(b)), dest)[1]
    )
    provider_setup._ensure_gopls(root)
    assert copied == ["/usr/bin/gopls"]  # opt-in accepts the PATH binary


def test_ensure_csharp_ls_ignores_path_binary_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "providers"
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    monkeypatch.setattr(
        provider_setup.shutil,
        "which",
        lambda c: {"csharp-ls": "/usr/bin/csharp-ls", "dotnet": "/usr/bin/dotnet"}.get(c),
    )
    copied: list[str] = []
    monkeypatch.setattr(
        provider_setup, "_copy_binary_to_managed", lambda b, dest: (copied.append(str(b)), dest)[1]
    )

    def _fake_run(cmd, **_kw):
        captured = " ".join(cmd)
        assert "--version" in captured  # installs the pinned version, not the PATH binary
        dest = provider_setup._managed_bin_binary(root, "csharp-ls")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("", encoding="utf-8")
        return type("R", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr(provider_setup.subprocess, "run", _fake_run)
    provider_setup._ensure_csharp_ls(root)
    assert "/usr/bin/csharp-ls" not in copied


def test_ensure_rust_analyzer_uses_pinned_download_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "providers"
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    calls = {"rustup": 0, "download": 0}

    def _rustup(dest):
        calls["rustup"] += 1
        dest.write_text("", encoding="utf-8")
        return True

    def _download(dest):
        calls["download"] += 1
        dest.write_text("", encoding="utf-8")

    monkeypatch.setattr(provider_setup, "_copy_rust_analyzer_from_rustup", _rustup)
    monkeypatch.setattr(provider_setup, "_download_rust_analyzer", _download)
    provider_setup._ensure_rust_analyzer(root)
    assert calls["rustup"] == 0  # rustup/PATH not trusted by default
    assert calls["download"] == 1  # pinned, checksum-verified download used


def test_ensure_rust_analyzer_allows_rustup_with_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "providers"
    monkeypatch.setenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", "1")
    calls = {"download": 0}

    def _rustup(dest):
        dest.write_text("", encoding="utf-8")
        return True

    monkeypatch.setattr(provider_setup, "_copy_rust_analyzer_from_rustup", _rustup)
    monkeypatch.setattr(
        provider_setup,
        "_download_rust_analyzer",
        lambda dest: calls.__setitem__("download", calls["download"] + 1),
    )
    provider_setup._ensure_rust_analyzer(root)
    assert calls["download"] == 0  # opt-in: rustup used, pinned download skipped


def test_node_sha256_table_is_fully_populated() -> None:
    # CI completeness gate: every pinned Node archive must carry a real SHA-256. An empty entry
    # would silently defeat fail-closed verification (this is the gate that would have caught the
    # all-empty rust-analyzer table).
    assert provider_setup._NODE_SHA256, "Node SHA table must not be empty"
    for name, sha in provider_setup._NODE_SHA256.items():
        assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha.lower()), (
            f"{name} has a malformed/empty SHA-256: {sha!r}"
        )


def test_verify_node_archive_passes_on_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    archive = tmp_path / "node.tar.xz"
    archive.write_bytes(b"node-bytes")
    monkeypatch.setattr(
        provider_setup, "_NODE_SHA256", {"node.tar.xz": hashlib.sha256(b"node-bytes").hexdigest()}
    )
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    provider_setup._verify_node_archive(archive, "node.tar.xz")  # no raise


def test_verify_node_archive_fails_closed_on_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "node.tar.xz"
    archive.write_bytes(b"tampered")
    monkeypatch.setattr(provider_setup, "_NODE_SHA256", {"node.tar.xz": "a" * 64})
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    with pytest.raises(RuntimeError, match="failed checksum verification"):
        provider_setup._verify_node_archive(archive, "node.tar.xz")


def test_verify_node_archive_fails_closed_on_unknown_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "node.tar.xz"
    archive.write_bytes(b"x")
    monkeypatch.setattr(provider_setup, "_NODE_SHA256", {})
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    with pytest.raises(RuntimeError, match="No pinned SHA-256"):
        provider_setup._verify_node_archive(archive, "node.tar.xz")


def test_verify_node_archive_opt_out_skips_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "node.tar.xz"
    archive.write_bytes(b"whatever")
    monkeypatch.setattr(provider_setup, "_NODE_SHA256", {})
    monkeypatch.setenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", "1")
    provider_setup._verify_node_archive(archive, "node.tar.xz")  # opt-out -> no raise


def test_rust_analyzer_sha256_table_is_fully_populated() -> None:
    # CI completeness gate: rust-analyzer verified NOTHING before this (all-empty table + warn).
    assert provider_setup._RUST_ANALYZER_SHA256, "rust-analyzer SHA table must not be empty"
    for key, sha in provider_setup._RUST_ANALYZER_SHA256.items():
        assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha.lower()), (
            f"{key} has a malformed/empty SHA-256: {sha!r}"
        )


def test_rust_analyzer_windows_artifact_is_zip(monkeypatch: pytest.MonkeyPatch) -> None:
    # The Windows release asset is a .zip (the old .gz name 404'd, breaking Windows installs).
    monkeypatch.setattr(provider_setup, "sys_platform", lambda: "windows")
    monkeypatch.setattr(provider_setup, "_normalized_machine", lambda: "x86_64")
    artifact, key = provider_setup._rust_analyzer_artifact_name()
    assert artifact.endswith(".zip")
    assert key == "windows/x86_64"


def test_verify_rust_analyzer_fails_closed_on_missing_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "ra.gz"
    archive.write_bytes(b"x")
    monkeypatch.setattr(
        provider_setup, "_rust_analyzer_artifact_name", lambda: ("ra.gz", "linux/x86_64")
    )
    monkeypatch.setattr(provider_setup, "_RUST_ANALYZER_SHA256", {"linux/x86_64": ""})
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    with pytest.raises(RuntimeError, match="No pinned SHA-256 for rust-analyzer"):
        provider_setup._verify_rust_analyzer_checksum(archive)


def test_verify_rust_analyzer_fails_closed_on_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "ra.gz"
    archive.write_bytes(b"tampered")
    monkeypatch.setattr(
        provider_setup, "_rust_analyzer_artifact_name", lambda: ("ra.gz", "linux/x86_64")
    )
    monkeypatch.setattr(provider_setup, "_RUST_ANALYZER_SHA256", {"linux/x86_64": "a" * 64})
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        provider_setup._verify_rust_analyzer_checksum(archive)


def test_verify_rust_analyzer_passes_on_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    archive = tmp_path / "ra.gz"
    archive.write_bytes(b"good-bytes")
    monkeypatch.setattr(
        provider_setup, "_rust_analyzer_artifact_name", lambda: ("ra.gz", "linux/x86_64")
    )
    monkeypatch.setattr(
        provider_setup,
        "_RUST_ANALYZER_SHA256",
        {"linux/x86_64": hashlib.sha256(b"good-bytes").hexdigest()},
    )
    monkeypatch.delenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", raising=False)
    provider_setup._verify_rust_analyzer_checksum(archive)  # no raise


def test_verify_rust_analyzer_opt_out_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "ra.gz"
    archive.write_bytes(b"whatever")
    monkeypatch.setattr(provider_setup, "_RUST_ANALYZER_SHA256", {})
    monkeypatch.setenv("TG_ALLOW_UNVERIFIED_TOOLCHAIN", "1")
    provider_setup._verify_rust_analyzer_checksum(archive)  # opt-out -> no raise


def test_extract_rust_analyzer_exe_from_zip(tmp_path: Path) -> None:
    import zipfile

    zpath = tmp_path / "ra.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("rust-analyzer.exe", b"EXE-PAYLOAD")
        zf.writestr("rust_analyzer.pdb", b"PDB-IGNORED")
    dest = tmp_path / "out" / "rust-analyzer.exe"
    provider_setup._extract_rust_analyzer_exe_from_zip(zpath, dest)
    assert dest.read_bytes() == b"EXE-PAYLOAD"


def test_supported_lsp_languages_should_include_managed_provider_matrix() -> None:
    assert provider_setup.supported_lsp_languages() == [
        "python",
        "javascript",
        "typescript",
        "go",
        "rust",
        "java",
        "c",
        "cpp",
        "csharp",
        "php",
        "kotlin",
        "swift",
        "lua",
    ]


def test_managed_provider_command_should_resolve_node_and_bin_providers(tmp_path: Path) -> None:
    root = tmp_path / "providers"
    node_bin = root / "node-packages" / "node_modules" / ".bin"
    managed_bin = root / "bin"
    cmd_suffix = ".cmd" if provider_setup.is_windows() else ""
    exe_suffix = ".exe" if provider_setup.is_windows() else ""
    node_bin.mkdir(parents=True)
    managed_bin.mkdir(parents=True)
    (node_bin / f"pyright-langserver{cmd_suffix}").write_text("", encoding="utf-8")
    (node_bin / f"typescript-language-server{cmd_suffix}").write_text("", encoding="utf-8")
    (node_bin / f"intelephense{cmd_suffix}").write_text("", encoding="utf-8")
    (managed_bin / f"gopls{exe_suffix}").write_text("", encoding="utf-8")
    (managed_bin / f"rust-analyzer{exe_suffix}").write_text("", encoding="utf-8")
    (managed_bin / f"csharp-ls{exe_suffix}").write_text("", encoding="utf-8")

    assert provider_setup.managed_provider_command("python", managed_root=root) == [
        str(node_bin / f"pyright-langserver{cmd_suffix}"),
        "--stdio",
    ]
    assert provider_setup.managed_provider_command("ts", managed_root=root) == [
        str(node_bin / f"typescript-language-server{cmd_suffix}"),
        "--stdio",
    ]
    assert provider_setup.managed_provider_command("php", managed_root=root) == [
        str(node_bin / f"intelephense{cmd_suffix}"),
        "--stdio",
    ]
    assert provider_setup.managed_provider_command("go", managed_root=root) == [
        str(managed_bin / f"gopls{exe_suffix}")
    ]
    assert provider_setup.managed_provider_command("rust", managed_root=root) == [
        str(managed_bin / f"rust-analyzer{exe_suffix}")
    ]
    assert provider_setup.managed_provider_command("csharp", managed_root=root) == [
        str(managed_bin / f"csharp-ls{exe_suffix}")
    ]


def test_managed_provider_env_should_prefix_managed_node_runtime_for_node_shims(
    tmp_path: Path,
) -> None:
    root = tmp_path / "providers"
    node_runtime = root / "node-runtime"
    if provider_setup.is_windows():
        node_path_entry = node_runtime
    else:
        node_path_entry = node_runtime / "bin"
    node_bin = root / "node-packages" / "node_modules" / ".bin"
    node_bin.mkdir(parents=True)
    command = [str((node_bin / "pyright-langserver").resolve()), "--stdio"]

    (tmp_path / "system-path").mkdir()

    env = provider_setup.managed_provider_env(
        command,
        base_env={"PATH": str(tmp_path / "system-path")},
        workspace_root=tmp_path / "repo",
        managed_root=root,
    )

    assert env["PATH"].split(provider_setup.os.pathsep)[:2] == [
        str(node_path_entry),
        str((root / "bin").resolve()),
    ]
    assert env["PATH"].endswith("system-path")


def test_managed_provider_env_should_strip_python_runtime_vars_for_managed_node_shims(
    tmp_path: Path,
) -> None:
    root = tmp_path / "providers"
    node_bin = root / "node-packages" / "node_modules" / ".bin"
    node_bin.mkdir(parents=True)
    command = [str((node_bin / "pyright-langserver").resolve()), "--stdio"]

    (tmp_path / "system-path").mkdir()

    env = provider_setup.managed_provider_env(
        command,
        base_env={
            "PATH": str(tmp_path / "system-path"),
            "PYTHONHOME": r"C:\stale-python",
            "PYTHONPATH": r"C:\stale-python\Lib",
            "VIRTUAL_ENV": r"C:\stale-venv",
            "__PYVENV_LAUNCHER__": r"C:\stale-venv\python.exe",
        },
        managed_root=root,
        workspace_root=tmp_path / "repo",
    )

    assert "PYTHONHOME" not in env
    assert "PYTHONPATH" not in env
    assert "VIRTUAL_ENV" not in env
    assert "__PYVENV_LAUNCHER__" not in env
    assert env["PATH"].endswith("system-path")


def test_managed_provider_env_should_preserve_python_runtime_vars_for_path_providers(
    tmp_path: Path,
) -> None:
    root = tmp_path / "providers"
    command = [str((tmp_path / "path-provider" / "pyright-langserver").resolve()), "--stdio"]
    base_env = {
        "PATH": str(tmp_path / "system-path"),
        "PYTHONHOME": r"C:\custom-python",
        "PYTHONPATH": r"C:\custom-python\Lib",
        "VIRTUAL_ENV": r"C:\custom-venv",
        "__PYVENV_LAUNCHER__": r"C:\custom-venv\python.exe",
    }

    (tmp_path / "system-path").mkdir()

    env = provider_setup.managed_provider_env(
        command,
        base_env=base_env,
        managed_root=root,
        workspace_root=tmp_path / "repo",
    )

    assert env == {**base_env, "NoDefaultCurrentDirectoryInExePath": "1"}


@pytest.mark.parametrize(
    ("language", "binary_name", "expected_command"),
    [
        ("java", "jdtls", "jdtls"),
        ("c", "clangd", "clangd"),
        ("cpp", "clangd", "clangd"),
        ("kotlin", "kotlin-lsp", "kotlin-lsp"),
        ("lua", "lua-language-server", "lua-language-server"),
    ],
)
def test_path_provider_command_should_resolve_extended_path_binaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    language: str,
    binary_name: str,
    expected_command: str,
) -> None:
    suffix = ".exe" if provider_setup.os.name == "nt" else ""
    installed = tmp_path / "installed" / f"{binary_name}{suffix}"
    installed.parent.mkdir()
    installed.write_bytes(b"not a program")  # found, never run
    installed.chmod(0o755)
    monkeypatch.setenv("PATH", str(installed.parent))
    monkeypatch.setenv("PATHEXT", ".EXE")

    command = provider_setup.path_provider_command(language, workspace_root=tmp_path / "repo")

    assert command is not None and len(command) == 1
    assert provider_setup.os.path.samefile(command[0], installed)
    assert Path(command[0]).stem == expected_command


def test_resolved_provider_command_should_prefer_managed_over_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "providers"
    node_bin = root / "node-packages" / "node_modules" / ".bin"
    suffix = ".cmd" if provider_setup.is_windows() else ""
    node_bin.mkdir(parents=True)
    managed_pyright = node_bin / f"pyright-langserver{suffix}"
    managed_pyright.write_text("", encoding="utf-8")
    monkeypatch.setattr(provider_setup.shutil, "which", lambda _candidate: "/usr/bin/path-lsp")

    command = provider_setup.resolved_provider_command("python", managed_root=root)

    assert command == [str(managed_pyright), "--stdio"]


def test_ensure_node_packages_should_install_pinned_package_specs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "providers"
    captured: dict[str, list[str]] = {}

    def _fake_run_checked(command: list[str], *, cwd: Path | None = None) -> None:
        captured["command"] = command
        suffix = ".cmd" if provider_setup.is_windows() else ""
        node_bin = root / "node-packages" / "node_modules" / ".bin"
        node_bin.mkdir(parents=True)
        for binary in ("pyright-langserver", "typescript-language-server", "intelephense"):
            (node_bin / f"{binary}{suffix}").write_text("", encoding="utf-8")

    monkeypatch.setattr(provider_setup, "_ensure_node_runtime", lambda _root: root)
    monkeypatch.setattr(provider_setup, "_run_checked", _fake_run_checked)

    provider_setup._ensure_node_packages(root)

    assert "pyright@1.1.409" in captured["command"]
    assert "typescript@6.0.3" in captured["command"]
    assert "typescript-language-server@5.1.3" in captured["command"]
    assert "intelephense@1.18.0" in captured["command"]
    # Supply-chain: lifecycle/binding.gyp scripts must be disabled (pure-JS providers need none).
    assert "--ignore-scripts" in captured["command"]


def test_install_managed_lsp_providers_should_not_mutate_toolchains_by_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "providers"

    monkeypatch.setattr(provider_setup, "_ensure_node_packages", lambda _root: None)
    monkeypatch.setattr(
        provider_setup,
        "_ensure_rust_analyzer",
        lambda _root: (_ for _ in ()).throw(AssertionError("rustup should not run")),
    )
    monkeypatch.setattr(
        provider_setup,
        "_ensure_gopls",
        lambda _root: (_ for _ in ()).throw(AssertionError("go install should not run")),
    )
    monkeypatch.setattr(
        provider_setup,
        "_ensure_csharp_ls",
        lambda _root: (_ for _ in ()).throw(AssertionError("dotnet should not run")),
    )
    monkeypatch.setattr(
        provider_setup,
        "resolved_provider_command",
        lambda _language, *, managed_root=None: None,
    )

    payload = provider_setup.install_managed_lsp_providers(
        python_executable="python",
        managed_root=root,
    )

    assert payload["include_toolchain_providers"] is False
    assert "install_errors" not in payload


def test_install_managed_lsp_providers_should_return_status_without_network(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    root = tmp_path / "providers"

    monkeypatch.setattr(provider_setup, "_ensure_node_packages", lambda _root: None)
    monkeypatch.setattr(
        provider_setup, "_ensure_rust_analyzer", lambda _root: root / "bin" / "rust-analyzer"
    )
    monkeypatch.setattr(provider_setup, "_ensure_gopls", lambda _root: root / "bin" / "gopls")
    monkeypatch.setattr(
        provider_setup, "_ensure_csharp_ls", lambda _root: root / "bin" / "csharp-ls"
    )

    def _fake_resolved(language: str, *, managed_root: Path | None = None) -> list[str] | None:
        mapping = {
            "python": [
                str(root / "node-packages" / "node_modules" / ".bin" / "pyright-langserver"),
                "--stdio",
            ],
            "javascript": [
                str(
                    root / "node-packages" / "node_modules" / ".bin" / "typescript-language-server"
                ),
                "--stdio",
            ],
            "typescript": [
                str(
                    root / "node-packages" / "node_modules" / ".bin" / "typescript-language-server"
                ),
                "--stdio",
            ],
            "go": [str(root / "bin" / "gopls")],
            "rust": [str(root / "bin" / "rust-analyzer")],
            "java": ["/usr/bin/jdtls"],
            "c": ["/usr/bin/clangd"],
            "cpp": ["/usr/bin/clangd"],
            "csharp": [str(root / "bin" / "csharp-ls")],
            "php": [
                str(root / "node-packages" / "node_modules" / ".bin" / "intelephense"),
                "--stdio",
            ],
            "kotlin": ["/usr/bin/kotlin-lsp"],
            "swift": ["/usr/bin/sourcekit-lsp"],
            "lua": ["/usr/bin/lua-language-server"],
        }
        return mapping.get(language)

    monkeypatch.setattr(provider_setup, "resolved_provider_command", _fake_resolved)

    payload = provider_setup.install_managed_lsp_providers(
        python_executable="python",
        managed_root=root,
        include_toolchain_providers=True,
    )

    assert payload["managed_provider_root"] == str(root.resolve())
    assert payload["include_toolchain_providers"] is True
    assert payload["providers"]["php"]["available"] is True
    assert payload["providers"]["php"]["command"][0].endswith("intelephense")
    assert payload["providers"]["go"]["command"][0].endswith("gopls")
    assert payload["providers"]["java"]["command_source"] == "path"
    assert payload["providers"]["csharp"]["command_source"] == "managed"
    assert payload["summary"]["available_count"] == len(provider_setup.supported_lsp_languages())
    assert payload["summary"]["total_count"] == len(provider_setup.supported_lsp_languages())
    assert payload["summary"]["missing_languages"] == []
    assert payload["summary"]["toolchain_opt_in_languages"] == []
    assert payload["summary"]["external_sdk_languages"] == []
    assert payload["summary"]["next_step_hint"] is None


def test_build_lsp_setup_summary_classifies_toolchain_opt_in_and_external_sdk_missing() -> None:
    supported = provider_setup.supported_lsp_languages()
    node_only = {"python", "javascript", "typescript", "php"}
    providers = {lang: {"available": lang in node_only} for lang in supported}

    summary = provider_setup._build_lsp_setup_summary(providers)

    assert summary["available_count"] == 4
    assert summary["total_count"] == len(supported)
    assert summary["available_languages"] == ["python", "javascript", "typescript", "php"]
    assert summary["toolchain_opt_in_languages"] == ["rust", "go", "csharp"]
    assert summary["external_sdk_languages"] == ["kotlin", "swift"]
    assert summary["next_step_hint"] == (
        "Optional toolchain LSPs not installed (rust, go, csharp; tree-sitter/text fallback active). "
        "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp'."
    )


def test_build_lsp_setup_summary_distinguishes_toolchain_only_vs_mixed_missing() -> None:
    supported = provider_setup.supported_lsp_languages()

    toolchain_only = {"rust", "go", "csharp"}
    tc_summary = provider_setup._build_lsp_setup_summary({
        lang: {"available": lang not in toolchain_only} for lang in supported
    })
    assert tc_summary["next_step_hint"] == (
        "Optional toolchain LSPs not installed (rust, go, csharp; tree-sitter fallback active). "
        "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp'."
    )

    go_kotlin = {"go", "kotlin"}
    mixed_summary = provider_setup._build_lsp_setup_summary({
        lang: {"available": lang not in go_kotlin} for lang in supported
    })
    assert mixed_summary["next_step_hint"] == (
        "Optional toolchain LSPs not installed (go; tree-sitter/text fallback active). "
        "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp'."
    )


def test_build_lsp_setup_summary_falls_back_to_external_hint_when_toolchains_present() -> None:
    supported = provider_setup.supported_lsp_languages()
    missing = {"kotlin", "swift"}
    providers = {lang: {"available": lang not in missing} for lang in supported}

    summary = provider_setup._build_lsp_setup_summary(providers)

    assert summary["available_count"] == len(supported) - 2
    assert summary["total_count"] == len(supported)
    assert summary["missing_languages"] == ["kotlin", "swift"]
    assert summary["toolchain_opt_in_languages"] == []
    assert summary["external_sdk_languages"] == ["kotlin", "swift"]
    assert summary["next_step_hint"] == (
        "Optional external LSPs not installed (kotlin, swift; text/regex fallback active). "
        "Run 'tg doctor --with-lsp' to inspect."
    )


def test_build_lsp_setup_summary_discloses_mixed_and_parser_only_external_fallbacks() -> None:
    supported = provider_setup.supported_lsp_languages()

    mixed_missing = {"java", "kotlin"}
    mixed_summary = provider_setup._build_lsp_setup_summary({
        lang: {"available": lang not in mixed_missing} for lang in supported
    })
    assert mixed_summary["next_step_hint"] == (
        "Optional external LSPs not installed (java, kotlin; tree-sitter/text fallback active). "
        "Run 'tg doctor --with-lsp' to inspect."
    )

    parser_only_missing = {"c", "cpp", "java"}
    parser_summary = provider_setup._build_lsp_setup_summary({
        lang: {"available": lang not in parser_only_missing} for lang in supported
    })
    assert parser_summary["next_step_hint"] == (
        "Optional external LSPs not installed (java, c, cpp; tree-sitter fallback active). "
        "Run 'tg doctor --with-lsp' to inspect."
    )


def test_lsp_setup_cli_human_output_prints_summary_and_hint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    supported = provider_setup.supported_lsp_languages()
    available = {"python", "javascript", "typescript", "php"}
    providers = {
        lang: {
            "command": [f"/managed/{lang}"] if lang in available else None,
            "available": lang in available,
            "command_source": "managed" if lang in available else "missing",
            "install_error": None,
        }
        for lang in supported
    }
    fake_payload = {
        "python_executable": "python",
        "managed_provider_root": str(tmp_path),
        "include_toolchain_providers": False,
        "node": {"installed": True},
        "providers": providers,
        "summary": provider_setup._build_lsp_setup_summary(providers),
    }
    monkeypatch.setattr(
        provider_setup,
        "install_managed_lsp_providers",
        lambda **_kwargs: fake_payload,
    )

    result = CliRunner().invoke(app, ["lsp-setup"])

    assert result.exit_code == 0, result.output
    assert f"LSP providers available: 4/{len(supported)}" in result.output
    assert (
        "Hint: Optional toolchain LSPs not installed "
        "(rust, go, csharp; tree-sitter/text fallback active). "
        "Run 'tg lsp-setup --include-toolchain-providers' or 'tg doctor --with-lsp'."
        in result.output
    )


def test_find_on_path_returns_an_absolute_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    name = "rust-analyzer.exe" if provider_setup.os.name == "nt" else "rust-analyzer"
    installed = tmp_path / "tools" / name
    installed.parent.mkdir()
    installed.write_bytes(b"not a program")  # found, never run
    installed.chmod(0o755)
    monkeypatch.setenv("PATHEXT", ".EXE")
    # A drive-relative PATH entry ("\\Users\\...") is not absolute, so it is not used.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", provider_setup.os.pathsep.join(["tools", str(installed.parent)]))

    resolved = provider_setup._find_on_path(["rust-analyzer"], tmp_path / "repo")

    assert resolved is not None and provider_setup.os.path.isabs(resolved)
    assert provider_setup.os.path.samefile(resolved, installed)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.invalid/node.tar.gz",
        "file:///etc/passwd",
        "ftp://example.invalid/node.tar.gz",
        "",
    ],
)
def test_download_rejects_non_https_urls(tmp_path: Path, bad_url: str) -> None:
    destination = tmp_path / "node.tar.gz"
    with pytest.raises(ValueError, match="non-HTTPS"):
        provider_setup._download(bad_url, destination)
    assert not destination.exists()


def test_download_exceeds_total_deadline_raises_runtime_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import itertools

    class _FakeDripResponse:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = iter(chunks)

        def __enter__(self) -> _FakeDripResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self, _size: int = -1) -> bytes:
            return next(self._chunks, b"")

    monkeypatch.setattr(
        provider_setup.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: _FakeDripResponse([b"a" * 8, b"b" * 8]),
    )
    monkeypatch.setenv("TG_LSP_DOWNLOAD_DEADLINE_S", "1")
    monotonic_values = itertools.chain([0.0, 0.5], itertools.repeat(5.0))
    monkeypatch.setattr(provider_setup.time, "monotonic", lambda: next(monotonic_values))

    destination = tmp_path / "node.tar.gz"
    with pytest.raises(RuntimeError, match="deadline"):
        provider_setup._download("https://example.invalid/node.tar.gz", destination)

    assert not destination.exists()
    assert list(tmp_path.glob(".tg-download-*")) == []


def test_download_zero_deadline_raises_runtime_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io

    monkeypatch.setattr(
        provider_setup.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: io.BytesIO(b"payload"),
    )
    monkeypatch.setenv("TG_LSP_DOWNLOAD_DEADLINE_S", "0")

    destination = tmp_path / "node.tar.gz"
    with pytest.raises(RuntimeError, match="deadline"):
        provider_setup._download("https://example.invalid/node.tar.gz", destination)

    assert not destination.exists()


def test_safe_extract_tar_rejects_hardlink_escaping_destination(tmp_path: Path) -> None:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        link = tarfile.TarInfo("a/b/c")
        link.type = tarfile.LNKTYPE
        link.linkname = "../../outside"
        tf.addfile(link)
    buf.seek(0)

    # Mode 1: Python 3.12+ filter="data" path — pre-check must reject before extractall runs.
    dest_filtered = tmp_path / "dest_filtered"
    dest_filtered.mkdir()
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r") as tf:
        extract_calls: list[tuple[object, object]] = []
        original_extractall = tf.extractall

        def _spy_extractall(*args: object, **kwargs: object) -> object:
            extract_calls.append((args, kwargs))
            return original_extractall(*args, **kwargs)

        tf.extractall = _spy_extractall  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="escapes destination"):
            provider_setup._safe_extract_tar(tf, dest_filtered)
        assert extract_calls == []

    # Mode 2: Simulated Python < 3.12 without filter="data" support — manual guard must reject.
    dest_unfiltered = tmp_path / "dest_unfiltered"
    dest_unfiltered.mkdir()
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r") as tf:
        fallback_calls: list[tuple[object, object]] = []

        def _no_filter_extractall(path: object = ".", **kwargs: object) -> None:
            if "filter" in kwargs:
                raise TypeError("unexpected keyword argument 'filter'")
            fallback_calls.append((path, kwargs))

        tf.extractall = _no_filter_extractall  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="escapes destination"):
            provider_setup._safe_extract_tar(tf, dest_unfiltered)
        assert fallback_calls == []


def test_safe_extract_tar_allows_valid_hardlink_with_and_without_filter_data(
    tmp_path: Path,
) -> None:
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        payload = b"hello-node"
        file_info = tarfile.TarInfo("pkg/a/target.txt")
        file_info.size = len(payload)
        tf.addfile(file_info, io.BytesIO(payload))

        link_info = tarfile.TarInfo("pkg/a/b/c")
        link_info.type = tarfile.LNKTYPE
        link_info.linkname = "pkg/a/target.txt"
        tf.addfile(link_info)

    dest_filtered = tmp_path / "filtered"
    dest_filtered.mkdir()
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r") as tf:
        provider_setup._safe_extract_tar(tf, dest_filtered)
    assert (dest_filtered / "pkg" / "a" / "b" / "c").read_bytes() == b"hello-node"

    dest_fallback = tmp_path / "fallback"
    dest_fallback.mkdir()
    with tarfile.open(fileobj=io.BytesIO(buf.getvalue()), mode="r") as tf:
        original_extractall = tf.extractall

        def _legacy_extractall(*args: object, **kwargs: object) -> object:
            if "filter" in kwargs:
                raise TypeError("unexpected keyword argument 'filter'")
            return original_extractall(*args, **kwargs)

        tf.extractall = _legacy_extractall  # type: ignore[method-assign]
        provider_setup._safe_extract_tar(tf, dest_fallback)
    assert (dest_fallback / "pkg" / "a" / "b" / "c").read_bytes() == b"hello-node"


def test_safe_extract_tar_and_zip_reject_oversized_uncompressed_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io
    import tarfile
    import zipfile

    monkeypatch.setattr(provider_setup, "_MAX_TOOLCHAIN_EXTRACTED_BYTES", 100)

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tf:
        for idx in range(2):
            data = b"x" * 60
            info = tarfile.TarInfo(f"dir/f{idx}.bin")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    tar_dest = tmp_path / "tar_dest"
    tar_dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(tar_buf.getvalue()), mode="r") as tf:
        with pytest.raises(RuntimeError, match="exceeds 100 bytes"):
            provider_setup._safe_extract_tar(tf, tar_dest)
    assert list(tar_dest.iterdir()) == []

    zip_path = tmp_path / "bomb.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("dir/f0.bin", b"x" * 60)
        zf.writestr("dir/f1.bin", b"x" * 60)
    zip_dest = tmp_path / "zip_dest"
    zip_dest.mkdir()
    with zipfile.ZipFile(zip_path) as zf:
        with pytest.raises(RuntimeError, match="exceeds 100 bytes"):
            provider_setup._safe_extract_zip(zf, zip_dest)
    assert list(zip_dest.iterdir()) == []


def test_managed_provider_js_entrypoint_rejects_bin_escape(tmp_path: Path) -> None:
    root = tmp_path / "providers"
    pkg_dir = root / "node-packages" / "node_modules" / "pyright"
    pkg_dir.mkdir(parents=True)
    outside = root / "outside.js"
    outside.write_text("evil", encoding="utf-8")

    (pkg_dir / "package.json").write_text(
        '{"bin": {"pyright-langserver": "../../../outside.js"}}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes package directory"):
        provider_setup.managed_provider_js_entrypoint("pyright-langserver", root)

    (pkg_dir / "package.json").write_text(
        '{"bin": "../../../missing-outside.js"}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="escapes package directory"):
        provider_setup.managed_provider_js_entrypoint("pyright-langserver", root)

    # Positive control: bin inside package_dir resolves cleanly.
    entry_rel = pkg_dir / "dist" / "index.js"
    entry_rel.parent.mkdir(parents=True)
    entry_rel.write_text("ok", encoding="utf-8")
    (pkg_dir / "package.json").write_text(
        '{"bin": {"pyright-langserver": "dist/index.js"}}',
        encoding="utf-8",
    )
    assert provider_setup.managed_provider_js_entrypoint("pyright-langserver", root) == (
        entry_rel.resolve()
    )


def test_ensure_node_runtime_uses_index_lock_and_double_checks_inside_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from contextlib import contextmanager

    root = tmp_path / "providers"
    node_exe = provider_setup._node_executable(root)
    lock_paths: list[Path] = []
    download_calls: list[str] = []

    @contextmanager
    def _fake_lock(lock_path: Path, **_kwargs: object):
        lock_paths.append(lock_path)
        node_exe.parent.mkdir(parents=True, exist_ok=True)
        node_exe.write_text("installed-by-winner", encoding="utf-8")
        yield None

    monkeypatch.setattr(provider_setup, "index_lock", _fake_lock)
    monkeypatch.setattr(
        provider_setup,
        "_download",
        lambda url, _dest: download_calls.append(url),
    )

    result = provider_setup._ensure_node_runtime(root)
    assert result == provider_setup._node_runtime_dir(root)
    assert lock_paths == [root / ".node-runtime.lock"]
    assert download_calls == []


def test_subprocess_calls_enforce_timeouts_and_handle_timeout_expired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    seen_timeouts: list[object] = []

    def _timeout_run(cmd: list[str], **kwargs: object) -> object:
        seen_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout") or 0)

    monkeypatch.setattr(provider_setup, "is_windows", lambda: False)
    monkeypatch.setattr(provider_setup.subprocess, "run", _timeout_run)

    with pytest.raises(RuntimeError, match="timed out after 300s"):
        provider_setup._run_checked(["npm", "install"])

    monkeypatch.setattr(
        provider_setup.shutil,
        "which",
        lambda name: {
            "go": "/usr/bin/go",
            "dotnet": "/usr/bin/dotnet",
        }.get(name),
    )
    assert provider_setup._find_go_binary_name(tmp_path, "gopls") is None

    with pytest.raises(RuntimeError, match="timed out after 300s"):
        provider_setup._ensure_csharp_ls(tmp_path)

    monkeypatch.setattr(provider_setup, "sys_platform", lambda: "darwin")
    xcrun = tmp_path / "xcode" / ("xcrun.exe" if provider_setup.os.name == "nt" else "xcrun")
    xcrun.parent.mkdir()
    xcrun.write_bytes(b"not a program")  # subprocess.run is faked: found, never run
    xcrun.chmod(0o755)
    monkeypatch.setenv("PATH", str(xcrun.parent))
    monkeypatch.setenv("PATHEXT", ".EXE")
    assert provider_setup._swift_command(tmp_path / "repo") is None

    assert seen_timeouts == [300, 15, 300, 15]
