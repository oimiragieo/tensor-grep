from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

import pytest

from tensor_grep.cli import main as cli_main
from tensor_grep.cli import windows_launcher


def _windows_target_sddl(path: Path) -> str:
    from tensor_grep.cli import session_daemon_winsec as winsec
    from tensor_grep.io import windows_publication

    handle = winsec.open_no_follow(str(path), share=1)
    if handle is None:
        raise OSError(f"could not open ACL fixture: {path}")
    try:
        return windows_publication._security_descriptor_sddl(handle)
    finally:
        winsec.close_handle(handle)


def _install_protected_owner_rights_acl(path: Path) -> str:
    from tensor_grep.cli import session_daemon_winsec as winsec

    sid = winsec.current_user_sid()
    if sid is None:
        pytest.skip("current Windows SID is unavailable")
    adv = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    convert = adv.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    convert.restype = wintypes.BOOL
    set_security = adv.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    set_security.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    if not convert(
        f"D:P(A;;FA;;;{sid})(A;;FR;;;OW)",
        1,
        ctypes.byref(descriptor),
        None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        if not set_security(str(path), 0x4, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    finally:
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree(descriptor)
    return _windows_target_sddl(path)


def _normalized_sddl(value: str) -> str:
    return value.replace("D:PAI", "D:P").replace("D:AI", "D:")


def _version_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: "tg 1.2.3")


def _directory_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlink privilege unavailable")


def test_bridge_refresh_accepts_regular_parent_and_writes_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    bridge = tmp_path / "bin" / "tg.exe"
    bridge.parent.mkdir()
    native.write_bytes(b"new")
    bridge.write_bytes(b"old")

    refreshed = windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert refreshed == [bridge]
    assert bridge.read_bytes() == b"new"
    assert bridge.with_name("tg.exe.tensor-grep-bridge").read_bytes() == (
        b"tensor-grep managed tg.exe bridge\n"
    )


def test_bridge_refresh_refuses_linked_parent_without_touching_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    outside = tmp_path / "outside"
    linked = tmp_path / "linked"
    outside.mkdir()
    native.write_bytes(b"new")
    victim = outside / "tg.com"
    victim.write_bytes(b"victim")
    _directory_symlink(linked, outside)

    with pytest.raises(OSError, match=r"link/junction parent|Not a directory"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [linked / "tg.com"]
        )

    assert victim.read_bytes() == b"victim"


def test_bridge_refresh_refuses_linked_ancestor_above_real_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    outside = tmp_path / "outside"
    real_parent = outside / "nested" / "bin"
    linked_root = tmp_path / "linked-root"
    real_parent.mkdir(parents=True)
    native.write_bytes(b"new")
    victim = real_parent / "tg.com"
    victim.write_bytes(b"victim")
    _directory_symlink(linked_root, outside)

    with pytest.raises(OSError, match=r"link/junction parent|Not a directory"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [linked_root / "nested" / "bin" / "tg.com"]
        )

    assert victim.read_bytes() == b"victim"


@pytest.mark.skipif(os.name != "nt", reason="Windows junction control")
def test_bridge_refresh_refuses_junction_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _winapi

    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    outside = tmp_path / "outside"
    real_parent = outside / "nested" / "bin"
    junction = tmp_path / "junction"
    real_parent.mkdir(parents=True)
    native.write_bytes(b"new")
    victim = real_parent / "tg.com"
    victim.write_bytes(b"victim")
    _winapi.CreateJunction(str(outside), str(junction))

    with pytest.raises(OSError, match=r"link/junction parent|Not a directory"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [junction / "nested" / "bin" / "tg.com"]
        )

    assert victim.read_bytes() == b"victim"


def test_bridge_refresh_rejects_parent_replacement_after_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    parent = tmp_path / "bin"
    displaced = tmp_path / "old-bin"
    parent.mkdir()
    native.write_bytes(b"new")
    bridge = parent / "tg.com"
    bridge.write_bytes(b"old")
    target = windows_launcher._capture_windows_bridge_target(bridge)
    parent.rename(displaced)
    parent.mkdir()
    replacement = parent / "tg.com"
    replacement.write_bytes(b"replacement")

    with pytest.raises(OSError, match="changed after authorization"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [bridge], bridge_targets=[target]
        )

    assert replacement.read_bytes() == b"replacement"
    assert (displaced / "tg.com").read_bytes() == b"old"


def test_bridge_refresh_parent_swap_during_publish_cannot_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    parent = tmp_path / "bin"
    displaced = tmp_path / "old-bin"
    outside = tmp_path / "outside"
    parent.mkdir()
    outside.mkdir()
    native.write_bytes(b"new")
    bridge = parent / "tg.com"
    bridge.write_bytes(b"old")
    victim = outside / "tg.com"
    victim.write_bytes(b"victim")
    probe = tmp_path / "probe"
    _directory_symlink(probe, outside)
    probe.unlink()
    real_publish = windows_launcher.atomic_write_bytes_confined
    attempted = False

    def _raced_publish(root: Path, path: Path, data: bytes, **options: object):
        nonlocal attempted
        original = options["before_publish"]

        def _swap() -> None:
            nonlocal attempted
            assert callable(original)
            original()
            if not attempted:
                attempted = True
                parent.rename(displaced)
                parent.symlink_to(outside, target_is_directory=True)

        options["before_publish"] = _swap
        return real_publish(root, path, data, **options)

    monkeypatch.setattr(windows_launcher, "atomic_write_bytes_confined", _raced_publish)
    with pytest.raises((OSError, BaseExceptionGroup)):
        windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert attempted
    assert victim.read_bytes() == b"victim"


@pytest.mark.parametrize("linked_leaf", ["bridge", "marker"])
def test_bridge_refresh_refuses_multiply_linked_bridge_or_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked_leaf: str
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    parent = tmp_path / "bin"
    parent.mkdir()
    native.write_bytes(b"new")
    bridge = parent / "tg.exe"
    bridge.write_bytes(b"old")
    marker = parent / "tg.exe.tensor-grep-bridge"
    marker.write_bytes(b"old marker")
    selected = bridge if linked_leaf == "bridge" else marker
    alias = parent / f"{linked_leaf}.alias"
    try:
        os.link(selected, alias)
    except OSError:
        pytest.skip("hard links unavailable")

    with pytest.raises(OSError, match="linked target"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert bridge.read_bytes() == b"old"
    assert marker.read_bytes() == b"old marker"
    assert alias.read_bytes() == selected.read_bytes()


def test_absent_bridge_authorization_is_no_clobber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    parent = tmp_path / "bin"
    parent.mkdir()
    native.write_bytes(b"new")
    bridge = parent / "tg.com"
    target = windows_launcher._capture_windows_bridge_target(bridge)
    bridge.write_bytes(b"intruder")

    with pytest.raises(OSError, match="changed after authorization"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [bridge], bridge_targets=[target]
        )

    assert bridge.read_bytes() == b"intruder"


def test_bridge_refresh_refuses_symlink_native_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    real_native = tmp_path / "real-native.exe"
    native = tmp_path / "native.exe"
    bridge = tmp_path / "tg.com"
    real_native.write_bytes(b"new")
    bridge.write_bytes(b"old")
    try:
        native.symlink_to(real_native)
    except OSError:
        pytest.skip("file symlink privilege unavailable")

    with pytest.raises(OSError, match="linked target"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert bridge.read_bytes() == b"old"


def test_bridge_refresh_refuses_hardlinked_native_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    alias = tmp_path / "native-alias.exe"
    bridge = tmp_path / "tg.com"
    native.write_bytes(b"new")
    bridge.write_bytes(b"old")
    try:
        os.link(native, alias)
    except OSError:
        pytest.skip("hard links unavailable")

    with pytest.raises(OSError, match="linked target"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert native.read_bytes() == b"new"
    assert alias.read_bytes() == b"new"
    assert bridge.read_bytes() == b"old"


def test_bridge_refresh_refuses_native_source_identity_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    bridge = tmp_path / "tg.com"
    native.write_bytes(b"new-content")
    bridge.write_bytes(b"old")
    real_read = windows_launcher._read_captured_windows_target
    swapped = False

    def _swap_then_read(target: dict[str, object], **options: int) -> bytes:
        nonlocal swapped
        if not swapped:
            swapped = True
            native.rename(tmp_path / "native.displaced")
            native.write_bytes(b"replacement")
        return real_read(target, **options)

    monkeypatch.setattr(windows_launcher, "_read_captured_windows_target", _swap_then_read)
    with pytest.raises(OSError, match=r"changed after authorization|exceeds \d+ bytes"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert native.read_bytes() == b"replacement"
    assert bridge.read_bytes() == b"old"


def test_bridge_refresh_refuses_oversized_native_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    bridge = tmp_path / "tg.com"
    with native.open("wb") as stream:
        stream.truncate(windows_launcher._MAX_NATIVE_BYTES + 1)
    bridge.write_bytes(b"old")

    with pytest.raises(OSError, match="exceeds"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert bridge.read_bytes() == b"old"


@pytest.mark.parametrize("existing", [False, True])
def test_bridge_marker_failure_restores_target_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    bridge = tmp_path / "tg.exe"
    marker = bridge.with_name("tg.exe.tensor-grep-bridge")
    native.write_bytes(b"new")
    if existing:
        bridge.write_bytes(b"old")
        marker.write_bytes(b"old marker")
    targets = [windows_launcher._capture_windows_bridge_target(bridge)]
    real_publish = windows_launcher._publish_windows_write_target
    failed = False

    def _fail_marker_once(
        target: dict[str, object], data: bytes, **options: object
    ) -> tuple[int, int]:
        nonlocal failed
        if Path(str(target["path"])) == marker and not failed:
            failed = True
            raise OSError("injected marker failure")
        return real_publish(target, data, **options)

    monkeypatch.setattr(windows_launcher, "_publish_windows_write_target", _fail_marker_once)
    with pytest.raises(OSError, match="injected marker failure"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [bridge], bridge_targets=targets
        )

    assert bridge.read_bytes() == b"old" if existing else not bridge.exists()
    assert marker.read_bytes() == b"old marker" if existing else not marker.exists()

    assert windows_launcher._refresh_windows_tensor_grep_com_bridges(
        "1.2.3", native, [bridge], bridge_targets=targets
    ) == [bridge]
    assert bridge.read_bytes() == b"new"
    assert marker.read_bytes() == b"tensor-grep managed tg.exe bridge\n"


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failed_leaf", ["bridge", "marker"])
def test_post_publish_failure_restores_bridge_pair_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    failed_leaf: str,
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    bridge = tmp_path / "tg.exe"
    marker = bridge.with_name("tg.exe.tensor-grep-bridge")
    native.write_bytes(b"new")
    if existing:
        bridge.write_bytes(b"old")
        marker.write_bytes(b"old marker")
    targets = [windows_launcher._capture_windows_bridge_target(bridge)]
    failed_path = bridge if failed_leaf == "bridge" else marker
    real_atomic_write = windows_launcher.atomic_write_bytes_confined
    failed = False

    def _publish_then_fail(
        root: Path, path: Path, data: bytes, **options: object
    ) -> tuple[int, int]:
        nonlocal failed
        identity = real_atomic_write(root, path, data, **options)
        if path == failed_path and not failed:
            failed = True
            raise OSError(f"injected post-publish {failed_leaf} failure")
        return identity

    monkeypatch.setattr(windows_launcher, "atomic_write_bytes_confined", _publish_then_fail)
    with pytest.raises(OSError, match=f"post-publish {failed_leaf} failure"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, [bridge], bridge_targets=targets
        )

    assert bridge.read_bytes() == b"old" if existing else not bridge.exists()
    assert marker.read_bytes() == b"old marker" if existing else not marker.exists()
    assert windows_launcher._refresh_windows_tensor_grep_com_bridges(
        "1.2.3", native, [bridge], bridge_targets=targets
    ) == [bridge]


def test_two_bridge_failure_rolls_back_all_targets_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    first = tmp_path / "tg.com"
    second = tmp_path / "tg.exe"
    marker = second.with_name("tg.exe.tensor-grep-bridge")
    native.write_bytes(b"new")
    first.write_bytes(b"old com")
    second.write_bytes(b"old exe")
    marker.write_bytes(b"old marker")
    paths = [first, second]
    targets = [windows_launcher._capture_windows_bridge_target(path) for path in paths]
    real_publish = windows_launcher._publish_windows_write_target
    failed = False

    def _fail_second_marker_once(
        target: dict[str, object], data: bytes, **options: object
    ) -> tuple[int, int]:
        nonlocal failed
        if Path(str(target["path"])) == marker and not failed:
            failed = True
            raise OSError("injected second marker failure")
        return real_publish(target, data, **options)

    monkeypatch.setattr(windows_launcher, "_publish_windows_write_target", _fail_second_marker_once)
    with pytest.raises(OSError, match="injected second marker failure"):
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, paths, bridge_targets=targets
        )

    assert first.read_bytes() == b"old com"
    assert second.read_bytes() == b"old exe"
    assert marker.read_bytes() == b"old marker"

    assert (
        windows_launcher._refresh_windows_tensor_grep_com_bridges(
            "1.2.3", native, paths, bridge_targets=targets
        )
        == paths
    )
    assert first.read_bytes() == b"new"
    assert second.read_bytes() == b"new"
    assert marker.read_bytes() == b"tensor-grep managed tg.exe bridge\n"


def test_bridge_batch_rollback_attempts_every_target_after_restore_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = tmp_path / "native.exe"
    first = tmp_path / "first.com"
    second = tmp_path / "second.com"
    native.write_bytes(b"new")
    first.write_bytes(b"old first")
    second.write_bytes(b"old second")
    targets = [windows_launcher._capture_windows_bridge_target(path) for path in (first, second)]
    real_restore = windows_launcher._restore_windows_bridge_target
    restore_attempts: list[Path] = []

    def _restore_or_fail(
        target: dict[str, object],
        snapshot: tuple[bytes | None, bytes | None],
        **options: bool,
    ) -> None:
        path = Path(str(target["path"]))
        restore_attempts.append(path)
        if path == second:
            raise OSError("persistent second rollback failure")
        real_restore(target, snapshot, **options)

    def _verify(path: Path) -> None:
        if path == second:
            raise RuntimeError("injected verification failure")

    monkeypatch.setattr(windows_launcher, "_restore_windows_bridge_target", _restore_or_fail)
    with pytest.raises(ExceptionGroup, match="batch publication rollback failed") as caught:
        windows_launcher._publish_windows_bridge_targets(targets, b"new", _verify)

    assert isinstance(caught.value.__cause__, RuntimeError)
    assert "injected verification failure" in str(caught.value.__cause__)
    assert restore_attempts == [second, first]
    assert first.read_bytes() == b"old first"
    assert second.read_bytes() == b"new"


def test_bridge_restore_reverts_bridge_when_marker_restore_persistently_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = tmp_path / "tg.exe"
    marker = bridge.with_name("tg.exe.tensor-grep-bridge")
    bridge.write_bytes(b"old-bridge")
    marker.write_bytes(b"old-marker")
    target = windows_launcher._capture_windows_bridge_target(bridge)
    snapshot = windows_launcher._windows_bridge_snapshot(target)
    windows_launcher._publish_windows_bridge_target(target, b"new-bridge")
    real_restore = windows_launcher._restore_windows_write_target

    def _restore_or_fail(member: dict[str, object], data: bytes | None) -> None:
        if Path(str(member["path"])) == marker:
            raise OSError("persistent marker restore failure")
        real_restore(member, data)

    monkeypatch.setattr(windows_launcher, "_restore_windows_write_target", _restore_or_fail)
    with pytest.raises(BaseExceptionGroup, match="bridge member rollback failed"):
        windows_launcher._restore_windows_bridge_target(target, snapshot)

    assert bridge.read_bytes() == b"old-bridge"
    assert marker.read_bytes() == b"tensor-grep managed tg.exe bridge\n"


@pytest.mark.parametrize("transaction", ["single", "batch", "native"])
def test_failure_before_first_rename_does_not_rewrite_untouched_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transaction: str,
) -> None:
    native = tmp_path / "native.exe"
    metadata = tmp_path / "tg-native-metadata.json"
    first = tmp_path / "first.com"
    second = tmp_path / "tg.exe"
    marker = second.with_name("tg.exe.tensor-grep-bridge")
    members = (native, metadata, first, second, marker)
    for index, path in enumerate(members):
        path.write_bytes(f"old-{index}".encode())
    identities = {
        path: (path.lstat().st_dev, path.lstat().st_ino, path.lstat().st_mtime_ns)
        for path in members
    }
    native_target = windows_launcher._capture_windows_write_target(native)
    metadata_target = windows_launcher._capture_windows_write_target(metadata)
    bridge_targets = [
        windows_launcher._capture_windows_bridge_target(first),
        windows_launcher._capture_windows_bridge_target(second),
    ]
    real_atomic = windows_launcher.atomic_write_bytes_confined
    failed = False

    def _fail_before_first_rename(
        root: Path, path: Path, data: bytes, **options: object
    ) -> tuple[int, int]:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("injected before first rename")
        return real_atomic(root, path, data, **options)

    monkeypatch.setattr(windows_launcher, "atomic_write_bytes_confined", _fail_before_first_rename)
    with pytest.raises(RuntimeError, match="before first rename"):
        if transaction == "single":
            windows_launcher._publish_windows_bridge_target(bridge_targets[1], b"new")
        elif transaction == "batch":
            windows_launcher._publish_windows_bridge_targets(
                bridge_targets, b"new", lambda _path: None
            )
        else:
            windows_launcher._publish_windows_native_state(
                native_target,
                b"new-native",
                bridge_targets,
                lambda _path: None,
                lambda _path: None,
                metadata_target=metadata_target,
                metadata_bytes=b"new-metadata",
            )

    for path in members:
        info = path.lstat()
        assert (info.st_dev, info.st_ino, info.st_mtime_ns) == identities[path]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL preservation control")
def test_windows_replacement_preserves_protected_owner_rights_descriptor(tmp_path: Path) -> None:
    target_path = tmp_path / "tg.exe"
    target_path.write_bytes(b"old")
    before = _install_protected_owner_rights_acl(target_path)
    assert "D:P" in before
    assert ";;;OW)" in before
    assert "O:" in before and "G:" in before
    target = windows_launcher._capture_windows_write_target(target_path)

    windows_launcher._publish_windows_write_target(target, b"new", refresh_authorization=True)

    assert target_path.read_bytes() == b"new"
    assert _normalized_sddl(_windows_target_sddl(target_path)) == _normalized_sddl(before)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL rollback control")
def test_windows_rollback_preserves_protected_owner_rights_descriptor(tmp_path: Path) -> None:
    target_path = tmp_path / "tg.exe"
    target_path.write_bytes(b"old")
    before = _install_protected_owner_rights_acl(target_path)
    target = windows_launcher._capture_windows_write_target(target_path)

    def _fail_verification(_path: Path) -> None:
        raise RuntimeError("injected verification failure")

    with pytest.raises(RuntimeError, match="injected verification failure"):
        windows_launcher._publish_windows_native_state(
            target,
            b"new",
            [],
            _fail_verification,
            lambda _path: None,
        )

    assert target_path.read_bytes() == b"old"
    assert _normalized_sddl(_windows_target_sddl(target_path)) == _normalized_sddl(before)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows managed junction control")
def test_managed_refresh_refuses_bin_swap_before_download_or_publication(
    trusted_base_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import native_frontdoor

    install_root = trusted_base_dir / "managed-refresh-bin-swap"
    bin_dir = install_root / "bin"
    saved_bin = install_root / "saved-bin"
    outside = trusted_base_dir / "managed-refresh-outside"
    native = bin_dir / "tg.exe"
    bin_dir.mkdir(parents=True)
    outside.mkdir()
    native.write_bytes(b"old-native")
    outside_sentinel = outside / "sentinel"
    outside_sentinel.write_bytes(b"unchanged")
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: native)
    monkeypatch.setattr(
        cli_main, "_ensure_windows_managed_native_first_on_path", lambda _path: None
    )
    monkeypatch.setattr(
        cli_main,
        "_remove_windows_stale_tensor_grep_python_launchers",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        cli_main, "_windows_stale_tensor_grep_com_bridges", lambda *_args, **_kwargs: []
    )
    monkeypatch.setattr(
        native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        lambda _data, _path: "tg 0.1.0",
    )
    download_started = False

    def _download_candidates(_version: str) -> list[object]:
        nonlocal download_started
        download_started = True
        return []

    monkeypatch.setattr(cli_main, "_native_frontdoor_download_candidates", _download_candidates)
    real_pin = native_frontdoor._pin_managed_directory
    swapped = False

    def _swap_then_pin(path: Path, held: object) -> str:
        nonlocal swapped
        if Path(path) == bin_dir and not swapped:
            swapped = True
            bin_dir.rename(saved_bin)
            _directory_symlink(bin_dir, outside)
        return real_pin(path, held)  # type: ignore[arg-type]

    monkeypatch.setattr(native_frontdoor, "_pin_managed_directory", _swap_then_pin)

    with pytest.raises(RuntimeError, match="native front-door refresh failed"):
        windows_launcher._refresh_managed_native_frontdoor("1.2.3")

    assert swapped
    assert not download_started
    assert outside_sentinel.read_bytes() == b"unchanged"
    assert not (outside / "tg.exe").exists()
    assert (saved_bin / "tg.exe").read_bytes() == b"old-native"


def test_path_launchers_are_report_only_even_with_foreign_rename_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "managed" / "tg.exe"
    foreign = tmp_path / "foreign" / "Scripts" / "tg.exe"
    adjacent_python = foreign.parent.parent / "python.exe"
    native.parent.mkdir()
    foreign.parent.mkdir(parents=True)
    native.write_bytes(b"managed")
    foreign.write_bytes(b"foreign")
    adjacent_python.write_bytes(b"hostile-python")
    monkeypatch.setenv("PATH", str(foreign.parent))
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "1.2.3")
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: native)
    executed: list[Path] = []

    def _version(path: Path) -> str:
        executed.append(Path(path))
        if Path(path) != native:
            pytest.fail("PATH-selected launcher must not execute")
        return "tg 1.2.3"

    monkeypatch.setattr(
        cli_main,
        "_doctor_tg_candidate_version",
        _version,
    )

    result = windows_launcher._repair_windows_python_subprocess_launcher(allow_foreign_rename=True)
    warning = windows_launcher._remove_windows_stale_tensor_grep_python_launchers("1.2.3", native)

    assert result["status"] == "blocked_untrusted_path_candidate"
    assert result["foreign_path"] == str(foreign)
    assert executed == []
    assert warning is not None and "left unchanged" in warning
    assert foreign.read_bytes() == b"foreign"
    assert adjacent_python.read_bytes() == b"hostile-python"
    assert list(foreign.parent.glob("*.bak")) == []


def test_unc_device_and_relative_path_entries_are_skipped_before_filesystem_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "managed" / "tg.exe"
    native.parent.mkdir()
    native.write_bytes(b"managed")
    unsafe_path = r"\\attacker\share;\\?\C:\device;relative"
    monkeypatch.setenv("PATH", unsafe_path)
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: native)
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "1.2.3")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", lambda _path: "tg 1.2.3")
    real_lexists = windows_launcher.os.path.lexists

    def _trusted_only_lexists(path: object) -> bool:
        if Path(path) == native:
            return real_lexists(path)
        pytest.fail(f"unsafe PATH entry reached filesystem: {path}")

    monkeypatch.setattr(
        windows_launcher.os.path,
        "lexists",
        _trusted_only_lexists,
    )

    assert windows_launcher._windows_report_only_path_tg_candidates(native) == []
    assert (
        windows_launcher._windows_python_subprocess_resolution_blocker(
            managed_dir=native.parent, path_value=unsafe_path
        )
        is None
    )
    result = windows_launcher._repair_windows_python_subprocess_launcher(allow_foreign_rename=True)

    assert result["status"] == "blocked_no_python_subprocess_tg"
    assert native.read_bytes() == b"managed"


