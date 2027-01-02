"""A Ctrl+C at a chosen point of an undo leaves no mixed state, stray file or hidden error."""

from __future__ import annotations

import _thread
import os
import signal
import sys
from collections import deque
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

from tensor_grep.cli import checkpoint_store, checkpoint_undo_io, signal_cleanup

SNAPSHOT = {"a.txt": b"snapshot-a\n", "b.txt": b"snapshot-b\n", "gone/c.txt": b"snapshot-c\n"}
WORKING = {"a.txt": b"working-a\n", "b.txt": b"working-b\n", "extra.txt": b"working-x\n"}
windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows handle calls")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX directory descriptors")


@pytest.fixture(autouse=True)
def ctrl_c_as_the_undo_command_takes_it(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(signal_cleanup, "_received", None)
    monkeypatch.setattr(signal_cleanup, "_restoring", True)
    monkeypatch.setattr(signal_cleanup, "_held", False)
    before = signal.signal(signal.SIGINT, signal_cleanup._handle)
    try:
        yield
    finally:
        sys.setprofile(None)
        sys.settrace(None)
        signal.signal(signal.SIGINT, before)


def _project(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "project"
    (root / "gone").mkdir(parents=True)
    for name, data in SNAPSHOT.items():
        (root / name).write_bytes(data)
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    (root / "gone/c.txt").unlink()
    (root / "gone").rmdir()
    for name, data in WORKING.items():
        (root / name).write_bytes(data)
    return root, checkpoint_id


def _left(root: Path) -> dict[str, bytes | None]:
    """Everything in the project but tg's own folder; a folder reads as ``None``."""
    return {
        path.relative_to(root).as_posix(): None if path.is_dir() else path.read_bytes()
        for path in root.rglob("*")
        if path.relative_to(root).parts[0] != ".tensor-grep"
    }


def _ctrl_c_when(reached: Callable[[FrameType, str, Any], bool]) -> list[bool]:
    """Send one real SIGINT at the first interpreter event that ``reached`` accepts."""
    sent: list[bool] = []

    def profile(frame: FrameType, event: str, arg: Any) -> None:
        if not sent and reached(frame, event, arg):
            sent.append(True)
            signal.raise_signal(signal.SIGINT)

    def trace(frame: FrameType, event: str, arg: Any) -> Any:
        profile(frame, event, arg)
        return trace

    sys.setprofile(profile)
    sys.settrace(trace)
    return sent


def _after_call(function: str, called: str) -> Callable[[FrameType, str, Any], bool]:
    return lambda frame, event, arg: (
        event == "c_return" and frame.f_code.co_name == function and arg.__name__ == called
    )


def _temporary_opened_in(root: Path) -> Callable[[FrameType, str, Any], bool]:
    function, kind = (
        ("open_temporary", "return") if os.name == "nt" else ("publish_confined", "c_return")
    )

    def reached(frame: FrameType, event: str, arg: Any) -> bool:
        if event != kind or frame.f_code.co_name != function:
            return False
        if os.name != "nt" and arg.__name__ != "open":
            return False
        return Path(frame.f_locals["path"]).parent == root  # not one of the saved copies

    return reached


def _handle_opened_for_removal(frame: FrameType, event: str, arg: Any) -> bool:
    return event == "line" and frame.f_code.co_name == "unlink_open" and "handle" in frame.f_locals


def _folder_made(frame: FrameType, event: str, arg: Any) -> bool:
    return (
        event == "return"
        and frame.f_code.co_name == "mkdir"
        and frame.f_locals["self"].name == "gone"
        and frame.f_back is not None
        and frame.f_back.f_code.co_name == "make_parents"
    )


@pytest.mark.parametrize(
    "point",
    [
        "temporary-opened",
        "folder-made",
        pytest.param("removal-opened", marks=windows_only),
        pytest.param("removal-renamed", marks=posix_only),
    ],
)
def test_ctrl_c_inside_one_file_operation_puts_everything_back(tmp_path: Path, point: str) -> None:
    root, checkpoint_id = _project(tmp_path)
    reached = {
        "temporary-opened": _temporary_opened_in(root),
        "folder-made": _folder_made,
        "removal-opened": _handle_opened_for_removal,
        "removal-renamed": _after_call("_unlink_expected_file_at", "rename"),
    }[point]
    sent = _ctrl_c_when(reached)

    with pytest.raises(KeyboardInterrupt):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert sent, "the chosen point was not reached"
    assert _left(root) == WORKING


def test_ctrl_c_does_not_hide_an_incomplete_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkpoint_id = _project(tmp_path)

    def failing(name: str, publish: Callable[..., None]) -> Callable[..., None]:
        def wrapper(root_arg: Path, path: Path, *args: Any, **kwargs: Any) -> None:
            if path.name == name:
                raise OSError("controlled failure")
            publish(root_arg, path, *args, **kwargs)

        return wrapper

    # The undo fails at b.txt, and a.txt, already written, cannot be put back.
    monkeypatch.setattr(
        checkpoint_store,
        "publish_restored_file",
        failing("b.txt", checkpoint_store.publish_restored_file),
    )
    monkeypatch.setattr(
        checkpoint_undo_io,
        "publish_restored_file",
        failing("a.txt", checkpoint_undo_io.publish_restored_file),
    )
    save = checkpoint_store.save_unrestored

    def ctrl_c_then_save(*args: Any) -> str:
        signal.raise_signal(signal.SIGINT)
        return save(*args)

    monkeypatch.setattr(checkpoint_store, "save_unrestored", ctrl_c_then_save)

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="was saved as"):
        try:
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
        except KeyboardInterrupt:  # would end the whole test run
            pytest.fail("the interruption replaced the incomplete-rollback error")

    assert signal_cleanup.signalled()
    assert signal_cleanup._held is False, "the hold must end with the undo"


def _fail_with_ctrl_c_pending(missing: Path) -> None:
    """A system call that fails while a Ctrl+C arrives: Python runs the handler only at its next
    call. Both happen inside one C call, as ``raise_signal`` would run the handler at once.
    """
    calls = [partial(_thread.interrupt_main, signal.SIGINT), partial(os.stat, str(missing))]
    deque(map(partial.__call__, calls), maxlen=0)


def test_ctrl_c_during_a_failing_call_still_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkpoint_id = _project(tmp_path)
    identity = checkpoint_store.dir_identity
    checked: list[Path] = []

    def fail_for_the_second_file(folder: Path) -> tuple[int, int]:
        checked.append(folder)
        if len(checked) == 2:  # a.txt and extra.txt are changed by now
            _fail_with_ctrl_c_pending(root / "missing")
        return identity(folder)

    monkeypatch.setattr(checkpoint_store, "dir_identity", fail_for_the_second_file)

    try:
        with pytest.raises(FileNotFoundError):
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    except KeyboardInterrupt:  # would end the whole test run
        pytest.fail("the interruption replaced the error")

    assert signal_cleanup.signalled()
    assert _left(root) == WORKING


def test_ctrl_c_after_the_last_file_still_removes_the_emptied_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkpoint_id = _project(tmp_path)
    (root / "added").mkdir()
    (root / "added/new.txt").write_bytes(b"added\n")
    prune = checkpoint_store.prune_emptied_folders

    def ctrl_c_then_prune(*args: Any) -> None:
        signal.raise_signal(signal.SIGINT)
        prune(*args)

    monkeypatch.setattr(checkpoint_store, "prune_emptied_folders", ctrl_c_then_prune)

    try:
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    except KeyboardInterrupt:  # would end the whole test run
        pytest.fail("the undo was complete and stayed unfinished")

    assert signal_cleanup.signalled()
    assert _left(root) == {**SNAPSHOT, "gone": None}
