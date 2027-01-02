"""An interrupted write is put back: through the PyPI entry point and in the policy rollback."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tensor_grep.cli import apply_policy, checkpoint_store, signal_cleanup
from tensor_grep.cli.apply_policy import ApplyPolicy, evaluate_apply_policy

SRC = Path(__file__).resolve().parents[2] / "src"
FILES = 12
# What ends a console program here and can be caught: Ctrl+Break on Windows.
ENDING = ["SIGINT", "SIGBREAK"] if sys.platform == "win32" else ["SIGINT", "SIGTERM", "SIGHUP"]


def _tree(root: Path, content: str) -> list[Path]:
    files = [root / f"f{number:02}.txt" for number in range(FILES)]
    for file in files:
        file.write_text(content, encoding="utf-8")
    return files


def _run_entry(script: Path, body: str, *argv: str) -> subprocess.CompletedProcess[str]:
    """A console script as pip writes one, with ``body`` run before it."""
    script.write_text(
        "import os, signal, sys\n"
        f"{textwrap.dedent(body)}\n"
        "from tensor_grep.cli.bootstrap import main_entry\n"
        "sys.exit(main_entry())\n",
        encoding="utf-8",
    )
    return subprocess.run(
        [sys.executable, str(script), *argv],
        env=dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1"),
        capture_output=True,
        text=True,
        timeout=120,
    )


# Signals itself while the third file is published, and twice more while the files go back.
_SIGNAL_DURING_UNDO = """
from tensor_grep.cli import checkpoint_store
publish = checkpoint_store.publish_restored_file
published = []
def publish_and_signal(*args, **kwargs):
    publish(*args, **kwargs)
    published.append(1)
    if len(published) == 3:
        signal.raise_signal(signal.NAME)
checkpoint_store.publish_restored_file = publish_and_signal
roll_back = checkpoint_store.rollback_overwrites
def signal_and_roll_back(*args, **kwargs):
    signal.raise_signal(signal.NAME)
    signal.raise_signal(signal.SIGINT)
    return roll_back(*args, **kwargs)
checkpoint_store.rollback_overwrites = signal_and_roll_back
"""


@pytest.mark.parametrize("name", ENDING)
def test_the_pypi_entry_puts_an_interrupted_undo_back(tmp_path: Path, name: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    files = _tree(root, "old\n")
    checkpoint = checkpoint_store.create_checkpoint(str(root))
    _tree(root, "new\n")

    done = _run_entry(
        tmp_path / "tg_script.py",
        _SIGNAL_DURING_UNDO.replace("NAME", name),
        "checkpoint",
        "undo",
        checkpoint.checkpoint_id,
        str(root),
    )

    assert {file.read_text(encoding="utf-8") for file in files} == {"new\n"}, done.stderr
    assert done.stderr.count("putting files back") == 1, done.stderr
    if sys.platform == "win32":
        assert done.returncode == 2
    else:
        assert done.returncode == -getattr(signal, name), done.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("argv", [["mcp"], ["lsp"], ["session", "serve"]])
def test_servers_keep_the_default_signal_actions(tmp_path: Path, argv: list[str]) -> None:
    probe = """
    import atexit
    from tensor_grep.cli import bootstrap
    def stop():
        print(signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)
        raise SystemExit(0)
    bootstrap._force_utf8_streams = stop
    """
    done = _run_entry(tmp_path / "tg_script.py", probe, *argv)
    assert done.stdout.strip() == "True", done.stderr


def _policy(root: Path) -> ApplyPolicy:
    return ApplyPolicy(
        version=1,
        lint_cmd="lint",
        test_cmd=None,
        on_failure="rollback",
        ruleset_scan=None,
        timeout=60,
        path=str(root / "policy.json"),
    )


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_an_interrupted_policy_check_rolls_the_apply_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], interruption: type[BaseException]
) -> None:
    files = _tree(tmp_path, "old\n")
    checkpoint = checkpoint_store.create_checkpoint(str(tmp_path))
    _tree(tmp_path, "new\n")
    payload = {
        "checkpoint": {"checkpoint_id": checkpoint.checkpoint_id},
        "edits": [{"file": str(file)} for file in files],
    }

    def interrupted(*_args: object) -> dict[str, object]:
        raise interruption

    with pytest.raises(interruption):
        evaluate_apply_policy(
            payload, _policy(tmp_path), path=str(tmp_path), run_command_fn=interrupted
        )

    assert {file.read_text(encoding="utf-8") for file in files} == {"old\n"}
    assert "restored 12 file(s)" in capsys.readouterr().err


def test_a_signal_during_the_rollback_of_a_failed_check_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _tree(tmp_path, "old\n")
    checkpoint = checkpoint_store.create_checkpoint(str(tmp_path))
    _tree(tmp_path, "new\n")
    payload = {
        "checkpoint": {"checkpoint_id": checkpoint.checkpoint_id},
        "edits": [{"file": str(file)} for file in files],
    }
    undo = apply_policy.undo_checkpoint

    def signalled_undo(*args: object, **kwargs: object) -> object:
        signal_cleanup._handle(signal.SIGINT, None)
        return undo(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(signal_cleanup, "_received", None)
    monkeypatch.setattr(apply_policy, "undo_checkpoint", signalled_undo)

    def failed(*_args: object) -> dict[str, object]:
        return {"passed": False, "detail": "no"}

    with pytest.raises(KeyboardInterrupt):
        evaluate_apply_policy(payload, _policy(tmp_path), path=str(tmp_path), run_command_fn=failed)

    assert {file.read_text(encoding="utf-8") for file in files} == {"old\n"}


@pytest.mark.parametrize("name", ENDING)
def test_a_signalled_checkpoint_create_removes_its_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _tree(tmp_path, "old\n")
    kept = checkpoint_store.create_checkpoint(str(tmp_path))
    storage = checkpoint_store._checkpoint_storage_dir(tmp_path)
    before = sorted(entry.name for entry in storage.iterdir())

    def interrupted(*_args: object, **_kwargs: object) -> None:
        signal_cleanup._handle(getattr(signal, name), None)

    monkeypatch.setattr(signal_cleanup, "_received", None)
    monkeypatch.setattr(checkpoint_store, "_write_checkpoint_metadata", interrupted)
    with pytest.raises(KeyboardInterrupt if name == "SIGINT" else SystemExit):
        checkpoint_store.create_checkpoint(str(tmp_path))

    assert sorted(entry.name for entry in storage.iterdir()) == before
    assert (storage / kept.checkpoint_id).is_dir()
