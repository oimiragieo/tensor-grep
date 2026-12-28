"""Without native tg, `tg run` must search the files its rewrite plan would change."""

import json
from pathlib import Path

import pytest

from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.cli.ast_workflows import run_command
from tensor_grep.cli.mcp_server import tg_ast_search
from tensor_grep.cli.runtime_paths import resolve_native_tg_binary
from tensor_grep.core.config import SearchConfig

PYTHON_FILES = {"normal.py", "UPPER.PY", "Mixed.Py", "window.pyw"}


@pytest.fixture
def python_only(monkeypatch, tmp_path):
    if not AstGrepWrapperBackend().is_available():
        pytest.skip("ast-grep binary not available")
    rust_core = pytest.importorskip("tensor_grep.rust_core")
    if not hasattr(rust_core, "ast_source_files"):
        pytest.skip("rust_core predates ast_source_files; rebuild the native extension")
    monkeypatch.setenv("TG_DISABLE_NATIVE_TG", "1")
    monkeypatch.chdir(tmp_path)
    resolve_native_tg_binary.cache_clear()
    yield
    resolve_native_tg_binary.cache_clear()


def _write(root, *names, text="foo(1)\n"):
    for name in names:
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")


def _files(capsys, key, path, pattern, **kwargs):
    code = run_command(pattern, path, json_mode=True, **kwargs)
    payload = json.loads(capsys.readouterr().out)
    assert code in (0, 1), payload
    return {item["file"].replace("\\", "/").removeprefix("./") for item in payload[key]}


def _assert_same_files(capsys, expected, path=".", pattern="foo($A)", lang="python"):
    searched = _files(capsys, "matches", path, pattern, lang=lang)
    planned = _files(capsys, "edits", path, pattern, lang=lang, rewrite="bar($A)")
    assert searched == planned == expected


@pytest.mark.parametrize("pattern", ["foo($A)", "foo(\n$A\n)"])
def test_extensions_and_rgignore(python_only, tmp_path, capsys, pattern):
    _write(tmp_path, *PYTHON_FILES, "ignored.py", "control.txt")
    _write(tmp_path, ".rgignore", text="\ufeffignored.py\n")

    _assert_same_files(capsys, PYTHON_FILES, pattern=pattern)


@pytest.mark.parametrize("target", ["vendor", "vendor/lib"])
def test_an_rgignored_folder_named_as_the_target(python_only, tmp_path, capsys, target):
    _write(tmp_path, "vendor/lib/a.py")
    _write(tmp_path, ".rgignore", text="vendor/\n")

    _assert_same_files(capsys, {"vendor/lib/a.py"}, path=target)


@pytest.mark.parametrize("override", [".rgignore", ".ignore"])
def test_a_file_re_included_over_gitignore(python_only, tmp_path, capsys, override):
    _write(tmp_path, "a.py", "b.py")
    _write(tmp_path, ".gitignore", text="*.py\n")
    _write(tmp_path, override, text="!a.py\n")

    _assert_same_files(capsys, {"a.py"})


def test_root_gitignore_outside_a_git_repository(python_only, tmp_path, capsys):
    _write(tmp_path, "kept.py", "dropped.py")
    _write(tmp_path, ".gitignore", text="dropped.py\n")

    _assert_same_files(capsys, {"kept.py"})


def test_project_sgconfig_is_left_in_charge(python_only, tmp_path, capsys):
    _write(tmp_path, "a.ts", "b.tsx", "c.vue")
    _write(tmp_path, "sgconfig.yml", text="ruleDirs: []\nlanguageGlobs:\n  html: ['*.vue']\n")

    _assert_same_files(capsys, {"a.ts", "b.tsx"}, lang="typescript")


def test_a_named_file_with_a_suffix_ast_grep_does_not_read(python_only, tmp_path, capsys):
    _write(tmp_path, "UPPER.PY", "window.pyw")

    _assert_same_files(capsys, {"UPPER.PY"}, path="UPPER.PY")
    _assert_same_files(capsys, {"window.pyw"}, path="window.pyw")


def test_globs_narrow_the_search_and_re_include_an_ignored_file(python_only, tmp_path, capsys):
    _write(tmp_path, "a.py", "gen.py", "sub/b.py")
    _write(tmp_path, ".ignore", text="gen.py\n")

    for globs, expected in ((["sub/**"], {"sub/b.py"}), (["gen.py"], {"gen.py"})):
        assert _files(capsys, "matches", ".", "foo($A)", lang="python", globs=globs) == expected


@pytest.mark.parametrize(
    ("pattern", "selector"), [("<any>$A", "type_assertion"), ("foo(\n<any>$A\n)", None)]
)
def test_a_typescript_only_query_survives_a_tsx_file(
    python_only, tmp_path, capsys, pattern, selector
):
    _write(tmp_path, "a.ts", text="foo(<any>b);\n")
    _write(tmp_path, "c.tsx")

    found = _files(capsys, "matches", ".", pattern, lang="typescript", selector=selector)
    assert found == {"a.ts"}


@pytest.mark.parametrize(
    ("selector", "project_config"), [("no_such_kind", "ruleDirs: []\n"), (None, "ruleDirs: [\n")]
)
def test_a_folder_of_only_tsx_files_does_not_hide_an_error(
    python_only, tmp_path, selector, project_config
):
    _write(tmp_path, "c.tsx")
    _write(tmp_path, "sgconfig.yml", text=project_config)

    config = SearchConfig(ast=True, lang="typescript", ast_selector=selector)
    with pytest.raises(BackendExecutionError, match="exit 8"):
        AstGrepWrapperBackend().search_many(["."], "foo($A)", config)


def test_mcp_ast_search_reads_every_python_suffix(python_only, tmp_path, monkeypatch):
    names = {"a.py", "b.pyw", "C.PY", "d.pyi"}
    _write(tmp_path, *names, text="print(1)\n")
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    payload = json.loads(tg_ast_search("print($A)", "python", str(tmp_path), structured_json=True))

    assert {Path(match["file"]).name for match in payload["matches"]} == names, payload
    assert payload["total_matches"] == payload["total_files"] == 4
    assert payload["result_incomplete"] is False


@pytest.mark.parametrize(
    ("name", "lang", "expected"),
    [
        ("plain.py", "python", 1),
        ("UPPER.PY", "python", 1),
        ("window.pyw", "python", 1),
        ("view.tsx", "typescript", 1),
        ("notes.txt", "python", 0),
        ("no_suffix", "python", 0),
    ],
)
def test_search_of_a_named_file(python_only, tmp_path, name, lang, expected):
    _write(tmp_path, name)
    config = SearchConfig(ast=True, lang=lang, query_pattern="foo($A)")

    result = AstGrepWrapperBackend().search(name, "foo($A)", config)

    assert [(m.file, m.line_number) for m in result.matches] == [(name, 1)] * expected
    assert result.matched_file_paths == [name] * expected
    assert (result.total_files, result.total_matches) == (expected, expected)


def test_search_of_a_tsx_file_that_the_project_maps_to_typescript(python_only, tmp_path):
    _write(tmp_path, "view.tsx")
    (tmp_path / "sgconfig.yml").write_text(
        "ruleDirs: []\nlanguageGlobs:\n  typescript: ['*.tsx']\n", encoding="utf-8"
    )
    config = SearchConfig(ast=True, lang="typescript", query_pattern="foo($A)")

    assert AstGrepWrapperBackend().search("view.tsx", "foo($A)", config).total_matches == 1
