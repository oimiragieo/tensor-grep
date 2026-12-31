"""What tg checks and pins before it starts git inside a project.

git obeys the repository's own configuration, so an extracted or cloned project could name a
program to run or a host to contact. Settings that have an "off" value are pinned through
``GIT_CONFIG_*``; they outrank every config file and are inherited by git's child processes.
Everything else is read first, one file at a time with ``git config -f``, and git is refused:

* altogether, when a path git would open leaves this drive or computer, or the check itself fails;
* for commands that read the working tree, when the project defines a program that they would run.

The user's own and the system configuration are not inspected.
"""

from __future__ import annotations

import codecs
import hashlib
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import cast

from tensor_grep.cli.subprocess_policy import configured_git_timeout_seconds
from tensor_grep.io.project_path import join_project_path

_PINS = (
    ("core.quotepath", "false"),
    ("core.fsmonitor", "false"),
    ("core.hooksPath", "/dev/null"),
    ("core.sshCommand", "false"),
    ("core.askPass", ""),
    ("core.pager", "cat"),
    ("core.editor", "false"),
    ("credential.helper", ""),
    ("log.showSignature", "false"),
    ("submodule.recurse", "false"),
    # A folder inside the project that merely looks like a bare repository is not one.
    ("safe.bareRepository", "explicit"),
)
# `git lfs install --local` writes these.
_LFS_COMMANDS = frozenset({
    "git-lfs clean -- %f",
    "git-lfs smudge -- %f",
    "git-lfs smudge --skip -- %f",
    "git-lfs filter-process",
    "git-lfs filter-process --skip",
})
# Project settings that change what the user's own LFS filter runs or writes to.
_LFS_UNSAFE = ("lfs.extension.", "lfs.storage")
_PATH_KEYS = frozenset({
    "core.worktree",
    "core.excludesfile",
    "core.attributesfile",
    "diff.orderfile",
    "extensions.refstorage",
    "mailmap.file",
})
# Config files and alternates of one repository; then repositories (submodules) altogether.
_LIMIT = 100
_REPOSITORIES = 1000
_MAX_BYTES = 16 * 1024 * 1024  # one file of git's own settings
_HEAD = re.compile(rb"ref:\s*refs/|[0-9a-fA-F]{40}")


class GitRefused(OSError):
    """git was not started; the message says why."""


class _Unfinished(GitRefused):
    """The check itself did not end, so it says nothing about the project."""


# (git, repositories) -> (stamps of everything the check looked at, verdict)
_checked: dict[tuple[object, ...], tuple[dict[Path, object], str | None]] = {}


def pinned_env(env: dict[str, str]) -> dict[str, str]:
    """``env`` with every transport off and the settings above applied.

    ``safe.directory`` entries already in ``env`` are the user's own and are kept.
    """
    pins = []
    count = env.get("GIT_CONFIG_COUNT", "")
    for number in range(int(count) if count.isdecimal() else 0):
        key = env.get(f"GIT_CONFIG_KEY_{number}", "")
        if key.lower() == "safe.directory":
            pins.append((key, env.get(f"GIT_CONFIG_VALUE_{number}", "")))
    for name in [n for n in env if n.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]:
        del env[name]
    pins += _PINS
    env["GIT_CONFIG_COUNT"] = str(len(pins))
    for index, (key, value) in enumerate(pins):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    # No protocol is called "none": this also stops the fetch a partial clone starts on its own.
    env["GIT_ALLOW_PROTOCOL"] = "none"
    env["GIT_NO_LAZY_FETCH"] = "1"
    return env


def _link(path: Path) -> str | None:
    try:
        return os.readlink(path)
    except OSError:
        return None


