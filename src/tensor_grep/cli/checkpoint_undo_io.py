"""Identity checks and best-effort confined checkpoint rollback."""

from __future__ import annotations

import errno
import hashlib
import itertools
import os
import stat
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from tensor_grep.cli._index_lock import (
    _is_link_or_junction,
    atomic_write_bytes_confined,
    dir_identity,
    replace_with_retry,
)
from tensor_grep.io.confined import (
    pin_confined_directory,
    read_confined,
    rmdir_confined,
    unlink_confined,
    validate_confined_parent_prefix,
)


@dataclass(frozen=True)
class SymlinkPayload:
    target: str
    is_dir: bool = False


PriorContent = bytes | SymlinkPayload


class _PublishedSymlinkIdentity(tuple[int, int]):
    pass


class _PinnedFileIdentity(tuple[int, int]):
    _descriptor: int | None
    _temporary: Path | None

    def __new__(cls, identity: tuple[int, int], descriptor: int) -> _PinnedFileIdentity:
        pinned = super().__new__(cls, identity)
        pinned._descriptor = descriptor
        return pinned

    def close(self) -> None:
        descriptor = self._descriptor
        self._descriptor = None
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def __del__(self) -> None:
        self.close()


def close_published_identity(identity: tuple[int, int] | None) -> None:
    if isinstance(identity, _PinnedFileIdentity):
        identity.close()


def _pin_published_file(path: Path, source_descriptor: int) -> int:
    if os.name != "nt":
        descriptor = os.dup(source_descriptor)
    else:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        create = kernel.CreateFileW
        create.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        create.restype = wintypes.HANDLE
        handle = create(
            str(path),
            0x80000000,
            0x7,
            None,
            3,
            0x00200000,
            None,
        )
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        try:
            descriptor = msvcrt.open_osfhandle(  # type: ignore[attr-defined]
                handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
            )
        except BaseException:
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
            raise

    try:
        pinned = os.fstat(descriptor)
        published = os.fstat(source_descriptor)
        if (pinned.st_dev, pinned.st_ino) != (published.st_dev, published.st_ino):
            raise OSError(
                "checkpoint restore target changed before its published handle was retained"
            )
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _reopen_if_hidden(path: Path, pinned: _PinnedFileIdentity) -> None:
    """Windows drives under WSL hide a renamed file while a handle from before is open."""
    if pinned._descriptor is None:
        return
    try:
        os.fstat(pinned._descriptor)
        return
    except FileNotFoundError:
        pinned.close()
    descriptor = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) != pinned:
            raise OSError(
                "checkpoint restore target changed before its published handle was retained"
            )
    except BaseException:
        os.close(descriptor)
        raise
    pinned._descriptor = descriptor


def _check_pinned_leaf(
    root: Path,
    path: Path,
    parent_identity: tuple[int, int] | None,
    file_identity: tuple[int, int] | None,
) -> None:
    if not isinstance(file_identity, _PinnedFileIdentity):
        return
    if file_identity._descriptor is None:
        raise OSError("checkpoint restore target's pinned handle is closed")
    temporary = getattr(file_identity, "_temporary", None)
    if temporary is not None:
        try:
            unlink_confined(
                root,
                temporary,
                expected_parent_identity=parent_identity,
                expected_file_identity=file_identity,
            )
        except FileNotFoundError:
            pass
        file_identity._temporary = None
    validate_confined_parent_prefix(root, path)
    _reopen_if_hidden(path, file_identity)
    info = path.lstat()
    pinned = os.fstat(file_identity._descriptor)
    if (
        (parent_identity is not None and dir_identity(path.parent) != parent_identity)
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or _is_link_or_junction(path)
        or (info.st_dev, info.st_ino) != (pinned.st_dev, pinned.st_ino)
    ):
        raise OSError("checkpoint restore target no longer names its pinned published file")


def _check_published_leaf(
    root: Path,
    path: Path,
    parent_identity: tuple[int, int],
    file_identity: tuple[int, int] | None,
) -> None:
    if isinstance(file_identity, _PublishedSymlinkIdentity):
        check_restore_target(root, path, parent_identity, file_identity, allow_symlink=True)
        return
    _check_pinned_leaf(root, path, parent_identity, file_identity)


def _is_directory_symlink(info: os.stat_result) -> bool:
    """Return True for a Windows directory symlink from its lstat metadata without following it."""
    return os.name == "nt" and bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10)
    )


