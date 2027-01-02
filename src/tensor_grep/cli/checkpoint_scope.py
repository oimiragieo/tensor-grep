"""Checkpoint path rules: `--paths` confinement and what undo may overwrite or remove.

Split out of ``checkpoint_store.py`` (file-size ratchet), mirroring ``checkpoint_retention.py``.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import os
import stat
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from tensor_grep.cli.checkpoint_retention import _created_at_sort_key
from tensor_grep.io.confined import read_confined, sibling_name

_JUNCTION = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT


def linked_parent(root: Path, rel_paths: Iterable[str]) -> str | None:
    """The first folder between ``root`` and one of ``rel_paths`` that is a link or junction.

    Writing or removing below one reaches files under another name.
    """
    seen: set[Path] = set()
    for rel in rel_paths:
        folder = root
        for part in PurePosixPath(rel).parts[:-1]:
            folder = folder / part
            if folder in seen:
                continue
            try:
                info = folder.lstat()
            except (FileNotFoundError, NotADirectoryError):
                break
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _JUNCTION:
                return folder.relative_to(root).as_posix()
            seen.add(folder)
    return None


@dataclass
class SavedCopies:
    """What undo kept before it overwrote or removed it."""

    folder: Path | None = None
    files: list[str] = field(default_factory=list)
    # What each file held when it was looked at. ``None``: this undo keeps no copies.
    digests: dict[Path, bytes] | None = None

    def where(self) -> str:
        """A sentence for the error of a failed undo."""
        return f" Copies of the current files are in {self.folder}." if self.folder else ""

    def name_in(self, *errors: BaseException | None) -> None:
        for error in errors:
            if error is not None and self.folder:
                error.add_note(self.where().strip())

    def check(self, path: Path, current: object) -> None:
        """Refuse to destroy ``current`` unless it is what was looked at."""
        if current is not None and self.digests is not None:
            if self.digests.get(path) != _digest_of(current):
                raise OSError(f"{str(path)!r} changed during undo, so it was left as it is")


def _digest_of(content: Any) -> bytes:
    """Of a file's bytes, or of a link's target text."""
    data = content if isinstance(content, bytes) else os.fsencode(content.target)
    return hashlib.sha256(data).digest()


def _private_folder(folder: Path) -> None:
    if sys.platform != "win32":
        folder.mkdir(mode=0o700, exist_ok=True)
        return
    from tensor_grep.io import winsec

    sid = winsec.current_user_sid()
    if sid is None or not winsec.create_directory_restricted(str(folder), sid):
        raise OSError(f"cannot create the owner-only folder {str(folder)!r}")


def _keep_git_away(root: Path, folder: Path) -> None:
    """``folder/.gitignore`` holds ``*``: the copies can hold what the project ignores, and not
    every checkpoint has the ``.git/info/exclude`` entry (native tg writes none).
    """
    from tensor_grep.cli import checkpoint_undo_io

    marker = folder / ".gitignore"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{str(marker)!r} is not a regular file")
        if marker.read_bytes() == b"*\n":
            return
        marker.unlink()
    checkpoint_undo_io._write_for_this_user(root, marker, b"*\n")


def _is_private(folder: Path) -> bool:
    """Whether the folder is this user's alone, so that its copies can be relied on."""
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_reparse_tag", 0) == _JUNCTION:
        return False
    if sys.platform != "win32":
        if info.st_uid != os.getuid():
            return False
        folder.chmod(0o700)  # a Windows drive under WSL shows 0777 whatever is set
        return True
    from tensor_grep.io import winsec

    handle = winsec.open_no_follow(str(folder), directory=True)
    if handle is None:
        return False
    try:
        queried = winsec.owner_and_dacl_sids(handle)
    finally:
        winsec.close_handle(handle)
    return queried is not None and set(queried[1]) == {winsec.current_user_sid()}


def _holds(root: Path, copy: Path, content: bytes) -> bool:
    try:
        return read_confined(root, copy, len(content), require_single_link=False) == content
    except (OSError, ValueError):
        return False


