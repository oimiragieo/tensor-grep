"""A home folder the user may not read must count as "not installed", never end in a traceback.

Real case: a container run with `--user 1000` while `HOME=/root`.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import (
    apply_policy,
    doctor_report,
    lsp_provider_setup,
    runtime_paths,
    rustup_proxy,
    session_root,
    symbols_cache_auth,
)
from tensor_grep.cli.main import app


def _projects(root: Path) -> Path:
    project = root / "project"
    (project / "src").mkdir(parents=True)
    (project / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (project / "src" / "lib.rs").write_text("pub fn beta() {}\n", encoding="utf-8")
    (project / "Cargo.toml").write_text('[package]\nname = "p"\n', encoding="utf-8")
    return project


def _point_home_at(home: Path, monkeypatch: pytest.MonkeyPatch, empty: Path) -> None:
    empty.mkdir()
    # Windows keeps the account folder it first works out in a process: ask before HOME moves,
    # or later tests in this worker find no signing key.
    with suppress(OSError):
        symbols_cache_auth._os_account_state_root()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in (
        "CARGO_HOME",
        "RUSTUP_HOME",
        "TENSOR_GREP_LSP_PROVIDER_HOME",
        "TG_SEMANTIC_MODEL_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    # No server on PATH, so every lookup goes on to the folders under home.
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")


@pytest.fixture
def refused_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make `stat` under home raise, as it does for a folder of another user (all systems)."""
    home = tmp_path / "home"
    home.mkdir()
    _point_home_at(home, monkeypatch, tmp_path / "empty")
    inside = os.path.normcase(os.path.realpath(home)) + os.sep

    def guard(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                if os.path.normcase(os.fsdecode(os.fspath(path))).startswith(inside):
                    raise PermissionError(13, "Permission denied", os.fsdecode(os.fspath(path)))
            return real(path, *args, **kwargs)

        return call

    for name in ("stat", "lstat"):
        monkeypatch.setattr(os, name, guard(getattr(os, name)))
    return tmp_path


def test_an_unreadable_provider_folder_holds_no_provider(refused_home: Path) -> None:
    for language in ("python", "javascript", "typescript", "php", "rust", "go", "csharp"):
        assert lsp_provider_setup.managed_provider_command(language) is None


def test_an_unreadable_cargo_folder_holds_no_rust_analyzer(refused_home: Path) -> None:
    assert rustup_proxy._find_primary_rust_analyzer() is None


@pytest.mark.parametrize(
    "command",
    [
        ["defs", "{project}", "alpha"],
        ["defs", "{project}", "beta"],
        ["defs", "{project}", "beta", "--provider", "lsp"],
        ["doctor", "{project}"],
        ["doctor", "{project}", "--with-lsp", "--json"],
    ],
)
def test_defs_and_doctor_finish_with_an_unreadable_home(
    refused_home: Path, command: list[str]
) -> None:
    project = _projects(refused_home)

    result = CliRunner().invoke(app, [part.format(project=project) for part in command])

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 0, result.output


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a folder the current user cannot enter",
)
@pytest.mark.parametrize(
    "command",
    [
        ["defs", "{project}", "alpha"],
        ["defs", "{project}", "beta"],
        ["defs", "{project}", "beta", "--provider", "lsp"],
        ["doctor", "{project}"],
        ["doctor", "{project}", "--with-lsp", "--json"],
    ],
)
def test_real_commands_finish_when_home_cannot_be_entered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    project = _projects(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    _point_home_at(home, monkeypatch, tmp_path / "empty")
    home.chmod(0)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "tensor_grep", *(p.format(project=project) for p in command)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    finally:
        home.chmod(0o700)

    assert "Traceback" not in completed.stderr, completed.stderr[-3000:]
    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]


def _refuse(target: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `stat` on ``target`` and everything under it raise, as for another user's folder."""
    refused = os.path.normcase(os.path.realpath(target))

    def guard(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                text = os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(path))))
                if text == refused or text.startswith(refused + os.sep):
                    raise PermissionError(13, "Permission denied", text)
            return real(path, *args, **kwargs)

        return call

    for name in ("stat", "lstat"):
        monkeypatch.setattr(os, name, guard(getattr(os, name)))


