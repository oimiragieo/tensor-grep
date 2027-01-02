"""``$file``/``{file}`` on a folder target, fed the ``plan.edits`` shape ``tg run --apply`` emits."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tensor_grep.cli.apply_policy import (
    _policy_command_instances,
    _policy_quote_arg,
    evaluate_apply_policy,
    load_apply_policy,
)

_NAMES = ["plain.py", "sub dir/with space.py", "it's.py", "b{file}.py", "c$file.py", "d {file}.py"]
if os.name != "nt":  # Windows file names cannot hold a double quote
    _NAMES += ['say "hi".py', 'q" {file} $file.py']

_TEMPLATES = ["$file", "{file}", '"$file"', '"{file}"', '--path="$file"']
if os.name != "nt":  # a single quote is not a quoting character in a Windows command line
    _TEMPLATES += ["'$file'", "'{file}'"]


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
    command = " ".join([
        _policy_quote_arg(sys.executable),
        _policy_quote_arg(str(checker)),
        template,
    ])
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
    prefix = "--path=" if template.startswith("--path=") else ""
    seen = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert seen == [[prefix + Path(name).as_posix()] for name in _NAMES]


def test_a_quoted_placeholder_inside_a_larger_argument_keeps_its_quotes(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")

    instances, error = _policy_command_instances(
        "lint",
        """python -c "open('{file}')" """,
        rewrite_payload={"edits": [{"file": str(tmp_path / "a.py")}]},
        target_path=tmp_path,
        working_root=tmp_path,
    )

    assert error is None
    assert instances == [("a.py", """python -c "open('a.py')" """)]
