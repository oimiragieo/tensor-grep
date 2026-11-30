"""Consumer regressions for intermediate-parent swaps after confinement pins."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import symbols_cache_io, unified_cache
from tensor_grep.core import registry_grounding
from tensor_grep.io import confined


class _ParentSwap:
    """Replace a retained parent with an outside link at a deterministic point."""

    def __init__(self, parent: Path, parked: Path, outside: Path) -> None:
        self.parent = parent
        self.parked = parked
        self.outside = outside
        self.requested = threading.Event()
        self.finished = threading.Event()
        self.cancelled = False
        self.swapped = False
        self.blocked: OSError | None = None
        self.errors: list[BaseException] = []
        self.thread = threading.Thread(target=self._replace)

    def _replace(self) -> None:
        try:
            if not self.requested.wait(30):
                raise AssertionError("consumer did not reach the synchronized parent pin")
            if self.cancelled:
                return
            try:
                self.parent.rename(self.parked)
            except OSError as exc:
                if os.name == "nt":
                    self.blocked = exc
                    return
                raise
            if os.name == "nt":
                result = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(self.parent), str(self.outside)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode:
                    raise AssertionError(f"junction replacement failed: {result.stderr}")
            else:
                self.parent.symlink_to(self.outside, target_is_directory=True)
            self.swapped = True
        except BaseException as exc:
            self.errors.append(exc)
        finally:
            self.finished.set()

    def start(self) -> None:
        self.thread.start()

    def synchronize(self) -> None:
        self.requested.set()
        assert self.finished.wait(10), "parent replacement did not finish"
        if self.errors:
            raise AssertionError("parent replacement control failed") from self.errors[0]

    def finish(self) -> None:
        if not self.requested.is_set():
            self.cancelled = True
            self.requested.set()
        self.thread.join(10)
        assert not self.thread.is_alive(), "parent replacement thread did not stop"
        if self.errors:
            raise AssertionError("parent replacement control failed") from self.errors[0]

    def restore(self) -> None:
        if not self.swapped:
            return
        if os.name == "nt":
            os.rmdir(self.parent)
        else:
            self.parent.unlink()
        self.parked.rename(self.parent)


def _synchronized_pin(
    real_pin: Any,
    swap: _ParentSwap,
    trigger: Path,
) -> tuple[Any, list[Path]]:
    reached: list[Path] = []
    trigger = Path(os.path.abspath(trigger))

    @contextmanager
    def pin(root: Path, directory: Path) -> Iterator[int | None]:
        with real_pin(root, directory) as parent_fd:
            current = Path(os.path.abspath(directory))
            if current == trigger and not reached:
                reached.append(current)
                swap.synchronize()
            yield parent_fd

    return pin, reached


def _assert_platform_swap_result(swap: _ParentSwap) -> None:
    if os.name == "nt":
        assert not swap.swapped
        assert swap.blocked is not None, "the retained Windows handle must block parent rename"
        assert getattr(swap.blocked, "winerror", None) in {5, 32}
        swap.parent.rename(swap.parked)
        swap.parked.rename(swap.parent)
    else:
        assert swap.swapped
        assert swap.blocked is None


def test_registry_cache_directory_creates_missing_suffix(tmp_path: Path) -> None:
    cache_root = tmp_path / "registry" / "nested" / "receipts"

    registry_grounding._ensure_cache_directory(cache_root)

    assert cache_root.is_dir()


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory mode semantics")
def test_registry_cache_directory_uses_private_mode_with_permissive_umask(tmp_path: Path) -> None:
    cache_root = tmp_path / "registry" / "nested" / "receipts"
    old_umask = os.umask(0)
    try:
        registry_grounding._ensure_cache_directory(cache_root)
    finally:
        os.umask(old_umask)

    for directory in (cache_root.parents[1], cache_root.parent, cache_root):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_registry_cache_creation_refuses_synchronized_intermediate_parent_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "registry-parent"
    parent.mkdir()
    parked = tmp_path / "parked-registry-parent"
    outside = tmp_path / "outside-registry"
    outside.mkdir()
    cache_root = parent / "nested" / "receipts"
    swap = _ParentSwap(parent, parked, outside)
    pin, reached = _synchronized_pin(confined.pin_confined_directory, swap, parent)
    monkeypatch.setattr(confined, "pin_confined_directory", pin)
    swap.start()
    try:
        if os.name == "nt":
            registry_grounding._ensure_cache_directory(cache_root)
        else:
            with pytest.raises(OSError):
                registry_grounding._ensure_cache_directory(cache_root)
    finally:
        swap.finish()
        _assert_platform_swap_result(swap)
        swap.restore()

    assert reached == [parent]
    assert not list(outside.iterdir()), "cache creation followed the swapped outside parent"
    if os.name == "nt":
        assert cache_root.is_dir()
    else:
        assert (parent / "nested").is_dir()
        assert not cache_root.exists()


def test_unified_regular_read_stays_on_pinned_parent_during_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    parent = root / "cache"
    leaf = parent / "view" / "artifact.bin"
    leaf.parent.mkdir(parents=True)
    original = b"trusted artifact bytes"
    leaf.write_bytes(original)
    parked = root / "parked-cache"
    outside = tmp_path / "outside-cache"
    outside_leaf = outside / "view" / leaf.name
    outside_leaf.parent.mkdir(parents=True)
    outside_leaf.write_bytes(b"outside bytes must not be read")
    swap = _ParentSwap(parent, parked, outside)
    pin, reached = _synchronized_pin(confined.pin_confined_directory, swap, leaf.parent)
    monkeypatch.setattr(unified_cache, "pin_confined_directory", pin)
    swap.start()
    try:
        digest = unified_cache._confined_regular_op(root, leaf, mode="hash")
    finally:
        swap.finish()
        _assert_platform_swap_result(swap)
        swap.restore()

    assert reached == [leaf.parent]
    assert digest == hashlib.sha256(original).hexdigest()
    assert outside_leaf.read_bytes() == b"outside bytes must not be read"


def test_unified_index_scan_stays_on_pinned_parent_during_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    parent = root / ".tg_cache"
    index_dir = parent / "index_v1"
    index_dir.mkdir(parents=True)
    original = b"trusted index bytes"
    (index_dir / "main.tg_index").write_bytes(original)
    parked = root / "parked-tg-cache"
    outside = tmp_path / "outside-tg-cache"
    outside_index = outside / "index_v1" / "main.tg_index"
    outside_index.parent.mkdir(parents=True)
    outside_index.write_bytes(b"outside index bytes must not be read")
    expected_file = hashlib.sha256(original).hexdigest()
    expected = hashlib.sha256(f"main.tg_index:{expected_file}\0".encode()).hexdigest()
    swap = _ParentSwap(parent, parked, outside)
    pin, reached = _synchronized_pin(confined.pin_confined_directory, swap, index_dir)
    monkeypatch.setattr(unified_cache, "pin_confined_directory", pin)
    swap.start()
    try:
        digest = unified_cache.compute_view_artifact_fingerprint(root, "index_v1")
    finally:
        swap.finish()
        _assert_platform_swap_result(swap)
        swap.restore()

    assert reached == [index_dir]
    assert digest == expected
    assert outside_index.read_bytes() == b"outside index bytes must not be read"


def test_symbol_lock_opens_original_leaf_from_pinned_parent_during_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "repo"
    parent = root / "cache"
    cache_dir = parent / "symbols"
    cache_dir.mkdir(parents=True)
    database = cache_dir / "metadata.sqlite3"
    lock = database.with_suffix(".lock")
    lock.write_bytes(b"0")
    expected_identity = (lock.stat().st_dev, lock.stat().st_ino)
    parked = root / "parked-cache"
    outside = tmp_path / "outside-cache"
    outside_lock = outside / "symbols" / lock.name
    outside_lock.parent.mkdir(parents=True)
    outside_lock.write_bytes(b"outside lock")
    outside_identity = (outside_lock.stat().st_dev, outside_lock.stat().st_ino)
    assert outside_identity != expected_identity
    swap = _ParentSwap(parent, parked, outside)
    pin, reached = _synchronized_pin(confined.pin_confined_directory, swap, cache_dir)
    monkeypatch.setattr(symbols_cache_io, "pin_confined_directory", pin)
    opened: list[tuple[int, int]] = []
    real_try = symbols_cache_io._try_cache_lock

    def observe_lock(
        path: Path,
        identity: tuple[int, int],
        *,
        parent_fd: int | None,
    ) -> int | None:
        descriptor = real_try(path, identity, parent_fd=parent_fd)
        if descriptor is not None:
            info = os.fstat(descriptor)
            opened.append((info.st_dev, info.st_ino))
        return descriptor

    monkeypatch.setattr(symbols_cache_io, "_try_cache_lock", observe_lock)
    swap.start()
    try:
        with symbols_cache_io.cache_lock(root, database, None):
            pass
    finally:
        swap.finish()
        _assert_platform_swap_result(swap)
        swap.restore()

    assert reached == [cache_dir]
    assert opened == [expected_identity]
    assert opened != [outside_identity]
    assert outside_lock.read_bytes() == b"outside lock"
