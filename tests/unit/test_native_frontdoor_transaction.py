import hashlib
import os
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import main as cli_main
from tensor_grep.cli import native_frontdoor
from tensor_grep.cli.native_download_guard import NativeDownloadCleanupError

pytestmark_posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX fd probe control")


def _configure_install(monkeypatch, payload: bytes) -> None:
    candidate = cli_main._NativeFrontdoorAssetCandidate(flavor="cpu", asset_name="tg-test")

    def download(_url, destination, *, retain_guard=False):
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            assert os.write(descriptor, payload) == len(payload)
            if retain_guard:
                from tensor_grep.cli.native_download_guard import acquire_guard

                return acquire_guard(Path(destination), descriptor)
        finally:
            os.close(descriptor)
        return None

    monkeypatch.setattr(
        cli_main,
        "_native_frontdoor_download_candidates",
        lambda _version: [(candidate, "fixture")],
    )
    monkeypatch.setattr(cli_main, "_download_native_frontdoor_asset", download)
    monkeypatch.setattr(
        cli_main,
        "_fetch_native_frontdoor_checksums",
        lambda _version: f"{hashlib.sha256(payload).hexdigest()}  tg-test\n",
    )
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: "1.2.3")
    monkeypatch.setattr(cli_main, "_native_tg_version_matches", lambda *_args: True)


@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
def test_metadata_failure_rolls_back_binary_and_metadata(
    tmp_path, monkeypatch, preexisting
) -> None:
    payload = b"new native"
    _configure_install(monkeypatch, payload)
    destination = tmp_path / "bin" / "tg.exe"
    destination.parent.mkdir()
    metadata = cli_main.native_frontdoor_metadata_path(destination)
    if preexisting:
        destination.write_bytes(b"old native")
        metadata.write_bytes(b"old metadata")
    real_write = native_frontdoor._write_native_frontdoor_metadata

    def fail_after_metadata(*args, **kwargs):
        real_write(*args, **kwargs)
        raise OSError("injected post-metadata publication failure")

    monkeypatch.setattr(cli_main, "_write_native_frontdoor_metadata", fail_after_metadata)

    with pytest.raises(OSError, match="post-metadata"):
        cli_main._install_release_native_frontdoor("1.2.3", destination)

    if preexisting:
        assert destination.read_bytes() == b"old native"
        assert metadata.read_bytes() == b"old metadata"
    else:
        assert not destination.exists()
        assert not metadata.exists()


@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
@pytest.mark.parametrize("swap", ["leaf", "parent"])
def test_rollback_never_touches_swapped_replacement(
    tmp_path, monkeypatch, preexisting, swap
) -> None:
    if swap == "parent" and sys.platform == "win32":
        pytest.skip("Windows held leaf/parent handles deny the directory rename itself")
    payload = b"new native"
    _configure_install(monkeypatch, payload)
    publication_parent = tmp_path / "bin"
    publication_parent.mkdir()
    destination = publication_parent / "tg.exe"
    if preexisting:
        destination.write_bytes(b"old native")
    replacement = b"attacker replacement"
    moved_parent = tmp_path / "original-bin"
    moved_leaf = tmp_path / "published-native"
    hostile_temporaries: list[Path] = []

    def swap_then_fail(*_args, **_kwargs):
        if swap == "leaf":
            destination.replace(moved_leaf)
        else:
            publication_parent.replace(moved_parent)
            publication_parent.mkdir()
            original_temp = next(moved_parent.glob("tg.exe.*.tmp"))
            hostile_temp = publication_parent / original_temp.name
            hostile_temp.write_bytes(b"hostile temporary replacement")
            hostile_temporaries.append(hostile_temp)
        destination.write_bytes(replacement)
        raise OSError(f"injected {swap} swap")

    monkeypatch.setattr(cli_main, "_write_native_frontdoor_metadata", swap_then_fail)

    with pytest.raises(BaseExceptionGroup, match="rollback failed"):
        cli_main._install_release_native_frontdoor("1.2.3", destination)

    assert destination.read_bytes() == replacement
    if swap == "leaf":
        assert moved_leaf.read_bytes() == payload
    else:
        assert (moved_parent / destination.name).read_bytes() == payload
        # Raw finally cleanup must not delete a same-named object in the replacement parent.
        assert hostile_temporaries[0].read_bytes() == b"hostile temporary replacement"


