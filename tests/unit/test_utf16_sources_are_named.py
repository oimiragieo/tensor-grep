"""A UTF-16 source file that was not searched is named, not silently skipped."""

import json
import os
import shutil
import subprocess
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


def _ast_grep(
    monkeypatch, listed, *, skipped=0, unlisted=0, knows_inspect=True, matches=(), trace=None
):
    """The real wrapper class over a fake ast-grep that reports `listed` and `skipped`."""
    calls = []

    def run(self, cmd, *, input_text=None):
        calls.append(cmd)
        if "--inspect" not in cmd:
            return CompletedProcess(cmd, 0 if matches else 1, json.dumps(list(matches)), "")
        if not knows_inspect:
            return CompletedProcess(cmd, 2, "", "error: unexpected argument '--inspect' found\n")
        lines = "".join(f"sg: entity|file|{name}: language=Python\n" for name in listed)
        counts = f"scannedFileCount={len(listed) + unlisted},skippedFileCount={skipped}"
        report = f"sg: summary|project: isProject=false\n{lines}sg: summary|file: {counts}\n"
        stderr = report if trace is None else trace
        return CompletedProcess(cmd, 0 if matches else 1, json.dumps(list(matches)), stderr)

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
    listed = ["wide.py", "latin.py", "wider.py", "fine.py", "blob.py", "bare.py"]
    calls = _ast_grep(monkeypatch, listed, skipped=5)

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
    assert "not checked" in json.loads(out)["skipped_files_note"]
    assert not json.loads(out).get("result_incomplete")
    assert "--inspect" not in calls[-1]


def test_file_names_cannot_write_terminal_controls(tmp_path, capsys, monkeypatch):
    # Windows forbids ESC; DEL and C1 are allowed everywhere. Line breaks are tested below.
    control = "\x7f\x9b" if os.name == "nt" else "\x1b]0;x\x07\x1b[2J"
    name = f"a{control}b.py"
    (tmp_path / name).write_bytes(_U16)
    _ast_grep(monkeypatch, [name], skipped=1)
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
    _ast_grep(monkeypatch, ["good.py", "wide.py"], skipped=1, matches=[match])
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


def _reads(monkeypatch) -> list[str]:
    """Record every file that is reopened to see whether ast-grep could read it."""
    from tensor_grep.cli import ast_scan

    read: list[str] = []
    real = ast_scan._undecodable_ast_scope_files

    def recording(files, languages, unreadable):
        read.extend(files)
        return real(files, languages, unreadable)

    monkeypatch.setattr(ast_scan, "_undecodable_ast_scope_files", recording)
    return read


@pytest.mark.parametrize(
    ("skipped", "listed", "expected_reads"),
    [
        (0, ["a.py", "wide.py", "z.py"], []),
        (1, ["wide.py", "a.py", "z.py"], ["wide.py"]),  # stops once all are explained
        (1, ["a.py", "empty.py", "z.py"], []),  # an empty file is the skipped one
    ],
)
def test_only_as_many_files_are_reopened_as_ast_grep_skipped(
    tmp_path, capsys, monkeypatch, skipped, listed, expected_reads
):
    _files(tmp_path, a=b"x = 1\n", z=b"x = 1\n", wide=_U16, empty=b"")
    _ast_grep(monkeypatch, listed, skipped=skipped)
    read = _reads(monkeypatch)

    _run(capsys, monkeypatch, tmp_path)

    assert read == expected_reads


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"listed": ["gone.py"], "skipped": 1}, "1 file(s) could not be checked (e.g. gone.py)"),
        ({"listed": ["a.py"], "skipped": 1}, "skipped 1 file(s) for a reason tg could not find"),
        ({"listed": ["a.py"], "unlisted": 2}, "scanned 2 file(s) that it did not name"),
        (
            {"listed": [], "trace": "sg: summary|file: 1 scanned\n"},
            "skipped files could not be checked",
        ),
        (
            {
                "listed": [],
                "trace": "sg: file a.py\nsg: summary|file: scannedFileCount=1,skippedFileCount=0\n",
            },
            "skipped files could not be checked",
        ),
    ],
    ids=["gone", "unexplained", "unnamed", "no-counts", "new-format"],
)
def test_a_skipped_file_that_cannot_be_accounted_for_is_incomplete(
    tmp_path, capsys, monkeypatch, options, message
):
    _files(tmp_path, a=b"x = 1\n")
    _ast_grep(monkeypatch, options.pop("listed"), **options)

    code, payload = _run(capsys, monkeypatch, tmp_path)

    assert code == 2
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert message in payload["incomplete_reason"]


