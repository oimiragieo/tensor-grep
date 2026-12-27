"""How `search_many` hands the plan's file list to ast-grep (no binary or rebuilt extension)."""

import json
import subprocess

import pytest

from tensor_grep import rust_core
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.core.config import SearchConfig

MATCH = {"file": "STDIN", "text": "foo(1)", "range": {"start": {"line": 0, "column": 0}}}


def _search(monkeypatch, listed, paths, **config):
    calls = []

    def run(cmd, *, input_text=None):
        calls.append((cmd[1:], input_text))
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


def test_tsx_is_piped_as_tsx_under_typescript(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "c.tsx").write_text("foo(1)\n", encoding="utf-8")

    _, calls = _search(monkeypatch, ["c.tsx"], ["."], lang="typescript")

    assert [cmd[-3:] for cmd, _ in calls] == [["--lang", "tsx", "--stdin"]]


@pytest.mark.parametrize("config", [{"lang": None}, {"lang": "go"}])
def test_other_languages_keep_the_ast_grep_walk(monkeypatch, tmp_path, config):
    _, calls = _search(monkeypatch, ["a.py"], [str(tmp_path)], **config)

    assert [cmd[-2:] for cmd, _ in calls] == [["--", str(tmp_path)]]