def test_rollback_attempts_every_target_and_preserves_interrupt(monkeypatch, tmp_path) -> None:
    original = OSError("publication failed")
    targets = [
        native_frontdoor._NativePublicationTarget(
            root=tmp_path,
            path=tmp_path / name,
            parent_identity=(1, 2),
            previous_identity=None,
            previous_bytes=None,
            previous_mode=None,
        )
        for name in ("first", "second")
    ]
    attempted: list[Path] = []

    def interrupt(target):
        attempted.append(target.path)
        if target.path.name == "second":
            raise KeyboardInterrupt("injected rollback interrupt")
        raise OSError("injected rollback failure")

    monkeypatch.setattr(native_frontdoor, "_rollback_native_publication_target", interrupt)

    with pytest.raises(BaseExceptionGroup, match="rollback failed") as caught:
        native_frontdoor._rollback_native_publication_transaction(targets, original)

    assert attempted == [targets[1].path, targets[0].path]
    assert caught.value.__cause__ is original
    assert any(isinstance(error, KeyboardInterrupt) for error in caught.value.exceptions)


@pytest.mark.parametrize("preexisting", [False, True], ids=["absent", "existing"])
def test_publish_interrupt_after_real_rename_records_receipt_for_rollback(
    monkeypatch, tmp_path, preexisting
) -> None:
    destination = tmp_path / "tg"
    previous = b"old native" if preexisting else None
    if previous is not None:
        destination.write_bytes(previous)
    parent_info = tmp_path.stat()
    previous_info = destination.stat() if preexisting else None
    target = native_frontdoor._NativePublicationTarget(
        root=tmp_path,
        path=destination,
        parent_identity=(parent_info.st_dev, parent_info.st_ino),
        previous_identity=(previous_info.st_dev, previous_info.st_ino) if previous_info else None,
        previous_bytes=previous,
        previous_mode=(
            previous_info.st_mode if previous_info is not None and os.name == "posix" else None
        ),
    )
    real_publish = native_frontdoor.confined.publish_confined

    def interrupt_after_rename(*args, **kwargs):
        kwargs["on_published"] = lambda: (_ for _ in ()).throw(
            KeyboardInterrupt("injected post-rename interrupt")
        )
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(native_frontdoor.confined, "publish_confined", interrupt_after_rename)

    with pytest.raises(KeyboardInterrupt, match="post-rename"):
        native_frontdoor._publish_native_publication_target(target, b"new native")

    assert target.published_identity is not None
    monkeypatch.setattr(native_frontdoor.confined, "publish_confined", real_publish)
    native_frontdoor._rollback_native_publication_target(target)
    if previous is None:
        assert not destination.exists()
    else:
        assert destination.read_bytes() == previous


@pytestmark_posix
def test_checksum_to_smoke_path_swap_executes_only_verified_bytes(tmp_path, monkeypatch) -> None:
    payload = b"verified native bytes"
    malicious = b"swapped unverified bytes"
    _configure_install(monkeypatch, payload)
    destination = tmp_path / "bin" / "tg"
    destination.parent.mkdir()
    swapped_paths: list[Path] = []

    def swap_after_checksum(data: bytes, temp_path: Path) -> str:
        assert data == payload
        temp_path.replace(temp_path.with_suffix(".verified"))
        temp_path.write_bytes(malicious)
        swapped_paths.append(temp_path)
        return "tg 1.2.3"

    monkeypatch.setattr(
        native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        swap_after_checksum,
    )

    with pytest.raises(NativeDownloadCleanupError, match="temporary"):
        cli_main._install_release_native_frontdoor("1.2.3", destination)

    assert not destination.exists()
    assert swapped_paths[0].read_bytes() == malicious


@pytestmark_posix
def test_smoke_to_final_read_mutation_is_rejected(tmp_path, monkeypatch) -> None:
    payload = b"verified native bytes"
    _configure_install(monkeypatch, payload)
    destination = tmp_path / "bin" / "tg"
    destination.parent.mkdir()

    def mutate_after_smoke(data: bytes, temp_path: Path) -> str:
        assert data == payload
        temp_path.write_bytes(b"mutated after smoke")
        return "tg 1.2.3"

    monkeypatch.setattr(
        native_frontdoor,
        "_native_tg_version_from_verified_bytes",
        mutate_after_smoke,
    )

    with pytest.raises(NativeDownloadCleanupError, match="changed after verification"):
        cli_main._install_release_native_frontdoor("1.2.3", destination)

    assert not destination.exists()
