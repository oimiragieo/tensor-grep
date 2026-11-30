"""Path-containment regression tests for the session store (audit HIGH).

``session_id`` reached ``_session_payload_path`` from the CLI, the MCP
``tg_session_show`` / ``tg_session_refresh`` tools, and the token-authenticated
session daemon with no validation. An absolute or ``..``-shaped id resets pathlib's
join and escapes the sessions dir, giving arbitrary ``.json`` read via ``get_session``
and destructive overwrite via ``refresh_session``. These import ONLY ``session_store``
so they run standalone in CI, mirroring ``test_checkpoint_containment.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tensor_grep.cli import session_store


@pytest.mark.parametrize(
    "evil_id",
    ["../escape", "../../escape", "sub/../../escape", ".."],
)
def test_session_payload_path_refuses_traversal(tmp_path: Path, evil_id: str) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(ValueError):
        session_store._session_payload_path(root, evil_id)


def test_session_payload_path_refuses_absolute(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    victim = tmp_path / "victim"
    with pytest.raises(ValueError):
        session_store._session_payload_path(root, str(victim))


def test_get_session_refuses_traversal_to_external_file(tmp_path: Path) -> None:
    """An unvalidated session_id let get_session read a .json OUTSIDE the sessions dir."""
    root = tmp_path / "repo"
    root.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    (external / "leak.json").write_text(json.dumps({"secret": "x"}), encoding="utf-8")

    sessions_dir = session_store._sessions_dir(root)
    # id such that f"{id}.json" resolves to external/leak.json
    evil_id = os.path.relpath(external / "leak", sessions_dir)
    with pytest.raises(ValueError):
        session_store.get_session(evil_id, str(root))


def test_session_index_read_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    index_path = session_store._index_path(root)
    index_path.parent.mkdir(parents=True)
    index_path.write_text("[" + " " * 64 + "]", encoding="utf-8")
    monkeypatch.setattr(session_store, "_SESSION_INDEX_MAX_BYTES", 16)

    with pytest.raises(OSError, match="exceeds 16 bytes"):
        session_store._load_index(root)


def test_session_index_read_refuses_symlink(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    external = tmp_path / "external-index.json"
    external.write_text("[]", encoding="utf-8")
    index_path = session_store._index_path(root)
    index_path.parent.mkdir(parents=True)
    try:
        os.symlink(external, index_path)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    with pytest.raises(
        OSError, match=r"refuses non-regular source|Too many levels of symbolic links"
    ):
        session_store._load_index(root)


def test_session_index_read_refuses_dangling_symlink(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    index_path = session_store._index_path(root)
    index_path.parent.mkdir(parents=True)
    try:
        os.symlink(tmp_path / "missing-index.json", index_path)
    except OSError as exc:
        pytest.skip(f"symlink creation unavailable: {exc}")

    with pytest.raises(
        OSError, match=r"refuses non-regular source|Too many levels of symbolic links"
    ):
        session_store._load_index(root)


def test_session_index_read_refuses_hard_link(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    external = tmp_path / "external-index.json"
    external.write_text("[]", encoding="utf-8")
    index_path = session_store._index_path(root)
    index_path.parent.mkdir(parents=True)
    try:
        os.link(external, index_path)
    except OSError as exc:
        pytest.skip(f"hard-link creation unavailable: {exc}")

    with pytest.raises(OSError, match="multiply linked source"):
        session_store._load_index(root)


def test_session_payload_path_allows_legit_id(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    payload_path = session_store._session_payload_path(
        root, "session-20260101000000000000-repo-deadbeef"
    )
    sessions_dir_resolved = session_store._sessions_dir(root).resolve()
    assert sessions_dir_resolved in payload_path.parents


def test_cleanup_paths_tolerate_traversal_id_without_raising(tmp_path: Path) -> None:
    """The traversal guard raises ValueError, so cleanup paths that only caught OSError
    would crash on a locally-tampered index.json record instead of skipping it. Both the
    session-store prune and the daemon implicit-cleanup must degrade gracefully."""
    from tensor_grep.cli.session_daemon import _remove_implicit_session_payload

    root = tmp_path / "repo"
    root.mkdir()

    # Must not raise even though "../../evil" is refused by _session_payload_path.
    _remove_implicit_session_payload(str(root), "../../evil")

    def _record(session_id: str) -> session_store.SessionRecord:
        return session_store.SessionRecord(
            version=1,
            session_id=session_id,
            root=str(root),
            created_at="2026-01-01T00:00:00+00:00",
            file_count=0,
            symbol_count=0,
        )

    # Two records so the traversal-shaped one lands in the dropped tail and its payload
    # unlink is attempted (records are newest-first; max_records clamps to a minimum of 1).
    records = [_record("session-keep"), _record("../../evil")]
    retained = session_store._prune_session_records(root, records, max_records=1)
    assert [r.session_id for r in retained] == ["session-keep"]
