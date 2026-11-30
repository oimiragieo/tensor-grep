import sys

import pytest

from tensor_grep.cli import managed_runtime_candidate, native_frontdoor, session_daemon_trust


@pytest.mark.parametrize(
    "venv_path",
    [
        ".tensor-grep/.venv/Scripts/python.exe",
        ".tensor-grep/runtimes/0123456789abcdef0123456789abcdef/.venv/Scripts/python.exe",
    ],
)
def test_ManagedInstallRoot_WhenLegacyOrGenerationVenvMatchesOsProfile_ReturnsRoot(
    monkeypatch, tmp_path, venv_path
):
    root = tmp_path / ".tensor-grep"
    pins = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: tmp_path)
    monkeypatch.setattr(session_daemon_trust, "_ancestors_trusted", lambda _path: True)
    monkeypatch.setattr(
        native_frontdoor,
        "_pin_managed_directory",
        lambda path, _held: (pins.append(path), str(path))[1],
    )

    install_root = native_frontdoor.managed_windows_install_root(str(tmp_path / venv_path))

    assert install_root == root
    assert pins == [root]


def test_ManagedInstallRoot_WhenPathShapedVenvIsOutsideOsProfile_RejectsRoot(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        managed_runtime_candidate,
        "_windows_profile_directory",
        lambda: tmp_path / "profile",
    )
    monkeypatch.setattr(session_daemon_trust, "_ancestors_trusted", lambda _path: True)
    monkeypatch.setattr(
        native_frontdoor,
        "_pin_managed_directory",
        lambda *_args: pytest.fail("outside-profile paths must refuse before pinning"),
    )

    executable = tmp_path / "attacker" / ".tensor-grep" / ".venv" / "Scripts" / "python.exe"

    with pytest.raises(RuntimeError, match="outside the OS-verified user profile"):
        native_frontdoor.managed_windows_install_root(str(executable))


def test_ManagedInstallRoot_WhenExecutableIsNotWindowsManagedPython_ReturnsNone(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        managed_runtime_candidate,
        "_windows_profile_directory",
        lambda: pytest.fail("unmanaged executables do not query profile authority"),
    )

    assert native_frontdoor.managed_windows_install_root(str(tmp_path / "python.exe")) is None


def test_HostileHomeCannotAuthorizeManagedLauncherWrites(monkeypatch, tmp_path):
    safe_profile = tmp_path / "os-known-profile"
    hostile_home = tmp_path / "caller-home"
    executable = hostile_home / ".tensor-grep" / ".venv" / "Scripts" / "python.exe"
    planted = hostile_home / ".tensor-grep" / "bin" / "tg.exe"
    executable.parent.mkdir(parents=True)
    planted.parent.mkdir(parents=True)
    executable.write_bytes(b"python")
    planted.write_bytes(b"hostile-launcher")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setenv("HOME", str(hostile_home))
    monkeypatch.setenv("USERPROFILE", str(hostile_home))
    monkeypatch.setattr(
        managed_runtime_candidate,
        "_windows_profile_directory",
        lambda: safe_profile,
    )
    monkeypatch.setattr(session_daemon_trust, "_ancestors_trusted", lambda _path: True)

    assert native_frontdoor._managed_native_frontdoor_path_from_env() is None
    assert native_frontdoor._windows_managed_native_bin_dir() is None
    assert planted.read_bytes() == b"hostile-launcher"


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows Known Folder API")
def test_WindowsProfileDirectory_WhenKnownFolderIsAvailable_ReturnsAbsolutePath():
    profile = managed_runtime_candidate._windows_profile_directory()

    assert profile.is_absolute()
