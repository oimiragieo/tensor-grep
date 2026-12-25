import os
from collections.abc import Iterable
from pathlib import Path

_CMD_SPECIAL = frozenset('&|<>^%!"\r\n')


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
                f"{program} runs through cmd.exe, which would read part of the {role} "
                f"{text!r} as a command; rename it or use a program that is not a batch file"
            )
    return None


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
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        path_dir = Path(directory or os.curdir).expanduser()
        try:
            path_dir = path_dir.resolve()
        except OSError:
            continue
        if path_dir == cwd or cwd in path_dir.parents:
            continue
        for name in candidate_names:
            if candidate := shutil.which(str(path_dir / name)):
                try:
                    resolved = Path(candidate).resolve()
                except (OSError, RuntimeError):
                    continue
                # Asked for an .exe: a link to a batch file is not one, so keep looking.
                if binary_name.lower().endswith(".exe") and resolved.suffix.lower() in {
                    ".cmd",
                    ".bat",
                }:
                    continue
                if resolved != cwd and cwd not in resolved.parents:
                    return str(resolved)
    return None
