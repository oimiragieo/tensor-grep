import json
import os
import shutil

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app

runner = CliRunner()


def test_tg_ast_info():
    """Verify that tg ast-info lists supported AST language identifiers."""
    result = runner.invoke(app, ["ast-info"])
    assert result.exit_code == 0
    assert "Supported AST Languages" in result.stdout
    assert "python" in result.stdout.lower()


def test_tg_ast_info_json():
    """Verify that tg ast-info can emit machine-readable language identifiers."""
    result = runner.invoke(app, ["ast-info", "--json"])
    assert result.exit_code == 0

    payload = json.loads(result.stdout)
    assert payload["languages"]
    assert "python" in payload["languages"]


@pytest.mark.skipif(os.name != "nt", reason="Windows absolute path argv smoke proof")
@pytest.mark.skipif(
    not any(shutil.which(name) for name in ("ast-grep", "ast-grep.exe", "sg")),
    reason="requires ast-grep binary",
)
def test_tg_run_js_function_pattern_accepts_windows_absolute_path_argv(tmp_path):
    """Smoke-prove JavaScript AST run handles literal pattern argv and Windows paths."""
    target = tmp_path / "handler.js"
    target.write_text(
        "function handleRequest(req, res) {\n"
        "  return res.send(req.url);\n"
        "}\n"
        "const untouched = () => 1;\n",
        encoding="utf-8",
    )
    target_path = str(target.resolve())

    assert ":" in target_path
    assert "\\" in target_path

    result = runner.invoke(
        app,
        [
            "run",
            "function $F($$$ARGS) { $$$ }",
            target_path,
            "--lang",
            "js",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["routing_backend"] == "AstGrepWrapperBackend"
    assert payload["query"] == "function $F($$$ARGS) { $$$ }"
    assert payload["path"] == target_path
    assert payload["total_matches"] == 1
    assert len(payload["matches"]) == 1
    assert "function handleRequest" in payload["matches"][0]["text"]


def test_ast_interactive_apply(tmp_path, monkeypatch):
    """Verify that --interactive mode prompts for confirmation."""
    import io

    from tensor_grep.cli.ast_workflows import run_command
    from tensor_grep.core.result import MatchLine, SearchResult

    test_file = tmp_path / "test.py"
    test_file.write_text("def foo():\n    return 1\n", encoding="utf-8")

    # Mock input to answer 'y'
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(
                matches=[MatchLine(line_number=2, text="    return 1", file=str(test_file))],
                matched_file_paths=[str(test_file)],
                total_files=1,
                total_matches=1,
            )

    def apply_rewrite(**kwargs):
        path = kwargs["path"]
        text = test_file.read_text(encoding="utf-8")
        test_file.write_text(text.replace("return 1", kwargs["replacement"]), encoding="utf-8")
        return f'{{"path": "{path}", "applied": true}}', 0

    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows.execute_rewrite_apply_json",
        apply_rewrite,
    )

    # Run interactive command
    # We call the core command directly to avoid subprocess complexity for mocking stdin
    exit_code = run_command(
        pattern="return 1", path=str(tmp_path), rewrite="return 2", lang="python", interactive=True
    )

    assert exit_code == 0
    assert "return 2" in test_file.read_text(encoding="utf-8")


def test_ast_interactive_audit_manifest_refuses_multiple_files_before_apply(
    tmp_path, monkeypatch, capsys
):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.core.result import MatchLine, SearchResult

    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_text("return 1\n", encoding="utf-8")
    second.write_text("return 1\n", encoding="utf-8")
    manifest = tmp_path / "audit.json"

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None):
            return SearchResult(
                matches=[
                    MatchLine(line_number=1, text="return 1", file=str(first)),
                    MatchLine(line_number=1, text="return 1", file=str(second)),
                ],
                matched_file_paths=[str(first), str(second)],
                total_files=2,
                total_matches=2,
            )

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    monkeypatch.setattr(
        ast_workflows,
        "execute_rewrite_apply_json",
        lambda **kwargs: pytest.fail("multi-file audited apply must fail closed"),
    )
    monkeypatch.setattr(
        "builtins.input", lambda prompt: pytest.fail("refusal must happen before prompting")
    )

    exit_code = ast_workflows.run_command(
        pattern="return 1",
        path=str(tmp_path),
        rewrite="return 2",
        lang="python",
        interactive=True,
        audit_manifest=str(manifest),
    )

    assert exit_code == 2
    assert "exactly one file" in capsys.readouterr().err
    assert first.read_text(encoding="utf-8") == "return 1\n"
    assert second.read_text(encoding="utf-8") == "return 1\n"
    assert not manifest.exists()


