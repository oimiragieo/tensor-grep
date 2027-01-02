"""``$file``/``{file}`` on a folder target, fed the ``plan.edits`` shape ``tg run --apply`` emits."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy
from tensor_grep.cli.apply_policy import evaluate_apply_policy, load_apply_policy

_NAMES = [
    "plain.py",
    "sub dir/with space.py",
    "it's.py",
    "b{file}.py",
    "c$file.py",
    "d {file}.py",
    "a --x=1.py",
]
if os.name != "nt":  # Windows file names cannot hold a double quote
    _NAMES += ['say "hi".py', 'q" {file} $file.py', 'q" -x y "b.py', "line\nbreak.py"]

_TEMPLATES = ["$file", "{file}", '"$file"', '"{file}"']
if os.name != "nt":  # a single quote is not a quoting character in a Windows command line
    _TEMPLATES += ["'$file'", "'{file}'"]


def _join(arguments: list[str]) -> str:
    return subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)


@pytest.mark.parametrize("template", _TEMPLATES)
def test_each_edited_file_of_a_folder_apply_reaches_the_command_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    project = tmp_path / "project"
    (project / "sub dir").mkdir(parents=True)
    for name in _NAMES:
        (project / name).write_text("x\n", encoding="utf-8")
    log = tmp_path / "argv.log"
    checker = tmp_path / "checker.py"
    checker.write_text(
        "import json, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as out:\n"
        "    print(json.dumps(sys.argv[1:]), file=out)\n",
        encoding="utf-8",
    )
    command = f"{_join([sys.executable, str(checker)])} {template}"
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": command,
            "test_cmd": None,
            "ruleset_scan": None,
            "on_failure": "fail",
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    edits = [{"file": os.path.join(".", name)} for name in _NAMES]

    payload, exit_code = evaluate_apply_policy(
        {"plan": {"edits": [*edits, edits[0]]}},
        load_apply_policy(str(policy_path)),
        path=".",
    )

    assert exit_code == 0, payload["lint_result"]
    seen = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    expected = [[Path(name).as_posix()] for name in _NAMES]
    assert seen == expected
    # The record shows the arguments the command got.
    recorded = [result["command"] for result in payload["lint_result"]["results"]]
    assert recorded == [_join([sys.executable, str(checker), *argv]) for argv in expected]


def test_a_name_that_starts_with_a_symbol_is_passed_as_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["@x.py", "@scope/x.py", "-x.py", "+x.py", "~x.py", "=x.py", "(g)/x.py"]
    unchanged = ["plain.py", "_x.py", ".x.py", "\u00e9.py", "a/@x.py"]
    for name in names + unchanged:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x\n", encoding="utf-8")
    checker = tmp_path.parent / f"{tmp_path.name}.py"
    checker.write_text("import sys\nprint(sys.argv[1:])\nsys.exit(3)\n", encoding="utf-8")
    command = f"{_join([sys.executable, str(checker)])} $file"
    policy_path = tmp_path.parent / f"{tmp_path.name}.json"
    policy_path.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": command,
            "test_cmd": None,
            "ruleset_scan": None,
            "on_failure": "warn",
        }),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    payload, _ = evaluate_apply_policy(
        {"edits": [{"file": name} for name in names + unchanged]},
        load_apply_policy(str(policy_path)),
        path=".",
    )

    expected = [f"./{name}" for name in names] + unchanged
    results = payload["lint_result"]["results"]
    assert [result["file"] for result in results] == expected
    # What the program printed, and what the record says it got.
    for result, argument in zip(results, expected, strict=True):
        assert repr([argument]) in result["detail"].encode("utf-8", "replace").decode(), result
        assert result["command"] == _join([sys.executable, str(checker), argument])


_CODE_TEMPLATES = [
    'sh -c "cat $file"',
    'env sh -c "cat {file}"',
    'bash --norc -c "cat $file"',
    'bash -lc "cat $file"',
    "sh -c $file",
    "sh -c -- {file}",
    """python -c "print('$file')" """,
    "python -c$file",
    """node -e "f('$file')" """,
    "node --eval=$file",
    "node -p $file",
    "perl -e $file",
    """ruby -e "x='$file'" """,
    'pwsh -c "gc $file"',
    "pwsh -Command Get-Content $file",
    "powershell -Comm gc $file",
    "powershell -EncodedCommand $file",
    "powershell Get-Content $file",
    "cmd /c type $file",
    'cmd /k type "$file"',
    "cmd.exe /s/c type $file",
    'awk "BEGIN { f = $file }"',
    "ssh host cat $file",
    "wsl cat $file",
    "ssh host pwsh -File check.ps1 $file",
    "wsl pwsh -File check.ps1 $file",
    "cmd /c pwsh -File check.ps1 $file",
    "make VAR=$file",
    "gmake check VAR=$file",
    "parallel echo $file",
    "watch cat $file",
    "lint src/{file}",
    "lint $file.bak",
    "lint -lc=$file",
    "lint -c=$file",
    "lint path={file}",
    "just VAR=$file",
    "mingw32-make VAR=$file",
    "powershell ./lint.ps1 -File $file",
    "powershell ./lint.ps1 -File lint.ini $file",
    "pwsh -File check.ps1 $file",
    "php -r=$file",
    "php --run=$file",
    "php -B $file",
    "pwsh-preview -Command $file",
    "pwsh-preview $file",
    "env pwsh $file",
    "sh -c -- $file",
    "lint --path=$file",
    'lint "--path=$file"',
    "lint -o=$file",
    "lint -f=$file",
    "lint -- $file",
    "eslint --fix $file",
    "eslint --name=$file",
    "lint -c lint.ini --fix $file",
    "$file --version",
    "bash -c -o pipefail $file",
    "bash -lc -o pipefail $file",
    "deno eval $file",
    "python -W ignore -c $file",
    "ruff check --fix $file",
    r'sh -c "cat \"$1\"" x "$file"',
    "lint -c lint.ini $file",
    'python -m py_compile "$file"',
    "python -m mypy $file",
]
if os.name == "nt":
    _CODE_TEMPLATES += ["lint /fix $file"]

_DATA_TEMPLATES = [
    "eslint $file",
    "eslint $file --fix",
    "ruff check $file",
    "ruff check $file --fix",
    "mypy $file",
    "sh check.sh $file",
]


def _run_without_spawning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str, name: str
) -> tuple[dict[str, object], list[list[str]]]:
    """The built-in runner with program lookup and process start replaced."""
    started: list[list[str]] = []

    def record(argv: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        started.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(apply_policy, "run_contained_command", record)
    monkeypatch.setattr(apply_policy.shutil, "which", lambda *_a, **_k: sys.executable)
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    result = apply_policy._run_policy_command("lint", template, repo, 10, inserted=name)
    return result, started


@pytest.mark.parametrize("template", _CODE_TEMPLATES)
def test_a_name_inside_interpreter_code_must_be_plain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    result, started = _run_without_spawning(tmp_path, monkeypatch, template, "a b.py")

    assert not result["passed"] and "before the options" in str(result["detail"]), result
    assert repr("a b.py") in str(result["detail"])
    assert started == []

    result, started = _run_without_spawning(tmp_path, monkeypatch, template, "src/a_b-1.py")

    assert result["passed"] and len(started) == 1, result


@pytest.mark.parametrize("template", _DATA_TEMPLATES)
def test_a_name_passed_as_data_is_not_restricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str
) -> None:
    result, started = _run_without_spawning(tmp_path, monkeypatch, template, "a b (1).py")

    assert result["passed"], result
    assert "a b (1).py" in started[0]


@pytest.mark.parametrize(
    "template", ["eslint $file", 'eslint "$file"', "eslint $file --fix", "ruff check $file"]
)
@pytest.mark.parametrize("name", ["app/(group)/[id]/page.tsx", "$slug.tsx"])
def test_web_project_names_keep_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str, name: str
) -> None:
    result, started = _run_without_spawning(tmp_path, monkeypatch, template, name)

    assert result["passed"], result
    assert name in started[0]