def test_a_named_file_of_another_kind_is_counted_but_not_missing(tmp_path, capsys, monkeypatch):
    (tmp_path / "notes.txt").write_bytes(b"x = 1\n")
    _ast_grep(monkeypatch, [], unlisted=1)

    _, payload = _run(capsys, monkeypatch, tmp_path, "notes.txt")

    assert not payload.get("result_incomplete")


def test_a_file_name_may_contain_the_trace_separator(monkeypatch):
    from tensor_grep.backends.ast_wrapper_backend import ScanReport, _read_trace

    monkeypatch.setattr(os.path, "isfile", lambda path: True)  # Windows forbids the name
    messages = (
        "ERROR: e/shut: Permission denied (os error 13)\n"
        "ERROR: File system loop found: e/loop points to an ancestor e\n"
        "Warning: Pattern contains an ERROR node and may cause unexpected results.\n"
        "Help: ast-grep parsed the pattern but it matched nothing in this run.\n"
        "See also: https://ast-grep.github.io/playground.html\n\n"
    )
    report = ScanReport()

    rest = _read_trace(
        "sg: summary|project: isProject=false\n"
        "sg: entity|file|a: language=b.py: language=Python\r\n"
        "sg: summary|file: scannedFileCount=1,skippedFileCount=0\n" + messages,
        report,
    )

    assert report.files == ["a: language=b.py"]
    assert (report.skipped, report.missing, report.unusable) == (0, 0, False)
    assert rest == messages


@pytest.mark.parametrize(
    "leftover",
    [
        "z.py: language=Python",
        "z.py: skipped=emptyFile",
        "ERROR: x (os error 1): language=Python",
        "sg: summary|project: isProject=true,projectDir=x: language=Python",
        "some other text",
        "sg: entity|file|fine.py",
    ],
)
def test_any_unexplained_line_makes_the_trace_untrusted(tmp_path, capsys, monkeypatch, leftover):
    _files(tmp_path, fine=b"x = 1\n")
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=0\n"
    _ast_grep(
        monkeypatch, [], trace=f"sg: entity|file|fine.py: language=Python\n{leftover}\n{counts}"
    )

    _assert_not_trusted(*_run(capsys, monkeypatch, tmp_path))


def test_with_a_file_passed_by_name_each_record_must_exist(tmp_path, capsys, monkeypatch):
    # notes.txt is counted but gets no line, which leaves room for one invented record.
    (tmp_path / "notes.txt").write_bytes(b"x = 1\n")
    _ast_grep(monkeypatch, ["ghost.py"])

    _assert_not_trusted(*_run(capsys, monkeypatch, tmp_path, "notes.txt"))


@pytest.mark.parametrize("by_name", [False, True], ids=["folder", "files"])
def test_records_are_not_looked_up_one_by_one(tmp_path, capsys, monkeypatch, by_name):
    names = [f"f{i}.py" for i in range(50)]
    _files(tmp_path, **{name[:-3]: b"x = 1\n" for name in names})
    _ast_grep(monkeypatch, names)
    monkeypatch.setattr(
        AstGrepWrapperBackend,
        "_select_files",
        lambda self, paths, config: (names if by_name else paths, [], []),
    )
    looked_up: list[str] = []
    real = os.path.isfile
    monkeypatch.setattr(os.path, "isfile", lambda path: looked_up.append(str(path)) or real(path))

    code, _ = _run(capsys, monkeypatch, tmp_path)

    assert code == 1
    assert len(looked_up) < 10, looked_up