def _open_snapshot_regular_fd(
    source: Path, parent_fd: int | None, expected_info: os.stat_result, rel_path: str
) -> int:
    if parent_fd is not None:
        descriptor = os.open(
            source.name,
            os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_CLOEXEC", 0)),
            dir_fd=parent_fd,
        )
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                expected_info.st_dev,
                expected_info.st_ino,
            ):
                raise OSError(f"checkpoint snapshot source changed during staging: {rel_path!r}")
            return int(descriptor)
        except BaseException:
            os.close(descriptor)
            raise
    import msvcrt

    from tensor_grep.io import winsec

    handle = winsec.open_no_follow(str(source), directory=False, share=1, raise_missing=True)
    if handle is None:
        after = source.lstat()
        if (
            stat.S_ISLNK(after.st_mode)
            or getattr(after, "st_file_attributes", 0) & 0x400
            or (after.st_dev, after.st_ino) != (expected_info.st_dev, expected_info.st_ino)
        ):
            raise OSError(f"checkpoint snapshot source changed during staging: {rel_path!r}")
        raise PermissionError(errno.EACCES, "snapshot source is unreadable", str(source))
    try:
        descriptor = msvcrt.open_osfhandle(  # type: ignore[attr-defined]
            handle, os.O_RDONLY | getattr(os, "O_BINARY", 0)
        )
    except BaseException:
        winsec.close_handle(handle)
        raise
    try:
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or getattr(opened, "st_file_attributes", 0) & 0x400
            or (opened.st_dev, opened.st_ino) != (expected_info.st_dev, expected_info.st_ino)
        ):
            raise OSError(f"checkpoint snapshot source changed during staging: {rel_path!r}")
        return int(descriptor)
    except BaseException:
        os.close(descriptor)
        raise


def stage_snapshot_entry(
    snapshot_dir: Path,
    snapshot_dir_resolved: Path,
    source: Path,
    staged: Path,
    rel_path: str,
) -> tuple[bool, bool]:
    """Validate and stage one snapshot entry under a pinned parent handle.

    Returns ``(staged_ok, is_dir_symlink)``; returns ``(False, False)`` when missing/unreadable
    so callers raise ``CheckpointCorruptError`` before mutating the working tree.
    """
    entered = False
    try:
        with pin_confined_directory(snapshot_dir, source.parent) as parent_fd:
            entered = True
            try:
                info = (
                    os.stat(source.name, dir_fd=parent_fd, follow_symlinks=False)
                    if parent_fd is not None
                    else source.lstat()
                )
            except OSError:
                return False, False
            if stat.S_ISLNK(info.st_mode):
                link_target = (
                    os.readlink(source.name, dir_fd=parent_fd)
                    if parent_fd is not None
                    else os.readlink(source)
                )
                after = (
                    os.stat(source.name, dir_fd=parent_fd, follow_symlinks=False)
                    if parent_fd is not None
                    else source.lstat()
                )
                current_target = (
                    os.readlink(source.name, dir_fd=parent_fd)
                    if parent_fd is not None
                    else os.readlink(source)
                )
                if (after.st_dev, after.st_ino, after.st_mtime_ns) != (
                    info.st_dev,
                    info.st_ino,
                    info.st_mtime_ns,
                ) or current_target != link_target:
                    raise OSError(
                        f"checkpoint snapshot source changed during staging: {rel_path!r}"
                    )
                resolved_leaf = (source.parent / link_target).resolve()
                if (
                    resolved_leaf != snapshot_dir_resolved
                    and snapshot_dir_resolved not in resolved_leaf.parents
                ):
                    raise ValueError(f"Refusing checkpoint entry outside root: {rel_path!r}")
                is_dir_symlink = _is_directory_symlink(info)
                try:
                    os.symlink(link_target, staged, target_is_directory=is_dir_symlink)
                except OSError as exc:
                    exc.add_note(
                        f"Failed while staging checkpoint symlink {rel_path!r}; "
                        "no working-tree files were modified."
                    )
                    raise
                return True, is_dir_symlink
            if getattr(info, "st_file_attributes", 0) & 0x400 or not stat.S_ISREG(info.st_mode):
                return False, False
            try:
                src_fd = _open_snapshot_regular_fd(source, parent_fd, info, rel_path)
            except (FileNotFoundError, PermissionError):
                return False, False
            try:
                opened = os.fstat(src_fd)
                dst_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | int(getattr(os, "O_NOFOLLOW", 0))
                    | int(getattr(os, "O_BINARY", 0))
                    | int(getattr(os, "O_CLOEXEC", 0))
                )
                dst_fd = os.open(staged, dst_flags, 0o600)
                try:
                    while chunk := os.read(src_fd, 65536):
                        view = memoryview(chunk)
                        while view:
                            written = os.write(dst_fd, view)
                            if written == 0:
                                raise OSError(errno.EIO, "short write staging snapshot file")
                            view = view[written:]
                finally:
                    os.close(dst_fd)
                os.utime(staged, ns=(opened.st_atime_ns, opened.st_mtime_ns))
                os.chmod(staged, stat.S_IMODE(opened.st_mode))
                return True, False
            finally:
                os.close(src_fd)
    except FileNotFoundError:
        if not entered:
            return False, False
        raise