def test_ast_verbose_filter_fails_closed_before_backend(monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows

    monkeypatch.setattr(
        ast_workflows,
        "_select_ast_backend_for_pattern",
        lambda config, pattern: pytest.fail("unsupported verbose route must not execute"),
    )

    exit_code = ast_workflows.run_command("foo", filter_regex="foo", verbose=True)

    assert exit_code == 1
    assert "--verbose is not supported" in capsys.readouterr().err


def test_ast_match_filtering(tmp_path, monkeypatch):
    """Verify that --filter narrows AST matches by node text regex."""
    from tensor_grep.cli.ast_workflows import run_command
    from tensor_grep.core.result import MatchLine, SearchResult

    test_file = tmp_path / "test.py"
    test_file.write_text("foo(1)\nbar(2)\n", encoding="utf-8")

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            _ = file_paths
            _ = pattern
            _ = config
            return SearchResult(
                matches=[
                    MatchLine(line_number=1, text="foo(1)", file=str(test_file)),
                    MatchLine(line_number=2, text="bar(2)", file=str(test_file)),
                ],
                matched_file_paths=[str(test_file)],
                total_files=1,
                total_matches=2,
            )

    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )

    # Search for all calls, but filter for 'foo'
    # We use json_mode to check internal matches
    import json
    from contextlib import redirect_stdout
    from io import StringIO

    f = StringIO()
    with redirect_stdout(f):
        run_command(
            pattern="$F($$$ARGS)",
            path=str(tmp_path),
            lang="python",
            filter_regex="foo",
            json_mode=True,
        )

    output = f.getvalue()
    if output:
        results = json.loads(output)
        assert len(results["matches"]) == 1
        assert "foo" in results["matches"][0]["text"]
        assert "bar" not in results["matches"][0]["text"]


def test_ast_filter_recomputes_empty_file_metadata(tmp_path, monkeypatch, capsys):
    from tensor_grep.cli import ast_workflows
    from tensor_grep.core.result import MatchLine, SearchResult

    test_file = tmp_path / "test.py"
    test_file.write_text("foo(1)\n", encoding="utf-8")

    class AstGrepWrapperBackend:
        def search_many(self, file_paths, pattern, config=None) -> SearchResult:
            return SearchResult(
                matches=[MatchLine(line_number=1, text="foo(1)", file=str(test_file))],
                matched_file_paths=[str(test_file)],
                total_files=1,
                total_matches=1,
            )

    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern",
        lambda config, pattern: AstGrepWrapperBackend(),
    )
    emitted: dict[str, object] = {}
    real_emit = ast_workflows._emit_ast_run_search_results

    def capture_result(**kwargs):
        emitted["total_files"] = kwargs["result"].total_files
        emitted["matched_file_paths"] = list(kwargs["result"].matched_file_paths)
        return real_emit(**kwargs)

    monkeypatch.setattr(ast_workflows, "_emit_ast_run_search_results", capture_result)

    exit_code = ast_workflows.run_command(
        pattern="$F($$$ARGS)",
        path=str(tmp_path),
        lang="python",
        filter_regex="nevermatch",
        files_with_matches=True,
    )

    captured = capsys.readouterr()
    assert exit_code == 1
    assert str(test_file) not in captured.out
    assert emitted == {"total_files": 0, "matched_file_paths": []}