def _read(path: Path) -> bytes:
    """The content of ``path``, which the project controls: never waits and never reads on."""
    found = os.stat(path)
    if stat.S_ISCHR(found.st_mode) and os.path.samestat(found, os.stat(os.devnull)):
        return b""
    if stat.S_ISREG(found.st_mode):  # opening a device can already do something
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                data = handle.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise GitRefused(
                        f"git was not started: {path} is larger than {_MAX_BYTES} bytes"
                    )
                return data
    raise GitRefused(f"git was not started: {path} is not an ordinary file")


def _stamp(path: Path, *, index: bool = False) -> object:
    """What ``path`` holds now: the content of a file, links followed."""
    link = _link(path)
    try:
        found = os.stat(path)
        if stat.S_ISDIR(found.st_mode):
            return link, "folder", os.access(path, os.X_OK)
        # The index can be large, and a change to it only adds or removes submodules.
        if index:
            return link, "index", found.st_mtime_ns, found.st_size, found.st_ino
        return link, hashlib.sha256(_read(path)).digest()
    except GitRefused:
        raise
    except OSError:
        return link, None


def _unchanged(path: Path, stamp: object) -> bool:
    # A link that now leads elsewhere is not followed to compare it.
    try:
        return (
            isinstance(stamp, tuple)
            and _link(path) == stamp[0]
            and _stamp(path, index=stamp[1] == "index") == stamp
        )
    except GitRefused:
        return False


def _is_repository(repo: Path) -> bool:
    """Whether git stops at ``repo/.git`` instead of looking further up. When unsure: no."""
    git_dir = repo / ".git"
    try:
        if git_dir.is_file():
            git_dir = repo / _read(git_dir).decode("utf-8").removeprefix("gitdir:").strip()
        common = git_dir
        if (git_dir / "commondir").is_file():
            common = git_dir / _read(git_dir / "commondir").decode("utf-8").strip()
        head = git_dir / "HEAD"
        return (
            _link(head) is None
            and _HEAD.match(_read(head)[:255]) is not None
            and (common / "objects").is_dir()
            and (common / "refs").is_dir()
        )
    except (OSError, UnicodeDecodeError):
        return False


