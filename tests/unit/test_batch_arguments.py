"""A batch file, or cmd.exe, must not receive an inserted value it would read as a command."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import agent_capsule, apply_policy, runtime_paths

pytestmark = pytest.mark.skipif(os.name != "nt", reason="cmd.exe is a Windows matter")


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An npm-like `lint.cmd` on PATH, outside the repository, that records what it got."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "lint.cmd").write_text('@echo off\r\necho %*>"%~dp0got.txt"\r\n', encoding="utf-8")
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    (tools / "mark.cmd").write_text('@echo off\r\necho x>"%~dp0marker"\r\n', encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    return repo


def _lint(repo: Path, command: str, file_name: str) -> list[dict[str, object]]:
    (repo / file_name).write_text("x = 1\n", encoding="utf-8")
    instances, error = apply_policy._policy_command_instances(
        "lint",
        command,
        rewrite_payload={"edits": [{"file": str(repo / file_name)}]},
        target_path=repo,
        working_root=repo,
    )
    assert error is None
    return [
        apply_policy._run_policy_command("lint", command, repo, 60, inserted=file_arg)
        for file_arg, _rendered in instances
    ]


@pytest.mark.parametrize(
    "command",
    ['lint "{file}"', 'cmd /c lint "{file}"', 'CMD.EXE /c lint "{file}"'],
)
def test_a_file_name_cmd_would_run_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    repo = _project(tmp_path, monkeypatch)

    results = _lint(repo, command, "a&mark&.py")

    assert not (tmp_path / "tools" / "marker").exists()
    assert not results[0]["passed"]
    assert "cmd.exe" in str(results[0]["detail"])
    assert not (tmp_path / "tools" / "got.txt").exists()


@pytest.mark.parametrize("file_name", ["plain.py", "with space.py", "page (group).py"])
def test_an_ordinary_file_name_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_name: str
) -> None:
    repo = _project(tmp_path, monkeypatch)

    results = _lint(repo, "lint {file}", file_name)

    assert results[0]["passed"], results
    assert file_name in (tmp_path / "tools" / "got.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("file_name", ["a;b.py", "a,b.py", "a=b.py"])
def test_a_name_a_batch_file_would_split_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_name: str
) -> None:
    repo = _project(tmp_path, monkeypatch)

    results = _lint(repo, "lint {file}", file_name)

    assert not results[0]["passed"] and "cmd.exe" in str(results[0]["detail"]), results
    assert not (tmp_path / "tools" / "got.txt").exists()


@pytest.mark.parametrize("file_name", ["app/(group)/[id]/page.tsx", "$slug.tsx"])
def test_web_project_names_reach_a_batch_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_name: str
) -> None:
    repo = _project(tmp_path, monkeypatch)
    (repo / file_name).parent.mkdir(parents=True, exist_ok=True)

    results = _lint(repo, "lint {file}", file_name)

    assert results[0]["passed"], results
    assert file_name in (tmp_path / "tools" / "got.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("file_name", ["@x.py", "@scope/x.py", "+x.py"])
def test_a_name_that_starts_with_a_symbol_reaches_a_batch_wrapper_as_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_name: str
) -> None:
    repo = _project(tmp_path, monkeypatch)
    (repo / file_name).parent.mkdir(parents=True, exist_ok=True)

    results = _lint(repo, "lint {file}", file_name)

    assert results[0]["passed"], results
    assert (tmp_path / "tools" / "got.txt").read_text(encoding="utf-8").strip(
        ' "\r\n'
    ) == f"./{file_name}"


def test_what_the_user_wrote_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _project(tmp_path, monkeypatch)

    assert _lint(repo, 'lint "--rule=a^b" "--mode=a,b;c" {file}', "plain.py")[0]["passed"]


def test_an_apply_policy_run_passes_the_file_name_to_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _project(tmp_path, monkeypatch)
    (repo / "a&mark&.py").write_text("x = 1\n", encoding="utf-8")
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": 'lint "{file}"',
            "test_cmd": "lint ok",
            "ruleset_scan": None,
            "on_failure": "warn",
        }),
        encoding="utf-8",
    )

    payload, _ = apply_policy.evaluate_apply_policy(
        {"edits": [{"file": str(repo / "a&mark&.py")}]},
        apply_policy.load_apply_policy(str(policy_file)),
        path=str(repo),
    )

    assert not (tmp_path / "tools" / "marker").exists()
    assert "cmd.exe" in json.dumps(payload), payload


def _tg_scripts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """One PATH directory per name, in order, and no native tg."""
    directories = []
    for index, name in enumerate(names):
        directory = tmp_path / str(index)
        directory.mkdir()
        (directory / name).write_text('@echo off\r\necho x>"%~dp0ran"\r\n', encoding="utf-8")
        directories.append(str(directory))
    monkeypatch.setenv("PATH", os.pathsep.join(directories))
    monkeypatch.setattr(agent_capsule, "resolve_native_tg_binary", lambda: None)


def test_the_gpu_probe_prefers_tg_exe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tg_scripts(tmp_path, monkeypatch, "tg.cmd", "tg.exe")

    assert Path(agent_capsule._agent_gpu_tg_command()).name.lower() == "tg.exe"


def test_the_gpu_probe_does_not_hand_a_command_to_tg_cmd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tg_scripts(tmp_path, monkeypatch, "tg.cmd")

    evidence = agent_capsule._agent_gpu_evidence(
        "invoice", "src&mark", gpu_device_ids=[0], max_files=5, timeout_s=30
    )

    assert evidence["status"] == "failed" and "tg.exe" in evidence["reason"], evidence
    assert not (tmp_path / "0" / "ran").exists()


@pytest.mark.parametrize("variable", ["TG_NATIVE_TG_BINARY", "TG_MCP_TG_BINARY"])
def test_a_batch_file_is_not_accepted_as_the_native_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    script = tmp_path / "tg.cmd"
    script.write_text("@echo off\r\n", encoding="utf-8")
    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.delenv("TG_DISABLE_NATIVE_TG", raising=False)
    monkeypatch.setenv(variable, str(script))
    runtime_paths.resolve_native_tg_binary.cache_clear()

    try:
        with pytest.raises(FileNotFoundError, match="batch file") as caught:
            runtime_paths.resolve_native_tg_binary()
        importlib.import_module("tensor_grep.cli.mcp_server")  # must load before its split
        mcp_rewrite_tools = importlib.import_module("tensor_grep.cli.mcp_rewrite_tools")
        reply = json.loads(mcp_rewrite_tools._native_unavailable_error(tool="tg_x", payload={}))
        assert mcp_rewrite_tools._resolve_native_tg_binary_for_mcp()[1] == str(caught.value)
    finally:
        runtime_paths.resolve_native_tg_binary.cache_clear()
    for text in (str(caught.value), reply["error"]["message"]):
        assert variable in text and str(script) in text and ".exe" in text, text


@pytest.mark.parametrize("arguments", [["calibrate"], ["search", "x", ".", "--json"]])
def test_the_command_line_says_which_variable_is_wrong(
    tmp_path: Path, arguments: list[str]
) -> None:
    script = tmp_path / "tg.cmd"
    script.write_text("@echo off\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    env = {**os.environ, "TG_NATIVE_TG_BINARY": str(script)}
    env.pop("TG_DISABLE_NATIVE_TG", None)

    run = subprocess.run(
        [sys.executable, "-m", "tensor_grep", *arguments],
        cwd=tmp_path,
        env={**env, "PYTHONPATH": str(Path(runtime_paths.__file__).parents[2])},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )

    assert run.returncode == 2, (run.returncode, run.stderr[-2000:])
    assert "TG_NATIVE_TG_BINARY" in run.stderr and ".exe" in run.stderr
    assert "Traceback" not in run.stderr, run.stderr[-2000:]


def test_a_batch_link_to_a_file_with_another_ending_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _project(tmp_path, monkeypatch)
    tools = tmp_path / "tools"
    (tools / "lint.cmd").rename(tools / "shim")
    try:
        (tools / "lint.cmd").symlink_to(tools / "shim")
    except OSError:
        pytest.skip("creating a file link needs a privilege this account lacks")

    results = _lint(repo, 'lint "{file}"', "a&mark&.py")

    assert not (tools / "marker").exists()
    assert not results[0]["passed"] and "cmd.exe" in str(results[0]["detail"]), results


def test_a_checkout_below_a_folder_cmd_would_read_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    below = tmp_path / "R&D"
    below.mkdir()
    _project(tmp_path, monkeypatch).rename(below / "repo")

    results = _lint(below / "repo", "lint {file}", "plain.py")

    assert results[0]["passed"], results


def _override_env(tmp_path: Path) -> dict[str, str]:
    script = tmp_path / "tg.cmd"
    script.write_text("@echo off\n", encoding="utf-8")
    env = {**os.environ, "TG_NATIVE_TG_BINARY": str(script)}
    env.pop("TG_DISABLE_NATIVE_TG", None)
    env["PYTHONPATH"] = str(Path(runtime_paths.__file__).parents[2])
    return env


@pytest.mark.parametrize(
    "arguments",
    [["doctor", "--fast"], ["doctor", "--fast", "--json"], ["doctor"], ["doctor", "--json"]],
)
def test_doctor_reports_a_refused_override_and_carries_on(
    tmp_path: Path, arguments: list[str]
) -> None:
    env = _override_env(tmp_path)

    run = subprocess.run(
        [sys.executable, "-m", "tensor_grep", *arguments],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        check=False,
    )

    assert run.returncode == 0, (run.returncode, run.stderr[-1500:])
    assert "Traceback" not in run.stderr, run.stderr[-1500:]
    if "--json" in arguments:
        assert "TG_NATIVE_TG_BINARY" in json.loads(run.stdout)["native_tg_binary_error"]
    else:
        assert "batch file" in run.stdout and "TG_NATIVE_TG_BINARY names" in run.stdout


@pytest.mark.parametrize("planted", ["tg.exe", "tg.bat"])
def test_the_gpu_probe_does_not_start_tg_from_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    here = tmp_path / "here"
    here.mkdir()
    (here / planted).write_text('@echo off\r\necho x>"%~dp0ran"\r\n', encoding="utf-8")
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    # This development machine sets it, which would hide the search of the current directory.
    monkeypatch.delenv("NoDefaultCurrentDirectoryInExePath", raising=False)
    monkeypatch.setattr(agent_capsule, "resolve_native_tg_binary", lambda: None)
    monkeypatch.chdir(here)

    evidence = agent_capsule._agent_gpu_evidence(
        "invoice", str(here), gpu_device_ids=[0], max_files=5, timeout_s=30
    )

    assert evidence["status"] == "failed", evidence
    assert "tg.exe" in evidence["reason"] and "PATH" in evidence["reason"], evidence
    assert not (here / "ran").exists()


def test_a_tg_on_path_that_links_to_a_batch_file_is_not_the_native_tg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bin").mkdir()
    (tmp_path / "tg.cmd").write_text("@echo off\r\n", encoding="utf-8")
    try:
        (tmp_path / "bin" / "tg.exe").symlink_to(tmp_path / "tg.cmd")
    except OSError:
        pytest.skip("creating a file link needs a privilege this account lacks")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))

    assert runtime_paths._path_binary_candidates("tg.exe") == []


def test_the_capabilities_summary_shows_a_refused_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "tg.cmd"
    script.write_text("@echo off\r\n", encoding="utf-8")
    monkeypatch.setenv("TG_NATIVE_TG_BINARY", str(script))
    runtime_paths.resolve_native_tg_binary.cache_clear()
    server = importlib.import_module("tensor_grep.cli.mcp_server")

    try:
        reply = json.loads(server.tg_mcp_capabilities(summary=True))
    finally:
        runtime_paths.resolve_native_tg_binary.cache_clear()

    assert "TG_NATIVE_TG_BINARY" in reply["native_tg_error"], reply
