"""A refused policy file is explained in terms a command-line user can act on (real subprocess)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"
POLICY = {
    "version": 1,
    "lint_cmd": None,
    "test_cmd": None,
    "ruleset_scan": None,
    "on_failure": "warn",
}


def _apply(cwd: Path, policy: str, target: str) -> dict[str, object]:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    env.pop("TG_MCP_ROOT", None)
    args = ["run", "--policy", policy, "--apply", "-p", "foo($A)", "-r", "bar($A)", target]
    result = subprocess.run(
        [sys.executable, "-m", "tensor_grep", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    error = json.loads(result.stdout)["error"]
    assert error["code"] == "invalid_input"
    return error


def test_a_policy_is_refused_with_interactive_before_any_prompt(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("foo(1)\n", encoding="utf-8")
    (tmp_path / "policy.json").write_text(json.dumps(POLICY), encoding="utf-8")
    command = [sys.executable, "-m", "tensor_grep", "run", "--lang", "python", "--interactive"]
    command += ["--policy", "policy.json", "-p", "foo($A)", "-r", "bar($A)", "."]

    result = subprocess.run(
        command,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(SRC)},
        input="a\n",
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )

    assert result.returncode == 1, result.stderr
    assert "cannot be combined with --interactive" in result.stderr
    assert "Apply rewrite" not in result.stdout
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "foo(1)\n"


@pytest.mark.parametrize("where", ["policy outside the target", "target outside the directory"])
def test_a_refused_policy_names_both_requirements(tmp_path: Path, where: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("foo(1)\n", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    if where == "policy outside the target":
        cwd, policy, target = tmp_path, str(other / "policy.json"), "repo"
        (other / "policy.json").write_text(json.dumps(POLICY), encoding="utf-8")
    else:
        cwd, policy, target = other, "../repo/policy.json", "../repo"
        (repo / "policy.json").write_text(json.dumps(POLICY), encoding="utf-8")

    message = str(_apply(cwd, policy, target)["message"])

    assert message == (
        "policy must stay within the searched path as a regular file, and the searched path inside "
        "the current directory or TG_MCP_ROOT (refused)"
    )
    assert (repo / "a.py").read_text(encoding="utf-8") == "foo(1)\n"


def test_a_refused_baseline_names_where_it_must_be(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("foo(1)\n", encoding="utf-8")
    (tmp_path / "baseline.json").write_text("{}", encoding="utf-8")
    scan = {
        "path": ".",
        "rule_pack": "secrets-basic",
        "language": "python",
        "baseline": "../baseline.json",
    }
    (repo / "policy.json").write_text(
        json.dumps({**POLICY, "ruleset_scan": scan}), encoding="utf-8"
    )

    message = str(_apply(tmp_path, "policy.json", "repo")["message"])

    assert message == (
        "policy.ruleset_scan.baseline must be a regular file inside the policy file's folder "
        "(refused)"
    )
