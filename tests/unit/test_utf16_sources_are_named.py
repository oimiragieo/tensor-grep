"""A UTF-16 source file that was not searched is named, not silently skipped."""

import json
from pathlib import Path

import pytest

from tensor_grep.cli import ast_workflows
from tensor_grep.cli.repo_map import build_symbol_callers, build_symbol_defs, build_symbol_refs

_SOURCES = {
    "python": ("py", "def hidden_fn():\n    return 1\n"),
    "typescript": ("ts", "export function hidden_fn() { return 1 }\n"),
}
_BINARY = b"\x00\x01hidden_fn\x00\x02"


def _project(root: Path, language: str, folder: str, data: bytes) -> Path:
    suffix = _SOURCES[language][0]
    (root / folder).mkdir(parents=True, exist_ok=True)
    (root / f"plain.{suffix}").write_text("x = 1\n", encoding="utf-8")
    (root / folder / f"a.{suffix}").write_bytes(data)
    return root


@pytest.mark.parametrize("build", [build_symbol_defs, build_symbol_refs, build_symbol_callers])
@pytest.mark.parametrize("language", _SOURCES)
def test_utf16_in_a_skipped_folder_makes_an_empty_answer_incomplete(tmp_path, language, build):
    _project(tmp_path, language, "build", _SOURCES[language][1].encode("utf-16"))

    payload = build("hidden_fn", tmp_path)

    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "coverage_gap"


@pytest.mark.parametrize("language", _SOURCES)
def test_binary_in_a_skipped_folder_stays_silent(tmp_path, language):
    _project(tmp_path, language, "build", _BINARY)

    payload = build_symbol_defs("hidden_fn", tmp_path)

    assert not payload.get("result_incomplete")
    assert not payload.get("resolution_gaps")


def _run(capsys, monkeypatch, root: Path, language: str, **options) -> tuple[int, dict]:
    monkeypatch.chdir(root)
    code = ast_workflows.run_command("hidden_fn", ".", lang=language, json_mode=True, **options)
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("language", _SOURCES)
def test_run_names_a_utf16_file(tmp_path, capsys, monkeypatch, language):
    _project(tmp_path, language, "src", _SOURCES[language][1].encode("utf-16"))

    code, payload = _run(capsys, monkeypatch, tmp_path, language)

    assert code == 2
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert f"a.{_SOURCES[language][0]}" in payload["incomplete_reason"]


def test_run_without_lang_and_on_a_named_file(tmp_path, capsys, monkeypatch):
    _project(tmp_path, "python", "src", _SOURCES["python"][1].encode("utf-16"))
    monkeypatch.chdir(tmp_path)

    assert ast_workflows.run_command("hidden_fn", ".") == 2
    assert ast_workflows.run_command("hidden_fn", "src/a.py", lang="python") == 2
    assert "UTF-16" in capsys.readouterr().err


@pytest.mark.parametrize(
    "data", [_BINARY, b"\xef\xbb\xbf" + _SOURCES["python"][1].encode()], ids=["binary", "bom8"]
)
def test_run_stays_complete_for_binary_and_utf8_bom(tmp_path, capsys, monkeypatch, data):
    _project(tmp_path, "python", "src", data)

    code, payload = _run(capsys, monkeypatch, tmp_path, "python")

    assert code in (0, 1)
    assert not payload.get("result_incomplete")


def test_run_ignores_a_utf16_file_of_another_language(tmp_path, capsys, monkeypatch):
    _project(tmp_path, "typescript", "src", _SOURCES["typescript"][1].encode("utf-16"))

    _, payload = _run(capsys, monkeypatch, tmp_path, "python")

    assert not payload.get("result_incomplete")


@pytest.mark.parametrize("globs", [["*.py"], ["!src/*"]])
def test_run_through_ast_grep_names_only_files_in_scope(tmp_path, capsys, monkeypatch, globs):
    from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend

    if not AstGrepWrapperBackend().is_available():
        pytest.skip("ast-grep is not installed")
    _project(tmp_path, "python", "src", _SOURCES["python"][1].encode("utf-16"))

    _, payload = _run(capsys, monkeypatch, tmp_path, "python", globs=globs)

    assert bool(payload.get("result_incomplete")) is (globs == ["*.py"])