def test_mapped_drive_and_local_junction_path_entries_remain_lexical_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    native = tmp_path / "managed" / "tg.exe"
    native.parent.mkdir()
    native.write_bytes(b"managed")
    path_value = r"Z:\mapped-share;C:\local-junction-to-unc"
    monkeypatch.setenv("PATH", path_value)
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: native)
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "1.2.3")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", lambda _path: "tg 1.2.3")
    real_lexists = windows_launcher.os.path.lexists

    def _trusted_only_lexists(path: object) -> bool:
        if Path(path) == native:
            return real_lexists(path)
        pytest.fail(f"PATH discovery attempted a filesystem probe: {path}")

    monkeypatch.setattr(
        windows_launcher.os.path,
        "lexists",
        _trusted_only_lexists,
    )

    candidates = windows_launcher._windows_report_only_path_tg_candidates(native)
    result = windows_launcher._repair_windows_python_subprocess_launcher(allow_foreign_rename=False)

    assert candidates
    assert result["status"] == "blocked_untrusted_path_candidate"
    assert native.read_bytes() == b"managed"


def test_detached_helper_log_uses_known_folder_and_ignores_hostile_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import managed_runtime_candidate

    _version_ok(monkeypatch)
    known_profile = tmp_path / "known-profile"
    hostile_home = tmp_path / "hostile-home"
    monkeypatch.setenv("HOME", str(hostile_home))
    monkeypatch.setenv("USERPROFILE", str(hostile_home))
    monkeypatch.setattr(
        managed_runtime_candidate,
        "_windows_profile_directory",
        lambda: known_profile,
    )

    log_path = windows_launcher._windows_trusted_log_path("upgrade")

    assert log_path.is_relative_to(known_profile)
    assert not log_path.is_relative_to(hostile_home)


