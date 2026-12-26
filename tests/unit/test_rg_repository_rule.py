"""ripgrep found on PATH follows the repository rule, from the current directory."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tensor_grep.cli import runtime_paths
from tensor_grep.io import executable_paths, trusted_paths

_NAME = "rg.exe" if os.name == "nt" else "rg"


@pytest.fixture(autouse=True)
def _only_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("TG_RG_PATH", raising=False)
    monkeypatch.setattr(runtime_paths, "_repo_root", lambda: tmp_path)  # no bundled rg
    runtime_paths.resolve_ripgrep_binary.cache_clear()
    yield
    runtime_paths.resolve_ripgrep_binary.cache_clear()


def _rg(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / _NAME).write_bytes(b"not a program")
    (directory / _NAME).chmod(0o755)
    return (directory / _NAME).resolve()


def _path(monkeypatch: pytest.MonkeyPatch, *entries: Path | str) -> None:
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, entries)))


@pytest.mark.parametrize("marker", [".git", ".jj"])
def test_rg_elsewhere_in_the_current_checkout_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    (tmp_path / "repo" / marker).mkdir(parents=True)
    (tmp_path / "repo" / "src").mkdir()
    _rg(tmp_path / "repo" / "tools")
    outside = _rg(tmp_path / "bin")
    _path(monkeypatch, tmp_path / "repo" / "tools", tmp_path / "bin")
    monkeypatch.chdir(tmp_path / "repo" / "src")

    assert runtime_paths.resolve_ripgrep_binary() == outside


def test_a_relative_path_entry_is_not_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rg(tmp_path / "beside")
    (tmp_path / "work").mkdir()
    _path(monkeypatch, f"..{os.sep}beside")
    monkeypatch.chdir(tmp_path / "work")

    assert runtime_paths.resolve_ripgrep_binary() is None


def test_an_exe_that_links_to_a_batch_file_is_skipped_for_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name != "nt":
        pytest.skip("batch files are a Windows matter")
    (tmp_path / "first").mkdir()
    (tmp_path / "shim.cmd").write_bytes(b"not a program")
    try:
        (tmp_path / "first" / _NAME).symlink_to(tmp_path / "shim.cmd")
    except OSError:
        pytest.skip("creating a file link needs a privilege this account lacks")
    real = _rg(tmp_path / "second")
    _path(monkeypatch, tmp_path / "first", tmp_path / "second")
    monkeypatch.chdir(tmp_path)
    # `second` is below the current directory otherwise.
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")

    assert runtime_paths.resolve_ripgrep_binary() == real


@pytest.mark.parametrize("below_home", ["", "work"])
def test_a_home_directory_checkout_does_not_hide_the_users_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, below_home: str
) -> None:
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    (home / "work").mkdir()
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    tool = _rg(home / ".cargo" / "bin")
    _path(monkeypatch, tool.parent)
    monkeypatch.chdir(home / below_home)

    assert runtime_paths.resolve_ripgrep_binary() == tool


def test_the_answer_is_not_reused_in_another_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "away").mkdir()
    inside = _rg(tmp_path / "repo" / "tools")
    _path(monkeypatch, inside.parent)

    monkeypatch.chdir(tmp_path / "away")
    assert runtime_paths.resolve_ripgrep_binary() == inside
    monkeypatch.chdir(tmp_path / "repo")
    assert runtime_paths.resolve_ripgrep_binary() is None


def test_rg_on_a_network_share_is_not_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if os.name != "nt":
        pytest.skip("shares are a Windows matter here")
    (tmp_path / "work").mkdir()
    found = _rg(tmp_path / "bin")
    _path(monkeypatch, found.parent)
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setattr(
        trusted_paths,
        "_realpath",
        lambda path: path if len(path) <= 3 else "\\\\server\\share\\rg.exe",
    )

    assert runtime_paths.resolve_ripgrep_binary() is None


@pytest.mark.parametrize("entry", ["checkout", "relative"])
def test_a_skipped_rg_is_reported_once_with_its_path_and_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    entry: str,
) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    skipped = _rg(tmp_path / "repo" / "tools")
    _path(monkeypatch, skipped.parent if entry == "checkout" else "tools")
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.setattr(executable_paths, "_reported", set())

    for _ in range(2):
        runtime_paths.resolve_ripgrep_binary.cache_clear()
        assert runtime_paths.resolve_ripgrep_binary() is None

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1, messages
    reason = "checkout" if entry == "checkout" else "relative PATH entry"
    assert _NAME in messages[0] and "tools" in messages[0] and reason in messages[0]
    assert capsys.readouterr().out == ""


def test_nothing_is_reported_when_another_rg_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    skipped = _rg(tmp_path / "repo" / "tools")
    used = _rg(tmp_path / "bin")
    _path(monkeypatch, skipped.parent, used.parent)
    monkeypatch.chdir(tmp_path / "repo")

    assert runtime_paths.resolve_ripgrep_binary() == used
    assert caplog.records == []


def test_the_system_root_is_only_asked_for_when_comparing_a_drive_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def asked() -> str:
        raise AssertionError("loads ctypes on Windows: not needed for an ordinary folder")

    monkeypatch.setattr(trusted_paths, "_system_root", asked)

    assert trusted_paths._abspath_beneath_or_equal(tmp_path / "a", tmp_path)
    assert not trusted_paths._abspath_beneath_or_equal(tmp_path, tmp_path / "a")
