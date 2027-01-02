import os
import stat
from collections.abc import Iterable
from pathlib import Path

from tensor_grep.io.trusted_paths import (
    _distrusted_directories,
    _unconfinable_reason,
    printable,
    shadow_executable_refusal,
)

_reported: set[str] = set()  # a skipped program is mentioned once per run

# What cmd.exe or a batch file does not pass on unchanged as part of one argument.
_CMD_SPECIAL = frozenset('&|<>^%!"\r\n;,=')


def is_batch_file(program: str) -> bool:
    """Whether Windows would run ``program`` through cmd.exe, by its name or a link's target."""
    return os.name == "nt" and any(
        name.lower().rstrip(". ").endswith((".cmd", ".bat"))
        for name in (program, os.path.realpath(program))
    )


def batch_argument_refusal(program: str, values: Iterable[tuple[str, str]]) -> str | None:
    """Why the inserted ``values``, each ``(role, text)``, must not reach ``program``, or None.

    A batch file runs through cmd.exe, which reads its arguments again as command text. Only
    what tg inserts is checked, never what the user wrote."""
    if os.name != "nt":
        return None
    shells = {"cmd", "cmd.exe"}
    target = Path(os.path.realpath(program)).name.lower().rstrip(". ")
    given = Path(program).name.lower().rstrip(". ")
    if not (is_batch_file(program) or shells & {given, target}):
        return None
    for role, text in values:
        if _CMD_SPECIAL.intersection(text):
            return (
                f"{program} runs through cmd.exe, which would not read the {role} {text!r} "
                "as one plain argument; rename it or use a program that is not a batch file"
            )
    return None


def is_file_or_warn(path: str | Path, setting: str) -> bool:
    """``os.path.isfile``, but a set ``setting`` that cannot be looked at is named on stderr."""
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return False
    except OSError as exc:
        value = os.environ.get(setting)
        reason = f"{setting}={printable(value or '')}: {exc.strerror}"
        if value and reason not in _reported:
            import logging

            _reported.add(reason)
            logging.getLogger(__name__).warning("cannot use %s", reason)
        return False


def resolve_executable_path(binary_name: str) -> str | None:
    import shutil

    raw_extensions = os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD"
    extensions = [ext for ext in raw_extensions.split(os.pathsep) if ext]
    candidate_names = (
        (binary_name, *(binary_name + ext for ext in extensions))
        if os.name == "nt"
        and not any(binary_name.lower().endswith(ext.lower()) for ext in extensions)
        else (binary_name,)
    )
    cwd = Path.cwd().resolve()
    # The rule git is found by, with the current directory as the target.
    distrusted = _distrusted_directories(str(cwd), str(cwd))

    def refused(path: Path) -> bool:
        return (
            path.parent == cwd  # the current directory itself, even when it is home
            or _unconfinable_reason(path) is not None
            or any(shadow_executable_refusal(path, root) for root in distrusted)
        )

    skipped = ""
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        path_dir = Path(directory).expanduser()
        if not path_dir.is_absolute():  # "", "." and friends follow the current directory
            if found := next((n for n in candidate_names if (path_dir / n).is_file()), None):
                skipped = skipped or f"{os.path.abspath(path_dir / found)}: a relative PATH entry"
            continue
        for name in candidate_names:
            if candidate := shutil.which(str(path_dir / name)):
                try:
                    resolved = Path(candidate).resolve()
                except (OSError, RuntimeError):
                    continue
                # Asked for an .exe: a link to a batch file is not one, so keep looking.
                if binary_name.lower().endswith(".exe") and is_batch_file(candidate):
                    skipped = skipped or f"{candidate}: a batch file"
                    continue
                given = Path(os.path.abspath(candidate))
                if not (refused(given) or refused(resolved)):
                    return str(resolved)
                reason = _unconfinable_reason(given) or _unconfinable_reason(resolved)
                reason = reason or "in the current directory or the checkout around it"
                skipped = skipped or f"{candidate}: {reason}"
    # As for git: said only when nothing else was found, on stderr through logging.
    # normcase: Windows spells one program both ``x.EXE`` (from PATHEXT) and ``x.exe``.
    if skipped and os.path.normcase(skipped) not in _reported:
        import logging

        _reported.add(os.path.normcase(skipped))
        name = Path(binary_name).name
        logging.getLogger(__name__).warning("ignored %s at %s", name, printable(skipped))
    return None


def system_executable(filename: str) -> str:
    """Absolute path of a Windows system program, never taken from PATH or the current directory.

    Raises ``OSError`` when it cannot be located. Off Windows ``filename`` is returned as is:
    the call sites are Windows-only and run there just under tests that simulate Windows.
    """
    if os.name != "nt":
        return filename
    import ctypes

    buffer = ctypes.create_unicode_buffer(32768)
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
    copied = kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if copied <= 0 or copied >= len(buffer):
        raise OSError("the Windows system directory could not be resolved")
    path = os.path.join(buffer.value, filename)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"system program not found: {path}")
    return path
