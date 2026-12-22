from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import ast_workflows
from tensor_grep.cli.main import app
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine, SearchResult
from tensor_grep.io.directory_scanner import DirectoryScanner


def test_search_passthrough_preserves_stdin_only_for_dash_operand() -> None:
    backend = RipgrepBackend()
    fake_proc = subprocess.CompletedProcess(args=["rg"], returncode=0)

    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=fake_proc
        ) as mock_run,
    ):
        assert backend.search_passthrough("-", "needle", SearchConfig(stats=True)) == 0
        assert mock_run.call_args.kwargs["stdin"] is None

        mock_run.reset_mock()
        assert backend.search_passthrough(["a.py", "-"], "needle", SearchConfig(stats=True)) == 0
        assert mock_run.call_args.kwargs["stdin"] is None

        mock_run.reset_mock()
        assert backend.search_passthrough(["a.py"], "needle", SearchConfig(stats=True)) == 0
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL


def test_ast_run_command_propagates_scanner_truncation(tmp_path: Path, capsys) -> None:
    py_file = tmp_path / "a.py"
    py_file.write_text("x = 1\n", encoding="utf-8")

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    def _truncating_collect(scanner, _paths):
        scanner.scan_truncated = True
        scanner.scan_truncation_cause = "max-scan-entries"
        return [str(py_file)], {str(py_file)}, set()

    with (
        patch.object(ast_workflows, "_select_ast_backend_for_pattern", return_value=fake_backend),
        patch.object(ast_workflows, "_collect_candidate_files", side_effect=_truncating_collect),
    ):
        code = ast_workflows.run_command(
            "def $F(): $$$",
            lang="python",
            path=str(tmp_path),
            json_mode=True,
        )

    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["result_incomplete"] is True
    assert payload["incomplete_reason_class"] == "scan_limit"


def test_files_without_match_fails_closed_on_timeout(tmp_path: Path) -> None:
    f1 = tmp_path / "a.py"
    f1.write_text("needle\n", encoding="utf-8")
    f2 = tmp_path / "b.py"
    f2.write_text("other\n", encoding="utf-8")

    class _FakeTimeoutPipeline:
        selected_backend_name = "CPUBackend"
        selected_backend_reason = "test"
        selected_gpu_device_ids = ()
        selected_gpu_chunk_plan_mb = ()
        fallback_reason = None

        def get_backend(self):
            class _FakeBackend:
                def search(self, _path, _pattern, config=None):
                    return SearchResult(
                        matches=[],
                        total_files=0,
                        total_matches=0,
                        result_incomplete=True,
                        incomplete_reason="search exceeded configured timeout",
                        incomplete_reason_class="timeout",
                    )

            return _FakeBackend()

    runner = CliRunner()
    with (
        patch("tensor_grep.core.pipeline.Pipeline", return_value=_FakeTimeoutPipeline()),
        patch(
            "tensor_grep.cli.main.resolve_native_tg_binary",
            return_value=None,
        ),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
    ):
        result = runner.invoke(app, ["search", "--files-without-match", "needle", str(tmp_path)])

    assert result.exit_code == 2
    assert result.stdout == ""


