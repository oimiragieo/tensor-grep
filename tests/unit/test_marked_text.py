"""Files with an encoding mark, searched without ripgrep."""

from __future__ import annotations

import codecs
import json
import os
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.backends.base import BackendExecutionError, PassthroughExecutionError
from tensor_grep.cli.main import app
from tensor_grep.cli.marked_text import encoding_mark, search_decoded
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import SearchResult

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


def test_an_ast_search_keeps_a_file_with_a_utf8_mark(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_bytes(codecs.BOM_UTF8 + b"def marked():\n    return 1\n")
    options = ["search", "--ast", "--lang", "python", "-l", "def $F(): $$$B", str(tmp_path)]
    result = CliRunner().invoke(app, options)
    assert "m.py" in result.stdout, result.output


@pytest.mark.parametrize("limit, code", [(-1, 1), (0, 0)])
def test_the_size_limit_applies_to_the_original_file(tmp_path: Path, limit: int, code: int) -> None:
    for name, text in (("latin.txt", "alpha\n" * 9), ("chinese.txt", "alpha" + "\u4e2d" * 90)):
        path = tmp_path / name
        path.write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
        size = str(path.stat().st_size + limit)
        assert _search(path, "--max-filesize", size, "alpha").exit_code == code


def test_the_copy_leaves_no_cache_behind(tmp_path: Path, monkeypatch) -> None:
    from tensor_grep.backends import cache_identity

    cache = tmp_path / "cache" / "entry"
    with cache_identity.no_persisted_search_cache():
        assert not cache_identity.write_persisted_search_cache(cache, b"text")
    assert not cache.exists()
    assert cache_identity.write_persisted_search_cache(cache, b"text")
    path = tmp_path / "little.txt"
    path.write_bytes(ENCODED["little.txt"])
    seen = []

    def search(copy: str, _config: SearchConfig) -> SearchResult:
        seen.append(cache_identity.write_persisted_search_cache(cache, b"other"))
        return SearchResult()

    search_decoded(search, str(path), SearchConfig())
    assert seen == [False]


@pytest.mark.parametrize("failure", [BackendExecutionError, PassthroughExecutionError])
def test_an_error_names_the_original_file(tmp_path: Path, failure) -> None:
    path = tmp_path / "little.txt"
    path.write_bytes(ENCODED["little.txt"])

    def search(copy: str, _config: SearchConfig) -> SearchResult:
        raise failure(f"cannot search {copy} {copy!r}")

    with pytest.raises(failure) as caught:
        search_decoded(search, str(path), SearchConfig())
    assert str(caught.value) == f"cannot search {path} {str(path)!r}"


def test_a_copy_that_cannot_be_written_is_a_clean_error(tmp_path: Path, monkeypatch) -> None:
    def full(*_args, **_kwargs):
        raise OSError("no space left")

    path = tmp_path / "little.txt"
    path.write_bytes(ENCODED["little.txt"])
    monkeypatch.setattr("tempfile.TemporaryDirectory", full)
    result = _search(path, "--json", "other")
    assert result.exit_code == 2
    assert "no space left" in json.loads(result.stdout)["detail"]


def test_files_without_match_lists_utf16(marked: Path) -> None:
    assert _search(marked, "--files-without-match", "zzz").stdout.strip() == str(marked)


def test_files_without_match_leaves_out_real_binary_data(tmp_path: Path) -> None:
    text = "alpha\0beta\n"
    (tmp_path / "nul16.txt").write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    (tmp_path / "nul8.txt").write_bytes(codecs.BOM_UTF8 + text.encode())
    (tmp_path / "text.txt").write_bytes(ENCODED["big.txt"])
    result = _search(tmp_path, "--files-without-match", "zzz")
    assert result.stdout.split() == [str(tmp_path / "text.txt")]


def test_files_without_match_does_not_decode_when_told_not_to(tmp_path: Path, rg_path) -> None:
    (tmp_path / "wide.txt").write_bytes(ENCODED["little.txt"])
    (tmp_path / "text.txt").write_bytes(b"plain\n")
    result = _search(tmp_path, "-E", "none", "--files-without-match", "zzz")
    assert result.stdout.split() == [str(tmp_path / "text.txt")]


def test_a_copy_that_cannot_be_deleted_does_not_lose_the_result(tmp_path, monkeypatch) -> None:
    path = tmp_path / "little.txt"
    path.write_bytes(ENCODED["little.txt"])
    found = SearchResult()

    def blocked(*_args, **_kwargs) -> None:
        raise PermissionError("in use")

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "tempdir", str(tmp_path))
        patch.setattr(os, "unlink", blocked)
        assert search_decoded(lambda *_: found, str(path), SearchConfig()) is found


def test_invalid_utf8_after_the_mark_reaches_the_engine_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "mixed.txt"
    path.write_bytes(codecs.BOM_UTF8 + b"caf\xe9\n")
    seen = []

    def search(copy: str, _config: SearchConfig) -> SearchResult:
        seen.append(Path(copy).read_bytes())
        return SearchResult()

    search_decoded(search, str(path), SearchConfig())
    assert seen == [b"caf\xe9\n"]


@pytest.mark.parametrize("failure", [OSError, UnicodeError])
def test_an_error_of_the_engine_is_not_called_a_decoding_error(tmp_path: Path, failure) -> None:
    path = tmp_path / "little.txt"
    path.write_bytes(ENCODED["little.txt"])

    def search(_copy: str, _config: SearchConfig) -> SearchResult:
        raise failure("engine")

    with pytest.raises(failure, match=r"^engine$"):
        search_decoded(search, str(path), SearchConfig())


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_is_not_read(tmp_path: Path) -> None:
    path = tmp_path / "pipe"
    os.mkfifo(path)
    assert encoding_mark(str(path)) is None  # must neither block nor take bytes


def test_the_mcp_search_finds_utf16(tmp_path: Path, monkeypatch) -> None:
    from tensor_grep.backends.ripgrep_backend import RipgrepBackend
    from tensor_grep.cli import mcp_server

    monkeypatch.setattr(RipgrepBackend, "is_available", lambda self: False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "little.txt").write_bytes(ENCODED["little.txt"])
    answer = str(mcp_server.tg_search("^h", "."))
    assert "one" in answer and "two" in answer
    assert "tg-text-" not in answer
