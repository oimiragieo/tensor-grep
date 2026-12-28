"""Policy commands leave no process behind and report failed cleanup honestly.

Real processes; they only ever write inside ``tmp_path`` and all end by themselves or are killed.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy, process_containment
from tensor_grep.cli.checkpoint_store import create_checkpoint

_TIMEOUT = 6  # two Python startups have to fit in
_GRANDCHILD_DELAY = 12
# Runner cleanup (at most 2s) plus process startup on a loaded runner.
_MARGIN = 3.5

_GRANDCHILD = """
import pathlib, sys, time
pathlib.Path(sys.argv[1]).write_text("started")
time.sleep(float(sys.argv[3]))
pathlib.Path(sys.argv[2]).write_text("late grandchild write")
"""

_CHILD = """
import subprocess, sys, time
subprocess.Popen([sys.executable, *sys.argv[1:]])
time.sleep(60)
"""


def _command(*args: object) -> str:
    argv = [str(arg) for arg in args]
    if sys.platform == "win32":
        return subprocess.list2cmdline(argv)
    return " ".join(shlex.quote(arg) for arg in argv)


def _policy(tmp_path: Path, command: str, **fields: object) -> Path:
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": None,
            "test_cmd": command,
            "ruleset_scan": None,
            "on_failure": "fail",
            **fields,
        }),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("on_failure", ["fail", "rollback"])
def test_timeout_stops_the_grandchild_before_result_and_rollback(
    tmp_path: Path, on_failure: str
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "a.py"
    target.write_text("original\n", encoding="utf-8")
    checkpoint = create_checkpoint(str(repo))
    target.write_text("edited\n", encoding="utf-8")

    (tmp_path / "child.py").write_text(_CHILD, encoding="utf-8")
    (tmp_path / "grandchild.py").write_text(_GRANDCHILD, encoding="utf-8")
    started = tmp_path / "started"
    marker = target if on_failure == "rollback" else tmp_path / "marker"
    command = _command(
        sys.executable,
        tmp_path / "child.py",
        tmp_path / "grandchild.py",
        started,
        marker,
        _GRANDCHILD_DELAY,
    )
    policy = apply_policy.load_apply_policy(
        str(_policy(tmp_path, command, on_failure=on_failure, timeout=_TIMEOUT))
    )

    before = time.monotonic()
    payload, exit_code = apply_policy.evaluate_apply_policy(
        {
            "checkpoint": {"checkpoint_id": checkpoint.checkpoint_id, "root": str(repo)},
            "edits": [{"file": str(target)}],
        },
        policy,
        path=str(repo),
    )
    elapsed = time.monotonic() - before
    assert started.exists(), "positive control: the grandchild never started"
    time.sleep(max(0.0, started.stat().st_mtime + _GRANDCHILD_DELAY + 1 - time.time()))

    if on_failure == "rollback":
        assert payload["policy_result"]["action_taken"] == "rollback"
        assert target.read_text(encoding="utf-8") == "original\n"
    else:
        assert not marker.exists(), "the grandchild wrote after tg reported the timeout"
    assert exit_code == 1
    assert payload["test_result"]["timed_out"] is True
    assert payload["test_result"]["detail"] == f"Command timed out after {_TIMEOUT}s."
    # The command gets the whole configured time, and not much more.
    assert _TIMEOUT - 0.1 <= elapsed <= _TIMEOUT + _MARGIN


@pytest.mark.parametrize("timeout", [86_401, 10**10])
def test_policy_timeout_is_capped_at_load(tmp_path: Path, timeout: int) -> None:
    with pytest.raises(apply_policy.PolicyValidationError) as excinfo:
        apply_policy.load_apply_policy(str(_policy(tmp_path, "tool", timeout=timeout)))

    assert excinfo.value.details == [{"field": "timeout", "message": "must be at most 86400"}]


@pytest.mark.parametrize("placeholder", ["", "{file}"])
def test_unverified_teardown_is_structured_on_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, placeholder: str
) -> None:
    monkeypatch.setattr(
        process_containment.Containment, "survivors", lambda self, deadline: ["still alive"]
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    command = f"{_command(sys.executable, '-c', 'pass')} {placeholder}"
    policy = apply_policy.load_apply_policy(str(_policy(tmp_path, command)))

    payload, _exit_code = apply_policy.evaluate_apply_policy(
        {"edits": [{"file": str(repo / "a.py")}]}, policy, path=str(repo)
    )

    [check] = payload["policy_result"]["checks"]
    assert check["passed"] is False
    assert check["cleanup_verified"] is False
    assert payload["test_result"]["cleanup_verified"] is False
    if not placeholder:  # a per-file summary only counts the failures
        assert "process tree cleanup failed: still alive" in payload["test_result"]["detail"]


def test_kill_error_does_not_fail_a_command_whose_tree_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_kill = process_containment.Containment.kill
    monkeypatch.setattr(
        process_containment.Containment, "kill", lambda self: [*real_kill(self), "killpg failed"]
    )

    completed = process_containment.run_contained_command(
        [sys.executable, "-c", "pass"], timeout=30
    )

    assert completed.returncode == 0


def test_error_after_launch_is_not_a_failure_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_teardown = process_containment.teardown_provider

    def fail_start(self: object) -> None:
        raise OSError("drain refused")

    def teardown(*args: object, **kwargs: object) -> list[str]:
        return [*real_teardown(*args, **kwargs), "still alive"]  # type: ignore[arg-type]

    monkeypatch.setattr(process_containment._BoundedCommandOutput, "start", fail_start)
    monkeypatch.setattr(process_containment, "teardown_provider", teardown)

    result = apply_policy._run_policy_command(
        "test", _command(sys.executable, "-c", "pass"), tmp_path, timeout=30
    )

    assert result["passed"] is False
    assert "failed to start" not in str(result["detail"])
    assert "failed after launch: drain refused" in str(result["detail"])
    assert "still alive" in str(result["detail"])
    assert result["cleanup_verified"] is False


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs Linux /proc")
def test_finished_but_uncollected_child_is_not_a_survivor() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    try:
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)  # exited, still a zombie
        containment = process_containment.Containment(
            process_containment.LEVEL_PROCESS_GROUP, degraded=False, pid=child.pid
        )

        assert containment.survivors(time.monotonic() + 0.5) == []
    finally:
        child.wait(timeout=10)


@pytest.mark.skipif(not os.path.isdir("/proc/self"), reason="needs Linux /proc")
def test_running_member_beside_a_finished_one_is_a_survivor() -> None:
    leader = subprocess.Popen([sys.executable, "-c", "pass"], process_group=0)
    member = None
    try:
        member = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], process_group=leader.pid
        )
        os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)  # exited, still a zombie
        containment = process_containment.Containment(
            process_containment.LEVEL_PROCESS_GROUP, degraded=False, pid=leader.pid
        )

        assert containment.survivors(time.monotonic() + 0.2) != []
    finally:
        if member is not None:
            member.kill()
            member.wait(timeout=10)
        leader.wait(timeout=10)


def test_argument_the_system_cannot_take_is_a_failed_check(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    command = _command(sys.executable, "-c", "pass") + " a\ud800b"
    if sys.platform != "win32":
        command += "\0"
    policy = apply_policy.load_apply_policy(str(_policy(tmp_path, command)))

    payload, exit_code = apply_policy.evaluate_apply_policy({"edits": []}, policy, path=str(repo))

    if sys.platform == "win32":  # Windows takes any UTF-16 unit, so the command simply runs
        assert exit_code == 0
    else:
        assert exit_code == 1
        assert payload["test_result"]["passed"] is False


def test_output_newlines_are_normalized_as_before(tmp_path: Path) -> None:
    """Guards existing behaviour: the runner returns bytes, not universal-newline text."""
    script = tmp_path / "emit.py"
    script.write_text(
        "import sys\nsys.stderr.buffer.write(b'a\\r\\nb\\rc\\xff')\nsys.exit(3)\n",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    repo.mkdir()

    result = apply_policy._run_policy_command(
        "test", _command(sys.executable, script), repo, timeout=30
    )

    assert result["exit_code"] == 3
    assert result["detail"] == "a\nb\nc\ufffd"