def test_ast_filter_rejects_invalid_regex_before_backend(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock

    from tensor_grep.cli.ast_workflows import run_command

    select_backend = Mock(side_effect=AssertionError("backend must not run"))
    monkeypatch.setattr(
        "tensor_grep.cli.ast_workflows._select_ast_backend_for_pattern", select_backend
    )

    exit_code = run_command(
        pattern="$F($$$ARGS)",
        path=str(tmp_path),
        lang="python",
        filter_regex="[",
    )

    assert exit_code == 2
    assert "invalid --filter regex" in capsys.readouterr().err.lower()
    select_backend.assert_not_called()


def test_ast_filter_rejects_interactive_rewrite_without_touching_file(
    tmp_path, monkeypatch, capsys
):
    from tensor_grep.cli import ast_workflows

    test_file = tmp_path / "test.py"
    original = "foo('keep')\nfoo('skip')\n"
    test_file.write_text(original, encoding="utf-8", newline="\n")
    monkeypatch.setattr(
        ast_workflows,
        "execute_rewrite_apply_json",
        lambda **_kwargs: pytest.fail("filtered interactive rewrite must not execute"),
    )

    exit_code = ast_workflows.run_command(
        pattern="foo($A)",
        path=str(test_file),
        rewrite="bar($A)",
        interactive=True,
        filter_regex="keep",
    )

    assert exit_code == 1
    assert "cannot be combined" in capsys.readouterr().err
    assert test_file.read_text(encoding="utf-8") == original


def test_ast_fast_cli_forwards_filter_and_interactive(monkeypatch, tmp_path):
    from tensor_grep.cli import ast_workflows

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        ast_workflows,
        "run_command",
        lambda *args, **kwargs: calls.append({"args": args, **kwargs}) or 0,
    )

    with pytest.raises(SystemExit) as filtered_exit:
        ast_workflows.main_entry(["run", "--pattern", "foo($A)", "--filter", "foo", str(tmp_path)])
    assert filtered_exit.value.code == 0
    assert calls[-1]["filter_regex"] == "foo"
    assert calls[-1]["interactive"] is False
    assert calls[-1]["rewrite"] is None

    with pytest.raises(SystemExit) as interactive_exit:
        ast_workflows.main_entry([
            "run",
            "--pattern",
            "foo($A)",
            "--rewrite",
            "bar($A)",
            "--interactive",
            str(tmp_path),
        ])
    assert interactive_exit.value.code == 0
    assert calls[-1]["filter_regex"] is None
    assert calls[-1]["interactive"] is True
    assert calls[-1]["rewrite"] == "bar($A)"


@pytest.mark.parametrize(("stdin", "expected"), [(False, "a.py:1:zed(1)"), (True, "1:zed(1)")])
def test_a_single_matching_file_is_named_as_in_the_native_run(capsys, stdin, expected) -> None:
    from tensor_grep.cli import ast_workflow_rules
    from tensor_grep.core.config import SearchConfig
    from tensor_grep.core.result import MatchLine, SearchResult

    code = ast_workflow_rules._emit_ast_run_search_results(
        json_mode=False,
        files_with_matches=False,
        stdin=stdin,
        stdin_input="zed(1)" if stdin else None,
        backend_name="AstGrepWrapperBackend",
        pattern="zed($A)",
        search_path=".",
        result=SearchResult(
            matches=[MatchLine(line_number=1, text="zed(1)", file="a.py")],
            total_files=1,
            total_matches=1,
        ),
        lang="python",
        selector="call",
        cfg=SearchConfig(),
        candidate_files=[],
    )
    assert (code, capsys.readouterr().out.strip()) == (0, expected)
