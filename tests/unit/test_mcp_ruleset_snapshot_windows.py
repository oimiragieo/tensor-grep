"""Windows NTFS directory metadata regression tests for MCP ruleset snapshots (TG-01)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tensor_grep.cli import mcp_ruleset_snapshot as snapshot_mod
from tensor_grep.cli import mcp_server as _mcp_server  # noqa: F401
from tensor_grep.cli.mcp import server as mcp_runtime
from tensor_grep.cli.mcp_ruleset_snapshot import (
    _iter_windows_snapshot_directory,
    _open_windows_snapshot_directory,
    _windows_entry_matches_stat,
    _windows_filetime_ns,
    _WindowsSnapshotEntry,
)
from tensor_grep.cli.mcp_snapshot_support import confined_mcp_scan_snapshot

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"

# Arbitrary Windows FILETIME (2025-01-01T00:00:00Z in 100ns ticks since 1601-01-01).
_SAMPLE_FILETIME = 133_801_632_000_000_000
_SAMPLE_CTIME_NS = _windows_filetime_ns(_SAMPLE_FILETIME)
_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_ARCHIVE = 0x20


def _fake_stat(
    *,
    st_mode: int,
    st_ino: int,
    st_size: int,
    st_file_attributes: int,
    st_ctime_ns: int = _SAMPLE_CTIME_NS,
    st_mtime_ns: int = _SAMPLE_CTIME_NS,
) -> Any:
    return SimpleNamespace(
        st_mode=st_mode,
        st_ino=st_ino,
        st_size=st_size,
        st_file_attributes=st_file_attributes,
        st_ctime_ns=st_ctime_ns,
        st_mtime_ns=st_mtime_ns,
    )


def test_windows_entry_matches_stat_allows_ntfs_directory_size_mismatch() -> None:
    """NTFS FileIdBothDirectoryInfo reports end_of_file=0 while lstat reports st_size=4096."""
    entry = _WindowsSnapshotEntry(
        name=".git",
        file_id=123456789,
        end_of_file=0,
        creation_time=_SAMPLE_FILETIME,
        last_write_time=_SAMPLE_FILETIME,
        change_time=_SAMPLE_FILETIME,
        file_attributes=_FILE_ATTRIBUTE_DIRECTORY,
    )
    info = _fake_stat(
        st_mode=stat.S_IFDIR | 0o755,
        st_ino=123456789,
        st_size=4096,
        st_file_attributes=_FILE_ATTRIBUTE_DIRECTORY,
        st_mtime_ns=_SAMPLE_CTIME_NS + 1_000_000_000,
    )

    assert _windows_entry_matches_stat(entry, cast("Any", info)) is True


def test_windows_entry_matches_stat_rejects_regular_file_size_or_id_toctou() -> None:
    """Regular files must still reject end_of_file != st_size and file_id != st_ino."""
    entry = _WindowsSnapshotEntry(
        name="app.py",
        file_id=987654321,
        end_of_file=128,
        creation_time=_SAMPLE_FILETIME,
        last_write_time=_SAMPLE_FILETIME,
        change_time=_SAMPLE_FILETIME,
        file_attributes=_FILE_ATTRIBUTE_ARCHIVE,
    )
    matching_info = _fake_stat(
        st_mode=stat.S_IFREG | 0o644,
        st_ino=987654321,
        st_size=128,
        st_file_attributes=_FILE_ATTRIBUTE_ARCHIVE,
    )
    size_changed_info = _fake_stat(
        st_mode=stat.S_IFREG | 0o644,
        st_ino=987654321,
        st_size=256,
        st_file_attributes=_FILE_ATTRIBUTE_ARCHIVE,
    )
    inode_changed_info = _fake_stat(
        st_mode=stat.S_IFREG | 0o644,
        st_ino=111111111,
        st_size=128,
        st_file_attributes=_FILE_ATTRIBUTE_ARCHIVE,
    )

    assert _windows_entry_matches_stat(entry, cast("Any", matching_info)) is True
    assert _windows_entry_matches_stat(entry, cast("Any", size_changed_info)) is False
    assert _windows_entry_matches_stat(entry, cast("Any", inode_changed_info)) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows NTFS directory snapshot test")
def test_confined_mcp_scan_snapshot_succeeds_with_populated_ntfs_subdirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real Windows NTFS directories with index allocations (st_size >= 4096) snapshot cleanly."""
    from tensor_grep.cli import session_daemon_winsec as winsec

    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("TG_MCP_ROOT", str(repo))

    # Populate subdirectories enough to force NTFS $INDEX_ALLOCATION (st_size >= 4096).
    git_dir = repo / ".git"
    git_dir.mkdir()
    for idx in range(45):
        (git_dir / f"entry_with_long_name_{idx:03d}.txt").write_text(
            f"data {idx}\n", encoding="utf-8"
        )

    pkg_dir = repo / "pkg"
    pkg_dir.mkdir()
    for idx in range(45):
        (pkg_dir / f"module_with_long_name_{idx:03d}.py").write_text(
            f"VALUE_{idx} = {idx}\n", encoding="utf-8"
        )

    target = repo / "app.py"
    target.write_text("def hello() -> int:\n    return 42\n", encoding="utf-8")

    # Explicitly prove the NTFS directory exhibits end_of_file == 0 while lstat().st_size > 0.
    pkg_stat = pkg_dir.lstat()
    assert pkg_stat.st_size > 0
    repo_handle = _open_windows_snapshot_directory(repo, repo.lstat())
    try:
        entries_by_name = {
            entry.name: entry for entry in _iter_windows_snapshot_directory(repo_handle)
        }
    finally:
        winsec.close_handle(repo_handle)
    assert entries_by_name["pkg"].end_of_file == 0
    assert entries_by_name[".git"].end_of_file == 0

    with confined_mcp_scan_snapshot(str(repo), label="path") as (_, snapshot):
        assert snapshot.is_directory is True
        assert (snapshot.scan_path / "app.py").read_text(encoding="utf-8") == target.read_text(
            encoding="utf-8"
        )
        assert (snapshot.scan_path / "pkg" / "module_with_long_name_000.py").exists()