def test_a_second_cause_is_appended(tmp_path):
    from tensor_grep.cli.marked_text import disclose_unsearched_sources
    from tensor_grep.core.config import SearchConfig

    _files(tmp_path, wide=_U16)
    result = SearchResult(result_incomplete=True, incomplete_reason="first cause")

    ours = disclose_unsearched_sources(
        result, AstBackend(), [], [str(tmp_path / "wide.py")], SearchConfig(ast=True, lang="python")
    )

    assert ours is False
    assert result.incomplete_reason.startswith("first cause; 1 file(s) are UTF-16")


@pytest.mark.parametrize("output", ["--json", "--ndjson"])
def test_search_ast_names_the_files_ast_grep_skipped(tmp_path, monkeypatch, output):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    _files(tmp_path, wide=_U16)
    _ast_grep(monkeypatch, [str(tmp_path / "wide.py")], skipped=1)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    result = CliRunner().invoke(
        app, ["search", "--ast", "--lang", "python", output, "hidden_fn($A)", str(tmp_path)]
    )

    assert result.exit_code == 2, result.output
    assert "are UTF-16 and were not searched" in result.output


def test_utf32_big_endian_in_a_skipped_folder_is_not_silent(tmp_path):
    source = b"\x00\x00\xfe\xff" + _SOURCES["python"][1].encode("utf-32-be")
    _project(tmp_path, "python", "build", source)

    assert build_symbol_defs("hidden_fn", tmp_path)["result_incomplete"] is True


@_NO_AST_GREP
@pytest.mark.parametrize("command", ["run", "search"])
def test_real_ast_grep_accounts_for_every_kind_of_file(tmp_path, monkeypatch, command):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    _files(tmp_path, wide=_U16, latin=_LATIN1, empty=b"", bare=b"\xff\xfe", fine=b"x = 1\n")
    (tmp_path / "notes.txt").write_bytes(b"x\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    args = (
        ["run", "--lang", "python", "--json", "--strictness", "smart", "f($A)", "."]
        if command == "run"
        else ["search", "--ast", "--lang", "python", "--json", "f($A)", "."]
    )

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2, result.output
    reason = json.loads(result.stdout)["incomplete_reason"]
    assert "1 file(s) are UTF-16" in reason and "1 file(s) are not valid UTF-8" in reason
    assert "did not name" not in reason and "could not find" not in reason


@_NO_AST_GREP
@pytest.mark.skipif(os.name != "nt", reason="needs a Windows share lock")
def test_real_ast_grep_locked_file_could_not_be_checked(tmp_path, capsys, monkeypatch):
    import ctypes

    _files(tmp_path, held=b"x = 1\n", fine=b"x = 1\n")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    handle = kernel.CreateFileW(str(tmp_path / "held.py"), 0x80000000, 0, None, 3, 0, None)
    try:
        code, payload = _run(capsys, monkeypatch, tmp_path, strictness="smart")
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))

    assert code == 2
    assert "1 file(s) could not be checked (e.g. " in payload["incomplete_reason"]
    assert "held.py" in payload["incomplete_reason"]


def _deny(monkeypatch, *names: str) -> None:
    """Make tg's own check fail to open these files."""
    from tensor_grep.cli import ast_scan

    real = ast_scan._undecodable_ast_scope_files

    def check(files, languages, unreadable):
        if Path(files[0]).name in names:
            unreadable.record(PermissionError(files[0]))
            return []
        return real(files, languages, unreadable)

    monkeypatch.setattr(ast_scan, "_undecodable_ast_scope_files", check)