def test_ast_scan_handles_empty_candidates_and_preserves_multifile_evidence(
    tmp_path: Path, capsys
) -> None:
    inline = """
id: find-foo
language: python
pattern: foo()
"""

    fake_backend = MagicMock()
    fake_backend.search.side_effect = [
        SearchResult(
            matches=[MatchLine(file=str(tmp_path / "a.py"), line_number=1, text="foo()")],
            total_files=1,
            total_matches=1,
        ),
        SearchResult(
            matches=[MatchLine(file=str(tmp_path / "b.py"), line_number=2, text="foo()")],
            total_files=1,
            total_matches=1,
        ),
    ]

    # Empty candidates + truncation must not crash and must preserve partial metadata.
    def _empty_truncated_collect(scanner, _paths):
        scanner.scan_truncated = True
        scanner.scan_truncation_cause = "max-scan-entries"
        return [], set(), set()

    with (
        patch.object(ast_workflows, "_select_ast_backend_for_rule", return_value=fake_backend),
        patch.object(
            ast_workflows, "_collect_candidate_files", side_effect=_empty_truncated_collect
        ),
    ):
        code = ast_workflows.scan_command(
            inline_rules=inline,
            path=str(tmp_path),
            json_mode=True,
            include_evidence=True,
        )

    assert code == 0
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["partial"] is True
    assert empty_payload["total_matches"] == 0

    # Multi-file candidates must retain evidence from every file, not just the last file.
    a_py = tmp_path / "a.py"
    b_py = tmp_path / "b.py"
    a_py.write_text("foo()\n", encoding="utf-8")
    b_py.write_text("\nfoo()\n", encoding="utf-8")

    with (
        patch.object(ast_workflows, "_select_ast_backend_for_rule", return_value=fake_backend),
        patch.object(
            ast_workflows,
            "_collect_candidate_files",
            return_value=([str(a_py), str(b_py)], {str(a_py), str(b_py)}, set()),
        ),
    ):
        code = ast_workflows.scan_command(
            inline_rules=inline,
            path=str(tmp_path),
            json_mode=True,
            include_evidence=True,
        )

    assert code == 0
    multi_payload = json.loads(capsys.readouterr().out)
    ev_files = {item["file"] for item in multi_payload["findings"][0]["evidence"]}
    assert ev_files == {str(a_py), str(b_py)}


