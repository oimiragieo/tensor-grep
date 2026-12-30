"""Join paths named by project and source files."""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath


def _without_prefix(path: str) -> str:
    """Drop ``\\\\?\\`` before a drive letter or UNC share; any other device path keeps it."""
    path = re.sub(r"^\\\\\?\\(?=[A-Za-z]:\\)", "", path.replace("/", "\\"))
    return re.sub(r"(?i)^\\\\\?\\UNC\\", r"\\\\", path)


def join_project_path(base: Path, *values: str, other_drive: bool = False) -> Path | None:
    """``base.joinpath(*values)`` for text read from a project or source file.

    None when a value names a drive or host other than the one ``base`` is on. ``other_drive`` also
    allows other drive letters, for files that record where a checkout is. Only Windows has
    such names: elsewhere `//a` is `/a`, and `\\\\a` and `a:b` are ordinary file names.
    """
    if os.name != "nt":
        return base.joinpath(*values)
    full = os.path.abspath(base)
    here = PureWindowsPath(_without_prefix(full)).drive.lower()
    long_share = full.upper().startswith("\\\\?\\UNC\\")
    for value in values:
        text = _without_prefix(value)
        parts = text.split("\\")
        # A drive further in (`./Z:x`) is lost on the way through `resolve()` before 3.13.
        if text.startswith("\\??") or any(PureWindowsPath(part).drive for part in parts[1:]):
            return None
        # Python does not always treat `\\?\UNC\host\share` as a root: `..` or `\x` can leave it.
        if ".." in parts and (long_share or value.replace("/", "\\").startswith("\\\\?\\")):
            return None
        if long_share and re.match(r"\\(?!\\)", text):
            return None
        named = PureWindowsPath(text).drive.lower()
        if not (named or text.startswith("\\\\")) or named == here:
            continue
        # Drive-relative `Z:x` is never what a tool records.
        if not (other_drive and re.match(r"[A-Za-z]:\\", text)):
            return None
    return base.joinpath(*values)
