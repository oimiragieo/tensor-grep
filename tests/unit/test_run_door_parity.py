"""`tg run` answers the same through either of its Python parsers (real subprocess, no native tg)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import ast_workflows
from tensor_grep.cli.formatters import human_fmt

SRC = Path(__file__).resolve().parents[2] / "src"


def _tg_run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(SRC), "TG_DISABLE_NATIVE_TG": "1"}
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep", "run", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )


def _project(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("def one():\n    return 1\n", encoding="utf-8")
    return tmp_path


def test_a_lone_path_is_not_searched_for_as_a_pattern(tmp_path: Path) -> None:
    result = _tg_run(_project(tmp_path), "src", "--selector", "function_definition")

    assert result.returncode == 2, result.stdout + result.stderr
    assert "require --pattern" in result.stderr


def test_a_pattern_given_by_flag_with_one_path_still_searches(tmp_path: Path) -> None:
    result = _tg_run(
        _project(tmp_path), "-p", "function_definition", "--selector", "function_definition", "src"
    )

    assert "require --pattern" not in result.stderr
    assert result.returncode in (0, 1), result.stdout + result.stderr


def test_a_very_long_pattern_is_searched_for_not_probed_as_a_path(tmp_path: Path) -> None:
    result = _tg_run(_project(tmp_path), "a" * 5000, "src")
    alone = _tg_run(tmp_path, "a" * 5000, "--selector", "identifier")

    for run in (result, alone):
        assert "Traceback" not in run.stderr, run.stderr
        assert run.returncode in (0, 1, 2), run.stdout + run.stderr


# Stubbed plan: a source checkout has no embedded rewrite engine to run without native tg.
@pytest.mark.parametrize(("target", "edits"), [("src", []), ("src/a.go", [{"file": "a.go"}])])
def test_a_rewrite_that_assumed_python_says_so_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str,
    edits: list[dict[str, str]],
) -> None:
    (_project(tmp_path) / "src" / "a.go").write_text("a = 1\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    plan = json.dumps({"total_edits": len(edits), "edits": edits})
    monkeypatch.setattr(ast_workflows, "execute_rewrite_plan_json", lambda **_: (plan, 0))
    monkeypatch.setattr(human_fmt, "format_rewrite_plan_human", lambda _: "plan")

    assert ast_workflows.run_command("f($A)", target, rewrite="h($A)") == 0

    assert capsys.readouterr().err.count("read as Python") == 1
