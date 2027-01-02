"""Bounded snapshots and confined publication shared by core and CLI consumers."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Literal, overload
from uuid import uuid4

_READ_CHUNK_BYTES = 64 * 1024


def _read_limited_stream(stream: BinaryIO, limit: int) -> bytes:
    """Read through EOF or one byte beyond the limit without a limit-sized request."""
    remaining = limit + 1
    chunks: list[bytes] = []
    while remaining:
        chunk = stream.read(min(remaining, _READ_CHUNK_BYTES))
        if chunk is None:
            raise OSError("confined source read returned no data")
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def sibling_name(name: str, suffix: str, prefix: str = ".") -> str:
    """``prefix + name + suffix``, with ``name`` cut so that a long one still fits in a folder."""
    # The limit is 255 UTF-16 units on Windows and 255 bytes elsewhere.
    windows = os.name == "nt"
    while name and len(
        name.encode("utf-16-le", "surrogatepass") if windows else os.fsencode(name)
    ) > (255 - len(prefix) - len(suffix)) * (2 if windows else 1):
        name = name[:-1]
    return f"{prefix}{name}{suffix}"


def _file_identity(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _publish_windows(
    path: Path,
    data: bytes,
    identity: tuple[int, int, int, int] | None,
    before_create: Callable[[], None] | None,
    temp_ready: Callable[[int, Path], None] | None,
    before_publish: Callable[[], None] | None,
    on_published: Callable[[], None] | None,
    replace_open_pinned_target: bool,
    running_program: bool = False,
) -> tuple[int, int]:
    """Publish under pinned directory handles, refusing new-destination races atomically."""
    from tensor_grep.io.windows_publication import (
        copy_security_descriptor,
        discard_open,
        open_temporary,
        rename_open,
    )

    temporary = path.with_name(sibling_name(path.name, f".{uuid4().hex}.tmp"))
    if before_create is not None:
        before_create()
    descriptor = open_temporary(temporary)
    published = False
    callback_started = False
    try:
        opened = os.fstat(descriptor)
        owned_identity = (opened.st_dev, opened.st_ino)
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
        if identity is not None:
            copy_security_descriptor(path, descriptor, identity[:2])
        if temp_ready is not None:
            temp_ready(descriptor, temporary)
        os.fsync(descriptor)
        if before_publish is not None:
            before_publish()
        if identity is not None and _file_identity(path) != identity:
            raise OSError("confined file changed before publication")
        if identity is None:
            rename_open(descriptor, path, replace=False)
        elif replace_open_pinned_target:
            from tensor_grep.io.windows_publication import replace_open

            replace_open(descriptor, path)
        else:
            try:
                rename_open(descriptor, path, replace=True)
            except PermissionError:
                if not running_program:
                    raise
                from tensor_grep.io.windows_publication import replace_running

                replace_running(descriptor, path, identity[:2])
        published = True
        if on_published is not None:
            callback_started = True
            on_published()
        return owned_identity
    finally:
        try:
            if not published:
                try:
                    opened = os.fstat(descriptor)
                    published = _file_identity(path)[:2] == (opened.st_dev, opened.st_ino)
                except FileNotFoundError:
                    pass
                except OSError:
                    published = True
            if published and not callback_started and on_published is not None:
                callback_started = True
                on_published()
            if not published:
                original = sys.exc_info()[1]
                try:
                    if not os.fstat(descriptor).st_mode & stat.S_IWRITE:
                        os.chmod(temporary, stat.S_IWRITE)  # Windows keeps a read-only file
                    discard_open(descriptor)
                except OSError as exc:
                    if original is None:
                        raise
                    original.add_note(f"(the temporary file {temporary} was left behind: {exc})")
        finally:
            os.close(descriptor)


def _verify_published(
    parent_fd: int, name: str, descriptor: int, identity: tuple[int, int], data: bytes
) -> None:
    """POSIX has no portable source-handle rename; never report raced publication as success."""
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        unchanged = stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == identity
    except FileNotFoundError:
        # Windows drives under WSL hide a renamed file while it is open, but still list it.
        os.lseek(parent_fd, 0, os.SEEK_SET)  # a borrowed descriptor can be partly read
        with os.scandir(parent_fd) as entries:
            unchanged = any(
                entry.name == name
                and entry.inode() == identity[1]
                and entry.is_file(follow_symlinks=False)
                for entry in entries
            )
    if not unchanged:
        raise OSError("confined publication source identity changed; cache is untrusted")
    os.lseek(descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    remaining = len(data)
    while remaining:
        block = os.read(descriptor, min(65536, remaining))
        if not block:
            raise OSError("confined publication bytes changed; cache is untrusted")
        digest.update(block)
        remaining -= len(block)
    if os.read(descriptor, 1) or digest.digest() != hashlib.sha256(data).digest():
        raise OSError("confined publication bytes changed; cache is untrusted")


def _cleanup_owned_temp(parent_fd: int, name: str, descriptor: int) -> None:
    """Leave detected unknown inodes; a same-user swap can still race the check and unlink."""
    try:
        current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    opened = os.fstat(descriptor)
    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
        raise OSError(f"confined temporary was substituted; left unknown object untouched: {name}")
    os.unlink(name, dir_fd=parent_fd)


def _confined_relative_parts(
    root: Path, path: Path, *, allow_root: bool = False
) -> tuple[str, ...]:
    """Validate lexical containment before observing any filesystem metadata."""
    parts = expand_system_link(path).relative_to(expand_system_link(root)).parts
    if os.name == "nt" and path.parts[: len(root.parts)] != root.parts:
        raise OSError("confined path must use the exact trusted root spelling")
    if ".." in parts:
        raise OSError("confined path contains parent traversal")
    if not parts and not allow_root:
        raise OSError("confined path must be below trusted root")
    return parts


def validate_confined_parent_prefix(root: Path, path: Path) -> None:
    """Check existing real parent components, allowing a still-missing suffix."""
    _confined_relative_parts(root, path)
    validate_confined_path(root, path.parent, allow_missing=True)


def confined_parent_identity(root: Path, path: Path) -> tuple[int, int]:
    """Capture the verified real parent used by later identity-bound publication."""
    _confined_relative_parts(root, path)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    with pin_confined_directory(root, path.parent) as parent_fd:
        info = path.parent.stat() if parent_fd is None else os.fstat(parent_fd)
        return info.st_dev, info.st_ino


def _windows_path_key(value: str) -> str:
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    return os.path.normcase(os.path.normpath(value))


def _windows_direct_child(child: str | None, parent: str, name: str) -> bool:
    return child is not None and _windows_path_key(child) == _windows_path_key(
        str(Path(parent) / name)
    )


def _validate_read_stat(
    info: os.stat_result, path: Path, limit: int, require_single_link: bool
) -> None:
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError(f"symbol cache refuses non-regular source: {path}")
    if require_single_link and info.st_nlink != 1:
        raise OSError(f"symbol cache refuses multiply linked source: {path}")
    if info.st_size > limit:
        raise OSError(f"symbol cache file exceeds {limit} bytes: {path}")


def expand_system_link(path: Path) -> Path:
    """Spell an absolute macOS path through /tmp, /var or /etc by its real /private folder.

    Those three are root-owned links that only root can retarget, so a no-follow walk starts from
    the real folder. Every other link is still refused.
    """
    if sys.platform == "darwin" and path.parts[:2] in {("/", "tmp"), ("/", "var"), ("/", "etc")}:
        return Path("/private", *path.parts[1:])
    return path


@contextmanager
def pin_confined_directory(root: Path, directory: Path) -> Iterator[int | None]:
    """Hold a real directory chain; POSIX callers also receive the final owned dirfd."""
    relative_parts = _confined_relative_parts(root, directory, allow_root=True)
    root = Path(os.path.abspath(root))
    directory = Path(os.path.abspath(directory))
    if os.name == "nt":
        from contextlib import ExitStack

        from tensor_grep.io import winsec

        current = Path(root.anchor)
        with ExitStack() as held:
            parent_final: str | None = None
            for index, name in enumerate((current.name, *root.parts[1:], *relative_parts)):
                if index:
                    current /= name
                handle = winsec.open_no_follow(
                    str(current), directory=True, share=3, raise_missing=True
                )
                if handle is None:
                    raise OSError(f"confined directory refuses link/junction parent: {current}")
                held.callback(winsec.close_handle, handle)
                final = winsec.final_path(handle)
                expected = str(
                    current if parent_final is None else Path(parent_final) / current.name
                )
                if final is None or _windows_path_key(final) != _windows_path_key(expected):
                    raise OSError(f"confined opened directory path changed: {current}")
                parent_final = final
            yield None
        return
    if os.name != "posix":
        raise OSError("confined directory pins require Windows or POSIX no-follow file APIs")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    descriptors: list[int] = []
    try:
        descriptors.append(os.open(root.anchor, flags))
        for name in expand_system_link(directory).parts[1:]:
            descriptors.append(os.open(name, flags, dir_fd=descriptors[-1]))
        yield descriptors[-1]
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


@contextmanager
def _borrow_or_pin_directory(
    root: Path, directory: Path, parent_fd: int | None
) -> Iterator[int | None]:
    if parent_fd is None:
        with pin_confined_directory(root, directory) as pinned:
            yield pinned
        return
    if os.name != "posix":
        raise OSError("borrowed parent descriptors require POSIX")
    duplicate = os.dup(parent_fd)
    try:
        with pin_confined_directory(root, directory) as pinned:
            if pinned is None:
                raise OSError("confined parent descriptor validation requires POSIX")
            opened = os.fstat(duplicate)
            expected = os.fstat(pinned)
            if not stat.S_ISDIR(opened.st_mode) or (opened.st_dev, opened.st_ino) != (
                expected.st_dev,
                expected.st_ino,
            ):
                raise OSError("borrowed parent descriptor differs from confined directory")
            yield duplicate
    finally:
        os.close(duplicate)


@overload
def validate_confined_path(
    root: Path,
    path: Path,
    *,
    allow_missing: bool = False,
    return_identity: Literal[False] = False,
) -> Path: ...


@overload
def validate_confined_path(
    root: Path,
    path: Path,
    *,
    allow_missing: bool = False,
    return_identity: Literal[True],
) -> tuple[Path, tuple[int, int, int, int, int, int]]: ...


def validate_confined_path(
    root: Path,
    path: Path,
    *,
    allow_missing: bool = False,
    return_identity: bool = False,
) -> Path | tuple[Path, tuple[int, int, int, int, int, int]]:
    """Validate lexical containment while progressively opening every existing component."""
    relative_parts = _confined_relative_parts(root, path, allow_root=True)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if os.name == "nt":
        from contextlib import ExitStack

        from tensor_grep.io import winsec

        directory_parts = [*root.parts[1:], *relative_parts[:-1]]
        with ExitStack() as held:
            current = Path(root.anchor)
            parent_final: str | None = None
            parent_handle = None
            for index, name in enumerate((current.name, *directory_parts)):
                if index:
                    current /= name
                try:
                    handle = winsec.open_no_follow(
                        str(current), directory=True, share=3, raise_missing=True
                    )
                except FileNotFoundError:
                    if allow_missing and index >= len(root.parts):
                        if return_identity:
                            raise
                        return path
                    raise
                if handle is None:
                    raise OSError(f"confined path refuses linked parent: {current}")
                held.callback(winsec.close_handle, handle)
                final = winsec.final_path(handle)
                expected = str(
                    current if parent_final is None else Path(parent_final) / current.name
                )
                if final is None or _windows_path_key(final) != _windows_path_key(expected):
                    raise OSError(f"confined opened parent path changed: {current}")
                parent_final = final
                parent_handle = handle
            if not relative_parts:
                if return_identity:
                    identity = winsec.file_id_info(parent_handle)
                    links = winsec.link_count(parent_handle)
                    if identity is None or links is None:
                        raise OSError("confined directory identity unavailable")
                    return path, (*identity, *identity, stat.S_IFDIR, links)
                return path
            try:
                leaf = winsec.open_no_follow(str(path), share=3, raise_missing=True)
                is_directory = False
            except FileNotFoundError:
                if allow_missing:
                    if return_identity:
                        raise
                    return path
                raise
            if leaf is None:
                leaf = winsec.open_no_follow(str(path), directory=True, share=3, raise_missing=True)
                is_directory = leaf is not None
            if leaf is None:
                raise OSError(f"confined path refuses linked leaf: {path}")
            held.callback(winsec.close_handle, leaf)
            if parent_final is None or not _windows_direct_child(
                winsec.final_path(leaf), parent_final, path.name
            ):
                raise OSError(f"confined leaf changed during validation: {path}")
            if return_identity:
                leaf_identity = winsec.file_id_info(leaf)
                parent_identity = winsec.file_id_info(parent_handle)
                links = winsec.link_count(leaf)
                if leaf_identity is None or parent_identity is None or links is None:
                    raise OSError("confined file identity unavailable")
                kind = stat.S_IFDIR if is_directory else stat.S_IFREG
                return path, (*leaf_identity, *parent_identity, kind, links)
    elif os.name == "posix":
        flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        descriptors: list[int] = []
        parents = expand_system_link(root.joinpath(*relative_parts[:-1])).parts[1:]
        trusted = len(parents) - len(relative_parts[:-1])
        try:
            descriptors.append(os.open(root.anchor, flags))
            for index, name in enumerate(parents):
                try:
                    descriptor = os.open(name, flags, dir_fd=descriptors[-1])
                except FileNotFoundError:
                    if allow_missing and index >= trusted:
                        if return_identity:
                            raise
                        return path
                    raise
                descriptors.append(descriptor)
            if not relative_parts:
                if return_identity:
                    info = os.fstat(descriptors[-1])
                    return path, (
                        info.st_dev,
                        info.st_ino,
                        info.st_dev,
                        info.st_ino,
                        stat.S_IFMT(info.st_mode),
                        info.st_nlink,
                    )
                return path
            try:
                leaf = os.stat(path.name, dir_fd=descriptors[-1], follow_symlinks=False)
            except FileNotFoundError:
                if allow_missing:
                    if return_identity:
                        raise
                    return path
                raise
            if stat.S_ISLNK(leaf.st_mode):
                raise OSError(f"confined path refuses linked leaf: {path}")
            if return_identity:
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0)
                    | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=descriptors[-1],
                )
                try:
                    opened = os.fstat(descriptor)
                    if (opened.st_dev, opened.st_ino) != (leaf.st_dev, leaf.st_ino):
                        raise OSError(f"confined leaf changed during validation: {path}")
                    parent_info = os.fstat(descriptors[-1])
                    return path, (
                        opened.st_dev,
                        opened.st_ino,
                        parent_info.st_dev,
                        parent_info.st_ino,
                        stat.S_IFMT(opened.st_mode),
                        opened.st_nlink,
                    )
                finally:
                    os.close(descriptor)
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    else:
        raise OSError("confined validation requires Windows or POSIX no-follow file APIs")
    return path


def read_confined(
    root: Path,
    path: Path,
    limit: int,
    *,
    require_single_link: bool = False,
    parent_fd: int | None = None,
) -> bytes:
    """Reject links/special files and read only through progressively pinned components."""
    _confined_relative_parts(root, path)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    with _borrow_or_pin_directory(root, path.parent, parent_fd) as opened_parent:
        if os.name == "nt":
            import msvcrt

            from tensor_grep.io import winsec

            leaf = winsec.open_no_follow(str(path), share=1, raise_missing=True)
            if leaf is None:
                raise OSError(f"symbol cache refuses non-regular source: {path}")
            try:
                msvcrt_mod: Any = msvcrt
                descriptor = msvcrt_mod.open_osfhandle(
                    leaf, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                )
            except BaseException:
                winsec.close_handle(leaf)
                raise
        elif opened_parent is not None:
            descriptor = os.open(
                path.name,
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_CLOEXEC", 0),
                dir_fd=opened_parent,
            )
        else:
            raise OSError("confined directory pin did not provide a usable parent")
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            _validate_read_stat(opened, path, limit, require_single_link)
            data = _read_limited_stream(stream, limit)
            after = os.fstat(stream.fileno())
        if os.name == "nt":
            current = after
        else:
            try:
                current = os.stat(path.name, dir_fd=opened_parent, follow_symlinks=False)
            except FileNotFoundError as exc:
                raise OSError(f"confined source changed during read: {path}") from exc
    observed = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    if (
        len(data) > limit
        or (
            require_single_link
            and (opened.st_nlink != 1 or after.st_nlink != 1 or current.st_nlink != 1)
        )
        or observed
        != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
        or (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino)
        or not stat.S_ISREG(current.st_mode)
        or getattr(current, "st_file_attributes", 0) & 0x400
    ):
        raise OSError(f"symbol cache source changed during read: {path}")
    return data


def stat_confined(root: Path, path: Path) -> os.stat_result:
    """Inspect one confined leaf without following parent or leaf links.

    POSIX uses ``fstatat`` relative to a pinned parent dirfd. Windows retains the no-reparse
    directory chain and opens the leaf with no-follow semantics before reading its handle stat.
    """
    relative_parts = _confined_relative_parts(root, path)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if os.name == "posix":
        with pin_confined_directory(root, path.parent) as parent_fd:
            if parent_fd is None:
                raise OSError("confined parent pin did not provide a usable directory descriptor")
            return os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
    if os.name != "nt":
        raise OSError("confined metadata inspection requires Windows or POSIX no-follow APIs")

    import msvcrt
    from contextlib import ExitStack

    from tensor_grep.io import winsec

    directory_parts = [*root.parts[1:], *relative_parts[:-1]]
    current = Path(root.anchor)
    parent_final: str | None = None
    with ExitStack() as held:
        for index, name in enumerate((current.name, *directory_parts)):
            if index:
                current /= name
            handle = winsec.open_no_follow(
                str(current), directory=True, share=3, raise_missing=True
            )
            if handle is None:
                raise OSError(f"confined metadata refuses linked parent: {current}")
            held.callback(winsec.close_handle, handle)
            final = winsec.final_path(handle)
            expected = str(current if parent_final is None else Path(parent_final) / current.name)
            if final is None or _windows_path_key(final) != _windows_path_key(expected):
                raise OSError(f"confined metadata parent changed: {current}")
            parent_final = final

        handle = winsec.open_no_follow(str(path), share=1, raise_missing=True)
        if handle is None:
            handle = winsec.open_no_follow(str(path), directory=True, share=3, raise_missing=True)
        if handle is None:
            raise OSError(f"confined metadata refuses linked leaf: {path}")
        descriptor = None
        try:
            final = winsec.final_path(handle)
            if parent_final is None or not _windows_direct_child(final, parent_final, path.name):
                raise OSError(f"confined metadata leaf changed: {path}")
            msvcrt_mod: Any = msvcrt
            descriptor = msvcrt_mod.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            handle = None
            return os.fstat(descriptor)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            elif handle is not None:
                winsec.close_handle(handle)


def publish_confined(
    root: Path,
    path: Path,
    data: bytes,
    *,
    only_if_missing: bool = False,
    before_create: Callable[[], None] | None = None,
    temp_ready: Callable[[int, Path], None] | None = None,
    before_publish: Callable[[], None] | None = None,
    on_published: Callable[[], None] | None = None,
    parent_fd: int | None = None,
    expected_parent_identity: tuple[int, int] | None = None,
    expected_file_identity: tuple[int, int] | None = None,
    running_program: bool = False,
) -> tuple[int, int]:
    """Publish rebuildable advisory bytes; this is not a same-user filesystem CAS boundary.

    Absent targets use atomic no-clobber publication. Existing-target identity is checked,
    but a same-user mutator can swap it between that check and rename; the raced directory
    entry may be replaced. Replacement never writes through an existing inode/hardlink.
    Windows binds the source through its held rename handle. POSIX detects source substitution
    after publication and refuses success, but cannot guarantee arbitrary same-user mutation
    was never briefly visible. Cooperative cache writers must use cache_lock.

    A supplied POSIX parent descriptor is borrowed: only its owned duplicate is closed.
    """
    _confined_relative_parts(root, path)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    with _borrow_or_pin_directory(root, path.parent, parent_fd) as opened_parent:
        if opened_parent is None:
            parent_info = path.parent.stat()
            try:
                info = path.lstat()
            except FileNotFoundError:
                info = None
        else:
            parent_info = os.fstat(opened_parent)
            try:
                info = os.stat(path.name, dir_fd=opened_parent, follow_symlinks=False)
            except FileNotFoundError:
                info = None
        if (
            expected_parent_identity is not None
            and (
                parent_info.st_dev,
                parent_info.st_ino,
            )
            != expected_parent_identity
        ):
            raise OSError(f"confined parent identity changed: {path.parent}")
        identity = (
            (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) if info is not None else None
        )
        if expected_file_identity is not None and (
            identity is None or identity[:2] != expected_file_identity
        ):
            raise OSError(f"confined file identity changed before rollback: {path}")
        if info is not None:
            if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise OSError(f"symbol cache refuses linked cache: {path}")
            if only_if_missing:
                raise FileExistsError(f"symbol cache metadata already exists: {path}")
        if opened_parent is None:
            owned_identity = _publish_windows(
                path,
                data,
                identity,
                before_create,
                temp_ready,
                before_publish,
                on_published,
                getattr(expected_file_identity, "replace_open_target", False),
                running_program,
            )
        else:
            temporary = sibling_name(path.name, f".{uuid4().hex}.tmp")
            descriptor = None
            try:
                if before_create is not None:
                    before_create()
                descriptor = os.open(
                    temporary,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=opened_parent,
                )
                opened = os.fstat(descriptor)
                owned_identity = (opened.st_dev, opened.st_ino)
                with os.fdopen(descriptor, "wb", closefd=False) as stream:
                    stream.write(data)
                    stream.flush()
                if temp_ready is not None:
                    temp_ready(descriptor, path.parent / temporary)
                os.fsync(descriptor)
                if identity is None:
                    if before_publish is not None:
                        before_publish()
                    os.link(
                        temporary,
                        path.name,
                        src_dir_fd=opened_parent,
                        dst_dir_fd=opened_parent,
                        follow_symlinks=False,
                    )
                else:
                    if before_publish is not None:
                        before_publish()
                    current = os.stat(path.name, dir_fd=opened_parent, follow_symlinks=False)
                    if (
                        current.st_dev,
                        current.st_ino,
                        current.st_size,
                        current.st_mtime_ns,
                    ) != identity:
                        raise OSError("symbol cache changed before publication")
                    os.replace(
                        temporary,
                        path.name,
                        src_dir_fd=opened_parent,
                        dst_dir_fd=opened_parent,
                    )
                if on_published is not None:
                    on_published()
                _verify_published(opened_parent, path.name, descriptor, owned_identity, data)
                os.fsync(opened_parent)
            finally:
                try:
                    if descriptor is not None:
                        _cleanup_owned_temp(opened_parent, temporary, descriptor)
                finally:
                    if descriptor is not None:
                        os.close(descriptor)
    return owned_identity


def _restore_quarantined_file(parent_fd: int, quarantine: str, name: str) -> None:
    os.link(
        quarantine,
        name,
        src_dir_fd=parent_fd,
        dst_dir_fd=parent_fd,
        follow_symlinks=False,
    )
    os.unlink(quarantine, dir_fd=parent_fd)


def _unlink_expected_file_at(
    parent_fd: int,
    name: str,
    path: Path,
    expected_identity: tuple[int, int],
    *,
    allow_reparse: bool = False,
) -> None:
    # POSIX has no unlink-by-handle; quarantine still ends in a name-based unlink.
    quarantine = sibling_name(name, f".{uuid4().hex}.undo")
    os.rename(name, quarantine, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
    descriptor = None
    try:
        current = os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)
        is_reparse = stat.S_ISLNK(current.st_mode) or bool(
            getattr(current, "st_file_attributes", 0) & 0x400
        )
        if (current.st_dev, current.st_ino) != expected_identity or (
            not stat.S_ISREG(current.st_mode) and not (allow_reparse and is_reparse)
        ):
            raise OSError(f"confined leaf identity changed: {path}")
        if not is_reparse:
            descriptor = os.open(
                quarantine,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                dir_fd=parent_fd,
            )
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino) != expected_identity
            ):
                raise OSError(f"confined leaf identity changed: {path}")
        os.unlink(quarantine, dir_fd=parent_fd)
    except BaseException as exc:
        try:
            _restore_quarantined_file(parent_fd, quarantine, name)
        except OSError as restore_error:
            raise OSError(
                f"confined rollback left a changed leaf at {path.parent / quarantine}"
            ) from restore_error
        raise exc
    finally:
        if descriptor is not None:
            os.close(descriptor)


def unlink_confined_at(
    parent_fd: int, name: str, path: Path, expected_identity: tuple[int, int]
) -> None:
    """Identity-bound POSIX unlink beneath a caller-held confined directory descriptor."""
    if os.name != "posix" or Path(name).name != name or name in {"", ".", ".."}:
        raise OSError("descriptor-relative confined unlink is unavailable")
    _unlink_expected_file_at(parent_fd, name, path, expected_identity)


def _remove_confined(
    root: Path,
    path: Path,
    *,
    directory: bool,
    expected_parent_identity: tuple[int, int] | None = None,
    expected_file_identity: tuple[int, int] | None = None,
    allow_reparse_leaf: bool = False,
) -> None:
    _confined_relative_parts(root, path)
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if directory and expected_file_identity is not None:
        raise ValueError("directory removal cannot use a regular-file identity")
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    kind = "directory" if directory else "regular file"
    with pin_confined_directory(root, path.parent) as parent_fd:
        parent_info = path.parent.stat() if parent_fd is None else os.fstat(parent_fd)
        if (
            expected_parent_identity is not None
            and (
                parent_info.st_dev,
                parent_info.st_ino,
            )
            != expected_parent_identity
        ):
            raise OSError(f"confined parent identity changed: {path.parent}")
        if parent_fd is None:
            if expected_file_identity is not None:
                from tensor_grep.io.windows_publication import unlink_open

                unlink_open(path, expected_file_identity, allow_reparse=allow_reparse_leaf)
            else:
                info = path.lstat()
                if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                    raise OSError(f"confined removal refuses non-{kind}: {path}")
                path.rmdir() if directory else path.unlink()
        else:
            info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
            is_reparse = stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & 0x400
            )
            if not expected(info.st_mode) and not (
                not directory and allow_reparse_leaf and is_reparse
            ):
                raise OSError(f"confined removal refuses non-{kind}: {path}")
            if (
                expected_file_identity is not None
                and (
                    info.st_dev,
                    info.st_ino,
                )
                != expected_file_identity
            ):
                raise OSError(f"confined leaf identity changed: {path}")
            if directory:
                os.rmdir(path.name, dir_fd=parent_fd)
            elif expected_file_identity is not None:
                _unlink_expected_file_at(
                    parent_fd,
                    path.name,
                    path,
                    expected_file_identity,
                    allow_reparse=allow_reparse_leaf,
                )
            else:
                os.unlink(path.name, dir_fd=parent_fd)


def unlink_confined(
    root: Path,
    path: Path,
    *,
    expected_parent_identity: tuple[int, int] | None = None,
    expected_file_identity: tuple[int, int] | None = None,
    allow_reparse_leaf: bool = False,
) -> None:
    """Unlink a confined regular file, optionally binding rollback to both identities."""
    _remove_confined(
        root,
        path,
        directory=False,
        expected_parent_identity=expected_parent_identity,
        expected_file_identity=expected_file_identity,
        allow_reparse_leaf=allow_reparse_leaf,
    )


def rmdir_confined(root: Path, path: Path) -> None:
    """Remove an empty real directory beneath root relative to a retained parent."""
    _remove_confined(root, path, directory=True)


def prepare_directory(root: Path, directory: Path, *, mode: int = 0o777) -> None:
    """Create only known cache components, refusing pre-existing links and junctions."""
    relative_parts = _confined_relative_parts(root, directory, allow_root=True)
    root = Path(os.path.abspath(root))
    directory = Path(os.path.abspath(directory))
    for count in range(1, len(relative_parts) + 1):
        current = root.joinpath(*relative_parts[:count])
        with pin_confined_directory(root, current.parent) as parent_fd:
            if parent_fd is None:
                from tensor_grep.io import winsec

                try:
                    current.mkdir(mode=mode)
                except FileExistsError:
                    pass
                handle = winsec.open_no_follow(str(current), directory=True, share=3)
                if handle is None:
                    raise OSError(f"confined directory refuses link/junction parent: {current}")
                winsec.close_handle(handle)
            else:
                try:
                    os.mkdir(current.name, mode=mode, dir_fd=parent_fd)
                except FileExistsError:
                    pass
                info = os.stat(current.name, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    raise OSError(f"confined directory refuses link/junction parent: {current}")
