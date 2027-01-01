from __future__ import annotations

import json
import logging
import os as os
import re
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic as monotonic
from time import time as wall_time
from typing import Any, cast
from uuid import uuid4

from tensor_grep.cli import session_content_reconciliation as _reconcile
from tensor_grep.cli._index_lock import (
    _TIMEOUT_S as _INDEX_LOCK_TIMEOUT_S,
)
from tensor_grep.cli._index_lock import (
    atomic_write_bytes_confined,
    atomic_write_json,
    index_lock,
    record_from_entry,
)
from tensor_grep.cli.agent_capsule import (
    build_agent_capsule_from_map as build_agent_capsule_from_map,
)
from tensor_grep.cli.orient_capsule import (
    build_orient_capsule_from_map as build_orient_capsule_from_map,
)
from tensor_grep.cli.repo_map import (
    DEFAULT_AGENT_REPO_MAP_LIMIT as DEFAULT_AGENT_REPO_MAP_LIMIT,
)
from tensor_grep.cli.repo_map import (
    _clear_all_source_caches as _clear_all_source_caches,
)
from tensor_grep.cli.repo_map import (
    _DeadlineBreakFlag as _DeadlineBreakFlag,
)
from tensor_grep.cli.repo_map import (
    _is_repo_context_file as _is_repo_context_file,
)
from tensor_grep.cli.repo_map import (
    _iter_repo_files as _iter_repo_files,
)
from tensor_grep.cli.repo_map import (
    _max_parse_bytes as _max_parse_bytes,
)
from tensor_grep.cli.repo_map import (
    _UnreadablePathFlag as _UnreadablePathFlag,
)
from tensor_grep.cli.repo_map import (
    apply_repo_map_output_limits as apply_repo_map_output_limits,
)
from tensor_grep.cli.repo_map import (
    build_context_edit_plan_from_map as build_context_edit_plan_from_map,
)
from tensor_grep.cli.repo_map import (
    build_context_pack_from_map as build_context_pack_from_map,
)
from tensor_grep.cli.repo_map import (
    build_context_render_from_map as build_context_render_from_map,
)
from tensor_grep.cli.repo_map import (
    build_file_importers_from_map as build_file_importers_from_map,
)
from tensor_grep.cli.repo_map import (
    build_repo_map as build_repo_map,
)
from tensor_grep.cli.repo_map import (
    build_repo_map_incremental as build_repo_map_incremental,
)
from tensor_grep.cli.repo_map import (
    build_symbol_blast_radius_from_map as build_symbol_blast_radius_from_map,
)
from tensor_grep.cli.repo_map import (
    build_symbol_blast_radius_plan_from_map as build_symbol_blast_radius_plan_from_map,
)
from tensor_grep.cli.repo_map import (
    build_symbol_blast_radius_render_from_map as build_symbol_blast_radius_render_from_map,
)
from tensor_grep.cli.repo_map import (
    build_symbol_callers_from_map as build_symbol_callers_from_map,
)
from tensor_grep.cli.repo_map import (
    build_symbol_defs_from_map as build_symbol_defs_from_map,
)
from tensor_grep.cli.repo_map import (
    build_symbol_impact_from_map as build_symbol_impact_from_map,
)
from tensor_grep.cli.repo_map import (
    build_symbol_refs_from_map as build_symbol_refs_from_map,
)
from tensor_grep.cli.session_provenance import (
    SessionPayloadError as SessionPayloadError,
)
from tensor_grep.cli.session_provenance import (
    read_session_payload as read_session_payload,
)
from tensor_grep.cli.session_provenance import (
    seal_session as seal_session,
)
from tensor_grep.cli.session_provenance import (
    verified_session as verified_session,
)
from tensor_grep.cli.session_response_cache import (
    _DEFAULT_SESSION_SERVE_RESPONSE_CACHE_MAX_BYTES as _DEFAULT_SESSION_SERVE_RESPONSE_CACHE_MAX_BYTES,
)
from tensor_grep.cli.session_response_cache import (
    _json_size_bytes as _json_size_bytes,
)
from tensor_grep.cli.session_response_cache import (
    _SessionResponseCacheBase as _SessionResponseCacheBase,
)
from tensor_grep.cli.session_root import (
    _MAX_PROJECT_ROOT_ASCENT as _MAX_PROJECT_ROOT_ASCENT,
)
from tensor_grep.cli.session_root import (
    _PROJECT_MANIFEST_MARKERS as _PROJECT_MANIFEST_MARKERS,
)
from tensor_grep.cli.session_root import (
    _SESSION_NEARBY_LOOKUP_ENV as _SESSION_NEARBY_LOOKUP_ENV,
)
from tensor_grep.cli.session_root import (
    _carry_last_prepare as _carry_last_prepare,
)
from tensor_grep.cli.session_root import (
    _find_project_root as _find_project_root,
)
from tensor_grep.cli.session_root import (
    _index_path as _index_path,
)

# Project-root resolution lives in `session_root` (split out when the file-size ratchet
# refused this file's growth). Re-exported here because `session_daemon`, `ledger_store`
# and `evidence_receipt` import these names from `session_store`; moving them without the
# re-export would be an invisible break for three modules. `X as X` is the EXPLICIT
# re-export form -- mypy runs with implicit re-export disabled, so the plain spelling
# fails CI for every consumer. The aliases are load-bearing; do not tidy them away.
from tensor_grep.cli.session_root import _names_another_drive
from tensor_grep.cli.session_root import (
    _nearby_lookup_enabled as _nearby_lookup_enabled,
)
from tensor_grep.cli.session_root import (
    _nearby_session_roots as _nearby_session_roots,
)
from tensor_grep.cli.session_root import (
    _resolve_literal_dir as _resolve_literal_dir,
)
from tensor_grep.cli.session_root import (
    _resolve_root as _resolve_root,
)
from tensor_grep.cli.session_root import (
    _session_payload_path as _session_payload_path,
)
from tensor_grep.cli.session_root import (
    _session_root_for_payload as _session_root_for_payload,
)
from tensor_grep.cli.session_root import (
    _session_scan_target as _session_scan_target,
)
from tensor_grep.cli.session_root import (
    _sessions_dir as _sessions_dir,
)
from tensor_grep.cli.session_root import (
    _shared_territory_roots as _shared_territory_roots,
)
from tensor_grep.cli.session_root import (
    _snapshot_generation as _snapshot_generation,
)
from tensor_grep.cli.symbols_cache import _EXTRACTOR_VERSION, collect_content_receipts
from tensor_grep.cli.symbols_cache_io import read_confined
from tensor_grep.core.config import configured_positive_int
from tensor_grep.io.confined import (
    pin_confined_directory,
    prepare_directory,
    stat_confined,
    unlink_confined,
    unlink_confined_at,
)

