"""Which folder the LSP server treats as the project.

The nearest ancestor with a project marker wins; with none, the widest opened workspace folder
that contains the file. The home and temp folders are shared by unrelated trees: a marker there
(or above one that has none of its own) is used only for a file directly inside, or when an opened
folder contains the marker's folder. A skipped marker means the answer may miss files. Rename is
then refused if the marker is ``.git`` (a real repository) or no opened folder contains the file;
otherwise it goes ahead in the opened folder. Every other skipped case is announced once.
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


def _marked(folder: Path) -> bool:
    return any((folder / marker).exists() for marker in _MARKERS)


def locate(
    path: Path, ls: Any, uri_to_path: Callable[[str], Path]
) -> tuple[Path, Path | None, bool]:
    """Return ``(root, skipped, refuse_rename)``; ``skipped`` holds a marker that was not used."""
    start = path if path.is_dir() else path.parent
    shared = session_root._shared_territory_roots()
    opened = _opened(ls, uri_to_path)
    folders = [start, *start.parents]
    # With no link or alias in ``start`` its parents are already resolved: skip one syscall each.
    # The walk itself stays on the path as given, so a linked subfolder keeps its own marker.
    real = start.resolve()
    resolve: Callable[[Path], Path] = (lambda f: f) if real == start else Path.resolve
    # Resolving is the costly step here and this runs per request: skip it with nothing open.
    outermost = (resolve(folder) for folder in reversed(folders)) if opened else ()
    workspace = next((folder for folder in outermost if folder in opened), None)
    root = workspace or real
    for candidate in folders:
        if resolve(candidate) in shared:
            break
        if _marked(candidate):
            return resolve(candidate), None, False
    else:
        return root, None, False
    # A file directly in a marked shared folder is rooted there anyway, so nothing is left out.
    if candidate == start and _marked(candidate):
        return root, None, False
    above = [candidate, *candidate.parents]
    # A .git anywhere above outranks a nearer manifest: it means a real repository.
    repository = next((folder for folder in above if (folder / ".git").exists()), None)
    found = repository or next((folder for folder in above if _marked(folder)), None)
    if found is None or (workspace is not None and found.resolve().is_relative_to(workspace)):
        return root, None, False
    skipped = found.resolve()
    return root, skipped, workspace is None or repository is not None


def _opened(ls: Any, uri_to_path: Callable[[str], Path]) -> set[Path]:
    if ls is None:
        return set()
    # The startup list and rootUri never change, so a client that manages folders is read live.
    if getattr(ls, "_client_sends_folders", False):
        uris = list(ls.workspace.folders)
    else:
        uris = resolve_initialized_workspace_uris(ls)
    opened: set[Path] = set()
    for uri in uris:
        # An unreadable folder URI does not count as opened, so rename stays refused.
        with suppress(OSError, ValueError):
            opened.add(uri_to_path(uri).resolve())
    return opened


def _explain(skipped: Path) -> str:
    return (
        f"the project marker in {skipped} was not used, because that is a home or temp folder or "
        "lies above one, so other files of that project are not searched. To include them, add a "
        "project marker such as pyproject.toml to your project's folder and open your project "
        f"folder as the workspace, or open {skipped} as the workspace."
    )


def _warn_once(ls: Any, skipped: Path) -> None:
    warned = ls.__dict__.setdefault("_warned_shared_folders", set())
    if skipped not in warned:
        warned.add(skipped)
        ls.window_show_message(
            ShowMessageParams(
                type=MessageType.Warning, message=f"Results may be incomplete: {_explain(skipped)}"
            )
        )


def rename_root(path: Path, ls: Any, uri_to_path: Callable[[str], Path]) -> Path:
    """The root for a rename; refuse rather than return an edit that leaves callers broken."""
    root, skipped, refuse = locate(path, ls, uri_to_path)
    if refuse:
        assert skipped is not None
        raise JsonRpcException(f"rename refused: {_explain(skipped)}", code=_REQUEST_FAILED)
    if skipped is not None:
        _warn_once(ls, skipped)
    return root


def answer_root(path: Path, ls: Any, uri_to_path: Callable[[str], Path]) -> Path:
    """The root for a read-only answer; warn once per folder when it is incomplete."""
    root, skipped, _refuse = locate(path, ls, uri_to_path)
    if skipped is not None:
        _warn_once(ls, skipped)
    return root