def _cleanup_owned_temp_symlink(
    root: Path,
    temp_path: Path,
    temp_name: str,
    parent_fd: int | None,
    *,
    expected_parent_identity: tuple[int, int],
    expected_temp_identity: tuple[int, int],
) -> None:
    try:
        current = (
            os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
            if parent_fd is not None
            else temp_path.lstat()
        )
    except FileNotFoundError:
        return
    if (
        not stat.S_ISLNK(current.st_mode)
        or (current.st_dev, current.st_ino) != expected_temp_identity
    ):
        raise OSError(
            f"temporary symlink was substituted; left unknown object untouched: {temp_path}"
        )
    try:
        unlink_confined(
            root,
            temp_path,
            expected_parent_identity=expected_parent_identity,
            expected_file_identity=expected_temp_identity,
            allow_reparse_leaf=True,
        )
    except FileNotFoundError:
        return


def make_parents(directory: Path, created: dict[Path, tuple[int, int]]) -> None:
    """Create ``directory`` and add the folders made here, deepest last, to ``created``."""
    missing = [path for path in (directory, *directory.parents) if not os.path.lexists(path)]
    for folder in reversed(missing):
        try:
            folder.mkdir()
        except FileExistsError:
            continue  # someone else made it meanwhile, so it is not ours to remove
        created.pop(folder, None)  # made again after someone removed it: keep the order
        created[folder] = dir_identity(folder)
    directory.mkdir(parents=True, exist_ok=True)  # fails if something else is in the way


def _is_deleted(identity: tuple[int, int] | None) -> bool:
    descriptor = getattr(identity, "_descriptor", None)
    try:
        return descriptor is None or os.fstat(descriptor).st_nlink == 0
    except OSError:
        return False  # unknown, so the handle stays open and the caller checks the file itself


def save_unrestored(root: Path, failures: list[Path], *entries: Sequence[tuple[Any, ...]]) -> str:
    """Save what a rollback could not put back; return a sentence that names the copies."""
    notes = []
    for path, content, *_ in itertools.chain(*entries):
        if path not in failures or content is None:
            continue
        if isinstance(content, SymlinkPayload):
            if not is_same_content(path, content):
                notes.append(f" {path} was a link to {content.target}.")
            continue
        if is_same_content(path, content):
            continue
        note = f" The content of {path} could not be saved."
        for folder in (path.parent, root):
            copy = folder / f"{path.name}.tg-saved-{uuid4().hex[:8]}"
            try:
                _write_for_this_user(root, copy, content)
            except (OSError, ValueError):
                continue  # try the project folder next; the note reports a total failure
            note = f" The content of {path} was saved as {copy}."
            break
        notes.append(note)
    return "".join(notes)


def _write_for_this_user(root: Path, path: Path, content: bytes) -> None:
    """The folder may grant others access that the original file did not."""
    if sys.platform != "win32":
        atomic_write_bytes_confined(root, path, content, replace=False)
        return
    from tensor_grep.io import windows_publication, winsec

    sid = winsec.current_user_sid()
    if sid is None:
        raise OSError("cannot determine the current user")
    with pin_confined_directory(root, path.parent):
        windows_publication.write_private_bytes_atomic(path, content, restrict_to_sid=sid)


def is_same_content(path: Path, content: PriorContent) -> bool:
    try:
        if isinstance(content, SymlinkPayload):
            return os.readlink(path) == content.target
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with path.open("rb") as current:  # bounded: the file there now can be huge
            return current.read(len(content) + 1) == content
    except OSError:
        return False


