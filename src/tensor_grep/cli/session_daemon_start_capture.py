"""Private stderr capture and subprocess spawning for the session daemon."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

_DAEMON_MODULE = "tensor_grep.cli.session_daemon"
_TRUSTED_MODULE_RUNNER = (
    "import importlib,sys; "
    "trusted_root=sys.argv.pop(1); "
    "sys.path.insert(0,trusted_root); "
    f"sys.argv[0]={_DAEMON_MODULE!r}; "
    f"raise SystemExit(importlib.import_module({_DAEMON_MODULE!r}).main())"
)


def _is_windows() -> bool:
    return os.name == "nt"


def _trusted_daemon_argv(root: Path) -> list[str]:
    """Launch the packaged daemon without importing from the caller's repository or PYTHONPATH."""
    # `session_daemon_start_capture.py` lives at <import-root>/tensor_grep/cli/.  Passing the
    # already-imported module's physical import root lets source/editable and wheel installs share
    # one isolated launch shape.  The fixed runner inserts only that trusted root after `-I` has
    # removed cwd, user-site and PYTHON* influence.
    import_root = Path(__file__).resolve().parents[2]
    return [
        sys.executable,
        "-I",
        "-X",
        "utf8",
        "-c",
        _TRUSTED_MODULE_RUNNER,
        str(import_root),
        "--root",
        str(root),
    ]


def spawn_daemon_subprocess(
    root: Path,
    sessions_dir: Path,
    remove_metadata: Callable[[Path], None],
) -> tuple[int, Path]:
    """Spawn a daemon with an exclusive, uniquely named stderr capture file."""
    # Task #143a-a: unconditional (force) removal is intentional and safe here -- every caller
    # holds the daemon-start lock for `root` (excluding any concurrent spawn), so nothing else can
    # be publishing fresh metadata for this root while we hold it, and we are about to Popen a
    # brand-new instance that will publish its OWN metadata momentarily. There is no prior "self"
    # identity to compare against yet, unlike the guarded callers in stop_session_daemon and
    # run_session_daemon_server's shutdown path below.
    remove_metadata(root)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    from tensor_grep.cli.git_exclude_hygiene import ensure_git_info_exclude

    ensure_git_info_exclude(root)
    env = os.environ.copy()
    # `-I` ignores these, and removing them keeps the child contract explicit for alternate
    # interpreters and diagnostics.  Other daemon configuration remains inherited.
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    spawn_cwd = root if root.is_dir() else root.parent
    # audit I7: detach the daemon from the launching process group/console so it is not
    # killed by signals delivered to the parent and survives the CLI invocation.
    breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0) if _is_windows() else 0
    base_creationflags = 0
    if _is_windows():
        base_creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    candidate_flags = (
        [base_creationflags | breakaway_flag, base_creationflags]
        if breakaway_flag
        else [base_creationflags]
    )
    capture_path = sessions_dir / f"daemon-start.{uuid4().hex}.stderr"
    # O_EXCL rejects a planted symlink or junction at this unique name; the fd is never
    # re-opened by path after creation.
    capture_flags = (
        os.O_RDWR
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_TEMPORARY", 0)
    )
    capture_fd = os.open(capture_path, capture_flags, 0o600)
    try:
        for index, creationflags in enumerate(candidate_flags):
            try:
                subprocess.Popen(
                    _trusted_daemon_argv(root),
                    stdout=subprocess.DEVNULL,
                    stderr=capture_fd,
                    stdin=subprocess.DEVNULL,
                    creationflags=creationflags,
                    start_new_session=not _is_windows(),
                    cwd=str(spawn_cwd),
                    env=env,
                )
                break
            except OSError as exc:
                if (
                    index + 1 < len(candidate_flags)
                    and getattr(exc, "winerror", None) == 5
                    and env.get("TG_WIN_JOB_NO_BREAKAWAY") != "1"
                ):
                    continue
                raise
    except BaseException:
        os.close(capture_fd)
        capture_path.unlink(missing_ok=True)
        raise
    return capture_fd, capture_path


def read_daemon_start_capture(capture_fd: int) -> bytes:
    capture_size = os.fstat(capture_fd).st_size
    os.lseek(capture_fd, max(0, capture_size - 4096), os.SEEK_SET)
    return os.read(capture_fd, 4096)


def cleanup_daemon_start_capture(capture_fd: int, capture_path: Path) -> None:
    with suppress(OSError):
        os.close(capture_fd)
    with suppress(OSError):
        capture_path.unlink(missing_ok=True)
