"""What a policy command is guaranteed to receive, and which program runs."""

from __future__ import annotations

import codecs
import importlib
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


def _ascii_mark(character: str, encoded: bytes) -> bool:
    return (
        len(encoded) == 1
        and encoded[0] < 128
        and not (chr(encoded[0]).isalnum() or encoded == b"?")
    )


@_WINDOWS
def test_every_character_that_becomes_an_ascii_mark_is_refused() -> None:
    wrong = []
    for point in range(0x80, 0x10000):
        character = chr(point)
        expected = _ascii_mark(character, character.encode("mbcs", "replace")) or _ascii_mark(
            character, codecs.code_page_encode(1252, character, "replace")[0]
        )
        if apply_policy._changes_in_ansi(f"a{character}b.py") != expected:
            wrong.append(f"U+{point:04X}")
    assert not wrong, (len(wrong), wrong[:20])


@_WINDOWS
@pytest.mark.parametrize("character", ["\u3000", "\u2003", "\uff0a", "\uff0d"])
def test_a_character_the_code_page_turns_into_a_mark_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, character: str
) -> None:
    started = _record_spawns(monkeypatch)

    result = apply_policy._run_policy_command(
        "lint", "eslint $file", tmp_path, 10, inserted=f"a{character}b.py"
    )

    assert not result["passed"] and "ANSI" in str(result["detail"]), result
    assert started == []


def test_a_command_runs_without_a_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ran"
    _program(tmp_path / "tools", "tool", marker)
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path / 'tools'}{os.pathsep}{os.environ['PATH']}")
    for variable in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(variable, raising=False)

    result = apply_policy._run_policy_command("lint", "tool", tmp_path / "repo", 30)

    assert result["passed"] and marker.exists(), result


@pytest.mark.skipif(sys.version_info < (3, 11), reason="PYTHONSAFEPATH is new in 3.11")
@pytest.mark.parametrize(
    ("template", "inserted"),
    [
        ("-m py_compile x.py", None),
        ("-m py_compile $file", "x.py"),
        ("-m compileall -q $file", "x.py"),
    ],
)
def test_a_listed_module_is_not_imported_from_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str, inserted: str | None
) -> None:
    (tmp_path / "x.py").write_text("x = 1\n", encoding="utf-8")
    marker = tmp_path / "imported"
    for module in ("py_compile", "compileall", "ast"):
        (tmp_path / f"{module}.py").write_text(
            f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8"
        )
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    command = f'"{Path(sys.executable).as_posix()}" {template}'

    result = apply_policy._run_policy_command("lint", command, tmp_path, 60, inserted=inserted)

    assert result["passed"], result
    assert not marker.exists()


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python -m mypy .", "1"),
        ("python -m pytest -q", None),
        ("python run.py", None),
        ("lint -m mypy", None),
    ],
)
def test_only_listed_modules_other_than_pytest_get_the_safe_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, expected: str | None
) -> None:
    seen: list[object] = []

    def record(_argv: object, **options: object) -> subprocess.CompletedProcess[str]:
        seen.append(options["env"].get("PYTHONSAFEPATH"))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(apply_policy, "run_contained_command", record)
    monkeypatch.setattr(apply_policy.shutil, "which", lambda *_a, **_k: sys.executable)
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)
    monkeypatch.chdir(tmp_path)

    apply_policy._run_policy_command("lint", command, tmp_path, 10)

    assert seen == [expected]


def test_a_relative_program_path_refusal_says_what_to_give(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "src").mkdir()
    program = _program(tmp_path / "bin", "tool", tmp_path / "ran")
    monkeypatch.chdir(tmp_path)

    result = apply_policy._run_policy_command("lint", f"bin/{program.name}", tmp_path / "src", 30)

    assert not result["passed"] and "give its full path" in str(result["detail"]), result


@pytest.mark.parametrize("command", ["lint $file && other", "lint $file > out"])
def test_the_mcp_error_says_why_a_command_cannot_be_split(tmp_path: Path, command: str) -> None:
    with pytest.raises(apply_policy.PolicyValidationError) as excinfo:
        apply_policy.load_apply_policy(str(_policy(tmp_path, command)))

    pytest.importorskip("mcp.server.mcpserver")  # an older `mcp` cannot load the server
    importlib.import_module("tensor_grep.cli.mcp_server")  # loads before its split
    mcp_rewrite_tools = importlib.import_module("tensor_grep.cli.mcp_rewrite_tools")
    sent = mcp_rewrite_tools._sanitize_policy_validation_details(excinfo.value.details)

    assert sent[0]["field"] == "lint_cmd" and "shell control operator" in sent[0]["message"], sent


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
