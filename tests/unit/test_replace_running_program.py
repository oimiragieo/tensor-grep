"""An update must be able to replace tg.exe while a tg command is running."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli import main as cli_main
from tensor_grep.cli._index_lock import atomic_write_bytes_confined
from tests.unit.test_native_frontdoor_transaction import _configure_install

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows locks running programs")


@pytest.fixture
def running(tmp_path: Path):
    """A copy of a Windows program that runs until its input is closed."""
    program = tmp_path / "tg.exe"
    shutil.copy(Path(os.environ["SystemRoot"]) / "System32" / "sort.exe", program)
    child = subprocess.Popen([program], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    yield program, child
    if child.poll() is None:
        child.communicate(timeout=30)


def _open_for_a_second(path: Path) -> subprocess.Popen[str]:
    code = "import sys, time; f = open(sys.argv[1], 'rb'); print('open', flush=True); time.sleep(1)"
    scanner = subprocess.Popen(
        [sys.executable, "-c", code, str(path)], stdout=subprocess.PIPE, text=True
    )
    assert scanner.stdout is not None and scanner.stdout.readline().strip() == "open"
    return scanner


def test_a_running_program_is_replaced_and_finishes_normally(running) -> None:
    from tensor_grep.io.windows_publication import remove_replaced

    program, child = running
    with pytest.raises(PermissionError):
        atomic_write_bytes_confined(program.parent, program, b"new")
    assert [p.name for p in program.parent.iterdir()] == ["tg.exe"]

    identity = atomic_write_bytes_confined(program.parent, program, b"new", running_program=True)

    info = program.lstat()
    assert (program.read_bytes(), identity) == (b"new", (info.st_dev, info.st_ino))
    other = program.with_name("tg.exe.mine.old")
    other.write_bytes(b"not ours")
    remove_replaced(program)
    assert len(list(program.parent.iterdir())) == 3, "the running file cannot be deleted yet"
    output, _ = child.communicate(b"b\r\na\r\n", timeout=30)
    assert (output.split(), child.returncode) == ([b"a", b"b"], 0)
    remove_replaced(program)
    assert {p.name for p in program.parent.iterdir()} == {"tg.exe", other.name}


def test_the_installer_replaces_a_running_launcher(running, monkeypatch) -> None:
    program, child = running
    _configure_install(monkeypatch, b"new")
    unused = program.with_name(f"tg.exe.{'0' * 32}.old")
    unused.write_bytes(b"left by an earlier update")
    metadata = cli_main.native_frontdoor_metadata_path(program)
    metadata.with_name(f"{metadata.name}.{'0' * 32}.old").write_bytes(b"left too")
    cli_main._install_release_native_frontdoor("1.2.3", program)
    assert program.read_bytes() == b"new"
    (in_use,) = program.parent.glob("*.old")
    assert in_use != unused
    child.communicate(timeout=30)
    cli_main._install_release_native_frontdoor("1.2.3", program)
    assert not list(program.parent.glob("*.old"))


def test_a_failed_installation_restores_a_running_launcher(running, monkeypatch) -> None:
    program, _child = running
    old = program.read_bytes()
    earlier = program.with_name(f"tg.exe.{'0' * 32}.old")
    earlier.write_bytes(b"perhaps the only good copy")
    _configure_install(monkeypatch, b"new")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("no metadata")

    monkeypatch.setattr(cli_main, "_write_native_frontdoor_metadata", fail)
    with pytest.raises(OSError, match="no metadata"):
        cli_main._install_release_native_frontdoor("1.2.3", program)
    assert program.read_bytes() == old
    assert earlier.exists()


def test_a_cleanup_error_does_not_fail_a_finished_installation(tmp_path, monkeypatch) -> None:
    program = tmp_path / "tg.exe"
    program.write_bytes(b"old")
    _configure_install(monkeypatch, b"new")

    def refuse(_folder: Path) -> None:
        raise PermissionError(13, "refused")

    monkeypatch.setattr(Path, "iterdir", refuse)
    cli_main._install_release_native_frontdoor("1.2.3", program)
    assert program.read_bytes() == b"new"


def test_a_program_that_was_swapped_meanwhile_is_not_replaced(running) -> None:
    from tensor_grep.io import windows_publication

    program, _child = running
    old = program.read_bytes()
    descriptor = windows_publication.open_temporary(program.with_name("new.tmp"))
    try:
        with pytest.raises(OSError, match="changed before replacement"):
            windows_publication.replace_running(descriptor, program, (0, 0))
        windows_publication.discard_open(descriptor)
    finally:
        os.close(descriptor)
    assert program.read_bytes() == old
    assert [p.name for p in program.parent.iterdir()] == ["tg.exe"]


def test_ctrl_c_right_after_the_rename_puts_the_old_program_back(running, monkeypatch) -> None:
    program, _child = running
    old = program.read_bytes()
    rename = os.rename

    def interrupted(source: Path, target: Path) -> None:
        rename(source, target)
        if Path(source) == program:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "rename", interrupted)
    with pytest.raises(KeyboardInterrupt):
        atomic_write_bytes_confined(program.parent, program, b"new", running_program=True)
    assert program.read_bytes() == old
    assert [p.name for p in program.parent.iterdir()] == ["tg.exe"]


def test_putting_the_old_program_back_waits_for_a_scanner(running, monkeypatch) -> None:
    from tensor_grep.io import windows_publication

    program, _child = running
    old = program.read_bytes()
    scanners = []

    def scanned_then_refused(*_args: object, replace: bool) -> None:
        if not replace:
            (aside,) = program.parent.glob("tg.exe.*.old")
            scanners.append(_open_for_a_second(aside))
        raise PermissionError(13, "refused")

    monkeypatch.setattr(windows_publication, "rename_open", scanned_then_refused)
    with pytest.raises(PermissionError):
        atomic_write_bytes_confined(program.parent, program, b"new", running_program=True)
    assert len(scanners) == 1
    assert program.read_bytes() == old
    scanners[0].communicate(timeout=30)


def test_a_failed_replacement_puts_the_old_program_back(running, monkeypatch) -> None:
    from tensor_grep.io import windows_publication

    program, _child = running
    old = program.read_bytes()

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(13, "refused")

    monkeypatch.setattr(windows_publication, "rename_open", refuse)
    with pytest.raises(PermissionError):
        atomic_write_bytes_confined(program.parent, program, b"new", running_program=True)
    assert program.read_bytes() == old
    assert [p.name for p in program.parent.iterdir()] == ["tg.exe"]


def test_a_scanner_that_blocks_the_rename_is_waited_for(tmp_path: Path) -> None:
    program = tmp_path / "tg.exe"
    program.write_bytes(b"old")
    scanner = _open_for_a_second(program)
    atomic_write_bytes_confined(tmp_path, program, b"new", running_program=True)
    assert program.read_bytes() == b"new"
    scanner.communicate(timeout=30)
