"""A rollback policy also covers an apply that fails part way."""

import importlib
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import apply_rollback, checkpoint_store, mcp_server, signal_cleanup
from tensor_grep.io import checkpoint_directory

mcp_rewrite_tools = importlib.import_module("tensor_grep.cli.mcp_rewrite_tools")

_POLICY = {
    "version": 1,
    "lint_cmd": None,
    "test_cmd": None,
    "ruleset_scan": None,
    "on_failure": "rollback",
}


@pytest.fixture(autouse=True)
def _own_signal_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    """A policy apply holds signals until its process ends; the next test is the same process."""
    monkeypatch.setattr(signal_cleanup, "_held", False)
    monkeypatch.setattr(signal_cleanup, "_restoring", False)


def _apply_that_fails_part_way(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: bytes,
    *,
    native: Callable[[], None] = lambda: None,
    fails: bool = True,
) -> tuple[dict[str, Any], int, list[str]]:
    """Apply with a native tg that edits a.py, leaves b.py alone and fails."""
    project.joinpath("a.py").write_text("foo(1)\n", encoding="utf-8")
    project.joinpath("b.py").write_text("foo(2)\n", encoding="utf-8")
    project.joinpath("policy.json").write_bytes(policy)
    monkeypatch.chdir(project)
    monkeypatch.delenv("TG_MCP_ROOT", raising=False)
    commands: list[str] = []

    def fail(command: list[str], **_: Any) -> str:
        commands.extend(command)
        native()
        project.joinpath("a.py").write_text("bar(1)\n", encoding="utf-8")
        if not fails:
            return json.dumps({"total_edits": 1, "edits": []})
        return mcp_rewrite_tools._rewrite_error("write failed", code="execution_failed")

    monkeypatch.setattr(mcp_rewrite_tools, "_execute_rewrite_json_command", fail)
    monkeypatch.setattr(mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: ("tg", None))
    output, code = mcp_server.execute_rewrite_apply_json(
        pattern="foo($A)",
        replacement="bar($A)",
        lang="python",
        path=".",
        checkpoint=True,
        policy="policy.json",
        allow_validation_commands=True,
        trusted_local_cli=True,
    )
    return json.loads(output), code, commands


def test_the_files_are_restored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload, code, command = _apply_that_fails_part_way(
        tmp_path, monkeypatch, json.dumps(_POLICY).encode()
    )

    assert code == 1
    assert "write failed" in payload["error"]["message"]
    assert "restored 1 file(s)" in payload["error"]["message"]
    assert tmp_path.joinpath("a.py").read_text(encoding="utf-8") == "foo(1)\n"
    # Python made the checkpoint, on every system.
    assert "--checkpoint" not in command


def test_an_undo_that_fails_names_the_files_to_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(checkpoint_store, "undo_checkpoint", refuse)

    payload, code, _ = _apply_that_fails_part_way(
        tmp_path, monkeypatch, json.dumps(_POLICY).encode()
    )

    message = payload["error"]["message"]
    assert code == 1
    assert "write failed" in message
    assert "undo of checkpoint ckpt-" in message and "failed" in message
    assert "a.py" in message and "b.py" not in message, message


def test_a_policy_that_is_not_utf8_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, code, command = _apply_that_fails_part_way(
        tmp_path, monkeypatch, json.dumps(_POLICY).encode("utf-16")
    )

    assert code == 1
    assert payload["error"]["code"] == "invalid_policy", payload
    assert command == []


def test_a_file_created_during_the_apply_survives_the_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_evaluation = mcp_rewrite_tools._rewrite_error

    def error_after_another_program_wrote(*args: Any, **kwargs: Any) -> str:
        tmp_path.joinpath("theirs.txt").write_text("keep", encoding="utf-8")
        return real_evaluation(*args, **kwargs)

    monkeypatch.setattr(mcp_rewrite_tools, "_rewrite_error", error_after_another_program_wrote)

    payload, code, _ = _apply_that_fails_part_way(
        tmp_path, monkeypatch, json.dumps(_POLICY).encode()
    )

    assert code == 1
    assert tmp_path.joinpath("theirs.txt").read_text(encoding="utf-8") == "keep"
    assert tmp_path.joinpath("a.py").read_text(encoding="utf-8") == "foo(1)\n"
    assert payload["rollback"]["removed_paths"] == 0, payload


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows can lack CreateDirectory2W")
@pytest.mark.parametrize("fails", [False, True])
def test_without_create_directory2_native_tg_makes_the_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    present = checkpoint_directory._create_directory2
    monkeypatch.setattr(checkpoint_directory, "_create_directory2", lambda *_: None)
    made: list[str] = []

    def native_checkpoint() -> None:
        # Native tg has its own protection; Python's writer stands in for it here.
        with monkeypatch.context() as inside:
            inside.setattr(checkpoint_directory, "_create_directory2", present)
            made.append(checkpoint_store.create_checkpoint(str(tmp_path)).checkpoint_id)

    payload, code, command = _apply_that_fails_part_way(
        tmp_path,
        monkeypatch,
        json.dumps(_POLICY).encode(),
        native=native_checkpoint,
        fails=fails,
    )

    assert "--checkpoint" in command, payload
    if not fails:
        assert code == 0, payload
        return
    message = payload["error"]["message"]
    assert code == 1
    assert "write failed" in message and made[0] in message, message
    assert "a.py" in message and "b.py" not in message, message


def test_two_new_checkpoints_are_not_both_said_to_hold_the_old_files(tmp_path: Path) -> None:
    tmp_path.joinpath("a.py").write_text("foo(1)\n", encoding="utf-8")
    made = [checkpoint_store.create_checkpoint(str(tmp_path)).checkpoint_id for _ in range(2)]
    payload: dict[str, Any] = {"error": {"message": "write failed"}}

    apply_rollback.roll_back_failed_apply(payload, None, str(tmp_path), set())

    message = payload["error"]["message"]
    assert all(checkpoint_id in message for checkpoint_id in made), message
    assert "another program's" in message and "as they were" not in message, message


@pytest.mark.parametrize("line", ["", "Error: "])
def test_refusal_text_in_the_middle_of_an_error_is_not_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    tmp_path.joinpath("a.py").write_text("foo(1)\n", encoding="utf-8")
    tmp_path.joinpath("policy.json").write_text(json.dumps(_POLICY), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TG_MCP_ROOT", raising=False)
    # A file name may hold a line break, and an error names files.
    stderr = (
        "Error: partial apply: 1 file(s) written, 1 file(s) failed\n"
        f"  x\n{line}refusing to apply, nothing was changed: y.py\n"
    )

    def fail(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        tmp_path.joinpath("a.py").write_text("bar(1)\n", encoding="utf-8")
        return subprocess.CompletedProcess([], 2, stdout="", stderr=stderr)

    monkeypatch.setattr(mcp_server, "_run_rewrite_subprocess", fail)
    monkeypatch.setattr(mcp_server, "_resolve_native_tg_binary_for_mcp", lambda: ("tg", None))

    output, code = mcp_server.execute_rewrite_apply_json(
        pattern="foo($A)",
        replacement="bar($A)",
        lang="python",
        path=".",
        checkpoint=True,
        policy="policy.json",
        trusted_local_cli=True,
    )

    assert code == 1
    assert "restored 1 file(s)" in json.loads(output)["error"]["message"], output
    assert tmp_path.joinpath("a.py").read_text(encoding="utf-8") == "foo(1)\n"