def test_detached_helper_log_rejects_unc_profile_before_publication_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import managed_runtime_candidate

    _version_ok(monkeypatch)
    monkeypatch.setattr(
        managed_runtime_candidate,
        "_windows_profile_directory",
        lambda: Path(r"\\attacker\share\profile"),
    )
    monkeypatch.setattr(
        windows_launcher,
        "_capture_new_windows_write_target",
        lambda *_args, **_kwargs: pytest.fail("UNC path must refuse before capture"),
    )

    with pytest.raises(OSError, match="not a local absolute path"):
        windows_launcher._windows_trusted_log_path("upgrade")


def test_unmarked_known_profile_bridge_is_never_refreshed_or_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    from tensor_grep.cli import managed_runtime_candidate

    profile = tmp_path / "known-profile"
    hostile_home = tmp_path / "hostile-home"
    native = tmp_path / "managed" / "tg.exe"
    bridge = profile / "bin" / "tg.exe"
    native.parent.mkdir()
    bridge.parent.mkdir(parents=True)
    hostile_home.mkdir()
    native.write_bytes(b"new-native")
    bridge.write_bytes(b"unmarked-old")
    monkeypatch.setenv("PATH", str(bridge.parent))
    monkeypatch.setenv("HOME", str(hostile_home))
    monkeypatch.setenv("USERPROFILE", str(hostile_home))
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: profile)
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: native)
    monkeypatch.setattr(
        cli_main,
        "_doctor_tg_candidate_version",
        lambda *_args: pytest.fail("PATH bridge must not execute during discovery"),
    )

    bridge_targets: list[dict[str, object]] = []
    stale = windows_launcher._windows_stale_tensor_grep_com_bridges(
        "1.2.3", native, bridge_targets=bridge_targets
    )

    assert stale == []
    assert bridge_targets == []
    assert bridge.read_bytes() == b"unmarked-old"


