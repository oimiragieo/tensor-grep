import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from tensor_grep.cli import (
    managed_runtime_activation,
    managed_runtime_reader,
    native_frontdoor,
    session_daemon_trust,
    session_daemon_winsec,
)
from tensor_grep.cli._index_lock import index_lock
from tensor_grep.cli.managed_runtime_reader import read_managed_runtime
from tensor_grep.cli.managed_runtime_selection import ManagedRuntimeSelection, encode_selection
from tensor_grep.cli.native_frontdoor import (
    _pin_managed_directory,
    _pin_managed_generation_executables,
    _publish_managed_generation,
    selected_managed_windows_version,
)
from tensor_grep.io import windows_publication

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="managed selection is Windows-only")


def _managed_root(trusted_base_dir, tmp_path):
    root = trusted_base_dir / f"managed-selection-version-{tmp_path.name}"
    assert session_daemon_trust._ensure_secret_dir(root)
    assert session_daemon_trust._parent_trusted(root)
    return root


def _write_selection(root, generation, version):
    path = root / "runtime-selection.json"
    sid = session_daemon_winsec.current_user_sid()
    assert sid is not None
    handle = session_daemon_winsec.create_new_restricted(str(path), sid)
    assert handle is not None
    try:
        assert session_daemon_winsec.write_all(
            handle,
            encode_selection(ManagedRuntimeSelection(generation=generation, version=version)),
        )
    finally:
        session_daemon_winsec.close_handle(handle)


def _write_raw_selection(root, payload):
    path = root / "runtime-selection.json"
    sid = session_daemon_winsec.current_user_sid()
    assert sid is not None
    handle = session_daemon_winsec.create_new_restricted(str(path), sid)
    assert handle is not None
    try:
        assert session_daemon_winsec.write_all(handle, payload)
    finally:
        session_daemon_winsec.close_handle(handle)


def _create_generation(root, generation):
    generation_root = root / "runtimes" / generation
    (generation_root / "bin").mkdir(parents=True)
    (generation_root / ".venv" / "Scripts").mkdir(parents=True)
    (generation_root / "bin" / "tg.exe").write_bytes(b"native")
    (generation_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"python")
    return generation_root


def test_SelectedManagedVersion_WhenNoSelectionExists_ReturnsNone(trusted_base_dir, tmp_path):
    root = _managed_root(trusted_base_dir, tmp_path)

    assert selected_managed_windows_version(root) is None


