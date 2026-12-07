from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import main as cli_main
from tensor_grep.cli import managed_runtime_upgrade, native_frontdoor, runtime_paths
from tensor_grep.cli.routers import upgrade as upgrade_router
from tensor_grep.io import windows_publication


def _real_windows_probe_executable() -> tuple[Path, str]:
    candidates = [
        Path.home() / ".tensor-grep" / "bin" / "tg.exe",
        Path(__file__).resolve().parents[2] / "rust_core" / "target" / "release" / "tg.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate, "tg "
    return Path(sys.executable), "Python "


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows ReOpenFile handle pinning")
def test_reopen_read_only_pinned_denies_write_and_delete_while_allowing_read(
    tmp_path: Path,
) -> None:
    from tensor_grep.cli import session_daemon_winsec as winsec

    sid = winsec.current_user_sid()
    assert sid is not None
    candidate = tmp_path / "pinned-probe.bin"
    payload = b"verified-probe-bytes"
    descriptor = windows_publication.open_temporary(candidate, restrict_to_sid=sid)
    with os.fdopen(descriptor, "wb", closefd=False) as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())

    pinned_ro = windows_publication.reopen_read_only_pinned(descriptor)
    try:
        # Pinned descriptor must be read-only (writing to it must fail).
        with pytest.raises(OSError):
            os.write(pinned_ro, b"x")

        assert candidate.read_bytes() == payload
        with pytest.raises(PermissionError):
            with candidate.open("ab"):
                pass
        with pytest.raises(PermissionError):
            candidate.unlink()
    finally:
        os.close(pinned_ro)

    candidate.unlink()
    assert not candidate.exists()


def test_reopen_read_only_pinned_refuses_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows_publication.sys, "platform", "linux")
    with pytest.raises(OSError, match="unavailable on this platform"):
        windows_publication.reopen_read_only_pinned(0)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows ReOpenFile handle pinning")
def test_verify_pinned_read_only_file_checks_kernel_identity_and_digest(tmp_path: Path) -> None:
    import hashlib

    from tensor_grep.cli import session_daemon_winsec as winsec

    sid = winsec.current_user_sid()
    assert sid is not None
    candidate = tmp_path / "pinned-verify.bin"
    other = tmp_path / "other-file.bin"
    payload = b"verified-probe-bytes-123"
    other.write_bytes(payload)

    descriptor = windows_publication.open_temporary(candidate, restrict_to_sid=sid)
    with os.fdopen(descriptor, "wb", closefd=False) as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())

    pinned_ro = windows_publication.reopen_read_only_pinned(descriptor)
    try:
        expected = hashlib.sha256(payload).digest()
        assert windows_publication.verify_pinned_read_only_file(candidate, pinned_ro, expected)
        assert not windows_publication.verify_pinned_read_only_file(
            candidate, pinned_ro, hashlib.sha256(b"wrong").digest()
        )
        # Same bytes at a different kernel file object must be rejected.
        assert not windows_publication.verify_pinned_read_only_file(other, pinned_ro, expected)
    finally:
        os.close(pinned_ro)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows probe verification")
