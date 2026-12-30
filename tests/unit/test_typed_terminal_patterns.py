"""`tg search -f -` typed at a terminal has no time limit; piped input keeps it."""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tensor_grep.cli import subprocess_policy


@pytest.mark.parametrize(
    ("args", "terminal", "unlimited"),
    [
        (["-f", "-", "."], True, True),
        (["-f-"], True, True),
        (["-if", "-"], True, True),
        (["-if=-"], True, True),
        (["--file=-"], True, True),
        (["--file", "-"], True, True),
        (["needle", "-"], True, True),
        (["-f", "-", "."], False, False),
        (["needle", "-"], False, False),
        (["needle", "."], True, False),
        (["-f", "patterns.txt"], True, False),
    ],
)
def test_rg_time_limit(
    monkeypatch: pytest.MonkeyPatch, args: list[str], terminal: bool, unlimited: bool
) -> None:
    monkeypatch.delenv("TG_SIDECAR_TIMEOUT_MS", raising=False)
    monkeypatch.setenv("TG_RG_TIMEOUT_SECONDS", "7")
    monkeypatch.setattr(sys, "argv", ["tg", "search", *args])
    monkeypatch.setattr(subprocess_policy, "_stdin_is_terminal", lambda: terminal)

    limit = subprocess_policy.configured_ripgrep_timeout_seconds()

    assert limit == (2_000_000.0 if unlimited else 7.0)


def _child_keeps_limit(setup: str = "", **popen_args: object) -> bool:
    """Ask a real child process, with its real standard input, which limit `-e -` gets."""
    code = (
        f"import os, sys; {setup}"
        "from tensor_grep.cli import subprocess_policy as policy; "
        "sys.argv = ['tg', 'search', '-e', '-']; "
        "sys.exit(10 if policy.configured_ripgrep_timeout_seconds() == 1.0 else 11)"
    )
    env = dict(os.environ, TG_RG_TIMEOUT_SECONDS="1")
    env["PYTHONPATH"] = str(Path(subprocess_policy.__file__).parents[2])
    env.pop("TG_SIDECAR_TIMEOUT_MS", None)
    proc = subprocess.run([sys.executable, "-c", code], env=env, timeout=60, **popen_args)
    assert proc.returncode in (10, 11), proc.returncode
    return proc.returncode == 10


def test_null_stdin_keeps_the_limit() -> None:
    assert _child_keeps_limit(stdin=subprocess.DEVNULL)


def test_closed_stdin_keeps_the_limit() -> None:
    assert _child_keeps_limit("os.close(0); ", stdin=subprocess.DEVNULL)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console")
def test_console_stdin_is_a_terminal() -> None:
    hidden = subprocess.STARTUPINFO()
    hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    hidden.wShowWindow = subprocess.SW_HIDE

    assert not _child_keeps_limit(startupinfo=hidden, creationflags=subprocess.CREATE_NEW_CONSOLE)


def _type_at_terminal(tmp_path: Path, args: list[str], keys: bytes) -> tuple[int, str]:
    """Run tg on a new controlling terminal, wait past the limit, then type `keys`."""
    import fcntl
    import termios

    corpus = tmp_path / "corpus.txt"
    corpus.write_text("haystack needle here\n", encoding="utf-8")
    master, slave = os.openpty()
    env = dict(os.environ, TG_RG_TIMEOUT_SECONDS="1", TG_PASSTHROUGH_TIMEOUT_MS="1000")
    env.pop("TG_SIDECAR_TIMEOUT_MS", None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "tensor_grep", "search", *args, str(corpus)],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        start_new_session=True,
        preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
    )
    os.close(slave)
    output = bytearray()

    def drain() -> None:
        try:
            while chunk := os.read(master, 4096):
                output.extend(chunk)
        except OSError:  # Linux reports the last close of the terminal as EIO
            pass

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    try:
        time.sleep(4)
        assert proc.poll() is None, output.decode(errors="replace")
        os.write(master, keys)
        code = proc.wait(timeout=20)
        # The terminal closes only when every process tg started is gone.
        reader.join(timeout=10)
        assert not reader.is_alive(), "a child outlived tg"
        return code, output.decode(errors="replace")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)
            proc.wait()
        reader.join(timeout=5)
        os.close(master)


posix_rg = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("rg") is None, reason="needs a pty and rg"
)


@posix_rg
@pytest.mark.parametrize("args", [["-f", "-"], ["--file=-"], ["-if-"]])
def test_typed_patterns_are_waited_for(tmp_path: Path, args: list[str]) -> None:
    code, output = _type_at_terminal(tmp_path, args, b"needle\n\x04")

    assert code == 0, output
    assert "needle here" in output


@posix_rg
def test_ctrl_c_ends_everything(tmp_path: Path) -> None:
    code, output = _type_at_terminal(tmp_path, ["-f", "-"], b"\x03")

    assert code != 0, output
    assert "needle here" not in output
