"""Content-hashed repository revision identity (v2) for ``tg ledger`` findings."""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import math
import os
import re
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tensor_grep.cli.subprocess_policy import (
    deadline_capped_timeout_seconds,
    decode_diagnostic_output,
    decode_protocol_output,
)

LEDGER_REVISION_DIGEST_VERSION = 2
_MAX_HASHED_ENTRIES = 10_000
_MAX_HASHED_FILE_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_HASHED_BYTES = 64 * 1024 * 1024
_MAX_GIT_STDOUT_BYTES = 16 * 1024 * 1024
_MAX_GIT_STDERR_BYTES = 256 * 1024
_HASH_CHUNK_BYTES = 64 * 1024
_LS_FILES_MAX_BATCH_PATHS = 100
_LS_FILES_MAX_BATCH_CHARS = 8192
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_REPARSE_ATTR = 0x400


class _UnavailableError(Exception):
    """Raised when revision capture cannot prove a valid identity and must fail closed."""


def _last_stderr_line(stderr: bytes | None) -> str:
    lines = decode_diagnostic_output(stderr).strip().splitlines()
    return lines[-1] if lines else "git exited non-zero with no stderr output"


def _read_stream_bounded(
    stream: Any, max_bytes: int, on_overflow: Callable[[], None]
) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    total = 0
    overflowed = False
    while True:
        read_size = min(_HASH_CHUNK_BYTES, max(1, (max_bytes + 1) - total))
        try:
            chunk = stream.read(read_size)
        except (OSError, ValueError):
            break
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            overflowed = True
            on_overflow()
            break
        chunks.append(chunk)
    return b"".join(chunks), overflowed


