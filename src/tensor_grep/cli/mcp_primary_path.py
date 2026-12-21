"""Primary MCP rewrite path authorization helpers."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from tensor_grep.cli._index_lock import dir_identity, file_identity
from tensor_grep.cli.mcp_path_errors import PathConfinementError


def _primary_apply_option_refusal(
    *, checkpoint: bool, lint_cmd: str | None, test_cmd: str | None
) -> str | None:
    if checkpoint:
        return "MCP file-scoped rewrites do not support checkpoint creation."
    if lint_cmd is not None or test_cmd is not None:
        return "MCP file-scoped rewrites do not support external lint or test commands."
    return None


def _native_directory_identity(
    path: Path, expected: tuple[int, int], *, label: str
) -> tuple[str, str]:
    """Encode a directory identity in the native writer's platform-specific format."""
    if os.name != "nt":
        return str(expected[0]), str(expected[1])
    from tensor_grep.cli import session_daemon_winsec as winsec

    if dir_identity(path) != expected:
        raise OSError(f"authorized audit manifest {label} changed before native execution")
    handle = winsec.open_no_follow(str(path), directory=True)
    if handle is None:
        raise OSError(f"authorized audit manifest {label} cannot be pinned")
    try:
        identity = winsec.file_id_info(handle)
        if identity is None or dir_identity(path) != expected:
            raise OSError(f"authorized audit manifest {label} changed before native execution")
        return str(identity[0]), str(identity[1])
    finally:
        winsec.close_handle(handle)


def _native_file_identity(
    path: Path, expected: tuple[int, int, int, int], *, label: str
) -> tuple[str, str]:
    """Encode a regular-file identity in the native writer's platform-specific format."""
    if os.name != "nt":
        return str(expected[0]), str(expected[1])
    from tensor_grep.cli import session_daemon_winsec as winsec

    if file_identity(path) != expected:
        raise OSError(f"authorized audit manifest {label} changed before native execution")
    handle = winsec.open_no_follow(str(path))
    if handle is None:
        raise OSError(f"authorized audit manifest {label} cannot be pinned")
    try:
        identity = winsec.file_id_info(handle)
        if identity is None or file_identity(path) != expected:
            raise OSError(f"authorized audit manifest {label} changed before native execution")
        return str(identity[0]), str(identity[1])
    finally:
        winsec.close_handle(handle)


def _primary_path_authorization(
    path: str, *, confined_identity: tuple[int, int, int, int, int, int]
) -> dict[str, Any]:
    """Serialize the identity receipt captured by MCP confinement for native enforcement."""
    from tensor_grep.cli.mcp_server import _mcp_root

    root = Path(os.path.abspath(_mcp_root().expanduser().resolve()))
    target = Path(os.path.abspath(Path(path).expanduser()))
    try:
        target.relative_to(root)
    except ValueError:
        raise PathConfinementError("path") from None
    target_identity = confined_identity[:2]
    parent_identity = confined_identity[2:4]
    target_kind = confined_identity[4]
    link_count = confined_identity[5]
    if target_kind != stat.S_IFREG or link_count != 1:
        # MCP rewrite currently authorizes a single pinned file. Directory walks need an
        # anchored descendant walker; refusing them here prevents name-based child reopen.
        raise PathConfinementError(
            "path",
            message=(
                "MCP rewrite requires one regular single-link file (refused); "
                "directory targets are only supported via the CLI (`tg run`)."
            ),
        )
    scope = target.parent
    if os.name == "nt":
        from tensor_grep.cli import session_daemon_winsec as winsec

        scope_handle = winsec.open_no_follow(str(scope), directory=True)
        if scope_handle is None:
            raise OSError("authorized audit manifest scope cannot be pinned")
        try:
            s_id = winsec.file_id_info(scope_handle)
        finally:
            winsec.close_handle(scope_handle)
        if s_id is None or s_id != parent_identity:
            raise OSError("authorized audit manifest scope changed before native execution")
        scope_identity = (str(s_id[0]), str(s_id[1]))

        leaf_handle = winsec.open_no_follow(str(target))
        if leaf_handle is None:
            raise OSError("authorized audit manifest leaf cannot be pinned")
        try:
            l_id = winsec.file_id_info(leaf_handle)
        finally:
            winsec.close_handle(leaf_handle)
        if l_id is None or l_id != target_identity:
            raise OSError("authorized audit manifest leaf changed before native execution")
        leaf_identity = (str(l_id[0]), str(l_id[1]))
    else:
        scope_identity = _native_directory_identity(scope, parent_identity, label="scope")
        leaf_identity = _native_file_identity(
            target,
            (target_identity[0], target_identity[1], target_kind, link_count),
            label="leaf",
        )
    return {
        "version": 1,
        "root": str(root),
        "path": str(target),
        "scope": str(scope),
        "is_directory": False,
        "scope_identity": list(scope_identity),
        "leaf_identity": list(leaf_identity),
    }


def _primary_path_authorization_json(authorization: dict[str, Any]) -> str:
    return json.dumps(authorization, separators=(",", ":"), sort_keys=True)


def _restore_primary_rewrite_paths(raw: str, authorization: dict[str, Any]) -> str:
    """Map native relative edit paths back to the public MCP path spellings."""
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    scope = Path(str(authorization["scope"]))
    target = Path(str(authorization["path"]))

    def restore(value: object) -> object:
        if isinstance(value, list):
            return [restore(item) for item in value]
        if isinstance(value, dict):
            return {
                key: (
                    str(target)
                    if key == "file" and not authorization["is_directory"] and item == target.name
                    else str(scope / Path(item))
                    if key == "file" and isinstance(item, str) and not Path(item).is_absolute()
                    else restore(item)
                )
                for key, item in value.items()
            }
        return value

    return json.dumps(restore(payload), indent=2)


def _restore_primary_diff_paths(diff: str, authorization: dict[str, Any]) -> str:
    scope = Path(str(authorization["scope"]))
    target = Path(str(authorization["path"]))
    restored: list[str] = []
    for line in diff.splitlines(keepends=True):
        if line.startswith(("--- a/", "+++ b/")):
            marker, separator, name = line.partition(" ")
            if separator and name.rstrip("\r\n") != "/dev/null":
                ending = line[len(line.rstrip("\r\n")) :]
                prefix = name[:2]
                internal = name.rstrip("\r\n")[2:]
                public = (
                    target
                    if not authorization["is_directory"] and Path(internal).name == target.name
                    else scope / internal
                )
                line = f"{marker} {prefix}{public}{ending}"
        restored.append(line)
    return "".join(restored)