def _new_folder(root: Path, base: Path) -> Path:
    name = f"{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid4().hex[:4]}"
    if found := linked_parent(root, [(base / name / "x").relative_to(root).as_posix()]):
        raise OSError(f"{found!r} is a link")
    _private_folder(base / name)
    return base / name


def _keep(root: Path, base: Path, needed: list[tuple[str, bytes]]) -> Path:
    """The folder that holds every (name, content) of ``needed``.

    A retry of a failed undo finds them in an earlier folder and writes nothing. Otherwise a
    new folder links to the copies that exist and writes the others. Nothing is ever replaced.
    """
    if found := linked_parent(root, [(base / "x").relative_to(root).as_posix()]):
        raise OSError(f"{found!r} is a link")
    _private_folder(base)
    _keep_git_away(root, base)  # before any copy, also where an earlier folder is reused
    earlier: dict[str, Path] = {}
    # shortcut: only the three newest folders are searched; more if retries alternate more
    old = sorted((p for p in base.iterdir() if p.is_dir()), reverse=True)[:3]
    for folder in old:
        if linked_parent(root, [(folder / "x").relative_to(root).as_posix()]):
            continue
        if not _is_private(folder):
            continue
        held = [(name, folder / name) for name, data in needed if _holds(root, folder / name, data)]
        if len(held) == len(needed):
            return folder
        for name, copy in held:
            earlier.setdefault(name, copy)
    from tensor_grep.cli import checkpoint_undo_io

    new = _new_folder(root, base)
    try:
        for name, content in needed:
            copy = new / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            if name in earlier:
                try:
                    os.link(earlier[name], copy)
                    continue
                except OSError:
                    pass  # no hard links on this drive
            checkpoint_undo_io._write_for_this_user(root, copy, content)
    except (OSError, ValueError) as exc:
        exc.add_note(f"Some copies are in {new}.")
        raise
    return new


def _with_parents(rel: str) -> tuple[PurePosixPath, ...]:
    path = PurePosixPath(rel)
    return (path, *path.parents)


def _link_copy_name(rel: str, taken: set[str]) -> str:
    """``rel`` + ``.link``, or a numbered form where a file or folder of the project has that."""
    head, slash, name = rel.rpartition("/")
    for number in itertools.count():
        suffix = f".{number}.link" if number else ".link"
        copy = f"{head}{slash}{sibling_name(name, suffix, prefix='')}"
        if copy.casefold() not in taken:
            break
    taken.add(copy.casefold())
    return copy


def save_current(
    root: Path,
    storage: Path,
    doomed: Iterable[tuple[str, Path, Path | None]],
) -> SavedCopies:
    """Keep copies of what undo is about to destroy in a folder below ``storage``/saved.

    ``doomed`` holds (relative path, file there now, snapshot copy that replaces it or ``None``
    when it is removed). A file that already equals its snapshot copy needs none. Runs before
    any change, so a copy that cannot be made stops the undo. Nothing here is ever deleted.
    """
    saved = SavedCopies(digests={})
    assert saved.digests is not None
    needed: list[tuple[str, bytes]] = []
    doomed = list(doomed)
    taken = {str(name).casefold() for rel, *_ in doomed for name in _with_parents(rel)}
    for rel, path, snapshot in doomed:
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        link = stat.S_ISLNK(info.st_mode)
        if link:
            content = os.fsencode(os.readlink(path))
        elif stat.S_ISREG(info.st_mode):
            content = path.read_bytes()
        else:
            continue  # nothing of its own to lose; the commit phase refuses it
        saved.digests[path] = hashlib.sha256(content).digest()
        if snapshot is not None and snapshot.is_symlink() == link:
            kept = os.fsencode(os.readlink(snapshot)) if link else snapshot.read_bytes()
            if kept == content:
                continue
        needed.append((_link_copy_name(rel, taken) if link else rel, content))
        saved.files.append(rel)
    if needed:
        saved.folder = _keep(root, storage / "saved", needed)
    saved.files.sort()
    return saved


