"""How `search_many` hands the plan's file list to ast-grep (no binary or rebuilt extension)."""

import json
import subprocess

import pytest

from tensor_grep import rust_core
from tensor_grep.backends import ast_wrapper_backend
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli.ast_scan import _AST_GREP_LANGUAGE_SUFFIXES
from tensor_grep.core.config import SearchConfig

MATCH = {"file": "STDIN", "text": "foo(1)", "range": {"start": {"line": 0, "column": 0}}}


def _search(monkeypatch, listed, paths, rejected=(), **config):
    calls = []

    def run(cmd, *, input_text=None):
        calls.append((cmd[1:], input_text))
        if any(lang in cmd for lang in rejected):
            return subprocess.CompletedProcess(cmd, 8, stdout="", stderr="Cannot parse query")
        stdout = json.dumps([MATCH] if input_text is not None else [])
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    backend = AstGrepWrapperBackend()
    monkeypatch.setattr(backend, "is_available", lambda: True)
    monkeypatch.setattr(backend, "_get_binary_name", lambda: "sg")
    monkeypatch.setattr(backend, "_run_ast_grep_command", run)
    monkeypatch.setattr(rust_core, "ast_source_files", lambda p, lang: listed, raising=False)
    config.setdefault("lang", "python")
    return backend.search_many(paths, "foo($A)", SearchConfig(ast=True, **config)), calls


def test_listed_files_are_named_and_odd_suffixes_are_piped(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "W.PY").write_bytes(b"foo(1)\r\n")

    result, calls = _search(monkeypatch, ["./a.py", "./W.PY"], ["."])

    run = ["run", "--json", "-p", "foo($A)", "--lang", "python"]
    assert calls == [([*run, "--", "a.py"], None), ([*run, "--stdin"], "foo(1)\r\n")]
    assert result.matched_file_paths == ["W.PY"]


def test_a_folder_with_nothing_to_read_runs_nothing(monkeypatch, tmp_path):
    result, calls = _search(monkeypatch, [], [str(tmp_path)])

    assert (calls, result.total_matches) == ([], 0)


def test_tsx_files_share_one_tsx_run_under_typescript(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "D.TSX").write_text("foo(1)\n", encoding="utf-8")

    listed = ["a.ts", "b.tsx", "c.tsx", "D.TSX"]
    _, calls = _search(monkeypatch, listed, ["."], lang="typescript")

    assert [cmd[cmd.index("--lang") + 1 :] for cmd, _ in calls] == [
        ["typescript", "--", "a.ts"],
        ["tsx", "--", "b.tsx", "c.tsx"],
        ["tsx", "--stdin"],
    ]


@pytest.mark.parametrize("tsx_file", ["b.tsx", "D.TSX"])
def test_a_query_that_only_typescript_accepts_keeps_its_matches(monkeypatch, tmp_path, tsx_file):
    monkeypatch.chdir(tmp_path)
    for name in ("a.TS", tsx_file):
        (tmp_path / name).write_text("foo(1)\n", encoding="utf-8")

    result, calls = _search(
        monkeypatch, ["a.TS", tsx_file], ["."], rejected=["tsx"], lang="typescript"
    )

    assert result.matched_file_paths == ["a.TS"]
    assert "" in [text for _, text in calls]  # TypeScript was asked whether the query is valid


@pytest.mark.parametrize("file", ["a.ts", "b.tsx", "D.TSX"])
def test_a_query_that_typescript_rejects_is_still_an_error(monkeypatch, tmp_path, file):
    monkeypatch.chdir(tmp_path)
    (tmp_path / file).write_text("foo(1)\n", encoding="utf-8")

    with pytest.raises(BackendExecutionError, match="exit 8"):
        _search(monkeypatch, [file], ["."], rejected=["typescript", "tsx"], lang="typescript")


def test_globs_leave_the_file_choice_to_ast_grep(monkeypatch, tmp_path):
    """ast-grep's globs re-include ignored and hidden files, which the plan's list lacks."""
    _, calls = _search(monkeypatch, ["a.py"], [str(tmp_path)], glob=["gen.py"])

    assert [cmd[-2:] for cmd, _ in calls] == [["--", str(tmp_path)]]


def test_a_file_name_that_is_not_utf8_is_batched():
    name = "caf\udce9.py"

    assert ast_wrapper_backend._batch_file_paths(["sg"], [name]) == [[name]]


def test_suffix_table_equals_the_scan_table():
    for lang, suffixes in ast_wrapper_backend._AST_GREP_SUFFIXES.items():
        assert suffixes == _AST_GREP_LANGUAGE_SUFFIXES[lang]


@pytest.mark.parametrize("config", [{"lang": None}, {"lang": "go"}])
def test_other_languages_keep_the_ast_grep_walk(monkeypatch, tmp_path, config):
    _, calls = _search(monkeypatch, ["a.py"], [str(tmp_path)], **config)

    assert [cmd[-2:] for cmd, _ in calls] == [["--", str(tmp_path)]]
