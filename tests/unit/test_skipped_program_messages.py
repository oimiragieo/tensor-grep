"""Messages about a passed-over program show its path in printable form, once per program."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy, lsp_provider_setup
from tensor_grep.io import executable_paths

_WINDOWS = os.name == "nt"
# A C1 control and a direction override: not printable, yet legal in a file name everywhere.
_ODD = "a\u009bb\u202ec"
_SHOWN = "a\\x9bb\\u202ec"


def _program(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    program = directory / (name + (".exe" if _WINDOWS else ""))
    program.write_bytes(b"never run")
    program.chmod(0o755)
    return program


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An odd-named current directory holding programs, and the only entry on PATH."""
    directory = tmp_path / _ODD
    for name in ("rg", "git", "ast-grep"):
        _program(directory, name)
    monkeypatch.chdir(directory)
    monkeypatch.setenv("PATH", str(directory))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setattr(executable_paths, "_reported", set())
    return directory


def _assert_printable(message: str) -> None:
    assert _SHOWN in message
    assert message.isprintable()


def test_skipped_rg_warning_is_printable(folder: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert executable_paths.resolve_executable_path("rg") is None

    _assert_printable(caplog.records[0].getMessage())


def test_ignored_git_notice_is_printable(folder: Path) -> None:
    found, notice = apply_policy.resolve_git()

    assert found is None
    _assert_printable(str(notice))


def test_ignored_toolchain_notice_is_printable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    (repository / "rust-toolchain.toml").write_text('[toolchain]\npath = "a\\u001bb"\n', "utf-8")
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path / "rustup"))

    notices = lsp_provider_setup.ignored_provider_notices("rust", repository)

    message = next(n for n in notices if "toolchain" in n)
    assert "a\\x1bb" in message
    assert message.isprintable()


@pytest.mark.skipif(not _WINDOWS, reason="file names differ only by case on Windows")
def test_one_program_is_reported_once(folder: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        executable_paths.resolve_executable_path("ast-grep")
        executable_paths.resolve_executable_path("ast-grep.exe")

    assert len(caplog.records) == 1