def paths_modified_since_checkpoint(
    created_at: str, resolved_targets: dict[str, Path]
) -> tuple[list[str], list[str]]:
    """Which targets were modified AFTER the checkpoint was taken (task #308).

    `created_at` is an ISO time, or whole epoch seconds from a native `tg run --checkpoint`;
    there the fraction is unknown, so files from that same second are not claimed.

    mtime, not content hashing, is the discriminator on purpose. "Differs from the snapshot" is
    the NORMAL case for undo and would flag every file every time, which is noise rather than
    signal. "Changed since the checkpoint was taken" is the thing a caller cannot otherwise see.

    Fails OPEN, deliberately and narrowly: an unparseable timestamp or an unstattable file yields
    NO claim rather than a false one. This function only ever adds disclosure -- it gates no
    behaviour, so a missing entry costs a caller information, while a fabricated entry would tell
    them a file was clobbered when it was not. Under-claiming is the safer error here, and it is
    the opposite of the fail-closed rule that applies to completeness fields.
    """
    known, threshold, raw_time = _created_at_sort_key(created_at)
    if not known:
        return [], []
    if raw_time.isdigit():
        threshold += 1

    diverged: list[str] = []
    unchecked: list[str] = []
    for rel_path, target in resolved_targets.items():
        try:
            if target.is_file() and target.stat().st_mtime > threshold:
                diverged.append(rel_path)
        except OSError:
            # Record unreadable files so missing mtime evidence is disclosed instead of dropped.
            unchecked.append(rel_path)
    return sorted(diverged), sorted(unchecked)


def prune_emptied_folders(
    root: Path, removed: list[Path], storage: Path, scoped_paths: list[str] | None
) -> None:
    """Remove the folders that removing ``removed`` left empty."""
    for directory in undo_prune_candidates(root, removed):
        # Never follow/remove symlinks: is_dir() follows links to dirs.
        if directory.is_symlink() or not directory.is_dir() or directory == storage:
            continue
        try:
            relative = directory.relative_to(root)
        except ValueError:
            continue
        if any(part in {".git", storage.name} for part in relative.parts):
            continue
        if scoped_paths is not None and not matches_scoped_paths(relative.as_posix(), scoped_paths):
            continue
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            pass


def resolved_rel_within(root_resolved: Path, target: Path) -> str | None:
    """POSIX path of ``target`` (symlinks resolved) relative to the root, or None if it escapes."""
    resolved = target.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        return None
    return resolved.relative_to(root_resolved).as_posix()


def matches_scoped_paths(rel_entry: str, scoped_list: list[str]) -> bool:
    """Return True if rel_entry matches or is contained within any of scoped_list."""
    norm_entry = Path(rel_entry).as_posix()
    for s in scoped_list:
        norm_s = Path(s).as_posix()
        if norm_s in (".", ""):
            return True
        if norm_entry == norm_s or norm_entry.startswith(norm_s.rstrip("/") + "/"):
            return True
    return False


def scope_violation(
    root_resolved: Path, target: Path, rel: str, scoped: list[str], what: str
) -> str | None:
    """Scoped undo pre-flight. ``target`` must resolve inside the root AND inside ``scoped``, so an
    in-scope symlink/junction cannot redirect a restore or delete onto an unselected file.
    Returns the refusal message, or None when the target is confined."""
    resolved_rel = resolved_rel_within(root_resolved, target)
    if resolved_rel is None:
        return f"{what} {rel!r} escapes checkpoint root: {target.resolve()}"
    if not matches_scoped_paths(resolved_rel, scoped):
        return (
            f"{what} {rel!r} resolves to {resolved_rel!r}, which escapes the scoped paths: {scoped}"
        )
    return None


def undo_prune_candidates(root: Path, removed: list[Path]) -> list[Path]:
    """Directories undo itself may have emptied: the ancestors (below ``root``) of files it
    removed, deepest first. A pre-existing empty directory undo never touched is not a candidate
    (F-04)."""
    found: set[Path] = set()
    for removed_path in removed:
        for parent in removed_path.parents:
            if parent == root or root not in parent.parents:
                break
            found.add(parent)
    return sorted(found, key=lambda d: len(d.parts), reverse=True)