def _run_git_bytes(
    args: Sequence[str], *, timeout_seconds: float, max_stdout_bytes: int | None = None
) -> subprocess.CompletedProcess[bytes]:
    stdout_cap = _MAX_GIT_STDOUT_BYTES if max_stdout_bytes is None else max_stdout_bytes
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise subprocess.TimeoutExpired(args, timeout_seconds)
    proc = subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None
    stdout_result: list[tuple[bytes, bool]] = []
    stderr_result: list[tuple[bytes, bool]] = []
    timed_out = False
    kill_lock = threading.Lock()

    def _kill_proc() -> None:
        with kill_lock:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        _kill_proc()

    def _read_stdout() -> None:
        stdout_result.append(_read_stream_bounded(proc.stdout, stdout_cap, _kill_proc))

    def _read_stderr() -> None:
        stderr_result.append(_read_stream_bounded(proc.stderr, _MAX_GIT_STDERR_BYTES, _kill_proc))

    stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
    timer = threading.Timer(timeout_seconds, _on_timeout)
    timer.daemon = True
    child_deadline = time.monotonic() + timeout_seconds
    returncode: int | None = None
    try:
        timer.start()
        stdout_thread.start()
        stderr_thread.start()
        stdout_thread.join(timeout=max(0.0, child_deadline - time.monotonic()))
        stderr_thread.join(timeout=max(0.0, child_deadline - time.monotonic()))
        if stdout_thread.is_alive() or stderr_thread.is_alive():
            timed_out = True
            _kill_proc()
        elif not timed_out:
            try:
                returncode = proc.wait(timeout=max(0.05, child_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_proc()
    finally:
        timer.cancel()
        stdout_overflowed = bool(stdout_result and stdout_result[0][1])
        stderr_overflowed = bool(stderr_result and stderr_result[0][1])
        if timed_out or stdout_overflowed or stderr_overflowed or proc.poll() is None:
            _kill_proc()
        stdout_thread.join(timeout=1.0)
        stderr_thread.join(timeout=1.0)
        with contextlib.suppress(OSError, ValueError):
            proc.stdout.close()
        with contextlib.suppress(OSError, ValueError):
            proc.stderr.close()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            if returncode is None:
                returncode = proc.wait(timeout=1.0)
    if timed_out:
        raise subprocess.TimeoutExpired(args, timeout_seconds)
    if stdout_overflowed:
        raise _UnavailableError(f"git stdout exceeded {stdout_cap} bytes")
    if stderr_overflowed:
        raise _UnavailableError(f"git stderr exceeded {_MAX_GIT_STDERR_BYTES} bytes")
    stdout_bytes = stdout_result[0][0] if stdout_result else b""
    stderr_bytes = stderr_result[0][0] if stderr_result else b""
    return subprocess.CompletedProcess(
        args=list(args),
        returncode=returncode if returncode is not None else 1,
        stdout=stdout_bytes,
        stderr=stderr_bytes,
    )


def _run_git_checked(
    args: Sequence[str],
    *,
    timeout_seconds: float,
    label: str,
    deadline_monotonic: float | None = None,
    max_stdout_bytes: int | None = None,
) -> bytes:
    remaining = deadline_capped_timeout_seconds(
        timeout_seconds, deadline_monotonic=deadline_monotonic
    )
    if remaining is None:
        raise _UnavailableError("ledger revision capture deadline exceeded")
    try:
        if max_stdout_bytes is None or max_stdout_bytes == _MAX_GIT_STDOUT_BYTES:
            res = _run_git_bytes(args, timeout_seconds=remaining)
        else:
            res = _run_git_bytes(args, timeout_seconds=remaining, max_stdout_bytes=max_stdout_bytes)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _UnavailableError(f"{label} could not run: {exc}") from exc
    if res.returncode != 0:
        raise _UnavailableError(_last_stderr_line(res.stderr))
    return res.stdout


def _parse_branch_header(header_text: str) -> str | None:
    text = header_text.strip()
    if text.startswith("No commits yet on "):
        return text[len("No commits yet on ") :].strip() or None
    if text == "HEAD (no branch)":
        return None
    return text.split("...", 1)[0].split(" ", 1)[0].strip() or None


def _path_excluded(path: str, exclude_prefixes: Sequence[str]) -> bool:
    norm_path = path.replace("\\", "/").strip("/")
    for prefix in exclude_prefixes:
        norm_prefix = prefix.replace("\\", "/").strip("/")
        if norm_prefix and (norm_path == norm_prefix or norm_path.startswith(norm_prefix + "/")):
            return True
    return False


def _parse_porcelain_z(
    raw: bytes, normalized_prefixes: Sequence[str]
) -> tuple[str | None, list[tuple[str, str, str | None]]]:
    tokens = raw.split(b"\0")
    if tokens and not tokens[-1]:
        tokens.pop()
    branch: str | None = None
    entries: list[tuple[str, str, str | None]] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        idx += 1
        if not tok:
            continue
        if tok.startswith(b"## ") and branch is None:
            branch = _parse_branch_header(os.fsdecode(tok[3:]))
            continue
        if len(tok) < 4 or tok[2:3] != b" ":
            raise _UnavailableError("malformed git status porcelain-z record")
        try:
            xy = tok[:2].decode("ascii", errors="strict")
        except UnicodeDecodeError as exc:
            raise _UnavailableError(f"git status code invalid ASCII: {exc}") from exc
        path = os.fsdecode(tok[3:])
        orig_path: str | None = None
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if idx >= len(tokens) or not tokens[idx]:
                raise _UnavailableError("missing rename/copy origin path in git status -z output")
            orig_path = os.fsdecode(tokens[idx])
            idx += 1
        if _path_excluded(path, normalized_prefixes) and (
            orig_path is None or _path_excluded(orig_path, normalized_prefixes)
        ):
            continue
        entries.append((xy, path, orig_path))
    return branch, entries


def _collect_staged_records(
    toplevel: Path,
    entries: Sequence[tuple[str, str, str | None]],
    *,
    timeout_seconds: float,
    deadline_monotonic: float | None = None,
) -> list[tuple[str, str, str, str]]:
    staged_paths = sorted({path for xy, path, _ in entries if xy[0] not in {" ", "?"}})
    batches: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    for path in staged_paths:
        pathspec = f":(literal){path}"
        cost = len(pathspec) + 1
        if current and (
            len(current) >= _LS_FILES_MAX_BATCH_PATHS
            or current_chars + cost > _LS_FILES_MAX_BATCH_CHARS
        ):
            batches.append(current)
            current, current_chars = [], 0
        current.append(pathspec)
        current_chars += cost
    if current:
        batches.append(current)
    records: list[tuple[str, str, str, str]] = []
    for batch in batches:
        args = [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-C",
            str(toplevel),
            "ls-files",
            "--stage",
            "-z",
            "--",
            *batch,
        ]
        stdout = _run_git_checked(
            args,
            timeout_seconds=timeout_seconds,
            deadline_monotonic=deadline_monotonic,
            label="git ls-files",
        )
        for tok in stdout.split(b"\0"):
            if not tok:
                continue
            parts = tok.split(b"\t", 1)
            if len(parts) != 2:
                raise _UnavailableError("malformed git ls-files --stage record")
            try:
                fields = parts[0].decode("ascii", errors="strict").split()
            except UnicodeDecodeError as exc:
                raise _UnavailableError(f"git ls-files metadata invalid ASCII: {exc}") from exc
            if len(fields) != 3:
                raise _UnavailableError("unexpected git ls-files --stage metadata field count")
            mode, oid, stage = fields
            records.append((os.fsdecode(parts[1]), stage, mode, oid))
    records.sort()
    return records


def _is_reparse_point(st: os.stat_result) -> bool:
    return os.name == "nt" and bool(getattr(st, "st_file_attributes", 0) & _WINDOWS_REPARSE_ATTR)


def _check_relative_path(rel_path: str) -> list[str]:
    invalid = (
        not rel_path
        or "\x00" in rel_path
        or rel_path.startswith(("/", "\\"))
        or rel_path.endswith(("/", "\\"))
    )
    candidate = Path(rel_path) if not invalid else None
    if candidate is None or candidate.is_absolute() or candidate.drive:
        raise _UnavailableError(f"dirty directory or unsafe path cannot be hashed: {rel_path}")
    parts = rel_path.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _UnavailableError(f"dirty directory or unsafe path cannot be hashed: {rel_path}")
    return parts


def _hash_regular_file(
    full_path: Path, rel_path: str, st: os.stat_result, total_hashed_bytes: int
) -> tuple[tuple[str, str, int, int, str], int]:
    if (
        st.st_size > _MAX_HASHED_FILE_BYTES
        or total_hashed_bytes + st.st_size > _MAX_TOTAL_HASHED_BYTES
    ):
        raise _UnavailableError(f"dirty file exceeds hash cap: {rel_path}")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(full_path, flags)
    except OSError as exc:
        raise _UnavailableError(f"cannot open dirty path {rel_path}: {exc}") from exc
    try:
        finfo = os.fstat(fd)
        if (
            not stat.S_ISREG(finfo.st_mode)
            or (finfo.st_dev, finfo.st_ino) != (st.st_dev, st.st_ino)
            or finfo.st_size > _MAX_HASHED_FILE_BYTES
        ):
            raise _UnavailableError(f"dirty path changed before read: {rel_path}")
        file_hash, file_bytes = hashlib.sha256(), 0
        while chunk := os.read(fd, _HASH_CHUNK_BYTES):
            file_bytes += len(chunk)
            total_hashed_bytes += len(chunk)
            if file_bytes > _MAX_HASHED_FILE_BYTES or total_hashed_bytes > _MAX_TOTAL_HASHED_BYTES:
                raise _UnavailableError(f"dirty content exceeds hash cap: {rel_path}")
            file_hash.update(chunk)
        post_finfo, post_lstat = os.fstat(fd), os.lstat(full_path)
        if (
            post_finfo.st_size != file_bytes
            or post_finfo.st_mtime_ns != finfo.st_mtime_ns
            or (post_lstat.st_dev, post_lstat.st_ino) != (finfo.st_dev, finfo.st_ino)
            or post_lstat.st_mtime_ns != finfo.st_mtime_ns
        ):
            raise _UnavailableError(f"dirty path modified during hash: {rel_path}")
        exec_bit = 0 if os.name == "nt" else (1 if finfo.st_mode & 0o111 else 0)
        return (rel_path, "file", exec_bit, file_bytes, file_hash.hexdigest()), total_hashed_bytes
    except OSError as exc:
        raise _UnavailableError(f"failed reading dirty path {rel_path}: {exc}") from exc
    finally:
        os.close(fd)


def _check_ancestors(
    toplevel: Path, parts: Sequence[str], rel_path: str, *, all_deleted: bool
) -> bool:
    cur = toplevel
    for part in parts[:-1]:
        cur = cur / part
        try:
            anc_st = os.lstat(cur)
        except FileNotFoundError as exc:
            if all_deleted:
                return True
            raise _UnavailableError(
                f"dirty ancestor vanished during revision capture: {rel_path}"
            ) from exc
        except OSError as exc:
            raise _UnavailableError(f"cannot stat dirty ancestor for {rel_path}: {exc}") from exc
        if stat.S_ISLNK(anc_st.st_mode) or _is_reparse_point(anc_st):
            raise _UnavailableError(f"symlink or reparse point ancestor refused: {rel_path}")
        if not stat.S_ISDIR(anc_st.st_mode):
            raise _UnavailableError(f"non-directory ancestor refused: {rel_path}")
    return False


def _inspect_worktree_entry(
    toplevel: Path, rel_path: str, statuses: Sequence[str], total_hashed_bytes: int
) -> tuple[tuple[str, str, int, int, str], int]:
    parts = _check_relative_path(rel_path)
    all_deleted = all(xy[1] == "D" or xy == "D " for xy in statuses)
    if _check_ancestors(toplevel, parts, rel_path, all_deleted=all_deleted):
        return (rel_path, "missing", 0, 0, ""), total_hashed_bytes
    full_path = toplevel / rel_path
    try:
        st = os.lstat(full_path)
    except FileNotFoundError as exc:
        if all_deleted:
            return (rel_path, "missing", 0, 0, ""), total_hashed_bytes
        raise _UnavailableError(f"dirty path vanished during revision capture: {rel_path}") from exc
    except OSError as exc:
        raise _UnavailableError(f"cannot stat dirty path {rel_path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or _is_reparse_point(st):
        if stat.S_ISDIR(st.st_mode):
            raise _UnavailableError(
                f"dirty directory or submodule entry cannot be hashed: {rel_path}"
            )
        try:
            target_bytes = os.fsencode(os.readlink(full_path))
        except OSError as exc:
            raise _UnavailableError(f"cannot read symlink {rel_path}: {exc}") from exc
        rec = (rel_path, "symlink", 0, len(target_bytes), hashlib.sha256(target_bytes).hexdigest())
        return rec, total_hashed_bytes
    if stat.S_ISDIR(st.st_mode):
        raise _UnavailableError(f"dirty directory or submodule entry cannot be hashed: {rel_path}")
    if not stat.S_ISREG(st.st_mode):
        raise _UnavailableError(f"dirty non-regular entry cannot be hashed: {rel_path}")
    return _hash_regular_file(full_path, rel_path, st, total_hashed_bytes)


def _feed_bytes(hasher: Any, payload: bytes) -> None:
    hasher.update(f"{len(payload)}:".encode("ascii") + payload + b"\x00")


def _compute_revision_digest(
    commit_sha: str,
    entries: Sequence[tuple[str, str, str | None]],
    staged_records: Sequence[tuple[str, str, str, str]],
    worktree_records: Sequence[tuple[str, str, int, int, str]],
) -> str:
    hasher = hashlib.sha256()
    _feed_bytes(hasher, b"tg-ledger-revision-v2")
    _feed_bytes(hasher, commit_sha.encode("ascii"))
    sorted_entries = sorted(entries, key=lambda item: (item[0], item[1], item[2] or ""))
    _feed_bytes(hasher, b"porcelain")
    _feed_bytes(hasher, str(len(sorted_entries)).encode("ascii"))
    for xy, path, orig_path in sorted_entries:
        for val in (xy, path, orig_path or ""):
            _feed_bytes(hasher, os.fsencode(val))
    _feed_bytes(hasher, b"staged")
    _feed_bytes(hasher, str(len(staged_records)).encode("ascii"))
    for rec in staged_records:
        for val in rec:
            _feed_bytes(hasher, os.fsencode(val))
    _feed_bytes(hasher, b"worktree")
    _feed_bytes(hasher, str(len(worktree_records)).encode("ascii"))
    for path, kind, exec_bit, size, content_sha256 in worktree_records:
        for val in (path, kind, str(exec_bit), str(size), content_sha256):
            _feed_bytes(hasher, os.fsencode(val))
    return hasher.hexdigest()


def _check_no_suppressed_index_entries(
    toplevel: Path,
    normalized_prefixes: Sequence[str],
    *,
    deadline_monotonic: float,
    timeout_seconds: float,
) -> None:
    args = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-C",
        str(toplevel),
        "ls-files",
        "-v",
        "-z",
    ]
    stdout = _run_git_checked(
        args,
        timeout_seconds=timeout_seconds,
        deadline_monotonic=deadline_monotonic,
        max_stdout_bytes=_MAX_GIT_STDOUT_BYTES,
        label="git ls-files -v",
    )
    for tok in stdout.split(b"\0"):
        if not tok:
            continue
        if len(tok) < 3 or tok[1:2] != b" ":
            raise _UnavailableError("malformed git ls-files -v record")
        tag = tok[0:1]
        if tag == b"S" or b"a" <= tag <= b"z":
            path = os.fsdecode(tok[2:])
            if not _path_excluded(path, normalized_prefixes):
                raise _UnavailableError(
                    f"repository index suppresses worktree tracking for {path} "
                    "(assume-unchanged/skip-worktree)"
                )


def _capture_revision_identity(
    root: Path, *, exclude_prefixes: Sequence[str], timeout_seconds: float
) -> dict[str, Any]:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise _UnavailableError("ledger revision capture deadline exceeded")
    deadline_monotonic = time.monotonic() + timeout_seconds
    commit_out = _run_git_checked(
        ["git", "--no-optional-locks", "-C", str(root), "rev-parse", "--verify", "HEAD"],
        timeout_seconds=timeout_seconds,
        deadline_monotonic=deadline_monotonic,
        label="git rev-parse",
    )
    try:
        commit_sha = decode_protocol_output(commit_out).strip()
        commit_sha.encode("ascii")
    except UnicodeError as exc:
        raise _UnavailableError(f"git rev-parse returned invalid output: {exc}") from exc
    if not commit_sha:
        raise _UnavailableError("git rev-parse HEAD returned no output")
    top_out = _run_git_checked(
        ["git", "--no-optional-locks", "-C", str(root), "rev-parse", "--show-toplevel"],
        timeout_seconds=timeout_seconds,
        deadline_monotonic=deadline_monotonic,
        label="git rev-parse --show-toplevel",
    )
    raw_top = (
        top_out[:-2]
        if top_out.endswith(b"\r\n")
        else (top_out[:-1] if top_out.endswith(b"\n") else top_out)
    )
    if not raw_top:
        raise _UnavailableError("git rev-parse --show-toplevel returned no output")
    toplevel = Path(os.fsdecode(raw_top))
    normalized_prefixes = [
        norm for p in exclude_prefixes if (norm := p.replace("\\", "/").strip("/"))
    ]
    in_repo = [
        p
        for p in normalized_prefixes
        if p and not Path(p).is_absolute() and not Path(p).drive and ".." not in Path(p).parts
    ]
    status_args = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-C",
        str(toplevel),
        "status",
        "--porcelain=v1",
        "-b",
        "-z",
        "-uall",
    ]
    if in_repo:
        status_args.extend(["--", ":(top)", *(f":(exclude,literal){p}" for p in in_repo)])
    status_out = _run_git_checked(
        status_args,
        timeout_seconds=timeout_seconds,
        deadline_monotonic=deadline_monotonic,
        label="git status",
    )
    branch, entries = _parse_porcelain_z(status_out, normalized_prefixes)
    if len(entries) > _MAX_HASHED_ENTRIES:
        raise _UnavailableError(
            f"dirty entry count {len(entries)} exceeds cap {_MAX_HASHED_ENTRIES}"
        )
    _check_no_suppressed_index_entries(
        toplevel,
        normalized_prefixes,
        deadline_monotonic=deadline_monotonic,
        timeout_seconds=timeout_seconds,
    )
    try:
        dirty_records = [xy.encode("ascii") + b" " + os.fsencode(path) for xy, path, _ in entries]
    except UnicodeEncodeError as exc:
        raise _UnavailableError(f"git status record invalid: {exc}") from exc
    dirty_tree_sha256 = hashlib.sha256(b"\n".join(sorted(dirty_records))).hexdigest()
    staged_records = _collect_staged_records(
        toplevel,
        entries,
        timeout_seconds=timeout_seconds,
        deadline_monotonic=deadline_monotonic,
    )
    entries_by_path: dict[str, list[str]] = {}
    for xy, path, _ in entries:
        entries_by_path.setdefault(path, []).append(xy)
    total_hashed_bytes = 0
    worktree_records: list[tuple[str, str, int, int, str]] = []
    for rel_path in sorted(entries_by_path):
        if (
            deadline_capped_timeout_seconds(timeout_seconds, deadline_monotonic=deadline_monotonic)
            is None
        ):
            raise _UnavailableError("ledger revision capture deadline exceeded")
        rec, total_hashed_bytes = _inspect_worktree_entry(
            toplevel, rel_path, entries_by_path[rel_path], total_hashed_bytes
        )
        worktree_records.append(rec)
    return {
        "status": "present",
        "commit_sha": commit_sha,
        "branch": branch,
        "dirty": bool(entries),
        "dirty_tree_sha256": dirty_tree_sha256,
        "dirty_file_count": len(entries),
        "revision_digest_version": LEDGER_REVISION_DIGEST_VERSION,
        "revision_digest_sha256": _compute_revision_digest(
            commit_sha, entries, staged_records, worktree_records
        ),
    }


def ledger_revision_identity(
    root: Path, *, exclude_prefixes: Sequence[str] = (), timeout_seconds: float = 5.0
) -> dict[str, Any]:
    """Capture commit, porcelain status, staged index OIDs, and bounded worktree content hashes."""
    try:
        return _capture_revision_identity(
            root, exclude_prefixes=exclude_prefixes, timeout_seconds=timeout_seconds
        )
    except _UnavailableError as exc:
        return {"status": "unavailable", "reason": str(exc)}


def finding_revision_matches(finding_revision: Any, current_revision: Any) -> bool:
    """Return True only when both revisions are v2 present records with matching commit & digest."""
    if not isinstance(finding_revision, dict) or not isinstance(current_revision, dict):
        return False
    if finding_revision.get("status") != "present" or current_revision.get("status") != "present":
        return False
    f_commit, c_commit = finding_revision.get("commit_sha"), current_revision.get("commit_sha")
    if (
        not isinstance(f_commit, str)
        or not isinstance(c_commit, str)
        or not f_commit
        or not c_commit
        or not hmac.compare_digest(f_commit.encode("utf-8"), c_commit.encode("utf-8"))
    ):
        return False
    if (
        type(finding_revision.get("revision_digest_version")) is not int
        or finding_revision.get("revision_digest_version") != LEDGER_REVISION_DIGEST_VERSION
        or type(current_revision.get("revision_digest_version")) is not int
        or current_revision.get("revision_digest_version") != LEDGER_REVISION_DIGEST_VERSION
    ):
        return False
    f_digest = finding_revision.get("revision_digest_sha256")
    c_digest = current_revision.get("revision_digest_sha256")
    if (
        not isinstance(f_digest, str)
        or not isinstance(c_digest, str)
        or _HEX_SHA256_RE.fullmatch(f_digest) is None
        or _HEX_SHA256_RE.fullmatch(c_digest) is None
    ):
        return False
    return hmac.compare_digest(f_digest, c_digest)