logger = logging.getLogger(__name__)
_snapshot_input_paths = _reconcile.snapshot_input_paths
content_digest = _reconcile.content_digest

# Task #287. ERROR_PATH_NOT_FOUND means a path component, not only the leaf, failed to resolve.
# ERROR_FILE_NOT_FOUND (2), where the parent resolved and only the file is absent. Both surface as
# `FileNotFoundError`; only the winerror separates them. `getattr(exc, "winerror", None)` is None
# on POSIX, so every non-Windows platform keeps the pre-#287 behaviour unchanged -- branch on the
# ATTRIBUTE being present, never on `sys.platform`.
_WINERROR_PATH_NOT_FOUND = 3

_SESSION_VERSION = 1
_TG_DIRNAME = ".tensor-grep"
_SESSIONS_SUBDIR = "sessions"
_INDEX_FILE = "index.json"
_SESSION_INDEX_MAX_BYTES = 4 * 1024 * 1024
_SESSION_SERVE_CACHE_MAX_ENTRIES = 32
_SESSION_SERVE_CACHE_MAX_BYTES_ENV = "TENSOR_GREP_SESSION_PAYLOAD_CACHE_MAX_BYTES"
_DEFAULT_SESSION_SERVE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_DEFAULT_SESSION_EDIT_PLAN_REPO_MAP_LIMIT: int = DEFAULT_AGENT_REPO_MAP_LIMIT
_DEFAULT_SESSION_CONTEXT_RENDER_REPO_MAP_LIMIT: int = DEFAULT_AGENT_REPO_MAP_LIMIT
_DEFAULT_SESSION_BLAST_RADIUS_PLAN_REPO_MAP_LIMIT: int = DEFAULT_AGENT_REPO_MAP_LIMIT
# task #94 Part A: the implicit-session default repo-file limit for the 5 symbol commands
# (defs/impact/refs/callers/blast_radius) opened via the daemon's no-explicit-session path.
# Same underlying value as the context-render/edit-plan limits above (kept as a distinct name
# for intent clarity at the call site, not a distinct behavior).
_DEFAULT_SESSION_SYMBOL_REPO_MAP_LIMIT: int = DEFAULT_AGENT_REPO_MAP_LIMIT
# task #108 (Tier-2 daemon capability): same underlying default as every limit above -- `orient` has no
# CLI --max-repo-files flag at all (always resolves this value), `agent`'s mirrors the
# symbol-command default. Kept as distinct names for intent clarity at the call site, not a
# distinct behavior.
_DEFAULT_SESSION_ORIENT_REPO_MAP_LIMIT: int = DEFAULT_AGENT_REPO_MAP_LIMIT
_DEFAULT_SESSION_AGENT_REPO_MAP_LIMIT: int = DEFAULT_AGENT_REPO_MAP_LIMIT
# Warm daemon handlers use an existing repo map, so CLI build deadlines do not bound their scans.
# Carry one absolute deadline through rebuild and stale checks to keep each request bounded.
WARM_DAEMON_DEFAULT_DEADLINE_SECONDS = 60.0
# audit I2: bound on-disk session retention; keep at most N newest explicit sessions per root
# so per-open cost and disk usage stay bounded. Configurable via TG_SESSION_MAX.
_SESSION_MAX_ENV = "TG_SESSION_MAX"
_DEFAULT_SESSION_MAX = 64
_SESSION_PAYLOAD_NAME = re.compile(r"session-\d{20}-.+-[0-9a-f]{8}\.json$", re.DOTALL)
# shortcut: old writers have no crash marker; keep payloads past their 12s lock wait.
_SESSION_ORPHAN_GRACE_S = max(60.0, _INDEX_LOCK_TIMEOUT_S * 2)
# audit S9: nearby-root session discovery loads payloads from parent/sibling dirs. Confine
# resolution to the explicit root by default; opt back in with TG_SESSION_NEARBY_LOOKUP=1.


@dataclass
class SessionRecord:
    version: int
    session_id: str
    root: str
    created_at: str
    file_count: int
    symbol_count: int


@dataclass
class SessionOpenResult:
    session_id: str
    root: str
    created_at: str
    file_count: int
    symbol_count: int
    refresh_type: str
    changeset: dict[str, list[str]]
    scan_limit: dict[str, Any] | None = None
    build_seconds: float | None = None


@dataclass
class SessionRefreshResult:
    session_id: str
    root: str
    refreshed_at: str
    file_count: int
    symbol_count: int
    refresh_type: str
    changeset: dict[str, list[str]]
    scan_limit: dict[str, Any] | None = None
    refresh_fallback_reason: str | None = None


class SessionStaleError(RuntimeError):
    pass


@dataclass
class _SessionServeCacheEntry:
    payload: dict[str, Any]
    size_bytes: int
    file_identity: tuple[int, int, int, int, int] | None = None


_configured_positive_int = configured_positive_int


def _configured_session_max() -> int:
    return _configured_positive_int(_SESSION_MAX_ENV, _DEFAULT_SESSION_MAX)