def test_marked_known_profile_bridge_is_the_only_automatic_refresh_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _version_ok(monkeypatch)
    from tensor_grep.cli import managed_runtime_candidate

    profile = tmp_path / "known-profile"
    native = tmp_path / "managed" / "tg.exe"
    bridge = profile / "bin" / "tg.exe"
    marker = bridge.with_name("tg.exe.tensor-grep-bridge")
    native.parent.mkdir()
    bridge.parent.mkdir(parents=True)
    native.write_bytes(b"new-native")
    bridge.write_bytes(b"marked-old")
    marker.write_bytes(b"tensor-grep managed tg.exe bridge\n")
    monkeypatch.setenv("PATH", str(bridge.parent))
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: profile)
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: native)

    bridge_targets: list[dict[str, object]] = []
    stale = windows_launcher._windows_stale_tensor_grep_com_bridges(
        "1.2.3", native, bridge_targets=bridge_targets
    )
    refreshed = windows_launcher._refresh_windows_tensor_grep_com_bridges(
        "1.2.3", native, stale, bridge_targets=bridge_targets
    )

    assert refreshed == [bridge]
    assert bridge.read_bytes() == b"new-native"
    assert marker.read_bytes() == b"tensor-grep managed tg.exe bridge\n"


def test_bridge_verification_uses_private_bytes_during_path_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import native_frontdoor

    _version_ok(monkeypatch)
    native = tmp_path / "native.exe"
    bridge = tmp_path / "bin" / "tg.exe"
    held = tmp_path / "held.exe"
    bridge.parent.mkdir()
    native.write_bytes(b"verified-native")
    bridge.write_bytes(b"old")
    observed: list[bytes] = []

    def _private_probe(data: bytes, path: Path) -> str:
        observed.append(data)
        path.rename(held)
        path.write_bytes(b"attacker")
        path.unlink()
        held.rename(path)
        return "tg 1.2.3"

    monkeypatch.setattr(
        native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        _private_probe,
    )

    refreshed = windows_launcher._refresh_windows_tensor_grep_com_bridges("1.2.3", native, [bridge])

    assert refreshed == [bridge]
    assert observed == [b"verified-native"]
    assert bridge.read_bytes() == b"verified-native"


