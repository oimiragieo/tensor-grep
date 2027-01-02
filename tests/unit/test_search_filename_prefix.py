"""A folder or several paths name the file even when only one file matches (audit S5)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.backends import cpu_backend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import runtime_paths
from tensor_grep.cli.main import app


@contextmanager
def _plain_open(path: Path, **_: Any) -> Iterator[Any]:
    # Windows refuses to open search files without the compiled extension; the open is
    # not what these tests are about.
    with open(path, "rb") as handle:
        yield handle


@pytest.fixture(autouse=True)
def _no_ripgrep_no_native(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cpu_backend, "_open_search_file", _plain_open)
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: False)
    monkeypatch.setattr(runtime_paths, "resolve_ripgrep_binary", lambda: None)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    (tmp_path / "p").mkdir()
    (tmp_path / "p" / "a.py").write_bytes(b"needle = 1\n")
    (tmp_path / "p" / "b.py").write_bytes(b"other\n")
    monkeypatch.chdir(tmp_path)


def _lines(*args: str) -> list[str]:
    result = CliRunner().invoke(app, ["search", *args])
    assert result.exit_code == 0, result.output
    return result.stdout.replace("\\", "/").splitlines()


_CASES = [
    (["--cpu", "-n"], "1:needle = 1"),
    (["--cpu"], "needle = 1"),
    (["--cpu", "-c"], "1"),
    (["-o"], "needle"),
    (["-r", "X"], "X = 1"),
    (["--cpu", "--heading"], "needle = 1"),
]


@pytest.mark.parametrize(("flags", "body"), _CASES)
@pytest.mark.parametrize("paths", [["p"], ["p/a.py", "p/b.py"]])
def test_the_file_is_named(flags: list[str], body: str, paths: list[str]) -> None:
    assert _lines(*flags, "needle", *paths) == [f"p/a.py:{body}"]


@pytest.mark.parametrize(("flags", "body"), _CASES)
def test_a_single_named_file_has_no_prefix(flags: list[str], body: str) -> None:
    assert _lines(*flags, "needle", "p/a.py") == [body]


@pytest.mark.parametrize(("flags", "body"), _CASES)
def test_no_filename_wins(flags: list[str], body: str) -> None:
    assert _lines(*flags, "-I", "needle", "p") == [body]