def test_newer_ast_grep_names_the_skipped_files_itself(tmp_path, capsys, monkeypatch):
    _files(tmp_path, wide=_U16, fine=b"x = 1\n", none=b"", odd=b"x = 1\n")
    _files(tmp_path, big=b"x\n" * 1_600_000, held=b"x = 1\n", shut=b"x = 1\n")
    _deny(monkeypatch, "held.py", "shut.py")
    reasons = {
        "wide.py": "invalidUtf8",
        "none.py": "emptyFile",
        "big.py": "fileTooLarge",
        "held.py": "ioError",
        "shut.py": "permissionDenied",
        "odd.py": "somethingNew",
    }
    lines = "".join(f"sg: entity|file|{name}: skipped={why}\n" for name, why in reasons.items())
    counts = "sg: summary|file: scannedFileCount=7,skippedFileCount=6\n"
    _ast_grep(monkeypatch, [], trace=f"{lines}sg: entity|file|fine.py: language=Python\n{counts}")
    read = _reads(monkeypatch)

    code, payload = _run(capsys, monkeypatch, tmp_path)

    reason = payload["incomplete_reason"]
    assert code == 2
    assert "1 file(s) are UTF-16 and were not searched (e.g. wide.py)" in reason
    assert "1 file(s) are too large and were not searched (e.g. big.py)" in reason
    assert "2 file(s) could not be checked (e.g. held.py, shut.py)" in reason
    assert "skipped 1 file(s) for a reason tg could not find" in reason
    assert "none.py" not in reason and "did not name" not in reason
    assert read == ["wide.py", "held.py", "shut.py"]


@pytest.mark.parametrize("why", ["emptyFile", "fileTooLarge", "ioError", "permissionDenied"])
def test_a_false_reason_does_not_explain_a_skipped_file(tmp_path, capsys, monkeypatch, why):
    _files(tmp_path, fine=b"x = 1\n")
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    _ast_grep(monkeypatch, [], trace=f"sg: entity|file|fine.py: skipped={why}\n{counts}")

    code, payload = _run(capsys, monkeypatch, tmp_path)

    assert code == 2
    assert "skipped 1 file(s) for a reason tg could not find" in payload["incomplete_reason"]


def test_a_record_outside_the_searched_path_explains_nothing(tmp_path, capsys, monkeypatch):
    _files(tmp_path, outside=b"")
    (tmp_path / "sub").mkdir()
    _ast_grep(monkeypatch, ["outside.py"], skipped=1)

    code, payload = _run(capsys, monkeypatch, tmp_path, "sub")

    assert code == 2
    assert "skipped 1 file(s) for a reason tg could not find" in payload["incomplete_reason"]
    assert "outside.py" not in payload["incomplete_reason"]


# File names whose own text reads as more trace lines; Linux allows every one of them.
_FORGED_NAMES = {
    "empty": "a: language=Python\nsg: entity|file|u.py: skipped=emptyFile\nz.py",
    "summary": "a: language=Python\nsg: summary|file: scannedFileCount=1,skippedFileCount=0\nz.py",
    "scanned": "a: language=Python\nsg: entity|file|ghost.py",
    "message": "a: language=Python\nERROR: forged-text\nz.py",
    "cut": "a: language=Python\nz.py",  # the cut name `a` is a real, empty file
}


def _assert_not_trusted(code: int, payload: dict) -> None:
    assert code == 2
    assert payload["incomplete_reason_class"] == "unreadable_path"
    assert "skipped files could not be checked" in payload["incomplete_reason"]
    assert "forged-text" not in json.dumps(payload) and "ghost" not in json.dumps(payload)


@pytest.mark.parametrize("forged", _FORGED_NAMES)
def test_a_forged_trace_is_not_trusted(tmp_path, capsys, monkeypatch, forged):
    _files(tmp_path, u=_U16)
    (tmp_path / "a").write_bytes(b"")
    _ast_grep(monkeypatch, [_FORGED_NAMES[forged], "u.py"], skipped=1)

    _assert_not_trusted(*_run(capsys, monkeypatch, tmp_path))