def remove_empty_directories(
    root: Path,
    directories: dict[Path, tuple[int, int]],
    overwrites: Sequence[tuple[Any, ...]],
) -> None:
    """Remove the folders an undo made. Windows keeps a folder while a handle below it is open."""
    for *_, identities, _state in overwrites:
        if _is_deleted(identities[0]):
            close_published_identity(identities[0])
    for directory, made in reversed(directories.items()):
        try:
            # shortcut: Linux can give a new folder the number of a deleted one, so an empty
            # folder of someone else can go; keep a directory handle open if that ever matters
            if dir_identity(directory) != made or any(directory.iterdir()):
                continue
            rmdir_confined(root, directory)
        except (OSError, ValueError):
            continue  # an empty folder is harmless and must not hide how the undo ended
        for path, *_, identities, state in overwrites:
            if path.parent == directory and _is_deleted(identities[0]):  # nothing left to do
                close_published_identity(identities[0])
                identities[0], state[0] = None, False


def check_restore_target(
    root: Path,
    path: Path,
    parent_identity: tuple[int, int],
    leaf_identity: tuple[int, int],
    *,
    allow_symlink: bool = False,
) -> None:
    validate_confined_parent_prefix(root, path)
    info = path.lstat()
    if dir_identity(path.parent) != parent_identity or (info.st_dev, info.st_ino) != leaf_identity:
        raise OSError("checkpoint restore target identity changed")
    if stat.S_ISLNK(info.st_mode):
        if not allow_symlink:
            raise OSError("checkpoint restore target identity changed")
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise OSError("the file has another hard link, which the undo would change or break")
    if not stat.S_ISREG(info.st_mode) or _is_link_or_junction(path):
        raise OSError("checkpoint restore target identity changed")


def read_for_rollback(
    root: Path, path: Path, checkpoint_id: str, read: Callable[[Path, str], bytes]
) -> tuple[PriorContent, tuple[int, int], tuple[int, int]]:
    parent_identity = dir_identity(path.parent)
    info = path.lstat()
    leaf_identity = (info.st_dev, info.st_ino)
    if stat.S_ISLNK(info.st_mode):
        check_restore_target(root, path, parent_identity, leaf_identity, allow_symlink=True)
        link_target = os.readlink(path)
        is_dir = _is_directory_symlink(info)
        check_restore_target(root, path, parent_identity, leaf_identity, allow_symlink=True)
        after_read = path.lstat()
        if (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after_read.st_dev,
            after_read.st_ino,
            after_read.st_mtime_ns,
        ) or os.readlink(path) != link_target:
            raise OSError("checkpoint restore target changed during rollback read")
        return SymlinkPayload(link_target, is_dir=is_dir), parent_identity, leaf_identity
    check_restore_target(root, path, parent_identity, leaf_identity)
    data = read(path, checkpoint_id)
    check_restore_target(root, path, parent_identity, leaf_identity)
    after_read = path.lstat()
    if (info.st_size, info.st_mtime_ns) != (after_read.st_size, after_read.st_mtime_ns):
        raise OSError("checkpoint restore target changed during rollback read")
    return data, parent_identity, leaf_identity


def unlink_with_pinned_parent(
    root: Path,
    path: Path,
    captured_parent: tuple[int, int] | None,
    captured_file: tuple[int, int] | None,
    *,
    allow_reparse_leaf: bool = False,
) -> None:
    """Remove only the undo-created leaf under the parent recorded in its journal."""
    if captured_parent is None or captured_file is None:
        raise OSError("Refusing to remove an undo target without captured file identities")
    _check_pinned_leaf(root, path, captured_parent, captured_file)
    if dir_identity(path.parent) != captured_parent:
        raise OSError("Refusing to remove an undo target whose parent directory changed")
    unlink_confined(
        root,
        path,
        expected_parent_identity=captured_parent,
        expected_file_identity=captured_file,
        allow_reparse_leaf=allow_reparse_leaf,
    )


