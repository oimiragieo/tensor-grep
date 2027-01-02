"""A UTF-16 source file that was not searched is named, not silently skipped."""

import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.cli import ast_workflows
from tensor_grep.cli.repo_map import build_symbol_callers, build_symbol_defs, build_symbol_refs
from tensor_grep.core.result import SearchResult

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


@pytest.mark.parametrize("data", [b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00"])
@pytest.mark.parametrize("folder", ["src", "build"])
def test_a_file_that_is_only_a_byte_order_mark_hides_nothing(tmp_path, folder, data):
    _project(tmp_path, "python", folder, data)

    payload = build_symbol_defs("hidden_fn", tmp_path)

    assert not payload.get("result_incomplete")
    assert not payload.get("resolution_gaps")


class AstBackend:
    """Stands for the native engine: it is chosen by class name and finds nothing."""

    def search(self, path, pattern, config=None):
        return SearchResult(matches=[], total_files=0, total_matches=0)


def _native(monkeypatch):
    monkeypatch.setattr(ast_workflows, "_select_ast_backend_for_pattern", lambda *_: AstBackend())


def _ast_grep(monkeypatch, scanned, *, knows_inspect=True, matches=()):
    """The real wrapper class over a fake ast-grep that says it scanned `scanned`."""
    calls = []

    def run(self, cmd, *, input_text=None):
        calls.append(cmd)
        if "--inspect" not in cmd:
            return CompletedProcess(cmd, 0 if matches else 1, json.dumps(list(matches)), "")
        if not knows_inspect:
            return CompletedProcess(cmd, 2, "", "error: unexpected argument '--inspect' found\n")
        lines = "".join(f"sg: entity|file|{name}: language=Python\n" for name in scanned)
        trace = f"sg: summary|project: isProject=false\n{lines}sg: summary|file: x=1\n"
        return CompletedProcess(cmd, 0 if matches else 1, json.dumps(list(matches)), trace)

    backend = AstGrepWrapperBackend()
    monkeypatch.setattr(AstGrepWrapperBackend, "_run_ast_grep_command", run)
    monkeypatch.setattr(AstGrepWrapperBackend, "is_available", lambda self: True)
    monkeypatch.setattr(AstGrepWrapperBackend, "_get_binary_name", lambda self: "sg")
    monkeypatch.setattr(AstGrepWrapperBackend, "_select_files", lambda self, p, c: (p, [], []))
    monkeypatch.setattr(AstGrepWrapperBackend, "pattern_warning", lambda self, p, c=None: None)
    monkeypatch.setattr(ast_workflows, "_select_ast_backend_for_pattern", lambda *_: backend)
    return calls


def _run(capsys, monkeypatch, root: Path, path=".", **options) -> tuple[int, dict]:
    monkeypatch.chdir(root)
    options.setdefault("lang", "python")
    code = ast_workflows.run_command("hidden_fn", path, json_mode=True, **options)
    return code, json.loads(capsys.readouterr().out)


def _files(root: Path, **files: bytes) -> None:
    for name, data in files.items():
        (root / f"{name}.py").write_bytes(data)


_U16 = _SOURCES["python"][1].encode("utf-16")
_LATIN1 = b"# \xe9\nhidden_fn()\n"


@pytest.mark.parametrize("language", _SOURCES)
def test_run_names_a_utf16_file_for_the_native_engine(tmp_path, capsys, monkeypatch, language):
    _project(tmp_path, language, "src", _SOURCES[language][1].encode("utf-16"))
    _native(monkeypatch)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=language)

    assert code == 2
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert f"a.{_SOURCES[language][0]}" in payload["incomplete_reason"]


def test_native_engine_reads_latin1_and_ignores_other_languages(tmp_path, capsys, monkeypatch):
    _files(tmp_path, latin=_LATIN1)
    (tmp_path / "a.ts").write_bytes(_U16)
    _native(monkeypatch)

    _, payload = _run(capsys, monkeypatch, tmp_path)

    assert not payload.get("result_incomplete")


def test_run_names_what_ast_grep_scanned_but_could_not_read(tmp_path, capsys, monkeypatch):
    bom32 = "x".encode("utf-32")
    _files(tmp_path, wide=_U16, latin=_LATIN1, wider=bom32, fine=b"\xef\xbb\xbfx = 1\n")
    _files(tmp_path, blob=b"\x00\xe9\x00", bare=b"\xff\xfe", skipped=_U16)
    calls = _ast_grep(
        monkeypatch, ["wide.py", "latin.py", "wider.py", "fine.py", "blob.py", "bare.py"]
    )

    code, payload = _run(capsys, monkeypatch, tmp_path)

    reason = payload["incomplete_reason"]
    assert code == 2
    assert "1 file(s) are UTF-16 and were not searched (e.g. wide.py)" in reason
    assert "1 file(s) are UTF-32 and were not searched (e.g. wider.py)" in reason
    assert "1 file(s) are not valid UTF-8 and were not searched (e.g. latin.py)" in reason
    for name in ("fine.py", "blob.py", "bare.py", "skipped.py"):
        assert name not in reason
    assert "--inspect" in calls[0]


def test_run_checks_a_named_file_whatever_its_suffix(tmp_path, capsys, monkeypatch):
    (tmp_path / "script").write_bytes(_LATIN1)
    _ast_grep(monkeypatch, [])

    code, payload = _run(capsys, monkeypatch, tmp_path, "script")

    assert code == 2
    assert "not valid UTF-8" in payload["incomplete_reason"]


def test_an_ast_grep_without_inspect_still_searches(tmp_path, capsys, monkeypatch):
    _files(tmp_path, a=b"hidden_fn()\n")
    match = {"file": "a.py", "text": "hidden_fn", "range": {"start": {"line": 0}}}
    calls = _ast_grep(monkeypatch, [], knows_inspect=False, matches=[match])
    monkeypatch.chdir(tmp_path)

    code = ast_workflows.run_command("hidden_fn", ".", lang="python", json_mode=True)

    out, err = capsys.readouterr()
    assert code == 0
    assert json.loads(out)["total_matches"] == 1
    assert "cannot list the files it scanned" in err
    assert "--inspect" not in calls[-1]


def test_file_names_cannot_write_terminal_controls(tmp_path, capsys, monkeypatch):
    # Windows forbids ESC and newline in names; DEL and C1 are allowed everywhere.
    control = "\x7f\x9b" if os.name == "nt" else "\x1b]0;x\x07\n\x1b[2J"
    name = f"a{control}b.py"
    (tmp_path / name).write_bytes(_U16)
    _ast_grep(monkeypatch, [name])
    monkeypatch.chdir(tmp_path)

    assert ast_workflows.run_command("hidden_fn", ".", lang="python") == 2

    err = capsys.readouterr().err
    assert "UTF-16" in err
    assert not [char for char in err if not char.isprintable() and char != "\n"]
    assert err.count("\n") == 1


def test_the_incomplete_message_is_cleaned(capsys):
    from tensor_grep.cli.ast_workflow_rules import _emit_ast_run_incomplete

    _emit_ast_run_incomplete("a\x1b]0;title\x07b")

    assert "\x1b" not in capsys.readouterr().err


def test_interactive_warns_then_applies_the_rest(tmp_path, capsys, monkeypatch):
    _files(tmp_path, good=b"hidden_fn()\n", wide=_U16)
    match = {"file": "good.py", "text": "hidden_fn()", "range": {"start": {"line": 0}}}
    _ast_grep(monkeypatch, ["good.py", "wide.py"], matches=[match])
    applied = []
    monkeypatch.setattr(
        ast_workflows,
        "execute_rewrite_apply_json",
        lambda **kwargs: (applied.append(kwargs["path"]), ("{}", 0))[1],
    )
    monkeypatch.setattr("builtins.input", lambda *_: "y")
    monkeypatch.chdir(tmp_path)

    code = ast_workflows.run_command(
        "hidden_fn()", ".", lang="python", rewrite="other()", interactive=True
    )

    assert applied == ["good.py"]
    assert code == 2
    assert "UTF-16" in capsys.readouterr().err


_NO_AST_GREP = pytest.mark.skipif(
    not AstGrepWrapperBackend().is_available(), reason="ast-grep is not installed"
)


@_NO_AST_GREP
@pytest.mark.parametrize("folder", ["build", "node_modules", "__pycache__"])
def test_real_ast_grep_scans_folders_tg_skips(tmp_path, capsys, monkeypatch, folder):
    _project(tmp_path, "python", folder, _U16)

    code, payload = _run(capsys, monkeypatch, tmp_path, globs=["*.py"])

    assert code == 2
    assert "a.py" in payload["incomplete_reason"]


@_NO_AST_GREP
def test_real_ast_grep_ignored_file_is_not_reported(tmp_path, capsys, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".gitignore").write_text("sub/gen.py\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "gen.py").write_bytes(_U16)
    (tmp_path / "sub" / "ok.py").write_text("x = 1\n", encoding="utf-8")

    _, payload = _run(capsys, monkeypatch, tmp_path, "sub", strictness="smart")

    assert not payload.get("result_incomplete")


@_NO_AST_GREP
@pytest.mark.parametrize("data", [_U16, _LATIN1], ids=["utf16", "latin1"])
def test_real_ast_grep_multiline_pattern_names_the_file(tmp_path, capsys, monkeypatch, data):
    _files(tmp_path, a=data)
    monkeypatch.chdir(tmp_path)

    code = ast_workflows.run_command("if $A:\n    $$$B", ".", lang="python", json_mode=True)

    assert code == 2
    assert "a.py" in json.loads(capsys.readouterr().out)["incomplete_reason"]