_REAL_LINUX = pytest.mark.skipif(os.name == "nt", reason="Windows forbids these names")


@_NO_AST_GREP
@_REAL_LINUX
@pytest.mark.parametrize("forged", _FORGED_NAMES)
def test_real_ast_grep_forged_file_name_is_not_trusted(tmp_path, capsys, monkeypatch, forged):
    _files(tmp_path, u=_U16)
    name = f"{_FORGED_NAMES[forged].removesuffix('.py')}.py"
    (tmp_path / name).write_bytes(_U16 if forged == "cut" else b"x = 1\n")
    if forged == "cut":
        (tmp_path / "a").write_bytes(b"")
        _files(tmp_path, found=b"hidden_fn\n")  # a match, so ast-grep exits 0
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    _assert_not_trusted(*_run(capsys, monkeypatch, tmp_path, strictness="smart"))


@_NO_AST_GREP
@_REAL_LINUX
def test_real_ast_grep_honest_odd_names_raise_no_warning(tmp_path, capsys, monkeypatch):
    for name in ("with space", "a:b", "a: language=b", "sg: x"):
        _files(tmp_path, **{name: b"x = 1\n"})
    _files(tmp_path, empty=b"")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    code, payload = _run(capsys, monkeypatch, tmp_path, strictness="smart")

    assert code == 1
    assert not payload.get("result_incomplete"), payload.get("incomplete_reason")


@_NO_AST_GREP
@_REAL_LINUX
def test_real_ast_grep_any_name_with_a_line_break_is_reported(tmp_path, capsys, monkeypatch):
    _files(tmp_path, **{"two\nlines": b"x = 1\n"})
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    _assert_not_trusted(*_run(capsys, monkeypatch, tmp_path, strictness="smart"))


def _complete(payload: dict) -> None:
    assert not payload.get("result_incomplete"), payload.get("incomplete_reason")


def test_without_a_language_unnamed_files_are_not_missing(tmp_path, capsys, monkeypatch):
    _files(tmp_path, app=b"x = 1\n")
    for name in ("README.md", "Makefile", "LICENSE"):
        (tmp_path / name).write_bytes(b"text\n")
    _ast_grep(monkeypatch, ["app.py"], unlisted=3)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=None)

    assert code == 1
    _complete(payload)
    assert "skipped_files_note" not in payload


def test_without_a_language_unnamed_files_of_a_parsed_kind_are_a_note(
    tmp_path, capsys, monkeypatch
):
    _files(tmp_path, app=b"x = 1\n")
    (tmp_path / "LICENSE").write_bytes(b"text\n")
    _ast_grep(monkeypatch, ["app.py"], unlisted=3)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=None)

    assert code == 1
    _complete(payload)
    assert "scanned 2 file(s) that it did not name" in payload["skipped_files_note"]


def test_without_a_language_an_unexplained_skip_is_only_a_note(tmp_path, capsys, monkeypatch):
    _files(tmp_path, app=b"x = 1\n")
    _ast_grep(monkeypatch, ["app.py"], skipped=1)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=None)

    assert code == 1
    _complete(payload)
    assert "skipped 1 file(s) for a reason tg could not find" in payload["skipped_files_note"]


def test_a_pattern_that_does_not_parse_explains_the_skip(tmp_path, capsys, monkeypatch):
    (tmp_path / "web.js").write_bytes(b"function a() {}\n")
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    _ast_grep(monkeypatch, [], trace=f"sg: entity|file|web.js: skipped=error\n{counts}")

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=None)

    assert code == 1
    _complete(payload)
    assert "skipped_files_note" not in payload


def _search_ast(monkeypatch, root: Path, name: str, lang: str, target: str = ".") -> tuple:
    """`tg search --ast` over a folder whose one file ast-grep lists as not UTF-8."""
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    (root / name).write_bytes(_U16)
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    record = f"sg: entity|file|{root / name}: skipped=invalidUtf8\n"
    _ast_grep(monkeypatch, [], trace=record + counts)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    monkeypatch.chdir(root)
    where = str(root / name) if target == "file" else str(root)
    result = CliRunner().invoke(app, ["search", "--ast", "--lang", lang, "--json", "f($A)", where])
    return result.exit_code, json.loads(result.stdout)