def test_native_tg_version_from_verified_bytes_refuses_execution_when_verification_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert cli_main._native_tg_version is runtime_paths._native_tg_version
    monkeypatch.setattr(
        windows_publication, "verify_pinned_read_only_file", lambda *_args, **_kwargs: False
    )
    executed: list[Path] = []
    original_run = subprocess.run

    def fail_if_called(*args: object, **kwargs: object) -> object:
        executed.append(tmp_path)
        return original_run(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(subprocess, "run", fail_if_called)
    version = native_frontdoor._native_tg_version_from_verified_bytes(
        b"dummy-bytes", tmp_path / "unused.exe"
    )
    assert version is None
    assert executed == []


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows CreateProcessW probe")
def test_native_tg_version_from_verified_bytes_real_windows_probe(tmp_path: Path) -> None:
    assert cli_main._native_tg_version is runtime_paths._native_tg_version
    executable, expected_prefix = _real_windows_probe_executable()
    data = executable.read_bytes()

    temp_root = Path(tempfile.gettempdir())
    before = {p.name for p in temp_root.glob("tensor-grep-native-probe-*")}

    version = native_frontdoor._native_tg_version_from_verified_bytes(
        data, tmp_path / "unused-path.exe"
    )

    after = {p.name for p in temp_root.glob("tensor-grep-native-probe-*")}
    assert version is not None
    assert version.startswith(expected_prefix), f"unexpected probe output: {version!r}"
    assert after - before == set()


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows CreateProcessW probe")
def test_native_tg_version_from_verified_bytes_corrupted_binary_returns_none_and_cleans_up(
    tmp_path: Path,
) -> None:
    assert cli_main._native_tg_version is runtime_paths._native_tg_version
    temp_root = Path(tempfile.gettempdir())
    before = {p.name for p in temp_root.glob("tensor-grep-native-probe-*")}

    version = native_frontdoor._native_tg_version_from_verified_bytes(
        b"not-a-valid-windows-pe-executable", tmp_path / "unused-corrupt.exe"
    )

    after = {p.name for p in temp_root.glob("tensor-grep-native-probe-*")}
    assert version is None
    assert after - before == set()


def test_upgrade_short_circuits_when_latest_and_managed_native_frontdoor_matches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native_binary = tmp_path / "bin" / "tg.exe"
    native_binary.parent.mkdir(parents=True)
    native_binary.write_bytes(b"stub-native")

    monkeypatch.setattr("importlib.metadata.version", lambda _name: "2.1.6")
    monkeypatch.setattr(cli_main, "_upgrade_running_session_daemon_snapshot", lambda: None)
    monkeypatch.setattr(cli_main, "_latest_pypi_tensor_grep_version", lambda: "2.1.6")
    monkeypatch.setattr(
        managed_runtime_upgrade, "handle_managed_windows_upgrade", lambda *_args: False
    )
    monkeypatch.setattr(cli_main, "_managed_native_frontdoor_path", lambda: native_binary)
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: "tg 2.1.6")
    monkeypatch.setattr(
        cli_main,
        "_run_upgrade",
        lambda _attempts: (_ for _ in ()).throw(
            AssertionError("up-to-date upgrade must short-circuit without invoking installers")
        ),
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert "tensor-grep is already at the latest PyPI version (2.1.6)." in result.stdout


def test_upgrade_does_not_short_circuit_when_managed_native_frontdoor_is_stale(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    native_binary = tmp_path / "bin" / "tg.exe"
    native_binary.parent.mkdir(parents=True)
    native_binary.write_bytes(b"stale-native")
    upgrade_calls: list[object] = []

    monkeypatch.setattr("importlib.metadata.version", lambda _name: "2.1.6")
    monkeypatch.setattr(cli_main, "_upgrade_running_session_daemon_snapshot", lambda: None)
    monkeypatch.setattr(cli_main, "_latest_pypi_tensor_grep_version", lambda: "2.1.6")
    monkeypatch.setattr(
        managed_runtime_upgrade, "handle_managed_windows_upgrade", lambda *_args: False
    )
    monkeypatch.setattr(cli_main, "_managed_native_frontdoor_path", lambda: native_binary)
    monkeypatch.setattr(cli_main, "_native_tg_version", lambda _path: "tg 2.1.5")
    monkeypatch.setattr(
        cli_main,
        "_run_upgrade",
        lambda attempts: (
            upgrade_calls.append(attempts)
            or subprocess.CompletedProcess(["pip"], 0, stdout="ok", stderr=""),
            "pip",
        ),
    )
    monkeypatch.setattr(
        upgrade_router,
        "_verify_target_python_tensor_grep_version",
        lambda _exe: "2.1.6",
    )
    monkeypatch.setattr(
        cli_main, "_refresh_managed_native_frontdoor", lambda _ver: "Native tg front door refreshed"
    )

    result = CliRunner().invoke(cli_main.app, ["upgrade"])

    assert result.exit_code == 0, result.output
    assert len(upgrade_calls) == 1
    assert "Native tg front door refreshed" in result.stdout