@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
@pytest.mark.parametrize("failure_member", ["native", "metadata"])
def test_native_state_post_publish_failure_restores_every_member_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preexisting: bool,
    failure_member: str,
) -> None:
    native = tmp_path / "tg.exe"
    metadata = tmp_path / "tg-native-metadata.json"
    bridge = tmp_path / "bin" / "tg.exe"
    bridge.parent.mkdir()
    paths = (native, metadata, bridge)
    old = {
        native: b"old-native",
        metadata: b"old-metadata",
        bridge: b"old-bridge",
    }
    if preexisting:
        for path in paths:
            path.write_bytes(old[path])
    native_target = windows_launcher._capture_windows_write_target(native)
    metadata_target = windows_launcher._capture_windows_write_target(metadata)
    bridge_target = windows_launcher._capture_windows_bridge_target(bridge)
    failed_path = native if failure_member == "native" else metadata
    real_atomic = windows_launcher.atomic_write_bytes_confined
    injected = False

    def _fail_after_publish(root: Path, path: Path, data: bytes, **options: object):
        nonlocal injected
        identity = real_atomic(root, path, data, **options)
        if Path(path) == failed_path and not injected:
            injected = True
            raise RuntimeError(f"injected {failure_member} post-publish failure")
        return identity

    monkeypatch.setattr(windows_launcher, "atomic_write_bytes_confined", _fail_after_publish)
    with pytest.raises(RuntimeError, match=f"injected {failure_member}"):
        windows_launcher._publish_windows_native_state(
            native_target,
            b"new-native",
            [bridge_target],
            lambda _path: None,
            lambda _path: None,
            metadata_target=metadata_target,
            metadata_bytes=b"new-metadata",
        )

    for path in paths:
        if preexisting:
            assert path.read_bytes() == old[path]
        else:
            assert not path.exists()
    assert not bridge.with_name("tg.exe.tensor-grep-bridge").exists()

    windows_launcher._publish_windows_native_state(
        native_target,
        b"new-native",
        [bridge_target],
        lambda _path: None,
        lambda _path: None,
        metadata_target=metadata_target,
        metadata_bytes=b"new-metadata",
    )
    assert native.read_bytes() == b"new-native"
    assert metadata.read_bytes() == b"new-metadata"
    assert bridge.read_bytes() == b"new-native"
    assert bridge.with_name("tg.exe.tensor-grep-bridge").read_bytes() == (
        b"tensor-grep managed tg.exe bridge\n"
    )