def _refuse_inside(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As a folder of mode 000: the folder itself can be seen, nothing in it."""
    real_folder = os.path.normcase(os.path.realpath(folder)) + os.sep

    def guard(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                text = os.path.normcase(os.path.abspath(os.fsdecode(os.fspath(path))))
                if text.startswith(real_folder):
                    raise PermissionError(13, "Permission denied", text)
            return real(path, *args, **kwargs)

        return call

    for name in ("stat", "lstat"):
        monkeypatch.setattr(os, name, guard(getattr(os, name)))


@pytest.mark.parametrize(
    "target",
    [
        "bin/tg",
        "bin/tg.exe",
        "project/.git",
        "project/.tg_cache",
        "project/.tensor-grep",
    ],
)
def test_doctor_finishes_when_one_thing_it_looks_at_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    project = _projects(tmp_path)
    _point_home_at(tmp_path / "home", monkeypatch, tmp_path / "empty")
    for name in ("tg", "tg.exe"):
        (tmp_path / "bin").mkdir(exist_ok=True)
        (tmp_path / "bin" / name).write_text("", encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    _refuse(tmp_path / target, monkeypatch)

    result = CliRunner().invoke(app, ["doctor", str(project), "--with-lsp", "--json"])

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 0, result.output


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no password database")
@pytest.mark.parametrize(
    "command",
    [
        ["defs", "{project}", "alpha"],
        ["doctor", "{project}", "--json"],
        ["search", "alpha", "{project}"],
    ],
)
def test_a_user_id_without_an_account_entry_can_run_tg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    import pwd

    def no_entry(uid: int) -> None:  # what `docker run --user 1000` gives
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    project = _projects(tmp_path)
    monkeypatch.setattr(pwd, "getpwuid", no_entry)
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")

    assert symbols_cache_auth.load_machine_key(project) is None
    result = CliRunner().invoke(app, [part.format(project=project) for part in command])

    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 0, result.output


def test_not_found_texts_allow_for_an_unreadable_folder(refused_home: Path) -> None:
    assert "or not readable" in lsp_provider_setup.binary_not_found_message("go")
    assert "not readable" in doctor_report._doctor_dense_model_status()["install_hint"]


needs_locked_folders = pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a folder the current user cannot enter",
)


def _planted_tool(folder: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A program beside the file being checked, on PATH, that tg must not run."""
    folder.mkdir(parents=True)
    tool = folder / (f"{name}.exe" if sys.platform == "win32" else name)
    tool.write_text("", encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(folder))


def test_a_target_that_cannot_be_looked_at_still_distrusts_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drop = tmp_path / "drop"
    _planted_tool(drop / "bin", "git", monkeypatch)
    (drop / "x.py").write_text("", encoding="utf-8")
    assert apply_policy.resolve_git(drop / "x.py")[0] is None
    _refuse(drop / "x.py", monkeypatch)

    assert apply_policy.resolve_git(drop / "x.py")[0] is None
    _expect_doctor_refuses(drop / "x.py")


def _expect_doctor_refuses(target: Path) -> None:
    """`tg doctor` names a target it cannot reach and stops."""
    result = CliRunner().invoke(app, ["doctor", str(target), "--json"])
    assert result.exit_code == 2, result.output[-2000:]
    assert "cannot access" in result.output


@needs_locked_folders
@pytest.mark.parametrize("target", ["x.py", "folder"])
def test_a_link_into_a_locked_folder_does_not_unlock_the_tools_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    locked, drop = tmp_path / "locked", tmp_path / "drop"
    (locked / "folder").mkdir(parents=True)
    (locked / "x.py").write_text("", encoding="utf-8")
    _planted_tool(drop / "bin", "git", monkeypatch)
    (drop / target).symlink_to(locked / target)
    locked.chmod(0)
    try:
        assert apply_policy.resolve_git(drop / target)[0] is None
        _expect_doctor_refuses(drop / target)
    finally:
        locked.chmod(0o700)


def _inner_project(tmp_path: Path) -> tuple[Path, Path]:
    """A project with its own `.git`, inside another one."""
    outer = tmp_path / "outer"
    inner = outer / "priv"
    for folder in (outer, inner):
        (folder / ".git").mkdir(parents=True)
    (inner / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    return outer, inner


def _expect_no_guessed_root(outer: Path, inner: Path) -> None:
    opened = CliRunner().invoke(app, ["session", "open", str(inner)])
    assert opened.exit_code == 2, opened.output
    assert not (outer / ".tensor-grep").exists()
    for command in (["defs", str(inner), "alpha"], ["doctor", str(inner), "--json"]):
        result = CliRunner().invoke(app, command)
        assert result.exception is None or isinstance(result.exception, SystemExit), (
            result.exception
        )


def test_a_git_folder_that_cannot_be_looked_at_is_not_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer, inner = _inner_project(tmp_path)
    _point_home_at(tmp_path / "home", monkeypatch, tmp_path / "empty")
    _refuse(inner / ".git", monkeypatch)

    with pytest.raises(PermissionError):
        session_root._resolve_root(inner)
    assert "session_daemon: unknown" in CliRunner().invoke(app, ["doctor", str(inner)]).output
    _expect_no_guessed_root(outer, inner)


@needs_locked_folders
def test_a_locked_project_is_not_stored_in_the_project_around_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outer, inner = _inner_project(tmp_path)
    _point_home_at(tmp_path / "home", monkeypatch, tmp_path / "empty")
    inner.chmod(0)
    try:
        _expect_no_guessed_root(outer, inner)
    finally:
        inner.chmod(0o700)


@pytest.mark.parametrize("variable", ["TG_RG_PATH", "TENSOR_GREP_LSP_PROVIDER_HOME", "CARGO_HOME"])
def test_a_setting_that_cannot_be_used_is_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    variable: str,
) -> None:
    _point_home_at(tmp_path / "home", monkeypatch, tmp_path / "empty")
    locked = tmp_path / "locked"
    locked.mkdir()
    value = locked / "rg" if variable == "TG_RG_PATH" else locked
    monkeypatch.setenv(variable, str(value))
    _refuse_inside(locked, monkeypatch)
    runtime_paths._find_rg.cache_clear()

    if variable == "TG_RG_PATH":
        runtime_paths.resolve_ripgrep_binary()
    elif variable == "CARGO_HOME":
        assert rustup_proxy._find_primary_rust_analyzer() is None
    else:
        assert lsp_provider_setup.managed_provider_command("python") is None

    assert f"cannot use {variable}" in caplog.text


def test_a_native_binary_setting_that_cannot_be_used_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "locked" / "tg"
    monkeypatch.delenv("TG_DISABLE_NATIVE_TG", raising=False)
    monkeypatch.setenv("TG_NATIVE_TG_BINARY", str(binary))
    runtime_paths.resolve_native_tg_binary.cache_clear()
    _refuse(binary.parent, monkeypatch)

    with pytest.raises(FileNotFoundError, match="is not accessible"):
        runtime_paths.resolve_native_tg_binary()


def _looping_link(path: Path) -> None:
    """A link that leads back to itself (Windows: two junctions that lead to each other)."""
    if sys.platform == "win32":
        import _winapi

        other = path.with_name(path.name + "-other")
        other.mkdir()
        _winapi.CreateJunction(str(other), str(path))
        other.rmdir()
        _winapi.CreateJunction(str(path), str(other))
    else:
        path.symlink_to(path)


def _real_tg(cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep", *arguments],
        cwd=cwd,
        env={**os.environ, "TG_SESSION_DAEMON_AUTOSTART": "0"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )


@pytest.mark.parametrize(
    "command",
    [
        ["doctor", "loop", "--json"],
        ["doctor", "loop", "--fast", "--json"],
        ["doctor", ".", "--config", "loop", "--json"],
        ["doctor", ".", "--config=loop", "--fast"],
    ],
)
def test_doctor_names_a_path_or_config_it_cannot_reach(tmp_path: Path, command: list[str]) -> None:
    _looping_link(tmp_path / "loop")

    completed = _real_tg(tmp_path, *command)

    assert completed.returncode == 2, completed.stdout[-2000:] + completed.stderr[-2000:]
    assert "cannot access" in completed.stderr
    assert "Traceback" not in completed.stderr


@pytest.mark.parametrize("extra", [[], ["--fast"]])
def test_doctor_names_a_config_setting_that_cannot_be_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: list[str]
) -> None:
    project = _projects(tmp_path)
    config = tmp_path / "rules.yml"
    config.write_text("ruleDirs: []\n", encoding="utf-8")
    _refuse(config, monkeypatch)

    result = CliRunner().invoke(app, ["doctor", str(project), "--config", str(config), *extra])

    assert result.exit_code == 2, result.output[-2000:]
    assert "cannot access" in result.output


@pytest.mark.parametrize("code", ["loop", 21, 123, 1921])
def test_a_name_the_system_cannot_follow_is_no_project_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str | int
) -> None:
    error = OSError(errno.ELOOP if code == "loop" else errno.EINVAL, "cannot follow")
    if code != "loop":
        error.winerror = code  # type: ignore[misc]

    def raising(path: object, *args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(os, "stat", raising)

    assert session_root._marker_exists(tmp_path / ".git") is False


@pytest.mark.parametrize(
    "command",
    [
        ["session", "list", "src/**/a.py"],
        ["session", "daemon", "status", "src/**/a.py"],
        ["session", "open", "."],
    ],
)
def test_session_commands_pass_over_a_name_that_cannot_be_followed(
    tmp_path: Path, command: list[str]
) -> None:
    project = _projects(tmp_path)
    _looping_link(project / ".git")

    completed = _real_tg(project, *command)

    assert completed.returncode == 0, completed.stdout[-2000:] + completed.stderr[-2000:]
