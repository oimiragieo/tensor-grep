"""What a policy command is guaranteed to receive, and which program runs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy

_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="Windows command lines")


def _record_spawns(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    started: list[object] = []

    def record(argv: object, **_options: object) -> subprocess.CompletedProcess[str]:
        started.append(argv)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(apply_policy, "run_contained_command", record)
    monkeypatch.setattr(apply_policy.shutil, "which", lambda *_a, **_k: sys.executable)
    return started


@_WINDOWS
@pytest.mark.parametrize("character", ["\uff02", "\u02ba", "\uff3c"])
def test_a_name_must_keep_its_meaning_in_the_ansi_code_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, character: str
) -> None:
    name = f"a{character}b.py"
    ansi = name.encode("mbcs", "replace").decode("mbcs", "replace")
    if '"' not in ansi and "\\" not in ansi:
        pytest.skip("this code page keeps the character")
    started = _record_spawns(monkeypatch)

    result = apply_policy._run_policy_command("lint", "eslint $file", tmp_path, 10, inserted=name)

    assert not result["passed"] and "ANSI" in str(result["detail"]), result
    assert started == []


@_WINDOWS
@pytest.mark.parametrize("name", ["[a].py", "{a,b}.py", "it's.py", "\u00e9.py", "a(1).py"])
def test_a_name_that_is_not_plain_is_always_quoted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    started = _record_spawns(monkeypatch)

    apply_policy._run_policy_command("lint", "lint $file", tmp_path, 10, inserted=name)

    assert str(started[0]).endswith(f' "{name}"'), started


@_WINDOWS
@pytest.mark.parametrize("name", ["[a].py", "{a,b}.py", "it's.py"])
def test_an_msys_program_receives_the_name_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    git = shutil.which("git")
    found = [p / "usr" / "bin" / "echo.exe" for p in Path(git).parents] if git else []
    echo = next((p for p in found if p.is_file()), None)
    if echo is None:
        pytest.skip("Git for Windows is not installed")
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")
    (tmp_path / name).write_text("x\n", encoding="utf-8")
    outputs: list[str] = []
    real = apply_policy.run_contained_command

    def keep(argv: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        completed = real(argv, **options)
        outputs.append(completed.stdout.strip())
        return completed

    monkeypatch.setattr(apply_policy, "run_contained_command", keep)

    result = apply_policy._run_policy_command(
        "lint", f'"{echo.as_posix()}" $file', tmp_path, 30, inserted=name
    )

    assert result["passed"] and outputs == [name], (result, outputs)


def _program(folder: Path, name: str, marker: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        program = folder / f"{name}.cmd"
        program.write_text(f'@echo x>"{marker}"\r\n', encoding="utf-8")
    else:
        program = folder / name
        program.write_text(f'#!/bin/sh\necho x>"{marker}"\n', encoding="utf-8")
        program.chmod(0o755)
    return program


@pytest.mark.parametrize("where", ["", "bin"])
def test_no_program_comes_from_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    marker = tmp_path / "ran"
    _program(project / where, "tool", marker)
    monkeypatch.chdir(project)
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    if where:
        command = f"{where}/tool.cmd" if os.name == "nt" else f"{where}/tool"
    elif os.name == "nt":
        command = "tool"  # Windows looks in the current folder for a bare name
    else:
        command = "./tool"

    result = apply_policy._run_policy_command("lint", command, project / "src", 30)

    assert not result["passed"], result
    assert not marker.exists()


def test_a_program_named_by_its_full_path_below_the_current_folder_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    marker = tmp_path / "ran"
    program = _program(tmp_path / "bin", "tool", marker)
    monkeypatch.chdir(tmp_path)

    result = apply_policy._run_policy_command(
        "lint", f'"{program.as_posix()}"', tmp_path / "src", 30
    )

    assert result["passed"] and marker.exists(), result


@_WINDOWS
def test_a_wrapper_finds_its_helpers_outside_the_working_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools, repo = tmp_path / "tools", tmp_path / "repo"
    _program(tools, "helper", tmp_path / "from-path")
    _program(repo, "helper", tmp_path / "from-repo")
    (tools / "lint.cmd").write_text("@helper\r\n", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    # Set in agent shells, which would hide what tg itself sets.
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)

    result = apply_policy._run_policy_command("lint", "lint", repo, 30)

    assert result["passed"], result
    assert (tmp_path / "from-path").exists()
    assert not (tmp_path / "from-repo").exists()


def _policy(tmp_path: Path, lint_cmd: str) -> Path:
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": lint_cmd,
            "test_cmd": None,
            "ruleset_scan": None,
            "on_failure": "rollback",
        }),
        encoding="utf-8",
    )
    return path


def test_a_folder_apply_that_changed_nothing_passes_for_no_files(tmp_path: Path) -> None:
    policy = apply_policy.load_apply_policy(str(_policy(tmp_path, "lint $file")))

    payload, exit_code = apply_policy.evaluate_apply_policy(
        {"plan": {"edits": []}}, policy, path=str(tmp_path)
    )

    assert exit_code == 0, payload
    assert payload["lint_result"]["passed"] and payload["lint_result"]["file_count"] == 0


@pytest.mark.parametrize("command", ["lint $file && other", "lint $file > out", "   x | y"])
def test_an_unusable_command_is_reported_when_the_policy_is_loaded(
    tmp_path: Path, command: str
) -> None:
    with pytest.raises(apply_policy.PolicyValidationError) as excinfo:
        apply_policy.load_apply_policy(str(_policy(tmp_path, command)))

    assert excinfo.value.details[0]["field"] == "lint_cmd", excinfo.value.details