class _SessionServeCache:
    def __init__(
        self,
        max_entries: int = _SESSION_SERVE_CACHE_MAX_ENTRIES,
        max_size_bytes: int | None = None,
    ) -> None:
        self._max_entries = max(1, max_entries)
        self._max_size_bytes = (
            _configured_positive_int(
                _SESSION_SERVE_CACHE_MAX_BYTES_ENV,
                _DEFAULT_SESSION_SERVE_CACHE_MAX_BYTES,
            )
            if max_size_bytes is None
            else max(1, int(max_size_bytes))
        )
        self._entries: OrderedDict[tuple[str, str], _SessionServeCacheEntry] = OrderedDict()
        self._size_bytes = 0
        self._mutation_epoch = 0
        self._hits = 0
        self._misses = 0
        self._refreshes = 0
        self._lock = threading.RLock()

    def _key(self, session_id: str, path: str) -> tuple[str, str]:
        return (str(_session_root_for_payload(session_id, path)), session_id)

    def _insert_locked(
        self,
        key: tuple[str, str],
        payload: dict[str, Any],
        *,
        file_identity: tuple[int, int, int, int, int] | None = None,
    ) -> dict[str, Any]:
        previous = self._entries.pop(key, None)
        if previous is not None:
            self._size_bytes -= previous.size_bytes

        entry = _SessionServeCacheEntry(
            payload=payload,
            size_bytes=_json_size_bytes(payload),
            file_identity=file_identity,
        )
        if entry.size_bytes > self._max_size_bytes:
            return payload
        self._entries[key] = entry
        self._size_bytes += entry.size_bytes

        while len(self._entries) > self._max_entries or self._size_bytes > self._max_size_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._size_bytes -= evicted.size_bytes

        return payload

    def get(self, session_id: str, path: str) -> dict[str, Any] | None:
        key = self._key(session_id, path)
        with self._lock:
            entry = self._entries.pop(key, None)
            if entry is None:
                self._misses += 1
                return None
            self._hits += 1
            self._entries[key] = entry
            return entry.payload

    def put(self, session_id: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        key = self._key(session_id, path)
        with self._lock:
            self._mutation_epoch += 1
            file_identity = _session_payload_identity(Path(key[0]), session_id)
            return self._insert_locked(key, payload, file_identity=file_identity)

    def evict(self, session_id: str, path: str) -> None:
        key = self._key(session_id, path)
        with self._lock:
            self._mutation_epoch += 1
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._size_bytes -= previous.size_bytes

    def _put_if_epoch(
        self,
        key: tuple[str, str],
        payload: dict[str, Any],
        expected_epoch: int,
        *,
        file_identity: tuple[int, int, int, int, int] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._mutation_epoch != expected_epoch:
                return payload
            return self._insert_locked(key, payload, file_identity=file_identity)

    def _load_validated(self, session_id: str, path: str) -> tuple[dict[str, Any], str]:
        key = self._key(session_id, path)
        root = Path(key[0])
        with self._lock:
            entry = self._entries.get(key)
            current_identity = _session_payload_identity(root, session_id)
            if (
                entry is not None
                and entry.file_identity is not None
                and current_identity is not None
                and entry.file_identity == current_identity
            ):
                self._entries.move_to_end(key)
                self._hits += 1
                return entry.payload, "hit"
            if entry is not None:
                self._entries.pop(key)
                self._size_bytes -= entry.size_bytes
                self._mutation_epoch += 1
            self._misses += 1
            observed_epoch = self._mutation_epoch

        identity_before = _session_payload_identity(root, session_id)
        payload = get_session(session_id, path)
        identity_after = _session_payload_identity(root, session_id)
        if identity_before is not None and identity_before == identity_after:
            payload = self._put_if_epoch(key, payload, observed_epoch, file_identity=identity_after)
        return payload, "miss"

    def load(self, session_id: str, path: str) -> dict[str, Any]:
        payload, _ = self._load_validated(session_id, path)
        return payload

    def load_with_status(self, session_id: str, path: str) -> tuple[dict[str, Any], str]:
        return self._load_validated(session_id, path)

    def record_refresh(self) -> None:
        with self._lock:
            self._refreshes += 1

    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def size_bytes(self) -> int:
        with self._lock:
            return self._size_bytes

    @property
    def max_size_bytes(self) -> int:
        return self._max_size_bytes

    @property
    def hits(self) -> int:
        with self._lock:
            return self._hits

    @property
    def misses(self) -> int:
        with self._lock:
            return self._misses

    @property
    def refreshes(self) -> int:
        with self._lock:
            return self._refreshes

    @property
    def root_count(self) -> int:
        with self._lock:
            return len({root for root, _ in self._entries})

    @property
    def sessions(self) -> list[dict[str, str]]:
        with self._lock:
            return [
                {"root": root, "session_id": session_id}
                for root, session_id in self._entries.keys()
            ]


class _SessionServeResponseCache(_SessionResponseCacheBase):
    pass


def _load_index(root: Path, *, parent_fd: int | None = None) -> list[SessionRecord]:
    index_path = _index_path(root)
    try:
        raw = read_confined(
            _sessions_dir(root),
            index_path,
            _SESSION_INDEX_MAX_BYTES,
            require_single_link=True,
            parent_fd=parent_fd,
        )
    except FileNotFoundError:
        return []
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, list) or not all(isinstance(entry, dict) for entry in payload):
        raise ValueError("session index must be a JSON array of objects")
    return [record_from_entry(SessionRecord, entry) for entry in payload]


def _write_json_atomic(path: Path, payload: Any, *, mode: int | None = None) -> None:
    """Write ``payload`` as pretty JSON to ``path`` atomically, refusing a pre-existing symlink.

    Thin wrapper over the shared C4/#659 hardening baseline
    (`_index_lock.atomic_write_json`/`atomic_write_bytes` -- see those docstrings for the full
    precheck + same-dir-temp + fsync + os.replace (+ POSIX O_EXCL|O_NOFOLLOW) rationale). Every
    caller of this function (session payloads/index, the daemon token + metrics files via
    session_daemon, and, via the C4 fix, the evidence-receipt and review-bundle CLI/MCP writers)
    gets the same protection, uniformized (task #211) across every sibling writer in the `cli`
    package instead of being re-implemented per module.
    """
    atomic_write_json(path, payload, mode=mode)


def _write_session_json(
    root: Path, path: Path, payload: Any, *, parent_fd: int | None = None
) -> None:
    atomic_write_bytes_confined(
        root,
        path,
        json.dumps(payload, indent=2).encode("utf-8"),
        parent_fd=parent_fd,
    )


def _write_index(
    root: Path,
    records: list[SessionRecord],
    *,
    after_publish: Callable[[], None] | None = None,
    parent_fd: int | None = None,
) -> None:
    _write_session_json(
        root,
        _index_path(root),
        [asdict(record) for record in records],
        parent_fd=parent_fd,
    )
    if after_publish is not None:
        after_publish()
    _unlink_orphaned_session_payloads(
        root,
        {record.session_id for record in records},
        parent_fd=parent_fd,
    )


def _prune_session_records(
    root: Path,
    records: list[SessionRecord],
    *,
    max_records: int | None = None,
    preserve_id: str | None = None,
    unlink_dropped: bool = True,
) -> list[SessionRecord]:
    """Bound on-disk retention, prioritizing an optional current writer before newest records."""
    limit = _configured_session_max() if max_records is None else max(1, int(max_records))
    if len(records) <= limit:
        return records
    ordered = sorted(
        records,
        key=lambda record: (
            preserve_id is not None and record.session_id == preserve_id,
            record.created_at,
        ),
        reverse=True,
    )
    retained = ordered[:limit]
    if preserve_id is not None:
        retained.sort(key=lambda record: record.created_at, reverse=True)
    if unlink_dropped:
        _unlink_session_records(root, ordered[limit:])
    return retained


def _unlink_session_records(
    root: Path, records: list[SessionRecord], *, parent_fd: int | None = None
) -> None:
    for dropped in records:
        try:
            _unlink_session_payload(
                root, _session_payload_path(root, dropped.session_id), parent_fd=parent_fd
            )
        except (OSError, ValueError):
            pass  # Unlink failure is durable via WAL tombstones; traversal ids are refused.


def _unlink_session_payload(root: Path, path: Path, *, parent_fd: int | None = None) -> None:
    if parent_fd is not None:
        try:
            info = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"session cleanup refuses non-regular payload: {path}")
        unlink_confined_at(parent_fd, path.name, path, (info.st_dev, info.st_ino))
        return
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise OSError(f"session cleanup refuses non-regular payload: {path}")
    parent = path.parent.stat()
    unlink_confined(
        root,
        path,
        expected_parent_identity=(parent.st_dev, parent.st_ino),
        expected_file_identity=(info.st_dev, info.st_ino),
    )


