"""Where a program may be taken from, relative to untrusted directories.

Moved unchanged out of ``cli.apply_policy``, which imports these names back. Kept light (``os``,
``sys``, ``pathlib``, and ``ctypes`` on Windows) so the search startup path can use it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_realpath = os.path.realpath  # seam: tests stand in for what a drive letter or link resolves to


def printable(text: str) -> str:
    """``text`` with every non-printable character escaped, for showing a path in a message."""
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text
    )


def _strip_extended_length_prefix(path_str: str) -> str:
    r"""Strip a Windows ``\\?\`` / ``\\?\UNC\`` extended-length prefix for a STRING
    comparison (#126).

    The prefix opts a path OUT of Windows' normal path processing (component
    normalization, 8.3 lookup, ``MAX_PATH`` checks) and is preserved verbatim by both
    ``os.path.abspath`` and ``Path.resolve()`` -- verified empirically on this box:
    neither adds nor removes it. An untrusted policy's ``lint_cmd``/``test_cmd`` can
    spell its ``argv[0]`` with this prefix explicitly; since ``shutil.which()`` returns
    an already-path-shaped ``argv[0]`` unchanged (a path containing a separator skips
    the PATH search and is returned as-is after an access check), the prefix survives
    all the way to the confinement comparison in ``_abspath_beneath_or_equal``. Left
    unstripped, a prefixed spelling of a location and an unprefixed spelling of the
    identical location never string-match, so the beneath-or-equal check silently
    returns False (not beneath) for a path that IS beneath -- fail OPEN. Stripping it
    here, ahead of ``normcase``/``normpath``, closes that gap for both operands
    uniformly. A no-op on POSIX and on any path that never had the prefix.
    """
    spelled = path_str.replace("/", "\\")
    if not spelled.startswith("\\\\?\\"):
        return path_str
    rest = spelled[4:]
    if rest[:4].upper() == "UNC\\":
        return "\\\\" + rest[4:]
    # Only a plain drive path is an ordinary local path; any other form keeps its prefix.
    return rest if rest[1:3] in (":", ":\\") else spelled


def _is_device_path(path_str: str) -> bool:
    return path_str.startswith(("\\\\?\\", "\\\\.\\"))


def _is_network_path(path_str: str) -> bool:
    stripped = _strip_extended_length_prefix(path_str)
    return stripped.startswith("\\\\") and not _is_device_path(stripped)


def _unconfinable_reason(path: Path) -> str | None:
    """Why ``path`` cannot be confined to a local directory, or None.

    A drive letter that is itself mapped to a share is accepted here (the containment checks
    still apply to it), as is a volume mounted at a folder.
    """
    given = _strip_extended_length_prefix(str(path))
    if os.name == "nt":
        given = given.replace("/", "\\")
    if _is_device_path(given):
        return "a device path"
    if given.startswith("\\\\"):
        return "on a network share"
    drive = os.path.splitdrive(given)[0]
    if not drive:
        return None
    try:
        if _is_network_path(_realpath(drive + os.sep)):
            return None
        resolved = _strip_extended_length_prefix(_realpath(given))
        if resolved.upper().startswith("\\\\?\\GLOBALROOT\\"):  # a volume with no name
            return "a device path"
        return "on a network share" if _is_network_path(resolved) else None
    except OSError:
        return "unresolvable"


def _system_root() -> str:
    """The filesystem or drive root that holds the operating system ("" if it cannot be told)."""
    if sys.platform == "win32":
        import ctypes

        buffer = ctypes.create_unicode_buffer(260)
        if not ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer)):
            return ""
        return os.path.splitdrive(buffer.value)[0] + os.sep
    return os.sep


def _abspath_beneath_or_equal(path: Path, root: Path) -> bool:
    r"""True if ``path`` is ``root`` itself or nested anywhere beneath it (any depth).

    Deliberately independent of ``_path_is_under()``/``Path.relative_to()``: the
    shadow-executable guard in ``_run_policy_command`` must run this check on an
    ``os.path.abspath``'d path that has NOT been passed through ``Path.resolve()`` --
    resolve() follows symlinks, which is exactly how the audit #35 / #453 symlink
    shadow (`repo/tool.cmd -> repo/sub/evil.cmd`) escaped an earlier version of this
    guard (its resolved target's parent no longer lexically starts with the repo
    root). Callers must pass the same abspath-only ``path`` value used for spawning.

    Comparison uses ``os.path.normcase(os.path.normpath(...))`` on both sides (not
    ``Path`` equality/``relative_to``) so a Windows case or separator mismatch between
    the PATH-resolved directory and the untrusted root can't produce a false
    "outside root" negative. The beneath check requires a ``os.sep`` boundary after
    the root prefix, so a sibling directory that merely shares a string prefix with
    the root (e.g. ``repo-other`` next to ``repo``) is never wrongly treated as
    nested inside it. Each side is also run through ``_strip_extended_length_prefix``
    first (#126) so a ``\\?\``-prefixed spelling of a path matches an unprefixed
    spelling of the identical location.
    """
    normalized_path = os.path.normcase(os.path.normpath(_strip_extended_length_prefix(str(path))))
    normalized_root = os.path.normcase(os.path.normpath(_strip_extended_length_prefix(str(root))))
    if normalized_path == normalized_root:
        return True
    # The one exemption: everything on PATH lives under the root that holds the operating
    # system, so that root is not treated as an untrusted container.
    # Asked only of a drive or filesystem root: telling which loads ctypes on Windows.
    is_root = os.path.dirname(normalized_root) == normalized_root
    if is_root and normalized_root == os.path.normcase(_system_root()):
        return False
    # A drive or filesystem root already ends with its separator.
    return normalized_path.startswith(normalized_root.rstrip(os.sep) + os.sep)


def _canonicalize_exec_parent(executable_path: Path) -> Path | None:
    r"""Canonicalize ``executable_path``'s PARENT directory chain for the repo-confinement
    comparison (#126, H2 fast-follow -- commit e10c91d explicitly deferred this: "the
    parent-canonicalization hardening (8.3/junction/\?\ edges) is intentionally NOT
    applied here -- it is a tracked fast-follow").

    ``_run_policy_command`` intentionally confines on ``os.path.abspath`` rather than
    ``Path.resolve()`` (see ``_abspath_beneath_or_equal``'s docstring): the #453 defense
    requires a repo-local shadow that is ITSELF a symlink/junction to be judged by where
    it lexically sits, never by where it points, or a symlink escaping the repo to an
    arbitrary outside target would slip the guard. But that same lexical-only comparison
    is bypassable in the OTHER direction: an 8.3 short name (``PROGRA~1`` vs
    ``Program Files``), an NTFS junction alias, or an explicit ``\\?\``-prefixed spelling
    can all name a location INSIDE the untrusted repo while spelling it differently from
    the repo root's own canonical string -- ``_abspath_beneath_or_equal`` then silently
    returns False (not beneath) for a path that IS beneath. Fail open.

    The fix resolves ONLY ``executable_path.parent`` -- never the full path, which would
    dereference the leaf and reopen #453 -- via ``Path.resolve(strict=True)``. Verified
    empirically on Windows: this single call both expands 8.3 short-name components at
    every level of the parent chain (``GetFinalPathNameByHandleW`` returns the
    filesystem's own canonical long name directly; a second ``GetLongPathNameW`` pass is
    not needed) and fully traverses NTFS junctions/symlinks in the parent chain, in one
    step. ``strict=True`` is intentional and mirrors this module's existing
    resolve-or-None convention (``_policy_file_arg``, above): the parent MUST exist by
    the time this runs (``resolved_executable`` was just confirmed to exist by
    ``shutil.which``), so a failure here means a TOCTOU race, a permission error, or
    other OS-level unresolvability -- not a legitimate case worth weakening the guard
    for.

    Returns ``None`` when canonicalization fails for any reason. Callers MUST fail
    closed (deny) on ``None`` -- mirroring the fail-closed contract already established
    at every other confinement chokepoint in this module and in
    ``mcp_server.py::_confine_mcp_path``. Never treat ``None`` as "not beneath root".
    """
    try:
        resolved_parent = executable_path.parent.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return resolved_parent / executable_path.name


def shadow_executable_refusal(resolved_path: Path, root: Path) -> str | None:
    """Why the absolute ``resolved_path`` must not run against the untrusted ``root``, or None."""
    # #126 : a UNC spelling of
    # the executable -- \\host\share\..., the loopback admin-share \\127.0.0.1\C$\...\<repo>\evil.cmd
    # / \\localhost\C$\..., or the \\?\UNC\... extended form -- names the SAME on-disk in-repo shadow
    # through the network/admin-share namespace, which Path.resolve() does NOT map back to its C:\
    # drive-letter form (verified empirically). So _canonicalize_exec_parent returns a still-UNC
    # parent and NEITHER the raw-stripped nor the canonical beneath-compare starts with the local
    # repo-root string -- the OR-guard below would pass and the shadow would spawn (reproduced live
    # end-to-end by the adversarial gate on a box where the C$ admin share is reachable). A
    # UNC-spelled executable can never be confined to a LOCAL drive-letter repo root by a string
    # comparison, and a legitimate local tool always resolves to a drive-letter path (C:\..., and
    # \\?\C:\... -> C:\... after the ext-length strip -- NOT a UNC prefix), so refuse any UNC
    # executable path outright. Fail closed, before the beneath-guard.
    reason = _unconfinable_reason(resolved_path)
    if reason is not None:
        kind = "UNC/network-share" if reason == "on a network share" else reason.removeprefix("a ")
        return (
            f"refusing a {kind} executable path {resolved_path} "
            "(cannot be confined to the local repo root)."
        )

    try:
        untrusted_root = root.resolve()
    except OSError:
        untrusted_root = root

    # #126 (Windows canonicalization fail-open, H2 fast-follow -- e10c91d deferred this):
    # resolved_path above is deliberately lexical-only (os.path.abspath, no symlink-follow --
    # see _abspath_beneath_or_equal's docstring), which an 8.3 short name / NTFS junction
    # alias / \?\-prefixed spelling of an in-repo location can evade. _canonicalize_exec_parent
    # closes that gap without reopening #453 (it never dereferences the leaf). Checked WITH,
    # never INSTEAD OF, the raw lexical guard below: the two conditions cover disjoint gaps --
    # raw catches "spelled in-repo", canonical catches "resolves in-repo but spelled
    # differently" -- so ORing them only ever denies a superset of what either denies alone;
    # a legitimate outside-root binary fails both and is never affected. Canonicalization
    # failure fails closed (denied), matching every other confinement chokepoint in this
    # module.
    canonical_exec_parent = _canonicalize_exec_parent(resolved_path)
    if canonical_exec_parent is None:
        return (
            f"could not canonicalize {resolved_path} for the repo-confinement check; "
            "refusing to run it."
        )
    # The root as written too: on a mapped drive or through a link it resolves elsewhere.
    roots = (Path(os.path.abspath(root)), untrusted_root)
    if any(
        _abspath_beneath_or_equal(path, spelling)
        for path in (resolved_path, canonical_exec_parent)
        for spelling in roots
    ):
        return (
            f"refusing a repo-local executable shadow: {resolved_path} (resolves inside the "
            f"untrusted target repository {untrusted_root})."
        )
    return None


def _worktree_root(start: Path) -> Path | None:
    return next(
        (d for d in (start, *start.parents) if any(os.path.exists(d / m) for m in (".git", ".jj"))),
        None,
    )


def _same_directory(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _spellings(path: str) -> list[Path]:
    """``path`` as written and with links followed: either spelling can refuse a git."""
    return [Path(path), Path(os.path.realpath(path))]


def _distrusted_directories(cwd: str | None, target: str | None) -> set[Path]:
    """The directories that may not supply a program to run against ``target``."""
    targets = [] if target is None else _spellings(target)
    targets = [t.parent if t.is_file() else t for t in targets]  # a file's folder is the target
    repositories = set(targets)
    repositories.update(tree for t in targets if (tree := _worktree_root(t)) is not None)
    for spelling in [] if cwd is None else _spellings(cwd):
        tree = _worktree_root(spelling)
        # An unrelated repository the caller happens to stand in is not distrusted.
        if tree is not None and any(_abspath_beneath_or_equal(t, tree) for t in targets):
            repositories.update(_spellings(str(tree)))
    # A tree that IS the home directory (a dotfiles repository) holds the user's own tools, so
    # it is not distrusted. One that merely holds home is an ordinary tree.
    home = os.path.expanduser("~")
    if not os.path.isabs(home):
        return repositories
    return {tree for tree in repositories if not _same_directory(tree, Path(home))}
