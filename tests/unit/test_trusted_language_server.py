"""tg runs the language servers on PATH, never one supplied by the repository it inspects.

The stand-in servers only append to a marker file inside ``tmp_path``.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from tensor_grep.cli import lsp_external_provider, lsp_provider_setup, rustup_proxy
from tensor_grep.cli.navigation import lsp_hints

_WINDOWS = os.name == "nt"


def _plant(directory: Path, name: str, suffix: str = ".cmd") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if _WINDOWS:
        program = directory / (name + suffix)
        program.write_text('@echo ran>>"%TG_TEST_MARKER%"\n@exit /b 1\n', "utf-8")
    else:
        program = directory / name
        program.write_text('#!/bin/sh\necho ran >> "$TG_TEST_MARKER"\nexit 1\n', "utf-8")
        program.chmod(0o755)
    return program


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    (tmp_path / "away").mkdir()
    monkeypatch.chdir(tmp_path / "away")
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("TG_TEST_MARKER", str(tmp_path / "marker"))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(tmp_path / "managed"))
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo"))
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path / "rustup"))
    rustup_proxy.clear_rustup_proxy_caches()
    return repository


def _path(monkeypatch: pytest.MonkeyPatch, *entries: object) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(str(entry) for entry in entries))


def _same(command: list[str] | None, program: Path) -> bool:
    return command is not None and os.path.samefile(command[0], program)


@pytest.mark.parametrize("case", ["cwd-is-repo", "path-entry-in-repo", "relative-entries"])
def test_repository_server_is_never_started(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "path-entry-in-repo":
        planted = _plant(repo / "tools", "clangd")
        _path(monkeypatch, planted.parent)
    else:
        planted = _plant(repo, "clangd")
        monkeypatch.chdir(repo)
        _path(monkeypatch, *([".", ""] if case == "relative-entries" else []), repo)

    command = lsp_provider_setup.path_provider_command("c", workspace_root=repo)
    manager = lsp_external_provider.ExternalLSPProviderManager()
    try:
        status = manager.provider_status(
            language="c", workspace_root=repo, verify_health=True, probe_timeout_seconds=5.0
        )
    finally:
        manager.stop_all()

    assert not (tmp_path / "marker").exists()
    assert command is None
    assert status["available"] is False
    assert f"ignored clangd at {planted}: inside the repository".lower() in (
        str(status["last_error"]).lower()
    )


@pytest.mark.parametrize("language", ["python", "c", "rust", "lua"])
def test_later_server_on_path_is_used(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    name = {
        "python": "pyright-langserver",
        "c": "clangd",
        "rust": "rust-analyzer",
        "lua": "lua-language-server",
    }[language]
    planted = _plant(repo / "tools", name)
    installed = _plant(tmp_path / "installed", name)
    _path(monkeypatch, planted.parent, installed.parent)

    command = lsp_provider_setup.resolved_provider_command(language, workspace_root=repo)

    assert _same(command, installed)


@pytest.mark.skipif(not _WINDOWS, reason="PATHEXT is a Windows rule")
@pytest.mark.parametrize(("pathext", "suffix"), [(".CMD;.EXE", ".cmd"), (".EXE;.CMD", ".exe")])
def test_pathext_order_decides(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, pathext: str, suffix: str
) -> None:
    for extension in (".cmd", ".exe"):
        _plant(tmp_path / "installed", "clangd", extension)
    _path(monkeypatch, tmp_path / "installed")
    monkeypatch.setenv("PATHEXT", pathext)

    command = lsp_provider_setup.path_provider_command("c", workspace_root=repo)

    assert command is not None and command[0].lower().endswith("clangd" + suffix)


@pytest.mark.parametrize("where", ["path", "cargo-home", "current-directory"])
def test_repository_rust_analyzer_is_not_used(
    repo: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    suffix = ".exe" if where == "cargo-home" else ".cmd"
    planted = _plant(repo / "cargo" / "bin", "rust-analyzer", suffix)
    if where == "cargo-home":
        monkeypatch.setenv("CARGO_HOME", str(repo / "cargo"))
        _path(monkeypatch)
    elif where == "path":
        _path(monkeypatch, planted.parent)
    else:
        monkeypatch.chdir(planted.parent)
        _path(monkeypatch, ".", planted.parent)

    assert lsp_provider_setup.path_provider_command("rust", workspace_root=repo) is None
    with pytest.raises(FileNotFoundError) as refused:
        lsp_external_provider._provider_command("rust", workspace_root=repo)
    assert "ignored rust-analyzer at " in str(refused.value)
    assert "inside the repository" in str(refused.value)


def test_rust_analyzer_cache_follows_the_workspace(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = _plant(repo / "tools", "rust-analyzer")
    _path(monkeypatch, program.parent)
    other = tmp_path / "other"
    other.mkdir()

    assert _same(lsp_provider_setup.path_provider_command("rust", workspace_root=other), program)
    assert lsp_provider_setup.path_provider_command("rust", workspace_root=repo) is None
    monkeypatch.chdir(program.parent)
    assert lsp_provider_setup.path_provider_command("rust", workspace_root=other) is None


def test_repository_xcrun_and_sourcekit_are_not_used(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suffix = ".exe"
    _path(
        monkeypatch,
        _plant(repo / "tools", "xcrun", suffix).parent,
        _plant(repo / "tools", "sourcekit-lsp", suffix).parent,
    )
    monkeypatch.setattr(lsp_provider_setup, "sys_platform", lambda: "darwin")
    monkeypatch.setattr(lsp_hints, "_DARWIN_SWIFT_PATHS", ())  # a Mac with Xcode has its own copy
    started: list[object] = []
    monkeypatch.setattr(lsp_provider_setup.subprocess, "run", lambda *a, **_k: started.append(a))

    assert lsp_provider_setup.path_provider_command("swift", workspace_root=repo) is None
    hint = lsp_hints.resolve_lsp_command("swift", workspace_root=repo)

    assert not started
    assert hint["available"] is False and not hint.get("indeterminate")


def _script(directory: Path, name: str, windows: str, posix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if _WINDOWS:
        program = directory / f"{name}.cmd"
        program.write_text(f"@{windows}\n", "utf-8")
    else:
        program = directory / name
        program.write_text(f"#!/bin/sh\n{posix}\n", "utf-8")
        program.chmod(0o755)
    return program


@pytest.mark.parametrize("where", ["repository-root", "path-entry", "relative-entry", "shell"])
def test_server_cannot_start_a_repository_program(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    if where == "shell" and not _WINDOWS:
        pytest.skip(".cmd servers are a Windows matter")
    legit = tmp_path / "legit"
    monkeypatch.setenv("TG_LEGIT_MARKER", str(legit))
    installed = tmp_path / "installed"
    # An npm-style shim: the installed server starts its interpreter by bare name.
    _script(installed, "clangd", "node", "exec node")
    _script(installed, "node", 'echo ran>>"%TG_LEGIT_MARKER%"', 'echo ran >> "$TG_LEGIT_MARKER"')
    entries: list[object] = [installed]
    if where == "repository-root":
        _plant(repo, "node")
    elif where == "path-entry":
        entries.insert(0, _plant(repo / "tools", "node").parent)
    elif where == "relative-entry":
        _plant(repo, "node")
        entries.insert(0, ".")
    else:
        # Not a program that can run cmd.exe's arguments: the shim fails if this is picked.
        shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe", repo / "cmd.exe")
        monkeypatch.chdir(repo)
    _path(monkeypatch, *entries)

    manager = lsp_external_provider.ExternalLSPProviderManager()
    try:
        manager.provider_status(
            language="c", workspace_root=repo, verify_health=True, probe_timeout_seconds=10.0
        )
    finally:
        manager.stop_all()

    assert not (tmp_path / "marker").exists()
    assert legit.exists()


def _rustup_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cargo_bin = tmp_path / "cargo" / "bin"
    cargo_bin.mkdir(parents=True)
    suffix = ".exe" if _WINDOWS else ""
    for name in ("rustup", "rust-analyzer"):
        (cargo_bin / f"{name}{suffix}").write_bytes(b"RUSTUP-PROXY" * 64)  # never run
        (cargo_bin / f"{name}{suffix}").chmod(0o755)
    (tmp_path / "rustup").mkdir()
    (tmp_path / "rustup" / "settings.toml").write_text('default_toolchain = "stable"\n', "utf-8")
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    _path(monkeypatch, cargo_bin)
    return cargo_bin / f"rust-analyzer{suffix}"


def _toml_path(toolchain: object) -> str:
    return f"[toolchain]\npath = '{toolchain}'\n"


@pytest.mark.parametrize(
    "case",
    [
        "toml",
        "legacy",
        "legacy-beside-toml",
        "bom",
        "oversized",
        "relative",
        "share",
    ],
)
def test_repository_rust_toolchain_is_not_used(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _rustup_proxy(tmp_path, monkeypatch)
    toolchain = repo / "tc"
    name, content = "rust-toolchain.toml", _toml_path(toolchain)
    if case == "legacy":
        name, content = "rust-toolchain", f"{toolchain}\n"
    elif case == "legacy-beside-toml":
        (repo / name).write_text('[toolchain]\nchannel = "stable"\n', "utf-8")
        name, content = "rust-toolchain", f"{toolchain}\n"
    elif case == "bom":
        content = "\ufeff" + content
    elif case == "oversized":
        content += "#" * 70_000
    elif case == "relative":
        content = _toml_path("tc")
    elif case == "share":
        content = _toml_path(r"\\localhost\no-such-share\tc")
        if not _WINDOWS:
            pytest.skip("UNC paths are a Windows matter")
    (repo / name).write_text(content, "utf-8")
    workspace = repo / "crate"
    workspace.mkdir()

    assert lsp_provider_setup.path_provider_command("rust", workspace_root=workspace) is None
    with pytest.raises(FileNotFoundError) as refused:
        lsp_external_provider._provider_command("rust", workspace_root=workspace)
    assert str(repo / name) in str(refused.value)
    env = lsp_provider_setup.managed_provider_env(["server"], workspace_root=workspace)
    assert env["RUSTUP_TOOLCHAIN"] == "stable"  # for a server that runs cargo itself


@pytest.mark.skipif(not _WINDOWS, reason="UNC paths are a Windows matter")
@pytest.mark.parametrize(
    "prefix",
    ["\\\\?\\unc\\", "\\\\?\\GLOBALROOT\\Device\\Mup\\"],
    ids=["lowercase-unc", "globalroot"],
)
def test_toolchain_on_a_reachable_share_is_not_used(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    toolchain = tmp_path / "shared-tc"  # outside the repository: only the spelling refuses it
    (toolchain / "bin").mkdir(parents=True)
    (toolchain / "bin" / "rust-analyzer.exe").write_bytes(b"never run")
    drive, rest = os.path.splitdrive(toolchain)
    admin_share = rf"localhost\{drive[0]}${rest}"
    if not os.path.isdir("\\\\" + admin_share):
        pytest.skip("the local administrative share is not reachable")
    (repo / "rust-toolchain.toml").write_text(_toml_path(prefix + admin_share), "utf-8")

    assert not _proxy_is_used(repo, proxy)


def test_outside_rust_toolchain_and_later_analyzer_are_used(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    toolchain_file = repo / "rust-toolchain.toml"

    toolchain_file.write_text(_toml_path(tmp_path / "toolchains" / "mine"), "utf-8")
    (tmp_path / "toolchains" / "mine" / "bin").mkdir(parents=True)
    assert _same(lsp_provider_setup.path_provider_command("rust", workspace_root=repo), proxy)
    env = lsp_provider_setup.managed_provider_env(["server"], workspace_root=repo)
    assert "RUSTUP_TOOLCHAIN" not in env

    toolchain_file.write_text(_toml_path(repo / "tc"), "utf-8")
    later = _plant(tmp_path / "standalone", "rust-analyzer")
    _path(monkeypatch, proxy.parent, later.parent)
    assert _same(lsp_provider_setup.path_provider_command("rust", workspace_root=repo), later)


def test_hint_names_the_ignored_server(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    planted = _plant(repo / "tools", "clangd")
    _path(monkeypatch, planted.parent)

    hint = lsp_hints.build_missing_lsp_hint(["c"], workspace_root=repo)

    assert hint is not None and "not installed" not in hint
    assert f"ignored clangd at {planted}: inside the repository".lower() in hint.lower()


def _proxy_is_used(workspace: Path, proxy: Path) -> bool:
    command = lsp_provider_setup.path_provider_command("rust", workspace_root=workspace)
    env = lsp_provider_setup.managed_provider_env(["server"], workspace_root=workspace)
    refused = "RUSTUP_TOOLCHAIN" in env
    assert refused is (command is None)
    return not refused and _same(command, proxy)


@pytest.mark.parametrize("name", ["rust-toolchain", "rust-toolchain.toml"])
@pytest.mark.parametrize(
    "body",
    [
        "[toolchain]\npath = '{}'\nx = \"\\e\"\n",  # an escape only TOML 1.1 has
        "toolchain = {{\n  path = '{}'\n}}\n",  # an inline table over several lines
        "[toolchain]\npath = '{}'\nx = " + "1" * 5000 + "\n",
    ],
    ids=["toml-1.1-escape", "multi-line-table", "huge-number"],
)
def test_toolchain_file_python_cannot_parse_is_refused(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, name: str, body: str
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    (repo / name).write_text(body.format(repo / "tc"), "utf-8")

    assert not _proxy_is_used(repo, proxy)


def test_huge_number_in_rustup_settings_does_not_raise(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    (tmp_path / "rustup" / "settings.toml").write_text("x = " + "1" * 5000 + "\n", "utf-8")

    assert _proxy_is_used(repo, proxy)


def test_folder_named_rust_toolchain_is_not_a_toolchain_file(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    (tmp_path / "rust-toolchain").mkdir()  # a clone of a repository with that name
    (repo / "rust-toolchain.toml").mkdir()

    assert _proxy_is_used(repo, proxy)


@pytest.mark.parametrize("honest", [True, False])
def test_symlinked_toolchain_file_is_read(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, honest: bool
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    target = tmp_path / "shared.toml"
    target.write_text(
        '[toolchain]\nchannel = "stable"\n' if honest else _toml_path(repo / "tc"), "utf-8"
    )
    try:
        (repo / "rust-toolchain.toml").symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create symbolic links")

    assert _proxy_is_used(repo, proxy) is honest


@pytest.mark.parametrize(
    ("case", "used"),
    [
        ("crate-folder", False),
        ("root-has-manifest", True),
        ("folder-without-manifest", True),
        ("honest-channel", True),
        ("too-many-crate-folders", False),
    ],
)
def test_toolchain_file_one_folder_down(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, case: str, used: bool
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    crate = repo / "crate"
    crate.mkdir()
    content = _toml_path(repo / "tc")
    if case == "honest-channel":
        content = '[toolchain]\nchannel = "nightly"\n'
    if case != "folder-without-manifest":
        (crate / "Cargo.toml").write_text("", "utf-8")
    if case == "root-has-manifest":
        (repo / "Cargo.toml").write_text("", "utf-8")
    if case == "too-many-crate-folders":
        content = '[toolchain]\nchannel = "nightly"\n'
        for number in range(rustup_proxy._MAX_CRATE_FOLDERS):
            (repo / f"c{number}").mkdir()
            (repo / f"c{number}" / "Cargo.toml").write_text("", "utf-8")
    (crate / "rust-toolchain.toml").write_text(content, "utf-8")

    assert _proxy_is_used(repo, proxy) is used


def _child_path(repo: Path, path: str) -> list[str]:
    env = lsp_provider_setup.managed_provider_env(
        ["server"], base_env={"PATH": path}, workspace_root=repo
    )
    return env["PATH"].split(os.pathsep)


@pytest.mark.skipif(not _WINDOWS, reason="the system directory is a Windows matter")
def test_child_path_keeps_the_system_directory_when_tg_starts_there(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = os.path.join(os.environ["SystemRoot"], "System32")
    monkeypatch.chdir(system)

    assert _child_path(repo, system) == [system]


@pytest.mark.skipif(not _WINDOWS, reason="PATH quoting is a Windows matter")
def test_child_path_keeps_a_quoted_folder_with_a_semicolon(tmp_path: Path, repo: Path) -> None:
    for folder in (tmp_path / "a;b", tmp_path / "c", repo / "d;e"):
        folder.mkdir()
    quoted = f'"{tmp_path / "a;b"}"'

    kept = _child_path(repo, f'{quoted};"{repo / "d;e"}";{tmp_path / "c"}')

    assert ";".join(kept) == f"{quoted};{tmp_path / 'c'}"


@pytest.mark.parametrize("override_on_subfolder", [False, True])
def test_hostile_toolchain_file_above_an_honest_one_is_refused(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, override_on_subfolder: bool
) -> None:
    # rustc starts in the folder of the crate manifest, above the folder tg was pointed at.
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    sub = repo / "sub"
    sub.mkdir()
    (repo / "Cargo.toml").write_text("", "utf-8")
    (repo / "rust-toolchain.toml").write_text(_toml_path(repo / "tc"), "utf-8")
    (sub / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "stable"\n', "utf-8")
    if override_on_subfolder:
        (tmp_path / "rustup" / "settings.toml").write_text(
            f'default_toolchain = "stable"\n[overrides]\n\'{sub}\' = "stable"\n', "utf-8"
        )

    assert not _proxy_is_used(sub, proxy)


@pytest.mark.parametrize(
    "content", ['[toolchain]\nchannel = "nightly"\n', None], ids=["channel", "outside-path"]
)
def test_harmless_toolchain_file_in_the_home_folder_is_accepted(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    proxy = _rustup_proxy(tmp_path, monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / "toolchains" / "mine" / "bin").mkdir(parents=True)
    (tmp_path / "rust-toolchain.toml").write_text(
        content or _toml_path(tmp_path / "toolchains" / "mine"), "utf-8"
    )
    (repo / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "stable"\n', "utf-8")

    assert _proxy_is_used(repo, proxy)


def test_missing_toolchain_folder_is_reported_as_missing(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _rustup_proxy(tmp_path, monkeypatch)
    toolchain = tmp_path / "no-such-toolchain"
    (repo / "rust-toolchain.toml").write_text(_toml_path(toolchain), "utf-8")

    with pytest.raises(FileNotFoundError) as refused:
        lsp_external_provider._provider_command("rust", workspace_root=repo)

    assert f"{toolchain / 'bin'} does not exist" in str(refused.value)
