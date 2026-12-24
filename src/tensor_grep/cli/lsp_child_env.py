"""Keep what a language server starts by bare name (``node``, ``python``) out of the repository."""

from __future__ import annotations

import ctypes
import os
import re
import sys
from pathlib import Path


def _system_directory() -> str | None:
    if sys.platform == "win32":
        buffer = ctypes.create_unicode_buffer(260)
        if 0 < ctypes.windll.kernel32.GetSystemDirectoryW(buffer, 260) < 260:
            return os.path.normcase(buffer.value)
    return None


def confine_child_lookups(env: dict[str, str], workspace_root: Path | None) -> None:
    """Drop the ``PATH`` entries a server must not search, and the current-directory search."""
    from tensor_grep.cli.apply_policy import program_filter

    usable = program_filter(workspace_root)
    system = _system_directory()
    windows = os.name == "nt"
    for key in list(env):
        name = key.upper() if windows else key
        if name == "NODEFAULTCURRENTDIRECTORYINEXEPATH":
            del env[key]
        elif name == "PATH":
            # On Windows a quoted folder may hold the separator.
            entries = (
                re.findall(r'(?:"[^"]*"?|[^;"])+', env[key]) if windows else env[key].split(":")
            )
            kept = []
            for entry in entries:
                directory = entry.replace('"', "") if windows else entry
                if not Path(directory).is_absolute():
                    continue
                # The system directory stays even when tg starts in it. "node" is only a probe
                # name, standing for any program in the folder.
                if os.path.normcase(os.path.normpath(directory)) == system or usable(
                    os.path.join(directory, "node")
                ):
                    kept.append(entry)
            # An empty PATH means the current directory on POSIX.
            env[key] = os.pathsep.join(kept) or ("" if windows else "/usr/bin:/bin")
    env["NoDefaultCurrentDirectoryInExePath"] = "1"