@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
def test_log_failure_after_native_state_leaves_explicit_committed_state(
    tmp_path: Path,
    preexisting: bool,
) -> None:
    native = tmp_path / "tg.exe"
    metadata = tmp_path / "tg-native-metadata.json"
    bridge = tmp_path / "bin" / "tg.exe"
    bridge.parent.mkdir()
    if preexisting:
        native.write_bytes(b"old-native")
        metadata.write_bytes(b"old-metadata")
        bridge.write_bytes(b"old-bridge")
    native_target = windows_launcher._capture_windows_write_target(native)
    metadata_target = windows_launcher._capture_windows_write_target(metadata)
    bridge_target = windows_launcher._capture_windows_bridge_target(bridge)

    windows_launcher._publish_windows_native_state(
        native_target,
        b"new-native",
        [bridge_target],
        lambda _path: None,
        lambda _path: None,
        metadata_target=metadata_target,
        metadata_bytes=b"new-metadata",
    )
    with pytest.raises(OSError, match="injected log failure"):
        raise OSError("injected log failure")

    assert native.read_bytes() == b"new-native"
    assert metadata.read_bytes() == b"new-metadata"
    assert bridge.read_bytes() == b"new-native"
    assert bridge.with_name("tg.exe.tensor-grep-bridge").read_bytes() == (
        b"tensor-grep managed tg.exe bridge\n"
    )