def publish_restored_symlink(
    root: Path,
    path: Path,
    link_target: str,
    *,
    target_is_directory: bool = False,
    expected_parent_identity: tuple[int, int] | None = None,
    expected_file_identity: tuple[int, int] | None = None,
    expect_absent: bool = False,
    on_new_file_identity: Callable[[tuple[int, int]], None] | None = None,
    on_publication: Callable[[], None] | None = None,
) -> None:
    """Restore a symlink atomically under the expected parent without following leaves."""
    _check_pinned_leaf(root, path, expected_parent_identity, expected_file_identity)
    validate_confined_parent_prefix(root, path)
    with pin_confined_directory(root, path.parent) as parent_fd:

        def _parent_id() -> tuple[int, int]:
            info = path.parent.stat() if parent_fd is None else os.fstat(parent_fd)
            return (info.st_dev, info.st_ino)

        def _leaf_lstat() -> os.stat_result:
            if parent_fd is not None:
                return os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            return path.lstat()

        def _verify_absent() -> None:
            if expected_parent_identity is not None and _parent_id() != expected_parent_identity:
                raise OSError(f"confined parent identity changed: {path.parent}")
            try:
                _leaf_lstat()
            except FileNotFoundError:
                return
            raise FileExistsError(
                errno.EEXIST,
                "confined destination appeared before symlink publication",
                str(path),
            )

        def _verify_ready() -> None:
            if expected_parent_identity is not None and _parent_id() != expected_parent_identity:
                raise OSError(f"confined parent identity changed: {path.parent}")
            if expect_absent:
                _verify_absent()
                return
            existing = _leaf_lstat()
            if stat.S_ISDIR(existing.st_mode) and not stat.S_ISLNK(existing.st_mode):
                raise OSError(f"confined symlink restore refuses directory target: {path}")
            if (
                expected_file_identity is not None
                and (existing.st_dev, existing.st_ino) != expected_file_identity
            ):
                raise OSError(f"confined leaf identity changed: {path}")

        _verify_ready()
        if expect_absent:
            if parent_fd is not None:
                os.symlink(link_target, path.name, dir_fd=parent_fd)
            else:
                os.symlink(link_target, path, target_is_directory=target_is_directory)
            published_info = _leaf_lstat()
            if not stat.S_ISLNK(published_info.st_mode):
                raise OSError(f"published symlink check failed: {path}")
            if on_new_file_identity is not None:
                on_new_file_identity(
                    _PublishedSymlinkIdentity((published_info.st_dev, published_info.st_ino))
                )
            if on_publication is not None:
                on_publication()
            return

        temp_name = f".{path.name}.{uuid4().hex}.tmp"
        temp_path = path.parent / temp_name
        temp_identity: tuple[int, int] | None = None
        published = False
        try:
            if parent_fd is not None:
                os.symlink(link_target, temp_name, dir_fd=parent_fd)
                temp_info = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
            else:
                os.symlink(link_target, temp_path, target_is_directory=target_is_directory)
                temp_info = temp_path.lstat()
            temp_identity = (temp_info.st_dev, temp_info.st_ino)
            if on_new_file_identity is not None:
                on_new_file_identity(_PublishedSymlinkIdentity(temp_identity))

            def _verify_temp_and_ready() -> None:
                _verify_ready()
                cur_temp = (
                    os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                    if parent_fd is not None
                    else temp_path.lstat()
                )
                cur_link = (
                    os.readlink(temp_name, dir_fd=parent_fd)
                    if parent_fd is not None
                    else os.readlink(temp_path)
                )
                if (
                    not stat.S_ISLNK(cur_temp.st_mode)
                    or (cur_temp.st_dev, cur_temp.st_ino) != temp_identity
                    or cur_link != link_target
                ):
                    raise OSError(f"temporary symlink identity changed before publish: {temp_path}")

            _verify_temp_and_ready()
            if parent_fd is not None:
                os.replace(temp_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                published = True
                os.fsync(parent_fd)
            else:
                try:
                    replace_with_retry(temp_path, path, precheck=_verify_temp_and_ready)
                except PermissionError:
                    current = _leaf_lstat()
                    if not stat.S_ISLNK(current.st_mode):
                        raise
                    unlink_confined(
                        root,
                        path,
                        expected_parent_identity=expected_parent_identity,
                        expected_file_identity=expected_file_identity,
                        allow_reparse_leaf=True,
                    )
                    replace_with_retry(temp_path, path, precheck=_verify_absent)
                published = True
            published_info = _leaf_lstat()
            published_link = (
                os.readlink(path.name, dir_fd=parent_fd)
                if parent_fd is not None
                else os.readlink(path)
            )
            if (
                not stat.S_ISLNK(published_info.st_mode)
                or (published_info.st_dev, published_info.st_ino) != temp_identity
                or published_link != link_target
            ):
                raise OSError(f"published symlink identity mismatch: {path}")
            if on_publication is not None:
                on_publication()
        except BaseException as exc:
            if temp_identity is not None and not published:
                try:
                    _cleanup_owned_temp_symlink(
                        root,
                        temp_path,
                        temp_name,
                        parent_fd,
                        expected_parent_identity=_parent_id(),
                        expected_temp_identity=temp_identity,
                    )
                except OSError as cleanup_exc:
                    if hasattr(exc, "add_note"):
                        exc.add_note(f"temporary symlink cleanup failed: {cleanup_exc}")
                    if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                        raise
                    raise cleanup_exc from exc
            raise


def publish_restored_file(
    root: Path,
    path: Path,
    data: bytes,
    metadata: os.stat_result,
    *,
    expected_parent_identity: tuple[int, int] | None = None,
    expected_file_identity: tuple[int, int] | None = None,
    expect_absent: bool = False,
    on_new_file_identity: Callable[[tuple[int, int]], None] | None = None,
    on_publication: Callable[[], None] | None = None,
) -> None:
    """Restore bytes atomically under the expected parent without writing through hardlinks."""
    _check_pinned_leaf(root, path, expected_parent_identity, expected_file_identity)
    effective_expect_absent = expect_absent
    effective_file_identity = expected_file_identity
    if not expect_absent and expected_file_identity is not None:
        validate_confined_parent_prefix(root, path)
        if (
            expected_parent_identity is not None
            and dir_identity(path.parent) != expected_parent_identity
        ):
            raise OSError("checkpoint restore target parent identity changed")
        current = path.lstat()
        if stat.S_ISLNK(current.st_mode):
            if (current.st_dev, current.st_ino) != expected_file_identity:
                raise OSError("checkpoint restore target identity changed")
            unlink_confined(
                root,
                path,
                expected_parent_identity=expected_parent_identity,
                expected_file_identity=expected_file_identity,
                allow_reparse_leaf=True,
            )
            effective_expect_absent = True
            effective_file_identity = None
    times = (metadata.st_atime_ns, metadata.st_mtime_ns)
    mode = stat.S_IMODE(metadata.st_mode)
    pins: list[_PinnedFileIdentity] = []

    def preserve_metadata(descriptor: int, temporary: Path) -> None:
        if os.name == "nt":
            os.utime(temporary, ns=times)
            os.chmod(temporary, mode)
        else:
            os.utime(descriptor, ns=times)
            fchmod = getattr(os, "fchmod", None)
            if fchmod is None:
                raise OSError("checkpoint restore cannot preserve file mode on this platform")
            fchmod(descriptor, mode)
        if on_new_file_identity is not None:
            info = os.fstat(descriptor)
            pinned = _PinnedFileIdentity(
                (info.st_dev, info.st_ino), _pin_published_file(temporary, descriptor)
            )
            pinned._temporary = temporary
            pins.append(pinned)
            try:
                on_new_file_identity(pinned)
            except BaseException:
                pinned.close()
                raise

    def record_published_identity() -> None:
        if on_publication is not None:
            on_publication()

    atomic_write_bytes_confined(
        root,
        path,
        data,
        replace=not effective_expect_absent,
        temp_ready=preserve_metadata,
        expected_parent_identity=expected_parent_identity,
        expected_file_identity=effective_file_identity,
        after_publish=record_published_identity,
    )
    for pinned in pins:
        _reopen_if_hidden(path, pinned)


def rollback_overwrites(
    root: Path,
    entries: list[
        tuple[
            Path,
            PriorContent | None,
            os.stat_result | None,
            tuple[int, int],
            list[tuple[int, int] | None],
            list[bool],
        ]
    ],
    *,
    interruptions: list[BaseException] | None = None,
) -> list[Path]:
    failures: list[Path] = []
    for entry in reversed(entries):
        path = entry[0]
        _attempt_rollback(
            path,
            partial(_rollback_overwrite, root, entry),
            failures,
            interruptions,
        )
    return failures


def _rollback_overwrite(
    root: Path,
    entry: tuple[
        Path,
        PriorContent | None,
        os.stat_result | None,
        tuple[int, int],
        list[tuple[int, int] | None],
        list[bool],
    ],
) -> None:
    path, prior_content, prior_info, parent_identity, published_identity, publication_state = entry
    expected_file_identity = published_identity[0]
    if expected_file_identity is None:
        if publication_state[0]:
            raise OSError("Refusing rollback without a pinned published identity")
        # Publication did not happen, so verify that the original target is still in
        # place before treating this entry as untouched.
        if prior_info is not None:
            if not os.path.lexists(path) and isinstance(prior_content, SymlinkPayload):
                publish_restored_symlink(
                    root,
                    path,
                    prior_content.target,
                    target_is_directory=prior_content.is_dir,
                    expected_parent_identity=parent_identity,
                    expect_absent=True,
                )
                return
            check_restore_target(
                root,
                path,
                parent_identity,
                (prior_info.st_dev, prior_info.st_ino),
                allow_symlink=isinstance(prior_content, SymlinkPayload),
            )
        return
    validate_confined_parent_prefix(root, path)
    if dir_identity(path.parent) != parent_identity:
        raise OSError("checkpoint restore target parent changed")
    if prior_content is None:
        if isinstance(expected_file_identity, _PublishedSymlinkIdentity):
            if not os.path.lexists(path):
                return
            current = path.lstat()
            if (
                not stat.S_ISLNK(current.st_mode)
                or (current.st_dev, current.st_ino) != expected_file_identity
            ):
                if not publication_state[0]:
                    return
                raise OSError("checkpoint restore target was replaced after publication")
            unlink_with_pinned_parent(
                root,
                path,
                parent_identity,
                expected_file_identity,
                allow_reparse_leaf=True,
            )
            return
        descriptor = getattr(expected_file_identity, "_descriptor", None)
        if descriptor is None or os.fstat(descriptor).st_nlink == 0:
            close_published_identity(expected_file_identity)
            if not os.path.lexists(path):
                return
            raise OSError("checkpoint restore target was replaced after rollback unlink")
    restored = published_identity[1]
    if restored is not None:
        try:
            _check_published_leaf(root, path, parent_identity, restored)
            return
        except OSError:
            pass
    try:
        _check_published_leaf(root, path, parent_identity, expected_file_identity)
    except OSError:
        if not publication_state[0] and prior_info is not None:
            if not os.path.lexists(path) and isinstance(prior_content, SymlinkPayload):
                publish_restored_symlink(
                    root,
                    path,
                    prior_content.target,
                    target_is_directory=prior_content.is_dir,
                    expected_parent_identity=parent_identity,
                    expect_absent=True,
                )
                return
            check_restore_target(
                root,
                path,
                parent_identity,
                (prior_info.st_dev, prior_info.st_ino),
                allow_symlink=isinstance(prior_content, SymlinkPayload),
            )
            return
        raise
    if restored is not None:
        close_published_identity(restored)
        published_identity[1] = None
    if prior_content is None:
        unlink_with_pinned_parent(
            root,
            path,
            parent_identity,
            expected_file_identity,
            allow_reparse_leaf=isinstance(expected_file_identity, _PublishedSymlinkIdentity),
        )
        return
    if prior_info is None:
        raise OSError("Refusing to restore an undo target without captured identities")
    if isinstance(prior_content, SymlinkPayload):
        publish_restored_symlink(
            root,
            path,
            prior_content.target,
            target_is_directory=prior_content.is_dir,
            expected_parent_identity=parent_identity,
            expected_file_identity=expected_file_identity,
            on_new_file_identity=partial(published_identity.__setitem__, 1),
        )
        close_published_identity(expected_file_identity)
        return
    if isinstance(expected_file_identity, _PublishedSymlinkIdentity):
        unlink_with_pinned_parent(
            root,
            path,
            parent_identity,
            expected_file_identity,
            allow_reparse_leaf=True,
        )
        publish_restored_file(
            root,
            path,
            prior_content,
            prior_info,
            expected_parent_identity=parent_identity,
            expect_absent=True,
            on_new_file_identity=partial(published_identity.__setitem__, 1),
        )
        return
    publish_restored_file(
        root,
        path,
        prior_content,
        prior_info,
        expected_parent_identity=parent_identity,
        expected_file_identity=expected_file_identity,
        on_new_file_identity=partial(published_identity.__setitem__, 1),
    )


def _attempt_rollback(
    path: Path,
    operation: Callable[[], None],
    failures: list[Path],
    interruptions: list[BaseException] | None,
) -> None:
    pending_interruption: BaseException | None = None
    failed = False
    while True:
        try:
            operation()
            break
        except (KeyboardInterrupt, SystemExit) as interruption:
            if interruptions is None:
                raise
            if pending_interruption is None:
                pending_interruption = interruption
            continue
        except OSError:
            failed = True
            break
    while True:
        try:
            if failed:
                failures.append(path)
            if pending_interruption is not None and interruptions is not None and not interruptions:
                interruptions.append(pending_interruption)
            return
        except (KeyboardInterrupt, SystemExit) as interruption:
            if interruptions is None:
                raise
            if pending_interruption is None:
                pending_interruption = interruption


def _check_removed_parent(path: Path, identity: tuple[int, int]) -> None:
    if dir_identity(path.parent) != identity:
        raise OSError("checkpoint removed parent identity changed")


def rollback_removes(
    root: Path,
    entries: list[tuple[Path, PriorContent, os.stat_result, tuple[int, int]]],
    restored_identities: dict[Path, list[tuple[int, int] | None]],
    *,
    interruptions: list[BaseException] | None = None,
) -> list[Path]:
    failures: list[Path] = []
    for entry in reversed(entries):
        path = entry[0]
        restored_identity = restored_identities.setdefault(path, [None])
        _attempt_rollback(
            path,
            partial(_rollback_remove, root, entry, restored_identity),
            failures,
            interruptions,
        )
    return failures


def _rollback_remove(
    root: Path,
    entry: tuple[Path, PriorContent, os.stat_result, tuple[int, int]],
    restored_identity: list[tuple[int, int] | None],
) -> None:
    path, prior_content, prior_info, parent_identity = entry
    check = partial(_check_removed_parent, path, parent_identity)
    check()
    restored = restored_identity[0]
    if restored is not None:
        try:
            _check_published_leaf(root, path, parent_identity, restored)
            return
        except OSError:
            if os.path.lexists(path):
                raise
            close_published_identity(restored)
            restored_identity[0] = None
    if os.path.lexists(path):
        current = path.lstat()
        identity = (prior_info.st_dev, prior_info.st_ino)
        if (current.st_dev, current.st_ino) != identity:
            raise OSError("checkpoint removed target was replaced before rollback")
        if isinstance(prior_content, SymlinkPayload):
            check_restore_target(root, path, parent_identity, identity, allow_symlink=True)
            if os.readlink(path) != prior_content.target:
                raise OSError("checkpoint removed target content changed before rollback")
            check_restore_target(root, path, parent_identity, identity, allow_symlink=True)
            return
        check_restore_target(root, path, parent_identity, identity)
        if read_confined(root, path, prior_info.st_size) != prior_content:
            raise OSError("checkpoint removed target content changed before rollback")
        check_restore_target(root, path, parent_identity, identity)
        return
    if isinstance(prior_content, SymlinkPayload):
        publish_restored_symlink(
            root,
            path,
            prior_content.target,
            target_is_directory=prior_content.is_dir,
            expected_parent_identity=parent_identity,
            expect_absent=True,
            on_new_file_identity=partial(restored_identity.__setitem__, 0),
        )
        return
    publish_restored_file(
        root,
        path,
        prior_content,
        prior_info,
        expected_parent_identity=parent_identity,
        expect_absent=True,
        on_new_file_identity=partial(restored_identity.__setitem__, 0),
    )


def is_unchanged(saved: Path, target: Path) -> bool:
    """Whether ``target`` still is what the snapshot holds."""
    try:
        before, now = saved.lstat(), target.lstat()
        if stat.S_ISLNK(before.st_mode):
            return stat.S_ISLNK(now.st_mode) and os.readlink(saved) == os.readlink(target)
        return (
            stat.S_ISREG(now.st_mode)
            and before.st_size == now.st_size
            and stat.S_IMODE(before.st_mode) == stat.S_IMODE(now.st_mode)
            and saved.read_bytes() == target.read_bytes()
        )
    except OSError:
        return False


def drop_unchanged(
    staged: list[tuple[Path, Path, bool]], only: bool | dict[str, bytes]
) -> list[tuple[Path, Path, bool]]:
    """Leave alone what already matches: nothing is written to it.

    A mapping names the targets (``os.path.normcase``) to restore; every other file is left
    alone. A named target that the checkpoint does not hold is REMOVED from the mapping, which
    tells the caller; ``still_ours`` removes the ones that changed.
    """
    if isinstance(only, dict):
        staged = [pair for pair in staged if os.path.normcase(str(pair[1])) in only]
        for key in set(only) - {os.path.normcase(str(pair[1])) for pair in staged}:
            del only[key]
    listed: dict[Path, set[str]] = {}

    def same_name(target: Path) -> bool:  # a rename that changed only the case is a change
        if target.parent not in listed:
            listed[target.parent] = set(os.listdir(target.parent))
        return target.name in listed[target.parent]

    return [pair for pair in staged if not (is_unchanged(pair[0], pair[1]) and same_name(pair[1]))]


def still_ours(only: bool | dict[str, bytes], target: Path, prior: PriorContent | None) -> bool:
    """Whether ``target``, as just read for its restore, holds the content the mapping names.

    Always true without a mapping. A target that holds anything else (or is a link, or is gone)
    is REMOVED from the mapping and must be left alone.
    """
    if not isinstance(only, dict):
        return True
    key = os.path.normcase(str(target))
    ours = isinstance(prior, bytes) and hashlib.sha256(prior).digest() == only.get(key)
    if not ours:
        only.pop(key, None)
    return ours