def _session_orphan_sweep_after_pin() -> None:
    """Test seam: runs after the sessions directory is pinned, before entry listing."""


def _sweep_orphaned_session_payloads(
    root: Path, sessions: Path, indexed_ids: set[str], sessions_fd: int | None
) -> None:
    _session_orphan_sweep_after_pin()
    names = (
        [entry.name for entry in os.scandir(sessions)]
        if sessions_fd is None
        else os.listdir(sessions_fd)
    )
    for name in names:
        if Path(name).stem in indexed_ids or _SESSION_PAYLOAD_NAME.fullmatch(name) is None:
            continue
        candidate = sessions / name
        try:
            info = (
                candidate.lstat()
                if sessions_fd is None
                else os.stat(name, dir_fd=sessions_fd, follow_symlinks=False)
            )
            if (
                not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
                or wall_time() - info.st_mtime < _SESSION_ORPHAN_GRACE_S
            ):
                continue
            if sessions_fd is None:
                _unlink_session_payload(root, candidate)
                continue
            unlink_confined_at(
                sessions_fd,
                name,
                candidate,
                (info.st_dev, info.st_ino),
            )
        except OSError:
            pass


def _unlink_orphaned_session_payloads(
    root: Path, indexed_ids: set[str], *, parent_fd: int | None = None
) -> None:
    root = Path(os.path.abspath(root))
    sessions = _sessions_dir(root)
    try:
        if parent_fd is not None:
            _sweep_orphaned_session_payloads(root, sessions, indexed_ids, parent_fd)
            return
        with pin_confined_directory(root, sessions) as sessions_fd:
            _sweep_orphaned_session_payloads(root, sessions, indexed_ids, sessions_fd)
    except OSError:
        return