@pytest.mark.parametrize("interrupt_member", ["native", "metadata", "bridge", "marker"])
def test_native_state_interrupt_after_each_publish_boundary_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interrupt_member: str,
) -> None:
    native = tmp_path / "tg.exe"
    metadata = tmp_path / "tg-native-metadata.json"
    bridge = tmp_path / "bin" / "tg.exe"
    marker = bridge.with_name("tg.exe.tensor-grep-bridge")
    bridge.parent.mkdir()
    originals = {
        native: b"old-native",
        metadata: b"old-metadata",
        bridge: b"old-bridge",
        marker: b"old-marker",
    }
    for path, data in originals.items():
        path.write_bytes(data)
    targets = {
        "native": native,
        "metadata": metadata,
        "bridge": bridge,
        "marker": marker,
    }
    native_target = windows_launcher._capture_windows_write_target(native)
    metadata_target = windows_launcher._capture_windows_write_target(metadata)
    bridge_target = windows_launcher._capture_windows_bridge_target(bridge)
    real_atomic = windows_launcher.atomic_write_bytes_confined
    interrupted = False

    def _interrupt_after_publish(root: Path, path: Path, data: bytes, **options: object):
        nonlocal interrupted
        identity = real_atomic(root, path, data, **options)
        if Path(path) == targets[interrupt_member] and not interrupted:
            interrupted = True
            raise KeyboardInterrupt(f"injected interrupt after {interrupt_member}")
        return identity

    monkeypatch.setattr(windows_launcher, "atomic_write_bytes_confined", _interrupt_after_publish)
    with pytest.raises(KeyboardInterrupt, match=f"after {interrupt_member}"):
        windows_launcher._publish_windows_native_state(
            native_target,
            b"new-native",
            [bridge_target],
            lambda _path: None,
            lambda _path: None,
            metadata_target=metadata_target,
            metadata_bytes=b"new-metadata",
        )

    for path, data in originals.items():
        assert path.read_bytes() == data