class _Inspection:
    def __init__(self, git: str, env: dict[str, str], deadline_monotonic: float | None) -> None:
        self.git = git
        # The whole check gets no more than one git command would.
        limit = time.monotonic() + configured_git_timeout_seconds()
        self.deadline_monotonic = min(
            limit, limit if deadline_monotonic is None else deadline_monotonic
        )
        self.env = pinned_env(env)
        self.stamps: dict[Path, object] = {}
        self.program: str | None = None
        self.configs: set[Path] = set()
        self.stores: set[Path] = set()

    def in_time(self) -> float:
        """The seconds left; the project decides how much there is to check."""
        left = self.deadline_monotonic - time.monotonic()
        if left <= 0:
            raise _Unfinished("git was not started: the deadline passed during its settings check")
        return left

    def exists(self, path: Path, *, index: bool = False) -> bool:
        self.in_time()
        hop = path
        for _ in range(10):  # each link of a chain is checked before anything follows it
            target = _link(hop)
            if target is None:
                break
            hop = self.local(hop.parent, target, path, other_drive=True)
        else:
            raise GitRefused(f"git was not started: too many links at {path}")
        self.stamps[path] = _stamp(path, index=index)
        return os.path.lexists(path)

    def local(self, base: Path, value: str, source: Path, *, other_drive: bool = False) -> Path:
        self.in_time()
        found = join_project_path(base, value, other_drive=other_drive)
        if found is None:
            raise GitRefused(
                f"git was not started: {source} names a path on another drive or computer"
            )
        return found

    def text(self, path: Path) -> str:
        try:
            return _read(path).decode("utf-8")
        except GitRefused:
            raise
        except (OSError, UnicodeDecodeError) as exc:
            raise GitRefused(f"git was not started: cannot read {path}: {exc}") from exc

    def output(self, cwd: Path, *args: str) -> bytes:
        timeout = self.in_time()
        try:
            done = subprocess.run(
                [self.git, *args],
                cwd=cwd,
                env=self.env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.in_time()
            raise _Unfinished(f"git was not started: its settings check failed: {exc}") from exc
        if done.returncode != 0:
            detail = done.stderr.decode("utf-8", errors="replace").strip()
            raise GitRefused(f"git was not started: its settings check failed: {detail}")
        return done.stdout

    def config(self, path: Path, git_dir: Path, worktree: list[Path]) -> None:
        if path in self.configs or not self.exists(path):
            return
        if len(self.configs) >= _LIMIT:
            raise GitRefused(f"git was not started: too many included config files at {path}")
        self.configs.add(path)
        # Started outside the project: git only parses the file and opens nothing it names.
        listed = self.output(
            Path(self.git).parent, "config", "-f", str(path), "--no-includes", "-z", "--list"
        )
        # A value in another encoding (a user name) is no reason to refuse; a path in one is.
        for entry in listed.decode("utf-8", errors="surrogateescape").split("\0")[:-1]:
            self.in_time()
            key, _, value = entry.partition("\n")
            section, name = key.split(".", 1)[0], key.rsplit(".", 1)[-1]
            include = key == "include.path" or (section == "includeif" and name == "path")
            if include or key in _PATH_KEYS:
                # `~` is the user's own folder; `%(prefix)` is git's.
                if not value or value.startswith("%(prefix)"):
                    continue
                if value != value.encode("utf-8", "replace").decode():
                    raise GitRefused(f"git was not started: {path} holds an unreadable path")
                if value.startswith("~"):
                    target = Path(os.path.expanduser(value))
                elif key == "core.worktree":
                    target = self.local(git_dir, value, path, other_drive=True)
                    worktree[:] = [target]
                else:
                    target = self.local(path.parent, value.partition("://")[2] or value, path)
                if include:
                    self.config(target, git_dir, worktree)
            elif (
                section == "filter"
                and name in ("clean", "smudge", "process")
                and value not in _LFS_COMMANDS
            ) or (section == "hook" and name == "command"):
                self.program = self.program or _program(path, key)
            elif key.startswith(_LFS_UNSAFE):
                self.program = self.program or _program(path, key)

    def alternates(self, objects: Path) -> None:
        listing = objects / "info" / "alternates"
        if not self.exists(listing):
            return
        for line in self.text(listing).split("\n"):
            line = line.rstrip("\r")
            if not line or line.startswith("#"):
                continue
            if line.startswith('"'):  # git's C-style quoting
                try:
                    raw = codecs.escape_decode(line[1 : line.rindex('"')].encode())[0]
                    line = cast(bytes, raw).decode("utf-8")  # typeshed calls it str
                except ValueError as exc:
                    raise GitRefused(f"git was not started: cannot read {listing}") from exc
            store = self.local(objects, line, listing, other_drive=True)
            if store not in self.stores:
                if len(self.stores) >= _LIMIT:
                    raise GitRefused(f"git was not started: too many alternates at {listing}")
                self.stores.add(store)
                self.alternates(store)

    def common_dir(self, git_dir: Path) -> Path:
        """``git_dir``, or the folder its ``commondir`` file names."""
        listing = git_dir / "commondir"
        if not self.exists(listing):
            return git_dir
        return self.local(git_dir, self.text(listing).strip(), listing, other_drive=True)

    def repository(self, repo: Path) -> list[Path]:
        """Check the repository at ``repo`` and return the checked-out submodules under it."""
        self.configs.clear()
        self.stores.clear()
        # git also tries the folder itself as a bare repository, and reads and looks there
        # before safe.bareRepository refuses it.
        if self.exists(repo / "HEAD"):
            common = self.common_dir(repo)
            self.exists(common / "objects")
            self.exists(common / "refs")
            if ".git" in repo.parts:  # one of git's own folders is accepted, settings and all
                self.config(common / "config", repo, [repo])
                self.config(repo / "config.worktree", repo, [repo])
                self.alternates(common / "objects")
        dot_git = repo / ".git"
        if not self.exists(dot_git):
            return []
        git_dir = dot_git
        if os.path.isfile(dot_git):
            named = self.text(dot_git).removeprefix("gitdir:").strip()
            git_dir = self.local(repo, named, dot_git, other_drive=True)
        if not self.exists(git_dir / "HEAD"):
            return []  # not a repository to git either; the ones above are checked as well
        common = self.common_dir(git_dir)
        worktree = [repo]
        self.config(common / "config", git_dir, worktree)
        self.config(git_dir / "config.worktree", git_dir, worktree)
        self.alternates(common / "objects")

        # Without these git goes on to an outer repository.
        self.exists(common / "objects")
        self.exists(common / "refs")
        self.exists(git_dir / "index", index=True)
        try:
            listed = self.output(repo, f"--git-dir={git_dir}", "ls-files", "--stage", "-z")
        except _Unfinished:
            raise
        except GitRefused:
            if _is_repository(repo):
                raise
            return []  # git goes on to an outer repository
        found = []
        for entry in listed.split(b"\0"):
            if entry.startswith(b"160000 "):
                # Checked as text before the disk is touched: the index is project content.
                try:
                    name = entry.partition(b"\t")[2].decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise GitRefused("git was not started: unreadable submodule name") from exc
                sub = self.local(worktree[0], name, git_dir / "index")
                if self.exists(sub / ".git"):
                    found.append(sub)
        return found


def _program(config: Path, key: str) -> str:
    key = key.encode("utf-8", "backslashreplace").decode()
    return (
        f"git did not read the working tree: {config} sets {key}, "
        "which would run a program the project chose"
    )


def may_hold_repository(folder: Path) -> bool:
    """Whether git would look into ``folder``: for ``.git``, or for a bare repository."""
    return os.path.lexists(folder / ".git") or os.path.lexists(folder / "HEAD")


def inspect_project(
    git: str,
    root: str | Path,
    env: dict[str, str],
    *,
    deadline_monotonic: float | None = None,
) -> tuple[str | None, str | None]:
    """``(why git must not start, why it must not read the working tree)`` for ``root``.

    Every repository at or above ``root`` is checked for paths that leave this computer, because
    git can fall back to an outer one, and every checked-out submodule, because ``status`` and
    ``diff`` start git inside them. Programs count up to the repository git will use.
    """
    chains = []
    # git works in the real folder; the path as given is checked too.
    for start in dict.fromkeys((Path(os.path.realpath(root)), Path(os.path.abspath(root)))):
        found_at = tuple(d for d in (start, *start.parents) if may_hold_repository(d))
        if found_at:
            chains.append(found_at)
    if not chains:
        return None, None
    key = (git, *chains)
    # One check serves a whole command; a change to anything it looked at repeats it.
    cached = _checked.get(key)
    inspection = _Inspection(git, env, deadline_monotonic)
    seen: dict[Path, tuple[list[Path], str | None]] = {}
    program = None
    try:
        if cached and all(
            inspection.in_time() and _unchanged(path, stamp) for path, stamp in cached[0].items()
        ):
            return None, cached[1]
        for tops in chains:
            counts = True
            for top in tops:
                pending, done = [top], set()
                while pending:
                    repo = pending.pop()
                    if repo in done:
                        continue
                    done.add(repo)
                    if repo not in seen:
                        if len(seen) >= _REPOSITORIES:
                            raise GitRefused(f"git was not started: too many submodules in {top}")
                        inspection.program = None
                        seen[repo] = (inspection.repository(repo), inspection.program)
                    subs, found = seen[repo]
                    pending += subs
                    if counts:
                        program = program or found
                counts = counts and not _is_repository(top)
    except GitRefused as exc:
        return str(exc), None
    _checked[key] = (inspection.stamps, program)
    return None, program
