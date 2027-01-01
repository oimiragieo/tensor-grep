"""Files with an encoding mark, searched without ripgrep."""

from __future__ import annotations

import codecs
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app

TEXT = "héllo one\nother\nhéllo two\n"
ENCODED = {
    "utf8.txt": codecs.BOM_UTF8 + TEXT.encode(),
    "little.txt": codecs.BOM_UTF16_LE + TEXT.encode("utf-16-le"),
    "big.txt": codecs.BOM_UTF16_BE + TEXT.encode("utf-16-be"),
}


@pytest.fixture(autouse=True)
def _use_the_python_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")  # an installed tg program would answer instead


def _search(path: Path, *options: str):
    return CliRunner().invoke(app, ["search", "--cpu", *options, str(path)])


@pytest.fixture(params=sorted(ENCODED))
def marked(request, tmp_path: Path) -> Path:
    path = tmp_path / request.param
    path.write_bytes(ENCODED[request.param])
    return path


@pytest.mark.parametrize("extra", [[], ["-F"], ["-w"]])
def test_every_match_is_found_and_the_mark_is_not_printed(marked: Path, extra) -> None:
    pattern = "héllo" if extra else "^héllo"
    result = _search(marked, "-n", *extra, pattern)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == ["1:héllo one", "3:héllo two"]


def test_counts_and_file_lists_name_the_original_file(marked: Path) -> None:
    assert _search(marked, "-c", "--with-filename", "^h").stdout.strip() == f"{marked}:2"
    listed = _search(marked, "-l", "^h")
    assert listed.stdout.strip() == str(marked)
    assert "tg-text-" not in listed.output


def test_json_names_only_the_original_file(marked: Path) -> None:
    result = _search(marked, "--json", "^h")
    payload = json.loads(result.stdout)
    assert payload["total_matches"] == 2
    assert {match["file"] for match in payload["matches"]} == {str(marked)}
    assert "tg-text-" not in result.stdout


def test_the_file_itself_is_not_changed(marked: Path) -> None:
    before = marked.read_bytes()
    _search(marked, "other")
    assert marked.read_bytes() == before


def test_utf16_without_a_mark_stays_binary(tmp_path: Path) -> None:
    path = tmp_path / "plain.txt"
    path.write_bytes(TEXT.encode("utf-16-le"))
    assert _search(path, "other").exit_code == 1


def test_the_mcp_search_finds_utf16(tmp_path: Path, monkeypatch) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "little.txt").write_bytes(ENCODED["little.txt"])
    answer = str(mcp_server.tg_search("^h", "."))
    assert "one" in answer and "two" in answer
    assert "tg-text-" not in answer
