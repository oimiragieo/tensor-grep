"""macOS ships /tmp, /var and /etc as root-owned links into /private.

The no-follow walks must accept those three and keep refusing every link a normal user can make.
Linux is the control: the same operations work there before and after the macOS fix.
"""

from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from tensor_grep.backends.cpu_backend import _verify_no_link_ancestry
from tensor_grep.cli.ast_taint import _validate_confined_file
from tensor_grep.cli.checkpoint_store import create_checkpoint, undo_checkpoint
from tensor_grep.cli.codemap_pinned import PinnedDirectory
from tensor_grep.cli.git_exclude_hygiene import _has_reparse_in_path
from tensor_grep.io import confined

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX system links")


@pytest.fixture
def short_root() -> Iterator[Path]:
    # Deliberately unresolved: on macOS this is /tmp/..., which passes through a system link.
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        yield Path(name)


@pytest.mark.parametrize(
    ("path", "expanded"),
    [
        ("/tmp/x", "/private/tmp/x"),
        ("/var", "/private/var"),
        ("/etc/hosts", "/private/etc/hosts"),
        ("/tmpx/a", "/tmpx/a"),
        ("/usr/tmp", "/usr/tmp"),
        ("/private/tmp/x", "/private/tmp/x"),
        ("tmp/x", "tmp/x"),
    ],
)
def test_only_the_three_system_links_are_expanded_and_only_on_macos(
    path: str, expanded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert confined.expand_system_link(Path(path)) == Path(path)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert confined.expand_system_link(Path(path)) == Path(expanded)


def test_confined_reads_work_below_a_system_link(short_root: Path) -> None:
    (short_root / "d").mkdir()
    (short_root / "d" / "f").write_bytes(b"ok")
    assert confined.read_confined(short_root, short_root / "d" / "f", 10) == b"ok"
    # The trusted root can be "/" itself, which puts the system link below the root.
    assert confined.read_confined(Path("/"), short_root / "d" / "f", 10) == b"ok"
    confined.validate_confined_path(Path("/"), short_root / "d" / "f")
    confined.validate_confined_path(Path("/"), short_root / "d" / "new", allow_missing=True)


def test_output_directory_pin_works_below_a_system_link(short_root: Path) -> None:
    with PinnedDirectory(short_root) as pin:
        assert pin.unchanged()


def test_link_checks_accept_a_system_link(short_root: Path) -> None:
    (short_root / "f.py").write_text("x = 1\n", encoding="utf-8")
    _verify_no_link_ancestry(short_root)
    assert _validate_confined_file(short_root / "f.py")[1] == b"x = 1\n"
    assert _validate_confined_file("f.py", root_dir=short_root)[1] == b"x = 1\n"
    assert not _has_reparse_in_path(short_root)


def test_checkpoint_round_trip_below_a_system_link(short_root: Path) -> None:
    target = short_root / "f.txt"
    target.write_text("before", encoding="utf-8")
    created = create_checkpoint(str(short_root))
    target.write_text("after", encoding="utf-8")
    undo_checkpoint(created.checkpoint_id, str(short_root))
    assert target.read_text(encoding="utf-8") == "before"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS spellings")
def test_a_root_and_a_file_may_use_different_spellings(short_root: Path) -> None:
    (short_root / "f.py").write_bytes(b"ok")
    private = Path("/private", *short_root.parts[1:])
    for root, other in ((short_root, private), (private, short_root)):
        assert confined.read_confined(root, other / "f.py", 10) == b"ok"
        assert _validate_confined_file(other / "f.py", root_dir=root)[1] == b"ok"


def test_a_link_made_by_a_user_is_still_refused(short_root: Path) -> None:
    real = short_root / "real"
    real.mkdir()
    (real / "f.py").write_text("x = 1\n", encoding="utf-8")
    # The name "tmp" shows that only the fixed top-level links are trusted, not their names.
    for name in ("link", "tmp"):
        link = short_root / name
        os.symlink(real, link)
        with pytest.raises(OSError):
            confined.read_confined(short_root, link / "f.py", 10)
        with pytest.raises(OSError):
            PinnedDirectory(link).__enter__()
        with pytest.raises(ValueError):
            _validate_confined_file(link / "f.py")
        with pytest.raises(Exception, match="symbolic link"):
            _verify_no_link_ancestry(link)
        assert _has_reparse_in_path(link)