def test_files_mode_rejects_structured_json_and_ndjson(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    runner = CliRunner()

    with patch(
        "tensor_grep.cli.main.resolve_native_tg_binary",
        return_value=None,
    ):
        for args in (
            ["search", "--files", "--json", str(tmp_path)],
            ["search", "--files", "--ndjson", str(tmp_path)],
            ["search", "--files", "--format", "json", str(tmp_path)],
            ["search", "--format", "rg", "--json", "--files", str(tmp_path)],
        ):
            result = runner.invoke(app, args)
            assert result.exit_code == 2, args
            if "--ndjson" in args:
                assert "unsupported_flag" in result.output or "--files" in result.output
            else:
                payload = json.loads(result.stdout)
                assert payload["error"] == "unsupported_flag"
                assert "--files" in payload["detail"]


def test_files_mode_honors_sort_and_sortr_path(tmp_path: Path, capfd) -> None:
    (tmp_path / "c.py").write_text("", encoding="utf-8")
    (tmp_path / "a.py").write_text("", encoding="utf-8")
    (tmp_path / "b.py").write_text("", encoding="utf-8")
    runner = CliRunner()

    with patch(
        "tensor_grep.cli.main.resolve_native_tg_binary",
        return_value=None,
    ):
        asc = runner.invoke(app, ["search", "--files", "--sort", "path", str(tmp_path)])
        asc_out = asc.stdout or capfd.readouterr().out
        desc = runner.invoke(app, ["search", "--files", "--sortr", "path", str(tmp_path)])
        desc_out = desc.stdout or capfd.readouterr().out

    assert asc.exit_code == 0
    assert [Path(line).name for line in asc_out.strip().splitlines()] == [
        "a.py",
        "b.py",
        "c.py",
    ]
    assert desc.exit_code == 0
    assert [Path(line).name for line in desc_out.strip().splitlines()] == [
        "c.py",
        "b.py",
        "a.py",
    ]


def test_directory_scanner_respects_no_glob_case_insensitive(tmp_path: Path) -> None:
    upper_dir = tmp_path / "upper"
    lower_dir = tmp_path / "lower"
    upper_dir.mkdir()
    lower_dir.mkdir()
    (upper_dir / "upper.PY").write_text("", encoding="utf-8")
    (lower_dir / "lower.py").write_text("", encoding="utf-8")
    (upper_dir / ".ENV").write_text("", encoding="utf-8")
    (lower_dir / ".env").write_text("", encoding="utf-8")

    # Positive control: glob_case_insensitive=True matches both cases.
    ci_scanner = DirectoryScanner(SearchConfig(glob=["*.py", ".env"], glob_case_insensitive=True))
    ci_names = {Path(p).name for p in ci_scanner.walk(str(tmp_path))}
    assert ci_names == {"upper.PY", "lower.py", ".ENV", ".env"}

    # Negative override: no_glob_case_insensitive=True restores case-sensitive matching
    # for both compiled globs and explicit hidden dotfile globs.
    cs_scanner = DirectoryScanner(
        SearchConfig(
            glob=["*.py", ".env"],
            glob_case_insensitive=True,
            no_glob_case_insensitive=True,
        )
    )
    cs_names = {Path(p).name for p in cs_scanner.walk(str(tmp_path))}
    assert cs_names == {"lower.py", ".env"}


def test_files_without_match_fails_closed_on_timeout_plus_unreadable_path(tmp_path: Path) -> None:
    f1 = tmp_path / "a.py"
    f1.write_text("needle\n", encoding="utf-8")
    f2 = tmp_path / "b.py"
    f2.write_text("other\n", encoding="utf-8")

    class _FakeTimeoutPipeline:
        selected_backend_name = "CPUBackend"
        selected_backend_reason = "test"
        selected_gpu_device_ids = ()
        selected_gpu_chunk_plan_mb = ()
        fallback_reason = None

        def get_backend(self):
            class _FakeBackend:
                def search(self, _path, _pattern, config=None):
                    return SearchResult(
                        matches=[],
                        total_files=0,
                        total_matches=0,
                        result_incomplete=True,
                        incomplete_reason="search exceeded configured timeout",
                        incomplete_reason_class="timeout",
                    )

            return _FakeBackend()

    def _collect_with_unreadable(scanner, _paths):
        scanner.scan_truncated = True
        scanner.scan_truncation_cause = "unreadable_path"
        scanner.unreadable_path_count = 1
        scanner.unreadable_path_sample = [str(tmp_path / "secret")]
        return [str(f1), str(f2)], {str(f1), str(f2)}

    runner = CliRunner()
    with (
        patch("tensor_grep.core.pipeline.Pipeline", return_value=_FakeTimeoutPipeline()),
        patch(
            "tensor_grep.cli.main.resolve_native_tg_binary",
            return_value=None,
        ),
        patch(
            "tensor_grep.backends.ripgrep_backend.RipgrepBackend.is_available",
            return_value=False,
        ),
        patch(
            "tensor_grep.cli.routers.search_exec._collect_candidate_files",
            side_effect=_collect_with_unreadable,
        ),
    ):
        result = runner.invoke(app, ["search", "--files-without-match", "needle", str(tmp_path)])

    assert result.exit_code == 2
    assert result.stdout == ""


def test_ast_scan_configured_project_propagates_scanner_truncation(tmp_path: Path, capsys) -> None:
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "find-foo.yml").write_text(
        "id: find-foo\nlanguage: python\nrule:\n  pattern: foo()\n",
        encoding="utf-8",
    )
    py_file = tmp_path / "a.py"
    py_file.write_text("foo()\n", encoding="utf-8")
    cfg_path = tmp_path / "sgconfig.yml"
    cfg_path.write_text("ruleDirs:\n  - rules\nlanguage: python\n", encoding="utf-8")

    fake_backend = MagicMock()
    fake_backend.search.return_value = SearchResult(matches=[], total_files=0, total_matches=0)

    def _truncating_collect(scanner, _paths):
        scanner.scan_truncated = True
        scanner.scan_truncation_cause = "max-scan-entries"
        return [str(py_file)], {str(py_file)}, set()

    with (
        patch.object(ast_workflows, "_select_ast_backend_for_rule", return_value=fake_backend),
        patch(
            "tensor_grep.cli.ast_workflow_rules._collect_candidate_files",
            side_effect=_truncating_collect,
        ),
    ):
        code = ast_workflows.scan_command(
            config=str(cfg_path),
            json_mode=True,
        )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["partial"] is True
    assert payload["total_matches"] == 1