@pytest.mark.parametrize("target", [".", "file"], ids=["in-a-folder", "named"])
def test_another_language_is_reported_only_when_named(tmp_path, monkeypatch, target):
    code, payload = _search_ast(monkeypatch, tmp_path, "wide.js", "python", target)

    assert code == (2 if target == "file" else 1), payload
    assert ("wide.js" in str(payload.get("incomplete_reason"))) is (target == "file")


@pytest.mark.parametrize("lang", ["javascript", "typescript", "css"])
def test_html_holds_scripts_and_styles(tmp_path, monkeypatch, lang):
    code, payload = _search_ast(monkeypatch, tmp_path, "page.html", lang)

    assert code == 2, payload
    assert "page.html" in payload["incomplete_reason"]


# Suffixes ast-grep opens that are in no table of tg's: its own, and `languageGlobs` ones.
_OTHER_SUFFIXES = [".tf", ".tfvars", ".scss", ".dart", ".zig", ".foo"]


@pytest.mark.parametrize("lang", [None, "python"], ids=["no-lang", "lang"])
@pytest.mark.parametrize(
    "record", ["skipped=invalidUtf8", "language=Hcl"], ids=["named", "counted"]
)
@pytest.mark.parametrize("suffix", _OTHER_SUFFIXES)
def test_whatever_ast_grep_listed_is_reported(tmp_path, capsys, monkeypatch, suffix, record, lang):
    (tmp_path / f"wide{suffix}").write_bytes(_U16)
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    _ast_grep(monkeypatch, [], trace=f"sg: entity|file|wide{suffix}: {record}\n{counts}")

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=lang)

    assert code == 2, payload
    assert f"wide{suffix}" in payload["incomplete_reason"]


def test_parse_error_records_are_read_only_within_the_time_limit(tmp_path, capsys, monkeypatch):
    from tensor_grep.cli import marked_text

    (tmp_path / "web.js").write_bytes(b"function a() {}\n")
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    _ast_grep(monkeypatch, [], trace=f"sg: entity|file|web.js: skipped=error\n{counts}")
    monkeypatch.setattr(marked_text, "_READ_SECONDS", -1.0)
    read = _reads(monkeypatch)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=None)

    assert read == []
    assert code == 1
    assert "1 skipped file(s), not all named" in payload["skipped_files_note"]
    assert "or the pattern does not fit their language" in payload["skipped_files_note"]


def test_the_note_allows_for_a_pattern_that_does_not_fit(tmp_path, capsys, monkeypatch):
    _files(tmp_path, app=b"x = 1\n")
    _ast_grep(monkeypatch, ["app.py"], skipped=1)

    _, payload = _run(capsys, monkeypatch, tmp_path, lang=None)

    assert "or the pattern does not fit their language" in payload["skipped_files_note"]


@pytest.mark.parametrize("lang", ["python", None])
def test_reading_stops_after_the_time_limit(tmp_path, capsys, monkeypatch, lang):
    from tensor_grep.cli import marked_text

    _files(tmp_path, wide=_U16)
    _ast_grep(monkeypatch, ["wide.py"], skipped=1)
    monkeypatch.setattr(marked_text, "_READ_SECONDS", -1.0)
    read = _reads(monkeypatch)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=lang)

    assert read == []
    said = payload["incomplete_reason"] if lang else payload["skipped_files_note"]
    assert "1 skipped file(s), not all named" in said
    assert code == (2 if lang else 1)


def test_empty_files_are_read_before_missing_ones(tmp_path):
    from tensor_grep.cli.marked_text import _read_order

    _files(tmp_path, empty=b"", full=b"x")
    names = [str(tmp_path / name) for name in ("full.py", "gone.py", "empty.py")]

    assert [Path(name).name for name in sorted(names, key=_read_order)] == [
        "empty.py",
        "gone.py",
        "full.py",
    ]


