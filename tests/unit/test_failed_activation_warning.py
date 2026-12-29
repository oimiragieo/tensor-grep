"""`tg doctor` tells the user when a staged `tg update` failed to activate."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import doctor_payload, native_frontdoor
from tensor_grep.cli.managed_runtime_activation import failed_activation_warning

_FAILED = "activation failed for 2.0.0: PermissionError: Access is denied: 'C:\\x\\tg.exe'\n"


@pytest.fixture
def root(tmp_path, monkeypatch):
    install_root = tmp_path / ".tensor-grep"
    (install_root / "logs").mkdir(parents=True)
    monkeypatch.setattr(native_frontdoor, "managed_windows_install_root", lambda _exe: install_root)
    venv = tmp_path / "venv"
    venv.mkdir()
    monkeypatch.setattr(sys, "prefix", str(venv))
    return install_root


def _log(root: Path, name: str, content: str | bytes, age: int = 0) -> Path:
    path = root / "logs" / f"activation-{name}.log"
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    os.utime(path, (1_700_000_000 - age, 1_700_000_000 - age))
    return path


def test_newer_version_that_failed_is_reported_with_reason_and_log_path(root):
    path = _log(root, "a", _FAILED)

    warning = failed_activation_warning("1.9.0")

    assert warning is not None
    assert "2.0.0" in warning and "1.9.0" in warning
    assert "PermissionError: Access is denied: 'C:\\x\\tg.exe'" in warning
    assert str(path) in warning


def test_failure_after_the_selector_step_is_reported_too(root):
    _log(root, "a", "activation pending after selector publication attempt for 2.0.0: OSError: x\n")

    assert "OSError: x" in str(failed_activation_warning("1.9.0"))


@pytest.mark.parametrize("running", ["2.0.0", "2.0.1", "10.0.0"])
def test_no_warning_when_the_running_version_is_the_failed_one_or_newer(root, running):
    _log(root, "a", _FAILED)

    assert failed_activation_warning(running) is None


def test_a_later_successful_activation_silences_the_warning(root):
    _log(root, "a", _FAILED, age=60)
    _log(root, "b", "activated 2.0.0 generation b\n")

    assert failed_activation_warning("1.9.0") is None


def test_the_newest_of_several_updates_decides(root):
    _log(root, "c", "activated 1.9.0 generation c\n", age=120)
    _log(root, "b", "activation failed for 1.9.5: RuntimeError: superseded-reason\n", age=60)
    _log(root, "a", _FAILED)
    (root / "logs" / "activation-a.stderr.log").write_text("noise", encoding="utf-8")

    warning = failed_activation_warning("1.9.0")

    assert warning is not None and "2.0.0" in warning and "superseded-reason" not in warning


def test_a_python_environment_installed_after_the_failure_silences_the_warning(root):
    _log(root, "a", _FAILED, age=60)
    (Path(sys.prefix) / "pyvenv.cfg").write_text("home = x\n", encoding="utf-8")

    assert failed_activation_warning("1.9.0") is None


@pytest.mark.parametrize(
    "content",
    [
        "",
        "activation failed: PermissionError\n",
        b"\xff\xfe\x00garbage",
        "activated 2.0.0 generation a\n" + _FAILED,
        "x" * 2_000_000,
    ],
    ids=["empty", "written-by-an-older-tg", "not-text", "failure-not-first", "very-large"],
)
def test_a_log_that_does_not_state_a_failed_version_is_ignored(root, content):
    _log(root, "a", content)

    assert failed_activation_warning("1.9.0") is None


def test_control_characters_and_long_messages_in_a_log_are_not_passed_on(root):
    _log(root, "a", "activation failed for 2.0.0: \x1b[2J\u202eboom" + "y" * 5000)

    warning = failed_activation_warning("1.9.0")

    assert warning is not None and "boom" in warning
    assert warning.isprintable()
    assert len(warning) < 800


def test_a_log_that_is_a_folder_is_ignored(root):
    (root / "logs" / "activation-a.log").mkdir()

    assert failed_activation_warning("1.9.0") is None


def test_a_log_that_is_a_link_is_not_followed(root, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text(_FAILED, encoding="utf-8")
    try:
        (root / "logs" / "activation-a.log").symlink_to(target)
    except OSError:
        pytest.skip("symlinks cannot be created here")

    assert failed_activation_warning("1.9.0") is None


def test_an_unreadable_log_is_ignored(root, monkeypatch):
    _log(root, "a", _FAILED)

    def refuse(*_args, **_kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "open", refuse)

    assert failed_activation_warning("1.9.0") is None


def test_no_logs_folder_means_no_warning(root):
    (root / "logs").rmdir()

    assert failed_activation_warning("1.9.0") is None


@pytest.mark.parametrize("outcome", [None, RuntimeError("untrusted"), OSError("denied")])
def test_no_warning_without_a_usable_managed_install(root, monkeypatch, outcome):
    _log(root, "a", _FAILED)

    def install_root(_exe):
        if outcome is None:
            return None
        raise outcome

    monkeypatch.setattr(native_frontdoor, "managed_windows_install_root", install_root)

    assert failed_activation_warning("1.9.0") is None


def test_doctor_shows_the_warning_in_json_and_in_text(root, monkeypatch, tmp_path):
    _log(root, "a", _FAILED)
    for name, value in {
        "_doctor_installed_version": lambda: "1.9.0",
        "resolve_native_tg_binary": lambda: None,
        "_doctor_path_tg_candidates": lambda: [],
        "_doctor_fresh_shell_path_tg_candidates": lambda: [],
        "_doctor_python_subprocess_path_tg_candidate": lambda: None,
        "_doctor_session_daemon_status": lambda _root: {"running": False},
        "_doctor_gpu_search_runtime_probe": lambda _binary: {"status": "skipped"},
    }.items():
        monkeypatch.setattr(f"tensor_grep.cli.main.{name}", value)

    payload = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)

    warning = payload["failed_activation_warning"]
    assert warning is not None and "2.0.0" in warning
    assert f"warning: {warning}" in doctor_payload._render_doctor_payload(payload).splitlines()
