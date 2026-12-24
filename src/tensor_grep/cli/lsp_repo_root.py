"""Which folder the LSP server treats as the project.

The nearest ancestor with a project marker wins; with none, the deepest opened workspace folder
that contains the file. The home and temp folders are shared by unrelated trees: the upward search
stops at them, and a marker there counts only for a file directly inside or when the client opened
that folder. When such a marker is skipped for a file outside every opened folder, the answer may
miss files: renames are refused and other whole-project answers are announced once.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from lsprotocol.types import MessageType, ShowMessageParams
from pygls.exceptions import JsonRpcException

from tensor_grep.cli import session_root
from tensor_grep.cli.lsp_position_encoding import resolve_initialized_workspace_uris

_MARKERS = ("pyproject.toml", "package.json", "Cargo.toml", ".git")
_REQUEST_FAILED = -32803


def locate(path: Path, ls: Any, uri_to_path: Callable[[str], Path]) -> tuple[Path, Path | None]:
    """Return ``(root, skipped)``; ``skipped`` is a shared folder whose marker was not used."""
    start = path if path.is_dir() else path.parent
    shared = session_root._shared_territory_roots()
    opened = _opened(ls, uri_to_path)
    ancestors = (folder.resolve() for folder in [start, *start.parents])
    workspace = next((folder for folder in ancestors if folder in opened), None)
    for candidate in [start, *start.parents]:
        resolved = candidate.resolve()
        marked = any((candidate / marker).exists() for marker in _MARKERS)
        if resolved in shared:
            if workspace is not None:
                return workspace, None
            # A file directly in the folder is rooted there anyway, so nothing is left out.
            skipped = resolved if marked and candidate != start else None
            return start.resolve(), skipped
        if marked:
            return resolved, None
    return workspace or start.resolve(), None


def _opened(ls: Any, uri_to_path: Callable[[str], Path]) -> set[Path]:
    opened: set[Path] = set()
    for uri in resolve_initialized_workspace_uris(ls) if ls is not None else ():
        # An unreadable folder URI does not count as opened, so rename stays refused.
        with suppress(OSError, ValueError):
            opened.add(uri_to_path(uri).resolve())
    return opened


def _explain(skipped: Path) -> str:
    return (
        f"the project marker in {skipped} was ignored because that is a home or temp folder, so "
        "other files of that project are not searched. To include them, open your project folder "
        "as the workspace, or add a project marker such as pyproject.toml or .git to it."
    )


def rename_root(path: Path, ls: Any, uri_to_path: Callable[[str], Path]) -> Path:
    """The root for a rename; refuse rather than return an edit that leaves callers broken."""
    root, skipped = locate(path, ls, uri_to_path)
    if skipped is not None:
        raise JsonRpcException(f"rename refused: {_explain(skipped)}", code=_REQUEST_FAILED)
    return root


def answer_root(path: Path, ls: Any, uri_to_path: Callable[[str], Path]) -> Path:
    """The root for a read-only answer; warn once per folder when it is incomplete."""
    root, skipped = locate(path, ls, uri_to_path)
    if skipped is not None:
        warned = ls.__dict__.setdefault("_warned_shared_folders", set())
        if skipped not in warned:
            warned.add(skipped)
            ls.window_show_message(
                ShowMessageParams(
                    type=MessageType.Warning,
                    message=f"Results may be incomplete: {_explain(skipped)}",
                )
            )
    return root