def test_markdown_is_never_a_missing_file():
    from tensor_grep.cli.marked_text import _parses

    assert not _parses("README.md", {"python", "markdown"})


_MIXED = {
    "app.py": b"def hidden_fn():\n    return 1\n",
    "web.js": b"function a() { return 1 }\n",
    "web.ts": b"export function b(): number { return 1 }\n",
    "README.md": b"# Title\n",
    "Makefile": b"all:\n\techo\n",
    "LICENSE": b"text\n",
    "empty.py": b"",
    "empty.txt": b"",
}


@_NO_AST_GREP
@pytest.mark.parametrize("command", [["run"], ["search", "--ast"]], ids=["run", "search"])
@pytest.mark.parametrize("pattern", ["def hidden_fn(): $$$B", "hashlib.md5($A)"])
@pytest.mark.parametrize("project", ["mixed", "docs"])
def test_real_ast_grep_ordinary_project_without_a_language_has_no_warning(
    tmp_path, monkeypatch, project, pattern, command
):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    if project == "mixed":
        for name, data in _MIXED.items():
            (tmp_path / name).write_bytes(data)
        root = tmp_path
    else:
        root = Path(__file__).resolve().parents[2] / "docs"
    monkeypatch.chdir(root)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    result = CliRunner().invoke(app, [*command, "--json", pattern, "."])

    assert result.exit_code in (0, 1), result.output
    _complete(json.loads(result.stdout))
    assert "incomplete" not in result.stderr  # the matches themselves may say it


@_NO_AST_GREP
@pytest.mark.parametrize("command", [["run"], ["search", "--ast"]], ids=["run", "search"])
@pytest.mark.parametrize(("lang", "wide"), [((), "wide.py"), (("--lang", "python"), "wide.js")])
def test_real_ast_grep_reports_only_files_it_would_have_searched(
    tmp_path, monkeypatch, command, lang, wide
):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    for name, data in _MIXED.items():
        (tmp_path / name).write_bytes(data)
    (tmp_path / wide).write_bytes(_U16)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    result = CliRunner().invoke(app, [*command, *lang, "--json", "hashlib.md5($A)", "."])

    payload = json.loads(result.stdout)
    if wide == "wide.py":
        assert result.exit_code == 2, result.output
        assert "wide.py" in payload["incomplete_reason"]
    else:
        assert result.exit_code == 1, result.output
        _complete(payload)


def _searched_suffixes() -> list[tuple[str, str]]:
    from tensor_grep.backends import ast_wrapper_backend as wrapper

    return [
        (lang, suffix)
        for lang, known in sorted(wrapper._AST_GREP_SUFFIXES.items())
        for suffix in sorted(known | wrapper._PLAN_ONLY_SUFFIXES.get(lang, set()))
    ]


@pytest.mark.parametrize(("lang", "suffix"), _searched_suffixes())
def test_every_suffix_tg_searches_is_reported(tmp_path, capsys, monkeypatch, lang, suffix):
    (tmp_path / f"wide{suffix}").write_bytes(_U16)
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    record = f"sg: entity|file|wide{suffix}: skipped=invalidUtf8\n"
    _ast_grep(monkeypatch, [], trace=record + counts)

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=lang)

    assert code == 2
    assert f"wide{suffix}" in payload["incomplete_reason"]


def test_the_two_suffix_tables_are_one():
    from tensor_grep.backends.ast_wrapper_backend import _AST_GREP_SUFFIXES
    from tensor_grep.cli.ast_scan import _AST_GREP_LANGUAGE_SUFFIXES

    for lang, suffixes in _AST_GREP_SUFFIXES.items():
        assert _AST_GREP_LANGUAGE_SUFFIXES[lang] == suffixes


