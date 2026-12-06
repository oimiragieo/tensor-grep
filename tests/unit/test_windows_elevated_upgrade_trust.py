"""Elevated-Admin upgrade reliability and fail-closed trust controls on Windows."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import main as cli_main
from tensor_grep.cli import managed_runtime_candidate, managed_runtime_reader, native_frontdoor
from tensor_grep.cli import managed_runtime_upgrade as upgrade
from tensor_grep.cli import session_daemon_trust as trust
from tensor_grep.cli import session_daemon_winsec as winsec
from tensor_grep.cli.managed_runtime_selection import ManagedRuntimeSelection, encode_selection
from tensor_grep.io import windows_publication
from tests.unit.managed_runtime_win32_fixture import (
    _LEAF_HANDLE,
    _ROOT_HANDLE,
    _install_reader_boundary,
)

_USER = "S-1-5-21-111-222-333-1001"
_FOREIGN = "S-1-5-21-111-222-333-1999"
_ADMINS = "S-1-5-32-544"
_SYSTEM = "S-1-5-18"
_EVERYONE = "S-1-1-0"
_FULL = 0x1F01FF
_READ_EXEC = 0x1200A9
_GEN = "0123456789abcdef0123456789abcdef"


@pytest.mark.parametrize(("elevated", "expected"), [(0, False), (1, True)])
def test_process_elevation_uses_token_elevation(
    elevated: int, expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[int | None] = []

    class Api:
        argtypes = None
        restype = None

        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    def open_token(_process, _access, token) -> int:
        token._obj.value = 123
        return 1

    def get_token_information(_token, info_class, info, _size, returned) -> int:
        assert info_class == 20
        info._obj.TokenIsElevated = elevated
        returned._obj.value = 4
        return 1

    kernel = type(
        "Kernel",
        (),
        {
            "GetCurrentProcess": Api(lambda: 7),
            "CloseHandle": Api(lambda handle: closed.append(handle.value) or 1),
        },
    )()
    advapi = type(
        "Advapi",
        (),
        {
            "OpenProcessToken": Api(open_token),
            "GetTokenInformation": Api(get_token_information),
        },
    )()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        ctypes,
        "WinDLL",
        lambda name, **_kwargs: kernel if name == "kernel32" else advapi,
        raising=False,
    )

    assert winsec.process_is_elevated() is expected
    assert closed == [123]


def _seams(
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: str,
    granted: list[str],
    parent_owner: str = _USER,
    parent_entries: list[tuple[str, int]] | None = None,
    token_owner: str = _USER,
) -> None:
    monkeypatch.setattr(trust, "_win_current_user_sid", lambda: _USER)
    monkeypatch.setattr(trust, "_win_token_owner_sid", lambda: token_owner, raising=False)
    monkeypatch.setattr(trust, "_win_owner_and_dacl", lambda _h: (owner, granted))
    entries = [(parent_owner, _FULL)] if parent_entries is None else parent_entries
    monkeypatch.setattr(trust, "_win_dacl_entries", lambda _h: (parent_owner, entries))


def _make_junction(link: Path, target: Path) -> None:
    done = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        pytest.skip("cannot create Windows junction in this environment")


# ---- Positive controls ----


def test_elevated_admin_owner_inside_verified_user_root_with_clean_dacl_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=[_USER, _SYSTEM, _ADMINS],
        parent_owner=_USER,
        parent_entries=[(_USER, _FULL), (_SYSTEM, _FULL), (_ADMINS, _FULL)],
        token_owner=_USER,
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Path semantics")
def test_read_managed_runtime_accepts_admin_owned_selector_inside_verified_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    boundary = _install_reader_boundary(monkeypatch)
    monkeypatch.setattr(trust, "_win_token_owner_sid", lambda: _USER, raising=False)
    boundary.security[_ROOT_HANDLE] = (_USER, [(_USER, _FULL), (_ADMINS, _FULL)])
    boundary.security[_LEAF_HANDLE] = (
        _ADMINS,
        [(_USER, _FULL), (_SYSTEM, _FULL), (_ADMINS, _FULL)],
    )

    result = managed_runtime_reader.read_managed_runtime(
        trusted_root=Path("C:\\managed\\tensor-grep")
    )

    assert result is not None
    assert result.selection == ManagedRuntimeSelection(_GEN, "1.2.3")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows handle trust")
def test_real_non_reparse_root_accepts_elevated_selector_when_dacl_is_clean(
    trusted_base_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = trusted_base_dir / f"elevated-pos-{tmp_path.name}"
    root = profile / ".tensor-grep"
    assert trust._ensure_secret_dir(profile)
    assert trust._ensure_secret_dir(root)
    gen_root = root / "runtimes" / _GEN
    (gen_root / "bin").mkdir(parents=True)
    (gen_root / ".venv" / "Scripts").mkdir(parents=True)
    (gen_root / "bin" / "tg.exe").write_bytes(b"native")
    (gen_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"python")

    sid = winsec.current_user_sid()
    assert sid is not None
    selector_path = root / "runtime-selection.json"
    handle = winsec.create_new_restricted(str(selector_path), sid)
    assert handle is not None
    try:
        assert winsec.write_all(handle, encode_selection(ManagedRuntimeSelection(_GEN, "1.2.3")))
    finally:
        winsec.close_handle(handle)

    real_entries = winsec.owner_and_dacl_entries

    def admin_leaf_entries(h: Any) -> tuple[str, list[tuple[str, int]]] | None:
        queried = real_entries(h)
        if queried is None:
            return None
        final = winsec.final_path(h) or ""
        if final.endswith("runtime-selection.json"):
            return _ADMINS, queried[1]
        return queried

    def admin_leaf_sids(h: Any) -> tuple[str, list[str]] | None:
        queried = admin_leaf_entries(h)
        if queried is None:
            return None
        return queried[0], [entry_sid for entry_sid, _mask in queried[1]]

    monkeypatch.setattr(trust, "_win_token_owner_sid", lambda: sid, raising=False)
    monkeypatch.setattr(trust, "_win_dacl_entries", admin_leaf_entries)
    monkeypatch.setattr(trust, "_win_owner_and_dacl", admin_leaf_sids)

    resolved = managed_runtime_reader.read_managed_runtime(trusted_root=root)
    assert resolved is not None
    assert resolved.selection == ManagedRuntimeSelection(_GEN, "1.2.3")


def test_elevated_target_owner_normalization_preserves_verified_non_admin_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / ".tensor-grep"
    root.mkdir()
    set_calls: list[tuple[Any, str]] = []
    closed: list[Any] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(winsec, "token_owner_sid", lambda: _ADMINS)
    monkeypatch.setattr(winsec, "current_user_sid", lambda: _USER)
    monkeypatch.setattr(winsec, "open_no_follow", lambda *_a, **_k: "h")
    monkeypatch.setattr(winsec, "close_handle", closed.append)
    monkeypatch.setattr(
        winsec,
        "owner_and_dacl_entries",
        lambda _h: (_ADMINS, [(_USER, _FULL)]),
    )

    def record_set_owner(handle: Any, owner: str) -> bool:
        set_calls.append((handle, owner))
        return True

    monkeypatch.setattr(winsec, "set_handle_owner", record_set_owner)

    target = winsec.elevated_target_owner_sid(root)
    assert target == _USER
    assert winsec.normalize_elevated_owner(root / "runtime-selection.json", target) is True
    assert set_calls == [("h", _USER)]
    assert closed == ["h", "h"]


# ---- Negative controls (must fail closed) ----


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
def test_symlink_or_junction_swap_is_refused(
    trusted_base_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = trusted_base_dir / f"elevated-junc-{tmp_path.name}"
    real_root = profile / "real-root"
    assert trust._ensure_secret_dir(profile)
    assert trust._ensure_secret_dir(real_root)
    sid = winsec.current_user_sid()
    assert sid is not None
    handle = winsec.create_new_restricted(str(real_root / "runtime-selection.json"), sid)
    assert handle is not None
    try:
        assert winsec.write_all(handle, encode_selection(ManagedRuntimeSelection(_GEN, "1.2.3")))
    finally:
        winsec.close_handle(handle)

    junction_root = profile / ".tensor-grep"
    _make_junction(junction_root, real_root)

    with pytest.raises(OSError, match="could not be trusted"):
        managed_runtime_reader.read_managed_runtime(trusted_root=junction_root)


def test_world_writable_dacl_on_leaf_or_parent_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=[_USER, _EVERYONE],
        parent_owner=_USER,
        parent_entries=[(_USER, _FULL)],
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False

    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=[_USER],
        parent_owner=_USER,
        parent_entries=[(_USER, _FULL), (_EVERYONE, _FULL)],
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False

    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=["NULL-DACL"],
        parent_owner=_USER,
        parent_entries=[(_USER, _FULL)],
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False


def test_foreign_non_admin_sid_and_untrusted_parent_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Foreign SID in leaf DACL (even read-only) is refused.
    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=[_USER, _FOREIGN],
        parent_owner=_USER,
        parent_entries=[(_USER, _FULL)],
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False

    # Foreign SID with write access on parent is refused.
    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=[_USER],
        parent_owner=_USER,
        parent_entries=[(_USER, _FULL), (_FOREIGN, _FULL)],
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False

    # Foreign owner on leaf or parent is refused.
    _seams(monkeypatch, owner=_FOREIGN, granted=[_USER], parent_owner=_USER)
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False

    _seams(
        monkeypatch,
        owner=_ADMINS,
        granted=[_USER],
        parent_owner=_SYSTEM,
        parent_entries=[(_USER, _FULL)],
    )
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=object()) is False

    # check_dacl=False never widens S-1-5-32-544 acceptance.
    _seams(monkeypatch, owner=_ADMINS, granted=[_USER], parent_owner=_USER)
    assert (
        trust._windows_handle_trusted(object(), check_dacl=False, parent_handle=object()) is False
    )

    # S-1-5-32-544 without a verified parent handle is refused even when DACL is clean.
    assert trust._windows_handle_trusted(object(), check_dacl=True, parent_handle=None) is False

    # Foreign read-only on leaf is refused even inside verified reader boundary.
    if sys.platform == "win32":
        boundary = _install_reader_boundary(monkeypatch)
        monkeypatch.setattr(trust, "_win_token_owner_sid", lambda: _USER, raising=False)
        boundary.security[_LEAF_HANDLE] = (_ADMINS, [(_USER, _FULL), (_FOREIGN, _READ_EXEC)])
        with pytest.raises(OSError, match="could not be trusted"):
            managed_runtime_reader.read_managed_runtime(
                trusted_root=Path("C:\\managed\\tensor-grep")
            )


@pytest.mark.skipif(os.name != "nt", reason="managed activation is Windows-only")
def test_activation_worker_does_not_swallow_status_write_oserror(
    monkeypatch: pytest.MonkeyPatch,
    trusted_base_dir: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    profile = trusted_base_dir / f"elevated-worker-{tmp_path.name}"
    root = profile / ".tensor-grep"
    assert trust._ensure_secret_dir(profile)
    assert trust._ensure_secret_dir(root)
    gen_root = root / "runtimes" / _GEN
    (gen_root / "bin").mkdir(parents=True)
    (gen_root / ".venv" / "Scripts").mkdir(parents=True)
    (gen_root / "bin" / "tg.exe").write_bytes(b"candidate native")
    (gen_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"candidate python")

    monkeypatch.setattr(winsec, "process_is_elevated", lambda: False)
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: profile)
    monkeypatch.setattr(
        managed_runtime_candidate,
        "_verify_managed_candidate_python",
        lambda _path, _version, **_kwargs: None,
    )
    monkeypatch.setattr(native_frontdoor, "_stable_dispatcher_matches_release", lambda *_args: True)
    monkeypatch.setattr(winsec, "wait_process", lambda *_args: True)

    def fail_status_write(path: Path, data: bytes, **_kwargs: Any) -> None:
        if path.name.startswith("activation-"):
            raise PermissionError("denied writing activation log")
        cli_main.atomic_write_bytes_anchored(path, data)

    monkeypatch.setattr(native_frontdoor, "atomic_write_bytes_anchored", fail_status_write)
    ready_handle = native_frontdoor._create_activation_ready_event()

    rc = native_frontdoor._activate_managed_generation_after_parent(
        0, ready_handle, root, _GEN, "1.2.3"
    )

    captured = capsys.readouterr()
    assert rc == 1
    assert "failed to write activation status log" in captured.err
    assert "PermissionError" in captured.err


@pytest.mark.skipif(os.name != "nt", reason="managed staging is Windows-only")
def test_stage_and_upgrade_precheck_directory_writability_before_spawning_activator(
    trusted_base_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = trusted_base_dir / f"elevated-precheck-{tmp_path.name}"
    root = profile / ".tensor-grep"
    assert trust._ensure_secret_dir(profile)
    assert trust._ensure_secret_dir(root)
    monkeypatch.setattr(winsec, "process_is_elevated", lambda: False)
    monkeypatch.setattr(managed_runtime_candidate, "_windows_profile_directory", lambda: profile)
    legacy_python = root / ".venv" / "Scripts" / "python.exe"
    legacy_python.parent.mkdir(parents=True)
    sid = winsec.current_user_sid()
    assert sid is not None
    handle = winsec.create_new_restricted(str(legacy_python), sid)
    assert handle is not None
    try:
        assert winsec.write_all(handle, b"legacy python")
    finally:
        winsec.close_handle(handle)

    monkeypatch.setattr(
        managed_runtime_candidate,
        "_managed_candidate_profile",
        lambda _exe: managed_runtime_candidate.ManagedCandidateProfile("1.0.0", (), None, ()),
    )
    monkeypatch.setattr(
        windows_publication,
        "open_temporary",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("directory read-only")),
    )
    monkeypatch.setattr(
        cli_main.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("detached activator must not spawn when unwritable"),
    )
    monkeypatch.setattr(
        cli_main.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("venv creation must not run when unwritable"),
    )

    with pytest.raises(upgrade.ManagedWindowsUpgradeError, match="not writable"):
        upgrade.try_managed_windows_upgrade(
            str(legacy_python), "1.0.0", "1.2.3", "tensor-grep==1.2.3", None
        )


def test_ensure_managed_directory_fails_closed_when_win32_sid_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    target = tmp_path / "managed-logs"
    with pytest.raises(RuntimeError, match="cannot resolve current Windows user SID"):
        winsec.ensure_managed_directory(target, None)
    assert not target.exists()


def test_elevated_owner_normalization_failure_returns_false_and_emits_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / ".tensor-grep"
    gen_root = root / "runtimes" / _GEN
    (gen_root / "bin").mkdir(parents=True)
    (gen_root / ".venv" / "Scripts").mkdir(parents=True)
    (root / "bin").mkdir(parents=True)
    (gen_root / "bin" / "tg.exe").write_bytes(b"native")
    (gen_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"python")
    stable_path = root / "bin" / "tg.exe"
    stable_path.write_bytes(b"stable")
    metadata_path = root / "bin" / "tg.native-frontdoor.json"
    metadata_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(winsec, "open_no_follow", lambda *_a, **_k: "h")
    monkeypatch.setattr(winsec, "close_handle", lambda _h: None)
    monkeypatch.setattr(
        winsec,
        "owner_and_dacl_entries",
        lambda _h: (_ADMINS, [(_USER, _FULL)]),
    )
    monkeypatch.setattr(winsec, "set_handle_owner", lambda *_a: False)

    assert winsec.normalize_elevated_owner(stable_path, _USER) is False
    assert winsec.normalize_elevated_owner_checked(stable_path, _USER) is False
    first_err = capsys.readouterr().err
    assert "failed to normalize elevated owner" in first_err
    assert "read-only trust still requires verified parent handle and safe DACL" in first_err

    assert (
        winsec.normalize_elevated_generation(gen_root, stable_path, metadata_path, _USER) is False
    )
    second_err = capsys.readouterr().err
    assert "failed to normalize elevated owner" in second_err


@pytest.mark.skipif(os.name != "nt", reason="managed preflight is Windows-only")
def test_preflight_managed_activation_targets_positive_control(
    trusted_base_dir: Path, tmp_path: Path
) -> None:
    profile = trusted_base_dir / f"preflight-pos-{tmp_path.name}"
    root = profile / ".tensor-grep"
    assert trust._ensure_secret_dir(profile)
    assert trust._ensure_secret_dir(root)
    sid = winsec.current_user_sid()
    assert sid is not None
    winsec.ensure_managed_directory(root / "bin", sid)
    winsec.ensure_managed_directory(root / "logs", sid)

    with ExitStack() as held:
        winsec.preflight_managed_activation_targets(
            root, sid, held, native_frontdoor._pin_managed_directory, create_missing=True
        )


@pytest.mark.skipif(os.name != "nt", reason="managed preflight is Windows-only")
@pytest.mark.parametrize(
    ("target_name", "create_missing", "precreate_logs"),
    [
        ("bin", False, True),
        ("logs", False, True),
        ("logs", True, False),
    ],
    ids=["unwritable-bin", "unwritable-existing-logs", "unwritable-newly-created-logs"],
)
def test_preflight_managed_activation_targets_fails_on_unwritable_directory(
    trusted_base_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_name: str,
    create_missing: bool,
    precreate_logs: bool,
) -> None:
    profile = (
        trusted_base_dir / f"preflight-neg-{target_name}-{int(create_missing)}-{tmp_path.name}"
    )
    root = profile / ".tensor-grep"
    assert trust._ensure_secret_dir(profile)
    assert trust._ensure_secret_dir(root)
    sid = winsec.current_user_sid()
    assert sid is not None
    winsec.ensure_managed_directory(root / "bin", sid)
    if precreate_logs:
        winsec.ensure_managed_directory(root / "logs", sid)

    failing_dir = root / target_name
    real_open_temporary = windows_publication.open_temporary

    def guarded_open_temporary(path: Path, *, restrict_to_sid: str | None = None) -> int:
        if path.parent == failing_dir:
            raise PermissionError(f"{target_name} read-only")
        return real_open_temporary(path, restrict_to_sid=restrict_to_sid)

    monkeypatch.setattr(windows_publication, "open_temporary", guarded_open_temporary)

    with (
        ExitStack() as held,
        pytest.raises(
            RuntimeError,
            match=rf"managed directory is not writable \({re.escape(str(failing_dir))}\)",
        ),
    ):
        winsec.preflight_managed_activation_targets(
            root, sid, held, native_frontdoor._pin_managed_directory, create_missing=create_missing
        )

    if create_missing:
        assert (root / "logs").is_dir()


def test_ensure_managed_directory_refuses_untrusted_dir_before_owner_normalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "untrusted_dir"
    target.mkdir()
    fake_handle = object()
    closed: list[Any] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(winsec, "open_no_follow", lambda *_a, **_kw: fake_handle)
    monkeypatch.setattr(winsec, "close_handle", closed.append)
    monkeypatch.setattr(trust, "_parent_handle_ok", lambda _h: False)
    monkeypatch.setattr(
        winsec,
        "set_handle_owner",
        lambda *_a, **_kw: pytest.fail("must not normalize untrusted directory"),
    )

    with pytest.raises(RuntimeError, match="not trusted"):
        winsec.ensure_managed_directory(target, _USER, target_owner=_USER)
    assert closed == [fake_handle]