def _install_mock_windows_dir_hooks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    handle_file_id: int,
    handle_metadata: tuple[int, int, int, int, int, bool],
) -> list[Any]:
    from tensor_grep.cli import session_daemon_winsec as winsec

    closed: list[Any] = []
    fake_handle = object()

    monkeypatch.setattr(winsec, "open_no_follow", lambda *_a, **_k: fake_handle)
    monkeypatch.setattr(winsec, "close_handle", lambda h: closed.append(h))
    monkeypatch.setattr(winsec, "file_id_info", lambda _h: (7, handle_file_id))
    monkeypatch.setattr(snapshot_mod, "_windows_volume_is_remote", lambda _h: False)
    monkeypatch.setattr(snapshot_mod, "_windows_filesystem_name", lambda _h: "NTFS")
    monkeypatch.setattr(snapshot_mod, "_windows_handle_metadata", lambda _h: handle_metadata)
    return closed


def test_open_windows_snapshot_directory_accepts_ntfs_zero_vs_4096_end_of_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directory open succeeds when enumeration reports EndOfFile=0 and handle reports 4096."""
    entry = _WindowsSnapshotEntry(
        name="pkg",
        file_id=123456789,
        end_of_file=0,
        creation_time=_SAMPLE_FILETIME,
        last_write_time=_SAMPLE_FILETIME,
        change_time=_SAMPLE_FILETIME,
        file_attributes=_FILE_ATTRIBUTE_DIRECTORY,
    )
    closed = _install_mock_windows_dir_hooks(
        monkeypatch,
        handle_file_id=123456789,
        handle_metadata=(
            _SAMPLE_FILETIME,
            _SAMPLE_FILETIME + 50,
            _SAMPLE_FILETIME + 50,
            _FILE_ATTRIBUTE_DIRECTORY,
            4096,
            True,
        ),
    )

    handle = _open_windows_snapshot_directory(tmp_path, None, expected_entry=entry)

    assert handle is not None
    assert closed == []


@pytest.mark.parametrize(
    ("handle_file_id", "handle_metadata"),
    [
        pytest.param(
            123456789,
            (
                _SAMPLE_FILETIME + 1,
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _FILE_ATTRIBUTE_DIRECTORY,
                4096,
                True,
            ),
            id="mismatched-creation-time",
        ),
        pytest.param(
            123456789,
            (
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _FILE_ATTRIBUTE_DIRECTORY | 0x2,
                4096,
                True,
            ),
            id="mismatched-file-attributes",
        ),
        pytest.param(
            123456789,
            (
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _FILE_ATTRIBUTE_DIRECTORY,
                4096,
                False,
            ),
            id="mismatched-directory-bit",
        ),
        pytest.param(
            999999999,
            (
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _SAMPLE_FILETIME,
                _FILE_ATTRIBUTE_DIRECTORY,
                4096,
                True,
            ),
            id="mismatched-file-id",
        ),
    ],
)
def test_open_windows_snapshot_directory_rejects_metadata_or_id_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    handle_file_id: int,
    handle_metadata: tuple[int, int, int, int, int, bool],
) -> None:
    """Mismatched creation_time, file_attributes, directory bit, or file_id must fail closed."""
    entry = _WindowsSnapshotEntry(
        name="pkg",
        file_id=123456789,
        end_of_file=0,
        creation_time=_SAMPLE_FILETIME,
        last_write_time=_SAMPLE_FILETIME,
        change_time=_SAMPLE_FILETIME,
        file_attributes=_FILE_ATTRIBUTE_DIRECTORY,
    )
    closed = _install_mock_windows_dir_hooks(
        monkeypatch,
        handle_file_id=handle_file_id,
        handle_metadata=handle_metadata,
    )

    with pytest.raises(OSError, match="metadata differs from enumeration"):
        _open_windows_snapshot_directory(tmp_path, None, expected_entry=entry)

    assert len(closed) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows stdio numpy preload test")
def test_preload_windows_numpy_ignores_shadow_module_in_cwd(tmp_path: Path) -> None:
    """_preload_windows_numpy must never execute a poisoned numpy.py from cwd or sys.path[0]."""
    (tmp_path / "numpy.py").write_text(
        'raise RuntimeError("shadowed numpy executed")\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    probe = (
        "import json, os, sys\n"
        "from tensor_grep.cli.mcp.server import _preload_windows_numpy\n"
        "sys.path[:0] = ['', '.', os.getcwd()]\n"
        "before = list(sys.path)\n"
        "_preload_windows_numpy()\n"
        "after = list(sys.path)\n"
        "mod = sys.modules.get('numpy')\n"
        "print(json.dumps({\n"
        "    'path_restored': before == after,\n"
        "    'numpy_file': getattr(mod, '__file__', None),\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    data = json.loads(proc.stdout)
    assert data["path_restored"] is True
    if data["numpy_file"] is not None:
        assert os.path.normcase(os.path.abspath(data["numpy_file"])) != os.path.normcase(
            os.path.abspath(tmp_path / "numpy.py")
        )


def test_preload_windows_numpy_skips_non_main_thread() -> None:
    """_preload_windows_numpy must be a no-op off the main thread."""
    original = list(sys.path)
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            mcp_runtime._preload_windows_numpy()
        except BaseException as exc:  # pragma: no cover - failure path
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert errors == []
    assert list(sys.path) == original


def test_windows_volume_matches_stat_dev_handles_py311_and_py312(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows CPython <3.12 truncates st_dev to 32 bits; 3.12+ uses full 64-bit volume serial."""
    from tensor_grep.cli import mcp_ruleset_snapshot

    full_serial = 0x12345678_9ABCDEF0
    low_32 = 0x9ABCDEF0

    monkeypatch.setattr(mcp_ruleset_snapshot.sys, "platform", "win32")
    monkeypatch.setattr(mcp_ruleset_snapshot.sys, "version_info", (3, 11, 9))
    assert mcp_ruleset_snapshot._windows_volume_matches_stat_dev(full_serial, low_32) is True
    assert mcp_ruleset_snapshot._windows_volume_matches_stat_dev(full_serial, low_32 + 1) is False

    monkeypatch.setattr(mcp_ruleset_snapshot.sys, "version_info", (3, 12, 5))
    assert mcp_ruleset_snapshot._windows_volume_matches_stat_dev(full_serial, full_serial) is True
    assert mcp_ruleset_snapshot._windows_volume_matches_stat_dev(full_serial, low_32) is False
    assert (
        mcp_ruleset_snapshot._windows_volume_matches_stat_dev(0x99999999_9ABCDEF0, full_serial)
        is False
    )