def test_a_file_tg_passed_by_name_is_always_reported(tmp_path, capsys, monkeypatch):
    (tmp_path / "wide.txt").write_bytes(_U16)
    _ast_grep(monkeypatch, [])
    monkeypatch.setattr(
        AstGrepWrapperBackend, "_select_files", lambda self, p, c: ([], [], ["wide.txt"])
    )
    monkeypatch.setattr(
        AstGrepWrapperBackend,
        "_search_piped",
        lambda self, *_: SearchResult(matches=[], total_files=0, total_matches=0),
    )

    code, payload = _run(capsys, monkeypatch, tmp_path)

    assert code == 2
    assert "wide.txt" in payload["incomplete_reason"]


@pytest.mark.parametrize(
    ("name", "data", "lang", "code", "noted"),
    [
        ("web.js", b"function a() {}\n", "javascript", 2, False),
        ("web.js", b"", None, 1, True),
        ("LICENSE", b"text\n", None, 1, True),
        ("web.js", _U16, None, 2, False),
    ],
    ids=["with-a-language", "empty", "no-parser", "utf-16"],
)
def test_a_parse_error_record_explains_only_a_readable_source_without_a_language(
    tmp_path, capsys, monkeypatch, name, data, lang, code, noted
):
    (tmp_path / name).write_bytes(data)
    counts = "sg: summary|file: scannedFileCount=1,skippedFileCount=1\n"
    _ast_grep(monkeypatch, [], trace=f"sg: entity|file|{name}: skipped=error\n{counts}")

    got, payload = _run(capsys, monkeypatch, tmp_path, lang=lang)

    assert got == code
    assert ("skipped_files_note" in payload) is noted


@pytest.mark.parametrize("output", [[], ["--json"]], ids=["text", "json"])
@pytest.mark.parametrize("command", [["run"], ["search", "--ast"]], ids=["run", "search"])
def test_the_note_reaches_a_person_reading_text(tmp_path, monkeypatch, command, output):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    _files(tmp_path, app=b"x = 1\n")
    _ast_grep(monkeypatch, [str(tmp_path / "app.py")], skipped=1)
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, [*command, *output, "hidden_fn($A)", str(tmp_path)])

    assert result.exit_code == 1, result.output
    assert ("tg: note: " in result.stderr) is not bool(output), result.stderr


@_NO_AST_GREP
@pytest.mark.parametrize(
    ("name", "config"),
    [
        ("wide.tf", None),
        ("wide.foo", "ruleDirs: []\nlanguageGlobs:\n  python: ['*.foo']\n"),
    ],
    ids=["tf", "language-glob"],
)
def test_real_ast_grep_suffix_outside_tgs_tables(tmp_path, capsys, monkeypatch, name, config):
    if name.endswith(".tf"):
        (tmp_path / name).write_bytes(b"x = 1\n")
        probe = [shutil.which("ast-grep") or "sg", "run", "--inspect", "entity", "-p", "x", name]
        listed = subprocess.run(probe, cwd=tmp_path, capture_output=True, timeout=60).stderr
        if name.encode() not in listed:
            pytest.skip("this ast-grep has no parser for .tf, so it never opens the file")
    (tmp_path / name).write_bytes(_U16)
    if config:
        (tmp_path / "sgconfig.yml").write_text(config, encoding="utf-8")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")

    code, payload = _run(capsys, monkeypatch, tmp_path, lang=None, strictness="smart")

    assert code == 2, payload
    assert name in payload["incomplete_reason"]


@_NO_AST_GREP
def test_real_ast_grep_html_under_a_script_language(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from tensor_grep.cli.main import app

    page = "<script>\nfunction a() { f(1) }\n</script>\n"
    (tmp_path / "page.html").write_bytes(page.encode("utf-16"))
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        app, ["search", "--ast", "--lang", "javascript", "--json", "f($A)", "."]
    )

    assert result.exit_code == 2, result.output
    assert "page.html" in json.loads(result.stdout)["incomplete_reason"]
