"""A failed policy check undoes this apply's own files, and nothing else."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy, checkpoint_store
from tensor_grep.cli.apply_policy import evaluate_apply_policy, load_apply_policy
from tensor_grep.cli.checkpoint_store import create_checkpoint
from tests.helpers.checkpoint_creation import requires_checkpoint_creation

FAILED = {"passed": False, "detail": "test failed", "exit_code": 7}


def _rollback_policy(folder: Path):
    path = folder / "apply-policy.json"
    path.write_text(
        json.dumps({
            "version": 1,
            "lint_cmd": None,
            "test_cmd": "test",
            "ruleset_scan": None,
            "on_failure": "rollback",
        }),
        encoding="utf-8",
    )
    return load_apply_policy(str(path))


def _applied(checkpoint: object, *files: Path) -> dict[str, object]:
    edits = [{"file": str(file)} for file in files]
    return {
        "version": 1,
        "checkpoint": checkpoint.__dict__,
        "plan": {"total_edits": len(edits), "edits": edits},
        "applied_edits": len(edits),
    }


def _project(tmp_path: Path) -> tuple[Path, Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    source = project / "a.py"
    source.write_bytes(b"foo(1)\r\n")
    notes = project / "notes.txt"
    notes.write_text("draft", encoding="utf-8")
    return project, source, notes


def _other_writer(project: Path, *also: Path):
    """A failing check, during which someone else writes in the same folder."""

    def run(*_args: object) -> dict[str, object]:
        (project / "notes.txt").write_text("new draft", encoding="utf-8")
        (project / "unrelated.txt").write_text("other writer", encoding="utf-8")
        for path in also:
            path.write_text("someone else's edit\n", encoding="utf-8")
        return dict(FAILED)

    return run


@requires_checkpoint_creation
def test_rollback_restores_the_rewritten_file_and_keeps_other_writers_work(
    tmp_path: Path,
) -> None:
    project, source, notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"bar(1)\r\n")

    payload, exit_code = evaluate_apply_policy(
        _applied(checkpoint, source),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=_other_writer(project),
    )

    assert exit_code == 1
    assert source.read_bytes() == b"foo(1)\r\n"
    assert notes.read_text(encoding="utf-8") == "new draft"
    assert (project / "unrelated.txt").read_text(encoding="utf-8") == "other writer"
    assert payload["rollback"]["performed"] is True
    assert payload["rollback"]["restored_files"] == 1
    assert payload["rollback"]["removed_paths"] == 0
    assert payload["policy_result"]["action_taken"] == "rollback"


@requires_checkpoint_creation
def test_rollback_with_no_applied_edit_touches_nothing(tmp_path: Path) -> None:
    project, source, notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))

    payload, exit_code = evaluate_apply_policy(
        _applied(checkpoint),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=_other_writer(project, source),
    )

    assert exit_code == 1
    assert source.read_text(encoding="utf-8") == "someone else's edit\n"
    assert notes.read_text(encoding="utf-8") == "new draft"
    assert (project / "unrelated.txt").exists()
    assert payload["rollback"]["restored_files"] == 0
    assert payload["rollback"]["removed_paths"] == 0


@requires_checkpoint_creation
def test_rollback_keeps_a_rewritten_file_that_someone_changed_again(tmp_path: Path) -> None:
    project, source, _notes = _project(tmp_path)
    other = project / "b.py"
    other.write_text("foo(2)\n", encoding="utf-8")
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"bar(1)\r\n")
    other.write_text("bar(2)\n", encoding="utf-8")

    payload, exit_code = evaluate_apply_policy(
        _applied(checkpoint, source, other),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=_other_writer(project, other),
    )

    assert exit_code == 1
    assert source.read_bytes() == b"foo(1)\r\n"
    assert other.read_text(encoding="utf-8") == "someone else's edit\n"
    assert payload["rollback"]["restored_files"] == 1
    assert payload["rollback"]["conflicts"] == [str(other)]
    assert payload["rollback"]["checkpoint_id"] == checkpoint.checkpoint_id
    assert payload["policy_result"]["action_taken"] == "rollback_incomplete"


@requires_checkpoint_creation
def test_rollback_of_a_single_file_at_a_git_root(tmp_path: Path) -> None:
    project, source, _notes = _project(tmp_path)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    checkpoint = create_checkpoint(str(source))
    source.write_bytes(b"bar(1)\r\n")

    payload, exit_code = evaluate_apply_policy(
        _applied(checkpoint, source),
        _rollback_policy(tmp_path),
        path=str(source),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert exit_code == 1
    assert source.read_bytes() == b"foo(1)\r\n"
    assert payload["rollback"]["performed"] is True
    assert payload["policy_result"]["action_taken"] == "rollback"


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@requires_checkpoint_creation
def test_rollback_keeps_a_save_made_right_after_the_apply(tmp_path: Path) -> None:
    project, source, _notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"an editor saved this\r\n")
    applied = _applied(checkpoint, source)
    applied["plan"]["edits"][0]["expected_file_sha256"] = _sha(b"bar(1)\r\n")

    payload, exit_code = evaluate_apply_policy(
        applied,
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert exit_code == 1
    assert source.read_bytes() == b"an editor saved this\r\n"
    assert payload["rollback"]["conflicts"] == [str(source)]
    assert payload["rollback"]["performed"] is False
    assert payload["policy_result"]["action_taken"] == "rollback_incomplete"


@requires_checkpoint_creation
def test_rollback_compares_again_after_the_checkpoint_is_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, source, _notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"bar(1)\r\n")
    stage = checkpoint_store.stage_snapshot_entry

    def stage_while_someone_saves(*args: object) -> object:
        source.write_bytes(b"saved during the undo\r\n")
        return stage(*args)

    monkeypatch.setattr(checkpoint_store, "stage_snapshot_entry", stage_while_someone_saves)

    payload, _exit_code = evaluate_apply_policy(
        _applied(checkpoint, source),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert source.read_bytes() == b"saved during the undo\r\n"
    assert payload["rollback"]["conflicts"] == [str(source)]


@requires_checkpoint_creation
def test_rollback_of_a_rewrite_that_changed_nothing_is_complete(tmp_path: Path) -> None:
    project, source, _notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))
    applied = _applied(checkpoint, source)
    unchanged = _sha(source.read_bytes())
    applied["plan"]["edits"][0].update(
        planned_file_sha256=unchanged, expected_file_sha256=unchanged
    )

    payload, _exit_code = evaluate_apply_policy(
        applied,
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert "conflicts" not in payload["rollback"]
    assert payload["policy_result"]["action_taken"] == "rollback"


@requires_checkpoint_creation
def test_rollback_that_cannot_run_names_the_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, source, _notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"bar(1)\r\n")

    def git_timed_out(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr(apply_policy, "undo_checkpoint", git_timed_out)

    payload, exit_code = evaluate_apply_policy(
        _applied(checkpoint, source),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert exit_code == 1
    assert payload["rollback"] == {
        "performed": False,
        "checkpoint_id": checkpoint.checkpoint_id,
        "error": "TimeoutExpired",
    }
    assert payload["policy_result"]["action_taken"] == "rollback_unavailable"


@requires_checkpoint_creation
def test_rollback_without_a_list_of_rewritten_files_claims_nothing(tmp_path: Path) -> None:
    project, source, _notes = _project(tmp_path)
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"bar(1)\r\n")

    payload, _exit_code = evaluate_apply_policy(
        {"checkpoint": checkpoint.__dict__, "plan": {"total_edits": 1}, "applied_edits": 0},
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert source.read_bytes() == b"bar(1)\r\n"
    assert payload["rollback"]["performed"] is False
    assert payload["policy_result"]["action_taken"] == "rollback_unavailable"


@requires_checkpoint_creation
def test_rollback_keeps_a_save_made_while_other_files_are_written_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project, source, _notes = _project(tmp_path)
    other = project / "b.py"
    other.write_bytes(b"foo(2)\r\n")
    checkpoint = create_checkpoint(str(project))
    source.write_bytes(b"bar(1)\r\n")
    other.write_bytes(b"bar(2)\r\n")
    publish = checkpoint_store.publish_restored_file
    saved: list[Path] = []

    def publish_while_someone_saves(root: Path, target: Path, *args: object, **kwargs: object):
        if not saved:
            saved.append(other if target.name == source.name else source)
            saved[0].write_bytes(b"saved during the write-back\r\n")
        return publish(root, target, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", publish_while_someone_saves)

    payload, _exit_code = evaluate_apply_policy(
        _applied(checkpoint, source, other),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert saved[0].read_bytes() == b"saved during the write-back\r\n"
    assert payload["rollback"]["conflicts"] == [str(saved[0])]
    assert payload["rollback"]["restored_files"] == 1
    assert payload["policy_result"]["action_taken"] == "rollback_incomplete"


def _git_project_with_ignored_file(tmp_path: Path) -> tuple[Path, Path]:
    project, _source, _notes = _project(tmp_path)
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    ignored = project / "ignored.py"
    ignored.write_bytes(b"foo(3)\r\n")
    return project, ignored


@requires_checkpoint_creation
def test_rollback_reports_a_rewritten_file_the_checkpoint_does_not_hold(tmp_path: Path) -> None:
    project, ignored = _git_project_with_ignored_file(tmp_path)
    checkpoint = create_checkpoint(str(project))
    ignored.write_bytes(b"bar(3)\r\n")

    payload, _exit_code = evaluate_apply_policy(
        _applied(checkpoint, ignored),
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert ignored.read_bytes() == b"bar(3)\r\n"
    assert payload["rollback"]["conflicts"] == [str(ignored)]
    assert payload["rollback"]["performed"] is False
    assert payload["policy_result"]["action_taken"] == "rollback_incomplete"


@requires_checkpoint_creation
def test_rollback_ignores_an_unchanged_file_the_checkpoint_does_not_hold(tmp_path: Path) -> None:
    project, ignored = _git_project_with_ignored_file(tmp_path)
    checkpoint = create_checkpoint(str(project))
    applied = _applied(checkpoint, ignored)
    unchanged = _sha(ignored.read_bytes())
    applied["plan"]["edits"][0].update(
        planned_file_sha256=unchanged, expected_file_sha256=unchanged
    )

    payload, _exit_code = evaluate_apply_policy(
        applied,
        _rollback_policy(tmp_path),
        path=str(project),
        run_command_fn=lambda *_args: dict(FAILED),
    )

    assert "conflicts" not in payload["rollback"]
    assert payload["policy_result"]["action_taken"] == "rollback"