def test_SelectedManagedVersion_WhenSelectedGenerationIsComplete_ReturnsItsVersion(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    generation = "0123456789abcdef0123456789abcdef"
    generation_root = root / "runtimes" / generation
    (generation_root / "bin").mkdir(parents=True)
    (generation_root / ".venv" / "Scripts").mkdir(parents=True)
    (generation_root / "bin" / "tg.exe").write_bytes(b"native")
    (generation_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"python")
    _write_selection(root, generation, "1.2.3")

    assert selected_managed_windows_version(root) == "1.2.3"


def test_SelectedManagedVersion_WhenSelectedGenerationLacksAnExecutable_RefusesSelection(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    generation = "0123456789abcdef0123456789abcdef"
    _write_selection(root, generation, "1.2.3")

    with pytest.raises(RuntimeError, match="incomplete or untrusted generation"):
        selected_managed_windows_version(root)


def test_SelectedManagedVersion_WhenSelectorIsMalformed_RefusesSelection(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    _write_raw_selection(root, b"{}")

    with pytest.raises(RuntimeError, match="selector cannot be trusted"):
        selected_managed_windows_version(root)


def test_SelectedManagedVersion_WhenSelectedNativeIsHardLinked_RefusesGeneration(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    generation = "0123456789abcdef0123456789abcdef"
    generation_root = root / "runtimes" / generation
    (generation_root / "bin").mkdir(parents=True)
    (generation_root / ".venv" / "Scripts").mkdir(parents=True)
    external_native = trusted_base_dir / f"outside-{tmp_path.name}.exe"
    native = generation_root / "bin" / "tg.exe"
    sid = session_daemon_winsec.current_user_sid()
    assert sid is not None
    native_handle = session_daemon_winsec.create_new_restricted(str(native), sid)
    assert native_handle is not None
    try:
        assert session_daemon_winsec.write_all(native_handle, b"native")
    finally:
        session_daemon_winsec.close_handle(native_handle)
    os.link(native, external_native)
    (generation_root / ".venv" / "Scripts" / "python.exe").write_bytes(b"python")
    _write_selection(root, generation, "1.2.3")

    native_handle = session_daemon_winsec.open_no_follow(str(native), share=3)
    assert native_handle is not None
    try:
        assert session_daemon_trust._windows_handle_trusted(native_handle, check_dacl=True)
        assert session_daemon_winsec.link_count(native_handle) == 2
    finally:
        session_daemon_winsec.close_handle(native_handle)

    with pytest.raises(RuntimeError, match="incomplete or untrusted generation"):
        selected_managed_windows_version(root)


def test_ManagedSelectionPublication_WhenCandidateMatchesSelectedVersion_SelectsGeneration(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    selected_generation = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    generation = "0123456789abcdef0123456789abcdef"
    _create_generation(root, selected_generation)
    generation_root = _create_generation(root, generation)
    (root / "runtimes").mkdir(exist_ok=True)
    _write_selection(root, selected_generation, "1.2.3")

    with ExitStack() as held:
        _pin_managed_directory(root, held)
        _pin_managed_directory(root / "runtimes", held)
        _pin_managed_directory(generation_root, held)
        _pin_managed_generation_executables(generation_root, held)
        with index_lock(root / "runtime-selection.json"):
            _publish_managed_generation(root, generation, "1.2.3", held)

    selected = read_managed_runtime(trusted_root=root)
    assert selected is not None
    assert selected.selection == ManagedRuntimeSelection(generation, "1.2.3")
    assert list(root.glob("runtime-selection.json.*.tmp")) == []


@pytest.mark.parametrize("swap_point", ["normalize", "readback"])
def test_ManagedSelectionPublication_HoldsPublishedSelectorAgainstLeafSwap(
    trusted_base_dir, tmp_path, monkeypatch, swap_point
):
    root = _managed_root(trusted_base_dir, tmp_path)
    previous_generation = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    candidate_generation = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    _create_generation(root, previous_generation)
    candidate_root = _create_generation(root, candidate_generation)
    _write_selection(root, previous_generation, "1.2.3")
    selector = root / "runtime-selection.json"
    attacker = root / "attacker-selection.json"
    attacker.write_bytes(encode_selection(ManagedRuntimeSelection(previous_generation, "1.2.3")))
    swap_attempted = False

    def attempt_swap() -> None:
        nonlocal swap_attempted
        swap_attempted = True
        with pytest.raises(OSError):
            os.replace(attacker, selector)

    if swap_point == "normalize":
        real_normalize = session_daemon_winsec.normalize_elevated_handle_owner_checked

        def normalize(*args, **kwargs):
            attempt_swap()
            return real_normalize(*args, **kwargs)

        monkeypatch.setattr(
            session_daemon_winsec,
            "normalize_elevated_handle_owner_checked",
            normalize,
        )
    else:
        real_read_managed_runtime = managed_runtime_reader.read_managed_runtime

        def read_with_swap(**kwargs):
            if kwargs.get("_selection_share") == 7:
                attempt_swap()
            return real_read_managed_runtime(**kwargs)

        monkeypatch.setattr(managed_runtime_reader, "read_managed_runtime", read_with_swap)

    with ExitStack() as held:
        _pin_managed_directory(candidate_root, held)
        _pin_managed_generation_executables(candidate_root, held)
        with index_lock(selector):
            _publish_managed_generation(root, candidate_generation, "1.2.4", held)

    assert swap_attempted
    selected = read_managed_runtime(trusted_root=root)
    assert selected is not None
    assert selected.selection == ManagedRuntimeSelection(candidate_generation, "1.2.4")
    assert attacker.is_file()


def test_ManagedSelectionPublication_PreservesBodyAndCloseFailures(
    trusted_base_dir, tmp_path, monkeypatch
):
    root = _managed_root(trusted_base_dir, tmp_path)
    candidate_generation = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    candidate_root = _create_generation(root, candidate_generation)
    captured_descriptor: list[int] = []
    close_calls: list[int] = []
    real_open = windows_publication.open_temporary
    real_close = managed_runtime_activation._close_selector_descriptor

    def open_temporary(*args, **kwargs):
        descriptor = real_open(*args, **kwargs)
        captured_descriptor.append(descriptor)
        return descriptor

    def close_with_receipt(descriptor):
        close_calls.append(descriptor)
        real_close(descriptor)
        if captured_descriptor and descriptor == captured_descriptor[0]:
            raise OSError("injected close failure")

    monkeypatch.setattr(windows_publication, "open_temporary", open_temporary)
    monkeypatch.setattr(
        managed_runtime_activation, "_close_selector_descriptor", close_with_receipt
    )
    real_read_managed_runtime = managed_runtime_reader.read_managed_runtime

    def interrupt_readback(**kwargs):
        if kwargs.get("_selection_share") == 7:
            raise KeyboardInterrupt("injected readback interrupt")
        return real_read_managed_runtime(**kwargs)

    monkeypatch.setattr(
        managed_runtime_reader,
        "read_managed_runtime",
        interrupt_readback,
    )

    with ExitStack() as held:
        _pin_managed_directory(candidate_root, held)
        _pin_managed_generation_executables(candidate_root, held)
        with index_lock(root / "runtime-selection.json"):
            with pytest.raises(BaseExceptionGroup) as caught:
                _publish_managed_generation(root, candidate_generation, "1.2.4", held)

    leaf_errors = list(caught.value.exceptions)
    assert any(isinstance(exc, KeyboardInterrupt) for exc in leaf_errors)
    assert any(isinstance(exc, OSError) and "close failure" in str(exc) for exc in leaf_errors)
    assert close_calls.count(captured_descriptor[0]) == 1


def test_ManagedSelectionPublication_ProtectsSelectorFromInheritedForeignRead(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    selected_generation = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    candidate_generation = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    _create_generation(root, selected_generation)
    candidate_root = _create_generation(root, candidate_generation)
    _write_selection(root, selected_generation, "1.2.3")
    old = session_daemon_winsec.open_no_follow(str(root / "runtime-selection.json"), share=5)
    assert old is not None
    icacls = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
    try:
        for arguments in (
            [str(root / "runtimes"), "/inheritance:d"],
            [str(root), "/grant", "*S-1-1-0:(OI)(CI)(IO)(R)"],
            [str(root), "/grant", "*S-1-1-0:(OI)(CI)(IO)(W)"],
        ):
            subprocess.run([str(icacls), *arguments], capture_output=True, check=True, timeout=15)
        control = root / "ordinary.tmp"
        control.write_bytes(b"ordinary")
        handle = session_daemon_winsec.open_no_follow(str(control))
        assert handle is not None
        try:
            assert not session_daemon_trust._windows_handle_trusted(handle, check_dacl=True)
            details = session_daemon_winsec.owner_and_dacl_entries(handle)
            assert details is not None
            assert any(
                sid == "S-1-1-0" and mask & session_daemon_trust._WIN_WRITE_MASK
                for sid, mask in details[1]
            )
        finally:
            session_daemon_winsec.close_handle(handle)

        with ExitStack() as held:
            _pin_managed_directory(candidate_root, held)
            _pin_managed_generation_executables(candidate_root, held)
            with index_lock(root / "runtime-selection.json"):
                _publish_managed_generation(root, candidate_generation, "1.2.4", held)

        assert session_daemon_winsec.read_all(old) == encode_selection(
            ManagedRuntimeSelection(selected_generation, "1.2.3")
        )
        assert read_managed_runtime(trusted_root=root).selection.generation == candidate_generation
        selector = session_daemon_winsec.open_no_follow(str(root / "runtime-selection.json"))
        assert selector is not None
        try:
            assert session_daemon_trust._windows_handle_trusted(selector, check_dacl=True)
        finally:
            session_daemon_winsec.close_handle(selector)
    finally:
        session_daemon_winsec.close_handle(old)


def test_ManagedSelectionPublication_WhenSidUnavailable_PreservesSelector(
    trusted_base_dir, tmp_path, monkeypatch
):
    root = _managed_root(trusted_base_dir, tmp_path)
    selected_generation = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    candidate_generation = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    _create_generation(root, selected_generation)
    candidate_root = _create_generation(root, candidate_generation)
    _write_selection(root, selected_generation, "1.2.3")
    original = (root / "runtime-selection.json").read_bytes()
    attempted = [False]

    with ExitStack() as held:
        _pin_managed_directory(candidate_root, held)
        _pin_managed_generation_executables(candidate_root, held)
        with index_lock(root / "runtime-selection.json"):
            monkeypatch.setattr(session_daemon_winsec, "current_user_sid", lambda: None)
            with pytest.raises(RuntimeError, match="selector owner could not be determined"):
                _publish_managed_generation(root, candidate_generation, "1.2.4", held, attempted)

    assert (root / "runtime-selection.json").read_bytes() == original
    assert attempted == [False]
    assert list(root.glob("runtime-selection.json.*.tmp")) == []


@pytest.mark.parametrize("failure", ["create", "validate", "replace"])
def test_ManagedSelectionPublication_WhenTemporaryFails_PreservesSelector(
    trusted_base_dir, tmp_path, monkeypatch, failure
):
    root = _managed_root(trusted_base_dir, tmp_path)
    selected_generation = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    candidate_generation = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    _create_generation(root, selected_generation)
    candidate_root = _create_generation(root, candidate_generation)
    _write_selection(root, selected_generation, "1.2.3")
    original = (root / "runtime-selection.json").read_bytes()
    attempted = [False]

    def refuse(*_args, **_kwargs):
        raise OSError(f"injected {failure} failure")

    if failure == "create":
        monkeypatch.setattr(windows_publication, "open_temporary", refuse)
    elif failure == "validate":
        monkeypatch.setattr(native_frontdoor, "_validate_managed_publication_descriptor", refuse)
    else:
        monkeypatch.setattr(windows_publication, "replace_open", refuse)

    with ExitStack() as held:
        _pin_managed_directory(candidate_root, held)
        _pin_managed_generation_executables(candidate_root, held)
        with index_lock(root / "runtime-selection.json"):
            with pytest.raises(OSError, match=f"injected {failure} failure"):
                _publish_managed_generation(root, candidate_generation, "1.2.4", held, attempted)

    assert (root / "runtime-selection.json").read_bytes() == original
    assert attempted == [failure == "replace"]
    assert list(root.glob("runtime-selection.json.*.tmp")) == []


def test_ManagedSelectionPublication_WhenCandidateIsOlder_PreservesNewerSelection(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    selected_generation = "0123456789abcdef0123456789abcdef"
    candidate_generation = "fedcba9876543210fedcba9876543210"
    _create_generation(root, selected_generation)
    candidate_root = _create_generation(root, candidate_generation)
    _write_selection(root, selected_generation, "1.3.0")
    original = (root / "runtime-selection.json").read_bytes()
    attempted = [False]

    with ExitStack() as held:
        _pin_managed_directory(root, held)
        _pin_managed_directory(root / "runtimes", held)
        _pin_managed_directory(candidate_root, held)
        _pin_managed_generation_executables(candidate_root, held)
        with index_lock(root / "runtime-selection.json"):
            with pytest.raises(RuntimeError, match="refusing to activate older candidate"):
                _publish_managed_generation(root, candidate_generation, "1.2.9", held, attempted)

    assert (root / "runtime-selection.json").read_bytes() == original
    assert attempted == [False]
    assert candidate_root.is_dir()
    assert list(root.glob("runtime-selection.json.*.tmp")) == []


def test_ManagedSelectionPublication_WhenSelectorIsLocked_PreservesOldRecordAndCleansTemp(
    trusted_base_dir, tmp_path
):
    root = _managed_root(trusted_base_dir, tmp_path)
    selected_generation = "0123456789abcdef0123456789abcdef"
    candidate_generation = "fedcba9876543210fedcba9876543210"
    _create_generation(root, selected_generation)
    candidate_root = _create_generation(root, candidate_generation)
    _write_selection(root, selected_generation, "1.2.3")
    original = (root / "runtime-selection.json").read_bytes()
    blocker = session_daemon_winsec.open_no_follow(str(root / "runtime-selection.json"), share=3)
    assert blocker is not None

    try:
        with ExitStack() as held:
            _pin_managed_directory(root, held)
            _pin_managed_directory(root / "runtimes", held)
            _pin_managed_directory(candidate_root, held)
            _pin_managed_generation_executables(candidate_root, held)
            with index_lock(root / "runtime-selection.json"):
                with pytest.raises(OSError):
                    _publish_managed_generation(root, candidate_generation, "1.2.4", held)
    finally:
        session_daemon_winsec.close_handle(blocker)

    assert (root / "runtime-selection.json").read_bytes() == original
    assert list(root.glob("runtime-selection.json.*.tmp")) == []


@pytest.mark.parametrize(
    ("generation", "version"),
    [("bad-generation", "1.2.3"), ("0123456789abcdef0123456789abcdef", "latest")],
)
def test_ManagedSelectionPublication_WhenRecordIsInvalid_RefusesBeforeTemporaryCreation(
    trusted_base_dir, tmp_path, generation, version
):
    root = _managed_root(trusted_base_dir, tmp_path)
    (root / "runtimes").mkdir()

    with ExitStack() as held, pytest.raises(ValueError, match="selection"):
        _publish_managed_generation(root, generation, version, held)

    assert list(root.iterdir()) == [root / "runtimes"]
    assert list(root.glob("runtime-selection.json.*.tmp")) == []