def paths_added_since(entries: Mapping[str, bool], current: Iterable[str]) -> set[str]:
    """Current paths without an entry. A saved file under a new case is no new file on Windows."""
    saved_names = {os.path.normcase(path) for path, exists in entries.items() if exists}
    return {p for p in current if p not in entries and os.path.normcase(p) not in saved_names}


def _content_digest(path: Path) -> bytes:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").digest()


def unsaved_paths(
    root: Path, snapshot_dir: Path, metadata: Mapping[str, Any], new_paths: Iterable[str]
) -> list[str]:
    """Those of ``new_paths`` that may be older than the checkpoint, which saved no copy.

    A file that git ignored at create time looks new once the rules change or it is added or
    renamed. Kept is what the checkpoint recorded as ignored or as a nested repository, and
    what has an older file time, unless it is a saved file under a new name. A checkpoint
    without the record keeps every new path when an ignore file differs.
    """
    entries: dict[str, bool] = metadata["entries"]
    saved = {path for path, exists in entries.items() if exists}
    # Git also lists a staged file that is gone.
    new_paths = {path for path in new_paths if os.path.lexists(root / path)}
    ignored = metadata.get("ignored_paths")
    nested = metadata.get("skipped_nested_repos")
    known = {f"{item.rstrip('/')}/" for item in nested or [] if isinstance(item, str)}
    if isinstance(ignored, list):
        known.update(item for item in ignored if isinstance(item, str))
    known = {os.path.normcase(item) for item in known}

    def recorded(path: str) -> bool:
        parents = PurePosixPath(path).parents
        return any(os.path.normcase(name) in known for name in (path, *(f"{p}/" for p in parents)))

    def content(path: Path) -> str | bytes | None:  # never reads through a link
        if path.is_symlink():
            return os.readlink(path)
        return _content_digest(path) if path.is_file() else None

    rules = [p for p in {*entries, *new_paths} if p.split("/")[-1] == ".gitignore"]
    # Only a Git snapshot leaves files out by ignore rule.
    if (
        metadata.get("mode") != "filesystem-snapshot"
        and not isinstance(ignored, list)
        and any(content(root / p) != content(snapshot_dir / p) for p in rules)
    ):
        kept = new_paths
    else:
        time_known, created, raw_time = _created_at_sort_key(str(metadata.get("created_at")))
        # A native checkpoint stores whole seconds.
        created = created + raw_time.isdigit() if time_known else math.inf
        missing: dict[int, list[Path]] = defaultdict(list)
        for path in saved:
            copy = snapshot_dir / path
            if not os.path.lexists(root / path) and copy.is_file() and not copy.is_symlink():
                missing[copy.stat().st_size].append(copy)
        digests: dict[int, set[bytes]] = {}

        def older(path: str) -> bool:
            info = (root / path).lstat()
            if min(info.st_mtime, info.st_ctime) >= created:  # Windows: st_ctime is the creation
                return False
            size = info.st_size
            if size not in missing or not stat.S_ISREG(info.st_mode):
                return True
            if size not in digests:
                digests[size] = {_content_digest(copy) for copy in missing[size]}
            return _content_digest(root / path) not in digests[size]

        kept = {path for path in new_paths if recorded(path) or older(path)}
    folders = {os.path.normcase(str(p)) for path in saved for p in PurePosixPath(path).parents}
    for path in kept:
        if os.path.normcase(path) in folders:
            raise FileExistsError(
                f"undo needs the folder {path!r}, but a file has that name now and this "
                "checkpoint did not save it; move the file and try again. No files were modified."
            )
    return sorted(kept)


def validate_scoped_paths(
    metadata: Mapping[str, object],
    metadata_path: Path,
    error_cls: type[Exception] = ValueError,
) -> list[str] | None:
    """Validate optional ``scoped_paths`` metadata as ``None`` or ``list[str]``."""
    if "scoped_paths" not in metadata:
        return None
    raw_scoped_paths = metadata["scoped_paths"]
    if isinstance(raw_scoped_paths, list) and all(
        isinstance(item, str) for item in raw_scoped_paths
    ):
        return raw_scoped_paths
    raise error_cls(f"checkpoint metadata is malformed: {metadata_path}")
