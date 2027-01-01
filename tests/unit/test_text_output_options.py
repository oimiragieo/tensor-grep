"""Options for text output when tg prints the results itself (--cpu, or ripgrep is missing)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli.formatters.ripgrep_fmt import RipgrepFormatter
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine, SearchResult

TEXT = b"first\n \t hello in\nlast\n"


@pytest.fixture(autouse=True)
def _use_the_python_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")  # an installed tg program would answer instead


def _search(root: Path, *options: str):
    return CliRunner().invoke(app, ["search", "--cpu", *options, "hello", str(root)])


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_bytes(TEXT)
    (tmp_path / "b.txt").write_bytes(TEXT)
    return tmp_path


def test_trim_removes_leading_whitespace(root: Path) -> None:
    plain = _search(root, "--no-filename", "--no-line-number")
    trimmed = _search(root, "--no-filename", "--no-line-number", "--trim")
    assert plain.stdout.splitlines() == [" \t hello in"] * 2
    assert trimmed.exit_code == 0, trimmed.output
    assert trimmed.stdout.splitlines() == ["hello in"] * 2


def test_trim_applies_to_context_lines_and_vimgrep(root: Path) -> None:
    (root / "a.txt").write_bytes(b"  before\n  hello\n")
    (root / "b.txt").unlink()
    context = _search(root, "--no-filename", "-n", "-B", "1", "--trim")
    assert context.stdout.splitlines() == ["1-before", "2:hello"]
    assert _search(root, "--vimgrep", "--trim").stdout.rstrip().endswith(":2:3:hello")


@pytest.mark.parametrize("options, rest", [(["-n"], "2: \t hello in"), (["-c"], "1")])
def test_null_ends_the_file_name(root: Path, options: list[str], rest: str) -> None:
    result = _search(root, *options, "--with-filename", "--null")
    assert result.exit_code == 0, result.output
    assert sorted(result.stdout.splitlines()) == [
        f"{root / name}\0{rest}" for name in ("a.txt", "b.txt")
    ]


@pytest.mark.parametrize(
    "options",
    [
        ["--byte-offset"],
        ["--passthru"],
        ["--context-separator", "##", "-C", "1"],
        ["--field-context-separator", "+", "-B", "1"],
        ["--field-match-separator", "+"],
    ],
)
def test_an_option_that_cannot_be_honoured_is_refused(root: Path, options: list[str]) -> None:
    result = _search(root, *options)
    assert result.exit_code == 2
    assert options[0] in result.output
    assert "hello in" not in result.output


def test_null_works_with_context_lines_and_vimgrep(root: Path) -> None:
    (root / "b.txt").unlink()
    path = root / "a.txt"
    context = _search(root, "--with-filename", "-n", "-B", "1", "--null")
    assert context.stdout.splitlines() == [f"{path}\0001-first", f"{path}\0002: \t hello in"]
    assert _search(root, "--vimgrep", "--null").stdout.startswith(f"{path}\0002:4:")


def test_trim_applies_to_every_line_of_a_match() -> None:
    config = SearchConfig(trim=True, line_number=False)
    match = MatchLine(line_number=1, text="  one\n\t two", file="a.txt")
    result = SearchResult(matches=[match], total_files=1, total_matches=1)
    assert RipgrepFormatter(config).format(result) == "one\ntwo"


@pytest.mark.parametrize("rg_available, advice", [(True, "--cpu"), (False, "install ripgrep")])
def test_the_refusal_names_a_way_out(root: Path, monkeypatch, rg_available, advice) -> None:
    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: rg_available)
    result = _search(root, "--byte-offset")
    assert result.exit_code == 2
    assert advice in result.output


@pytest.mark.parametrize(
    "options",
    [
        ["-l", "--byte-offset"],
        ["-c", "--byte-offset"],
        ["--ndjson", "--byte-offset"],
        ["--quiet", "--byte-offset"],
        ["--citations", "--byte-offset"],
        ["--context-separator", "##"],
        ["--field-context-separator", "+"],
    ],
)
def test_an_option_without_effect_on_the_output_is_accepted(root: Path, options: list[str]) -> None:
    result = _search(root, *options)
    assert result.exit_code == 0, result.output