@pytest.mark.skipif(os.name != "nt", reason="Windows rename receipt control")
@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
def test_native_state_reconciles_rename_that_interrupts_after_os_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preexisting: bool,
) -> None:
    from tensor_grep.io import windows_publication

    native = tmp_path / "tg.exe"
    if preexisting:
        native.write_bytes(b"old-native")
    target = windows_launcher._capture_windows_write_target(native)
    real_rename = windows_publication.rename_open
    interrupted = False

    def _rename_then_interrupt(*args: object, **kwargs: object) -> None:
        nonlocal interrupted
        real_rename(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt("injected immediately after rename")

    monkeypatch.setattr(windows_publication, "rename_open", _rename_then_interrupt)
    with pytest.raises(KeyboardInterrupt, match="immediately after rename"):
        windows_launcher._publish_windows_native_state(
            target,
            b"new-native",
            [],
            lambda _path: None,
            lambda _path: None,
        )

    if preexisting:
        assert native.read_bytes() == b"old-native"
    else:
        assert not native.exists()


def test_generated_bridge_refreshes_share_the_confined_publisher() -> None:
    launcher_source = Path(windows_launcher.__file__).read_text(encoding="utf-8")
    router_source = (Path(windows_launcher.__file__).with_name("routers") / "upgrade.py").read_text(
        encoding="utf-8"
    )

    for source in (launcher_source, router_source):
        assert "bridge_targets = json.loads" in source
        assert "_publish_windows_bridge_targets(" in source
        assert "_publish_windows_native_state(" in source
        assert "_native_tg_version_from_verified_bytes" in source
        assert '[str(path), "--version"]' not in source
        assert "publication_targets = json.loads" in source
        assert "download_bytes(" in source
        assert "os.open(temp_path" not in source
        assert "os.replace(temp_path, native_path)" not in source
        assert "native_path.read_bytes()" not in source
        assert "log_path.write_text" not in source
    assert "_package_owns_launcher" not in router_source
    assert '"pip",\n                                "uninstall"' not in router_source
    assert "atomic_write_bytes_anchored(bridge_path, native_bytes)" not in launcher_source
    assert "atomic_write_bytes_anchored(bridge_path, native_bytes)" not in router_source