def _capture_snapshot(
    file_paths: list[str],
    *,
    unreadable_hit: _UnreadablePathFlag | None = None,
    root: Path | None = None,
    deadline_monotonic: float | None = None,
    expected: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Capture bounded content receipts; disclose unreadable or generation-racing files."""
    return _reconcile.capture_snapshot(
        file_paths,
        limit=_max_parse_bytes(),
        root=root,
        deadline=deadline_monotonic,
        expected=expected,
        unreadable_hit=unreadable_hit,
    )


def _snapshot_path_key(raw_path: object) -> str:
    path = Path(str(raw_path)).expanduser()
    if path.anchor:
        return str(path)
    return str(path.resolve())


def _empty_changeset() -> dict[str, list[str]]:
    return {"added": [], "modified": [], "removed": []}


def _changeset_has_entries(changeset: dict[str, list[str]] | None) -> bool:
    return bool(
        changeset
        and any(changeset.get(key) for key in ("added", "modified", "removed", "unverified"))
    )


def _changeset_message(changeset: dict[str, list[str]]) -> str:
    details: list[str] = []
    for key in ("modified", "added", "removed", "unverified"):
        paths = changeset.get(key, [])
        if not paths:
            continue
        details.append(f"{key} {len(paths)}: {paths[0]}")
    if not details:
        return "cached session files changed on disk"
    return f"cached session files changed on disk ({'; '.join(details)})"


def _stale_changeset(
    payload: dict[str, Any],
    *,
    detect_added_files: bool = True,
    deadline_monotonic: float | None = None,
) -> dict[str, list[str]] | None:
    snapshot = cast(list[dict[str, Any]], payload.get("snapshot") or [])
    if not snapshot and not detect_added_files:
        return None

    root = _resolve_root(Path(str(payload.get("root", payload.get("path", ".")))))
    reconciliation_deadline = (
        deadline_monotonic
        if deadline_monotonic is not None
        else monotonic() + WARM_DAEMON_DEFAULT_DEADLINE_SECONDS
    )
    snapshot_by_path = {_snapshot_path_key(entry["path"]): entry for entry in snapshot}

    added: list[str] = []
    walk_unverified: list[str] = []
    current_paths: dict[str, Path] = {}
    if detect_added_files:
        scan_target = _session_scan_target(payload, root)
        context_root = scan_target if scan_target.is_dir() else scan_target.parent
        # M3 : bound the added-file probe walk to the session's
        # own recorded scan cap (or the shared default) instead of an unbounded full
        # recursive enumeration -- this is reachable from MCP on every tg_session_* call
        # with refresh_on_stale=True (_load_session_payload / refresh_session).
        probe_max_files = _effective_session_max_repo_files(None, payload)
        walk_deadline, walk_unreadable = _DeadlineBreakFlag(), _UnreadablePathFlag()
        current_files = [
            current
            for current in _iter_repo_files(
                scan_target,
                max_files=probe_max_files,
                deadline_monotonic=reconciliation_deadline,
                deadline_hit=walk_deadline,
                unreadable_hit=walk_unreadable,
            )
            if _is_repo_context_file(current, context_root)
        ]
        current_paths = {str(current): current for current in current_files}
        added = sorted(path for path in current_paths if path not in snapshot_by_path)
        if walk_deadline.hit or walk_unreadable.hit:
            walk_unverified.append(str(scan_target))

    removed: list[str] = []
    modified: list[str] = []
    # Accumulate indeterminate paths and emit ONE warning after the loop. Logging per file would
    # be unbounded-ish spam: `_stale_changeset` runs on EVERY session-serving request (both
    # `_load_session_payload` and `_session_health_payload`), the snapshot is capped only by
    # DEFAULT_AGENT_REPO_MAP_LIMIT (2000), and no handler is configured in this package -- so
    # Python's lastResort would put up to ~2000 lines on stderr per request.
    if detect_added_files and not walk_unverified:
        # An empty answer names these folders, so a change in them is a change of the map.
        saved_skips = payload.get("repo_map", {}).get("skipped_folders", [])
        modified.extend(set(saved_skips) ^ set(walk_unreadable.skipped))
    indeterminate: list[str] = walk_unverified
    indeterminate_kinds: set[str] = {"WalkIncomplete"} if walk_unverified else set()
    # Task #287. Entries whose stat failed with ERROR_PATH_NOT_FOUND: a path COMPONENT did not
    # resolve. Held back from `removed` until the loop ends, because one root probe decides the
    # whole batch (see the classification block after the loop).
    path_unresolved: list[str] = []
    for position, (current_path, snapshot_entry) in enumerate(snapshot_by_path.items()):
        if monotonic() >= reconciliation_deadline:
            indeterminate.extend(list(snapshot_by_path)[position:])
            indeterminate_kinds.add("ReconciliationDeadline")
            break
        try:
            stat = os.stat(current_paths.get(current_path) or current_path)
        except (FileNotFoundError, NotADirectoryError) as exc:
            # The file is genuinely GONE (or a parent stopped being a directory) -- USUALLY. A
            # disconnected Windows UNC share raises FileNotFoundError for EVERY file under it, so
            # a dropped mount would otherwise land here and report the whole tree as removed: the
            # same false-deletion class #286 fixed, arriving through the one arm that is supposed
            # to mean "really gone".
            #
            # MEASURED (task #287; an earlier version of this comment said "winerror 53", a value
            # that NEVER OCCURS here -- do not go hunting for it):
            #     missing local file                -> winerror 2  (ERROR_FILE_NOT_FOUND)
            #     unreachable UNC host              -> winerror 3  (ERROR_PATH_NOT_FOUND)
            #     missing file on a REACHABLE share -> winerror 3
            # winerror 2 is therefore a clean deletion signal. winerror 3 is AMBIGUOUS per file --
            # it is shared by "the share is gone" and "a parent directory was removed from a live
            # share" -- so it is deferred and decided at the TREE level after the loop.
            #
            # The discriminator keys on this asymmetry: a mass delete leaves the session root
            # reachable, a dropped mount does not. On any winerror-3 entry, probe the root ONCE
            # after the loop; if the root is also unreachable, those entries are indeterminate
            # rather than removed. Design + both required control arms are on task #287.
            if getattr(exc, "winerror", None) == _WINERROR_PATH_NOT_FOUND:
                path_unresolved.append(current_path)
            else:
                removed.append(current_path)
            continue
        except OSError as exc:
            # Refuse uncertain freshness; unreadable sources are never classified as deletions.
            indeterminate.append(current_path)
            indeterminate_kinds.add(type(exc).__name__)
            continue
        if int(stat.st_size) != int(snapshot_entry["size"]) or int(stat.st_mtime_ns) != int(
            snapshot_entry["mtime_ns"]
        ):
            modified.append(current_path)
            continue
        if not snapshot_entry.get("content_sha256"):
            modified.append(current_path)  # legacy metadata-only snapshots need one refresh
            continue
        try:
            digest = content_digest(
                root, Path(current_path), _max_parse_bytes(), reconciliation_deadline
            )
        except OSError as exc:
            indeterminate.append(current_path)
            indeterminate_kinds.add(type(exc).__name__)
        else:
            if digest != snapshot_entry["content_sha256"]:
                modified.append(current_path)

    if path_unresolved:
        # Task #287, the TREE-LEVEL discriminator. Each of these failed with ERROR_PATH_NOT_FOUND,
        # which per file cannot tell "the share dropped" from "a parent directory was deleted".
        # ONE probe of the session root decides the whole batch, because the two cases differ
        # there and only there: a mass delete leaves the root reachable, a dropped mount does not.
        #
        # Cost is one stat per changeset, and only when a path-level failure actually occurred --
        # the common path pays nothing.
        try:
            os.stat(root)
            root_reachable = True
        except OSError:
            root_reachable = False
        if root_reachable:
            # The mount is alive, so a missing path component is a REAL removal (a deleted parent
            # directory is a genuine deletion of everything under it). Original behaviour.
            removed.extend(path_unresolved)
        else:
            # The root itself is gone. Reporting these as deleted would be the #286 false-deletion
            # class arriving through the "really gone" arm. Fail SAFE: indeterminate, not removed.
            indeterminate.extend(path_unresolved)
            indeterminate_kinds.add("UnreachableRoot")

    if indeterminate:
        logger.warning(
            "session staleness check could not verify %d file(s) (%s); freshness is "
            "unverified rather than removed. Sample: %s",
            len(indeterminate),
            ", ".join(sorted(indeterminate_kinds)),
            ", ".join(indeterminate[:3]),
        )

    return {
        "added": added,
        "modified": sorted(dict.fromkeys(modified)),
        "removed": removed,
        **({"unverified": indeterminate} if indeterminate else {}),
    }


def _from_other_extractor(payload: dict[str, Any]) -> bool:
    return payload.get("extractor") != _EXTRACTOR_VERSION


def _ensure_session_not_stale(
    payload: dict[str, Any],
    *,
    detect_added_files: bool = False,
    deadline_monotonic: float | None = None,
) -> None:
    if payload.get("snapshot_unreadable_paths", {}).get("count"):
        raise SessionStaleError("session content snapshot is incomplete; refresh before reuse")
    if _from_other_extractor(payload):
        raise SessionStaleError(
            "session was saved by a tg version that reads source differently; "
            "run tg session refresh before reuse"
        )
    changeset = _stale_changeset(
        payload,
        detect_added_files=detect_added_files,
        deadline_monotonic=deadline_monotonic,
    )
    if _changeset_has_entries(changeset):
        raise SessionStaleError(_changeset_message(cast(dict[str, list[str]], changeset)))


def _resolve_request_session_target(
    request: dict[str, Any], session_id: str, path: str
) -> tuple[str, str]:
    raw_session_id = request.get("session_id")
    requested_session_id = (
        session_id if raw_session_id is None else (str(raw_session_id).strip() or session_id)
    )
    requested_path = request.get("path", request.get("root", path))
    resolved_path = str(requested_path).strip() if requested_path is not None else path
    return requested_session_id, resolved_path or path


def _new_session_id(root: Path) -> str:
    timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
    return f"session-{timestamp}-{root.name}-{uuid4().hex[:8]}"


def _effective_session_max_repo_files(
    requested: int | None,
    payload: dict[str, Any] | None = None,
) -> int:
    if requested is not None:
        return max(1, int(requested))
    if payload is not None:
        scan_limit = payload.get("scan_limit")
        if isinstance(scan_limit, dict) and scan_limit.get("max_repo_files") is not None:
            try:
                return max(1, int(cast(int | str, scan_limit["max_repo_files"])))
            except (TypeError, ValueError):
                pass
    return DEFAULT_AGENT_REPO_MAP_LIMIT


def open_session(
    path: str = ".",
    *,
    max_repo_files: int | None = DEFAULT_AGENT_REPO_MAP_LIMIT,
    deadline_monotonic: float | None = None,
) -> SessionOpenResult:
    """Open a bounded warm session; one deadline covers map build and snapshot capture."""
    root = _resolve_root(Path(path), must_exist=True)
    # Scan the caller's scope while storing beneath the anchored project root; do not widen it.
    scan_target = Path(path).expanduser().resolve()
    if not scan_target.is_dir():
        scan_target = scan_target.parent
    started_at = monotonic()
    effective_max_repo_files = _effective_session_max_repo_files(max_repo_files)
    with collect_content_receipts() as content_receipts:
        repo_map = build_repo_map(
            scan_target,
            max_repo_files=effective_max_repo_files,
            deadline_monotonic=deadline_monotonic,
        )
        built_at = monotonic()
    created_at = datetime.now(UTC).isoformat()
    session_id = _new_session_id(root)
    changeset = _empty_changeset()
    scan_limit = cast(dict[str, Any] | None, repo_map.get("scan_limit"))
    snapshot_unreadable = _UnreadablePathFlag()
    snapshot = _capture_snapshot(
        _snapshot_input_paths(
            root,
            repo_map["related_paths"],
            content_receipts,
            max(64, effective_max_repo_files),
            snapshot_unreadable,
        ),
        unreadable_hit=snapshot_unreadable,
        root=root,
        deadline_monotonic=deadline_monotonic,
        expected=content_receipts,
    )
    payload = {
        "version": _SESSION_VERSION,
        "extractor": _EXTRACTOR_VERSION,
        "session_id": session_id,
        "root": str(root),
        "created_at": created_at,
        "repo_map": repo_map,
        "snapshot": snapshot,
        "refresh_type": "full",
        "changeset": changeset,
        "scan_limit": scan_limit,
        "build_seconds": max(0.0, built_at - started_at),
        "current_generation": _snapshot_generation(snapshot),
    }
    if snapshot_unreadable.hit:
        # Task #288: mirrors `build_repo_map`'s `unreadable_paths = {count, sample}` shape (#276).
        # Emitted ONLY when it fired, so a clean capture is byte-identical to the old payload and
        # a reader can trust the key's ABSENCE to mean "the snapshot covered everything".
        payload["snapshot_unreadable_paths"] = {
            "count": snapshot_unreadable.count,
            "sample": list(snapshot_unreadable.sample),
        }
    prepare_directory(root, _sessions_dir(root))
    from tensor_grep.cli.git_exclude_hygiene import ensure_git_info_exclude

    ensure_git_info_exclude(root)
    session_path = _session_payload_path(root, session_id)
    seal_session(payload, root)

    record = SessionRecord(
        version=_SESSION_VERSION,
        session_id=session_id,
        root=str(root),
        created_at=created_at,
        file_count=len(repo_map["files"]),
        symbol_count=len(repo_map["symbols"]),
    )
    # q10 RMW race: load->mutate->write must be atomic w.r.t. every other writer of this
    # index.json, cross-process and cross-thread, or a concurrent insert can be lost (see
    # _index_lock.index_lock docstring / AGENTS.md Backend Fail-Closed Contract).
    index_published = False
    dropped_records: list[SessionRecord] = []

    def mark_index_published() -> None:
        nonlocal index_published
        index_published = True

    try:
        with index_lock(
            _index_path(root), deadline_monotonic=deadline_monotonic, root=root
        ) as parent_fd:
            records = _load_index(root, parent_fd=parent_fd)
            _write_session_json(root, session_path, payload, parent_fd=parent_fd)
            records = [existing for existing in records if existing.session_id != session_id]
            records.insert(0, record)
            candidates = list(records)
            records = _prune_session_records(
                root,
                records,
                preserve_id=session_id,
                unlink_dropped=False,
            )
            retained_ids = {existing.session_id for existing in records}
            dropped_records = [
                existing for existing in candidates if existing.session_id not in retained_ids
            ]
            if dropped_records:
                _record_pruned_session_ids(
                    root, [d.session_id for d in dropped_records], parent_fd=parent_fd
                )
            _write_index(
                root,
                records,
                after_publish=mark_index_published,
                parent_fd=parent_fd,
            )
            _unlink_session_records(root, dropped_records, parent_fd=parent_fd)
    finally:
        # Never remove an indexed payload before its replacement index is durable. Conversely,
        # a failed lock/index publication must not leave the just-written payload orphaned. A
        # signal can arrive after the atomic replace but before its receipt callback, so confirm
        # absence under the write lock; uncertainty preserves the payload for the next sweep.
        if not index_published:
            try:
                with index_lock(
                    _index_path(root), deadline_monotonic=deadline_monotonic, root=root
                ) as parent_fd:
                    if not any(
                        existing.session_id == session_id
                        for existing in _load_index(root, parent_fd=parent_fd)
                    ):
                        _unlink_session_records(root, [record], parent_fd=parent_fd)
            except BaseException:
                pass
    return SessionOpenResult(
        session_id=session_id,
        root=str(root),
        created_at=created_at,
        file_count=record.file_count,
        symbol_count=record.symbol_count,
        refresh_type="full",
        changeset=changeset,
        scan_limit=scan_limit,
        build_seconds=max(0.0, built_at - started_at),
    )


def refresh_session(
    session_id: str,
    path: str = ".",
    *,
    max_repo_files: int | None = None,
    payload_cache: _SessionServeCache | None = None,
    deadline_monotonic: float | None = None,
) -> SessionRefreshResult:
    # Invalidate process-local products before rederiving a session from current sources.
    _clear_all_source_caches()
    root = _resolve_root(Path(path))
    try:
        initial_records = _load_index(root)
    except (OSError, ValueError):
        initial_records = []
    was_indexed_initially = any(record.session_id == session_id for record in initial_records)
    verified_existing = True
    try:
        existing = get_session(session_id, path)
    except SessionStaleError:
        try:
            existing = _get_session_unverified(session_id, path)
        except SessionStaleError:
            existing = {"root": str(root)}
        verified_existing = False
    scan_target = _session_scan_target(existing, root) if verified_existing else root
    effective_max_repo_files = _effective_session_max_repo_files(
        max_repo_files,
        existing if verified_existing else None,
    )
    changeset = (
        _stale_changeset(
            existing,
            detect_added_files=True,
            deadline_monotonic=deadline_monotonic,
        )
        if verified_existing
        else None
    )
    refresh_type = "full"
    refresh_fallback_reason: str | None = (
        None if verified_existing else "unverified_session_provenance"
    )
    with collect_content_receipts() as content_receipts:
        if changeset is not None:
            try:
                repo_map = build_repo_map_incremental(
                    {**existing["repo_map"], "path": str(scan_target)},
                    changeset,
                    max_repo_files=effective_max_repo_files,
                    deadline_monotonic=deadline_monotonic,
                )
                refresh_type = "incremental"
            except Exception:
                logger.warning("Incremental session refresh failed; performing a full rebuild")
                repo_map = build_repo_map(
                    scan_target,
                    max_repo_files=effective_max_repo_files,
                    deadline_monotonic=deadline_monotonic,
                )
                refresh_type = "full"
                refresh_fallback_reason = "incremental_failed"
        else:
            repo_map = build_repo_map(
                scan_target,
                max_repo_files=effective_max_repo_files,
                deadline_monotonic=deadline_monotonic,
            )
            changeset = _empty_changeset()
    refreshed_at = datetime.now(UTC).isoformat()
    created_at = str(existing.get("created_at", refreshed_at))
    snapshot_unreadable = _UnreadablePathFlag()  # task #288, see open_session
    snapshot = _capture_snapshot(
        _snapshot_input_paths(
            root,
            repo_map["related_paths"],
            content_receipts,
            max(64, effective_max_repo_files),
            snapshot_unreadable,
        ),
        unreadable_hit=snapshot_unreadable,
        root=root,
        deadline_monotonic=deadline_monotonic,
        expected=content_receipts,
    )
    payload = {
        "version": _SESSION_VERSION,
        "extractor": _EXTRACTOR_VERSION,
        "session_id": session_id,
        "root": str(root),
        "created_at": created_at,
        "refreshed_at": refreshed_at,
        "repo_map": repo_map,
        "snapshot": snapshot,
        "refresh_type": refresh_type,
        "changeset": changeset,
        "scan_limit": cast(dict[str, Any] | None, repo_map.get("scan_limit")),
        "current_generation": _snapshot_generation(snapshot),
    }
    if snapshot_unreadable.hit:
        # Task #288: mirrors `build_repo_map`'s `unreadable_paths = {count, sample}` shape (#276).
        # Emitted ONLY when it fired, so a clean capture is byte-identical to the old payload and
        # a reader can trust the key's ABSENCE to mean "the snapshot covered everything".
        payload["snapshot_unreadable_paths"] = {
            "count": snapshot_unreadable.count,
            "sample": list(snapshot_unreadable.sample),
        }
    if refresh_fallback_reason is not None:
        payload["refresh_fallback_reason"] = refresh_fallback_reason
    session_path = _session_payload_path(root, session_id)

    # Serialize payload and index publication with every other session writer under one lock.
    with index_lock(
        _index_path(root), deadline_monotonic=deadline_monotonic, root=root
    ) as parent_fd:
        records = _load_index(root, parent_fd=parent_fd)
        is_indexed_now = any(record.session_id == session_id for record in records)
        try:
            pruned_ids = _load_pruned_session_ids(root, parent_fd=parent_fd)
        except (OSError, ValueError) as exc:
            raise SessionStaleError(f"session pruned tombstones unreadable: {exc}") from exc
        if not is_indexed_now and (was_indexed_initially or session_id in pruned_ids):
            if payload_cache is not None:
                payload_cache.evict(session_id, str(root))
            raise FileNotFoundError(f"Session not found: {session_id}") from None

        # Preserve a concurrent prepare only from a still-authenticated session payload.
        current_on_disk = existing
        try:
            current_on_disk = read_session_payload(root, session_path, parent_fd=parent_fd)
        except FileNotFoundError:
            if payload_cache is not None:
                payload_cache.evict(session_id, str(root))
            raise FileNotFoundError(f"Session not found: {session_id}") from None
        except (OSError, SessionPayloadError):
            # Payload unreadable at this instant (e.g. mid-write elsewhere); fall back to
            # the pre-lock snapshot rather than failing the refresh outright.
            current_on_disk = existing
        carried = current_on_disk.get("last_prepare")
        if (
            verified_existing
            and isinstance(carried, dict)
            and current_on_disk.get("session_id") == session_id
            and current_on_disk.get("root") == existing.get("root")
            and verified_session(current_on_disk, root)
        ):
            payload["last_prepare"] = _carry_last_prepare(carried, _snapshot_generation(snapshot))
        seal_session(payload, root)
        _write_session_json(root, session_path, payload, parent_fd=parent_fd)

        updated_record = SessionRecord(
            version=_SESSION_VERSION,
            session_id=session_id,
            root=str(root),
            created_at=created_at,
            file_count=len(repo_map["files"]),
            symbol_count=len(repo_map["symbols"]),
        )
        dropped_records: list[SessionRecord] = []
        for index, record in enumerate(records):
            if record.session_id == session_id:
                records[index] = updated_record
                break
        else:
            records.insert(0, updated_record)
            candidates = list(records)
            records = _prune_session_records(
                root,
                records,
                preserve_id=session_id,
                unlink_dropped=False,
            )
            retained_ids = {record.session_id for record in records}
            dropped_records = [
                record for record in candidates if record.session_id not in retained_ids
            ]
        if dropped_records:
            _record_pruned_session_ids(
                root, [d.session_id for d in dropped_records], parent_fd=parent_fd
            )
        _write_index(root, records, parent_fd=parent_fd)
        _unlink_session_records(root, dropped_records, parent_fd=parent_fd)
        if payload_cache is not None:
            for dropped in dropped_records:
                payload_cache.evict(dropped.session_id, str(root))
            payload_cache.put(session_id, str(root), payload)

    return SessionRefreshResult(
        session_id=session_id,
        root=str(root),
        refreshed_at=refreshed_at,
        file_count=len(repo_map["files"]),
        symbol_count=len(repo_map["symbols"]),
        refresh_type=refresh_type,
        changeset=changeset,
        scan_limit=cast(dict[str, Any] | None, repo_map.get("scan_limit")),
        refresh_fallback_reason=refresh_fallback_reason,
    )


def list_sessions(path: str = ".") -> list[SessionRecord]:
    root = _resolve_root(Path(path))
    return _load_index(root)


def list_sessions_with_discovery(path: str = ".") -> tuple[list[SessionRecord], str, bool]:
    root = _resolve_root(Path(path))
    direct = _load_index(root)
    if direct:
        return direct, str(root), False

    # audit S9: discovery here only reads index *metadata* (not session payloads), and is a
    # documented `tg session list` convenience for locating a child scope from a parent cwd.
    # Payload *loading* confinement is enforced in `_session_root_for_payload`/`get_session`.
    records: list[SessionRecord] = []
    discovered_roots = [candidate for candidate in _nearby_session_roots(path) if candidate != root]
    for discovered_root in discovered_roots:
        records.extend(_load_index(discovered_root))

    records.sort(key=lambda record: record.created_at, reverse=True)
    return (
        records,
        str(discovered_roots[0]) if len(discovered_roots) == 1 else str(root),
        bool(records),
    )


def _get_session_unverified(session_id: str, path: str = ".") -> dict[str, Any]:
    root = _session_root_for_payload(session_id, path)
    _session_payload_path(root, session_id)
    raw_session_path = _sessions_dir(root) / f"{session_id}.json"
    try:
        pruned_ids = _load_pruned_session_ids(root)
    except (OSError, ValueError) as exc:
        raise SessionStaleError(f"session pruned tombstones unreadable: {exc}") from exc
    if session_id in pruned_ids:
        try:
            indexed = any(r.session_id == session_id for r in _load_index(root))
        except (OSError, ValueError):
            indexed = False
        if not indexed:
            raise FileNotFoundError(f"Session not found: {session_id}")
    try:
        payload = read_session_payload(root, raw_session_path)
    except FileNotFoundError:
        raise FileNotFoundError(f"Session not found: {session_id}") from None
    except SessionPayloadError as exc:
        raise SessionStaleError(str(exc)) from exc
    # audit S9: verify the payload was written for the directory we loaded it from, so a
    # payload that escaped (or was planted) under a mismatched root is not silently served.
    # A refresh reads this payload before its seal is checked.
    if _names_another_drive(payload, root):
        raise SessionStaleError("session payload names another drive or host")
    recorded_root = payload.get("root")
    if recorded_root is not None:
        try:
            resolved_recorded_root: Path | None = _resolve_root(Path(str(recorded_root)))
        except OSError:
            # Cannot resolve the recorded root (e.g. transient FS error); skip the check
            # rather than failing a payload we loaded from the requested root.
            resolved_recorded_root = None
        if resolved_recorded_root is not None and resolved_recorded_root != root:
            raise FileNotFoundError(
                f"Session root mismatch for {session_id}: payload root {recorded_root!r} "
                f"does not match {root}"
            )
    return payload


def get_session(session_id: str, path: str = ".") -> dict[str, Any]:
    payload = _get_session_unverified(session_id, path)
    root = _session_root_for_payload(session_id, path)
    if payload.get("session_id") != session_id or not verified_session(payload, root):
        from tensor_grep.cli.symbols_cache_auth import key_folder_hint

        raise SessionStaleError(
            "session snapshot authentication failed or is unavailable; "
            f"{key_folder_hint()}run tg session refresh before reuse (unsigned legacy sessions require refresh)"
        )
    return payload


_PRUNED_FILE = "pruned.json"


def _pruned_path(root: Path) -> Path:
    return _sessions_dir(root) / _PRUNED_FILE


def _load_pruned_session_ids(root: Path, *, parent_fd: int | None = None) -> set[str]:
    try:
        raw = read_confined(
            root,
            _pruned_path(root),
            _SESSION_INDEX_MAX_BYTES,
            require_single_link=True,
            parent_fd=parent_fd,
        )
    except FileNotFoundError:
        return set()
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, list) or not all(isinstance(item, str) for item in payload):
        raise ValueError("session pruned tombstones must be a JSON array of strings")
    return set(payload)


def _is_single_segment_session_id(session_id: str) -> bool:
    if not session_id or session_id in {".", ".."} or os.sep in session_id:
        return False
    if os.altsep and os.altsep in session_id:
        return False
    candidate = Path(session_id)
    return not candidate.is_absolute() and len(candidate.parts) == 1


def _pruned_payload_still_present(
    root: Path, sessions: Path, sid: str, *, parent_fd: int | None = None
) -> bool:
    try:
        if parent_fd is not None:
            os.stat(f"{sid}.json", dir_fd=parent_fd, follow_symlinks=False)
        else:
            stat_confined(root, sessions / f"{sid}.json")
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _record_pruned_session_ids(
    root: Path, pruned_ids: list[str], *, parent_fd: int | None = None
) -> None:
    existing = _load_pruned_session_ids(root, parent_fd=parent_fd)
    sessions = _sessions_dir(root)
    live_existing = [
        sid
        for sid in sorted(existing)
        if _is_single_segment_session_id(sid)
        and _pruned_payload_still_present(root, sessions, sid, parent_fd=parent_fd)
    ]
    merged = list(dict.fromkeys([*live_existing, *pruned_ids]))
    if len(json.dumps(merged, indent=2).encode("utf-8")) > _SESSION_INDEX_MAX_BYTES:
        raise OSError(
            "session pruned tombstone log exceeds maximum size; clean up locked session payloads"
        )
    _write_session_json(root, _pruned_path(root), merged, parent_fd=parent_fd)


def _session_payload_identity(root: Path, session_id: str) -> tuple[int, int, int, int, int] | None:
    if not _is_single_segment_session_id(session_id):
        return None
    raw_path = _sessions_dir(root) / f"{session_id}.json"
    try:
        info = stat_confined(root, raw_path)
        if session_id in _load_pruned_session_ids(root) and not any(
            record.session_id == session_id for record in _load_index(root)
        ):
            return None
    except (OSError, ValueError):
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or (getattr(info, "st_file_attributes", 0) & 0x400)
        or info.st_nlink > 1
    ):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _load_session_payload(
    session_id: str,
    path: str = ".",
    *,
    refresh_on_stale: bool = False,
    payload_cache: _SessionServeCache | None = None,
) -> dict[str, Any]:
    try:
        payload = get_session(session_id, path)
        _ensure_session_not_stale(payload, detect_added_files=refresh_on_stale)
    except SessionStaleError:
        if not refresh_on_stale:
            raise
        refresh_session(session_id, path, payload_cache=payload_cache)
        payload = get_session(session_id, path)
        _ensure_session_not_stale(payload, detect_added_files=True)
    return payload


def _session_health_payload(
    session_id: str,
    payload: dict[str, Any],
    *,
    deadline_monotonic: float | None = None,
) -> dict[str, Any]:
    repo_map = cast(dict[str, Any], payload.get("repo_map") or {})
    changeset = (
        _stale_changeset(payload, detect_added_files=False, deadline_monotonic=deadline_monotonic)
        or _empty_changeset()
    )
    stale = _changeset_has_entries(changeset) or _from_other_extractor(payload)
    return {
        "version": _SESSION_VERSION,
        "session_id": session_id,
        "root": str(payload.get("root", repo_map.get("path", "."))),
        "created_at": str(payload.get("created_at", "")),
        "refreshed_at": str(payload.get("refreshed_at", payload.get("created_at", ""))),
        "refresh_type": str(payload.get("refresh_type", "full")),
        "file_count": len(cast(list[Any], repo_map.get("files", []))),
        "symbol_count": len(cast(list[Any], repo_map.get("symbols", []))),
        "ok": not stale,
        "stale": stale,
        "changeset": changeset,
    }


from tensor_grep.cli.state import session_serve as _session_serve  # noqa: E402

session_context = _session_serve.session_context
session_context_edit_plan = _session_serve.session_context_edit_plan
_limited_session_repo_map = _session_serve._limited_session_repo_map
_serve_request_cache_value = _session_serve._serve_request_cache_value
_serve_payload_fingerprint = _session_serve._serve_payload_fingerprint
_serve_response_cache_key = _session_serve._serve_response_cache_key
session_context_render = _session_serve.session_context_render
session_blast_radius = _session_serve.session_blast_radius
session_file_importers = _session_serve.session_file_importers
session_blast_radius_plan = _session_serve.session_blast_radius_plan
session_blast_radius_render = _session_serve.session_blast_radius_render
_serve_session_request_from_payload = _session_serve._serve_session_request_from_payload
serve_session_request = _session_serve.serve_session_request
serve_session_stream = _session_serve.serve_session_stream
