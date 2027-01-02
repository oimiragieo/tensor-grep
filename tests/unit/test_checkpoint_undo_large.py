"""Undo writes only what differs, holds no handle per file, and keeps one set of copies."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import checkpoint_scope, checkpoint_store
from tensor_grep.cli.apply_rollback import roll_back_failed_apply
from tensor_grep.cli.main import app
from tests.helpers.checkpoint_creation import requires_checkpoint_creation


def _project(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    root = tmp_path / "project"
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text.encode())
    return root, checkpoint_store.create_checkpoint(str(root)).checkpoint_id


def _fail_on(monkeypatch: pytest.MonkeyPatch, name: str, before=lambda: None) -> None:
    publish = checkpoint_store.publish_restored_file

    def failing(root: Path, path: Path, *args: object, **kwargs: object) -> None:
        if path.name == name:
            before()
            raise OSError("disk full")
        publish(root, path, *args, **kwargs)

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", failing)


def _saved_folders(root: Path) -> list[Path]:
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    return sorted(p for p in saved.iterdir() if p.is_dir()) if saved.exists() else []


@requires_checkpoint_creation
def test_unchanged_files_are_not_written(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "b.txt": "b", "sub/c.txt": "c"})
    (root / "a.txt").write_bytes(b"edited")
    os.utime(root / "b.txt", ns=(2**61, 2**61))  # touched: a newer time, the same content
    before = {name: (root / name).stat() for name in ("b.txt", "sub/c.txt")}

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (result.restored_files, result.diverged_paths) == (1, ["a.txt"])
    assert (root / "a.txt").read_bytes() == b"a"
    for name, info in before.items():
        now = (root / name).stat()
        assert (now.st_ino, now.st_mtime_ns) == (info.st_ino, info.st_mtime_ns)


@requires_checkpoint_creation
def test_same_size_and_time_with_other_content_is_restored(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "saved"})
    info = (root / "a.txt").stat()
    (root / "a.txt").write_bytes(b"other")
    os.utime(root / "a.txt", ns=(info.st_atime_ns, info.st_mtime_ns))

    assert checkpoint_store.undo_checkpoint(checkpoint_id, str(root)).restored_files == 1
    assert (root / "a.txt").read_bytes() == b"saved"


@requires_checkpoint_creation
def test_a_name_that_changed_only_its_case_is_restored(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"A.txt": "a"})
    (root / "A.txt").rename(root / "a.txt")

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert [path.name for path in root.glob("*.txt")] == ["A.txt"]


def _open_descriptors() -> int:
    count = 0
    for descriptor in range(1024):
        try:
            os.fstat(descriptor)
        except OSError:
            continue
        count += 1
    return count


@requires_checkpoint_creation
def test_no_descriptor_stays_open_per_restored_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"{i:02}.txt" for i in range(30)]
    root, checkpoint_id = _project(tmp_path, dict.fromkeys(names, "saved"))
    for name in names:
        (root / name).write_bytes(b"edited")
    seen: list[int] = []
    publish = checkpoint_store.publish_restored_file

    def counting(*args: object, **kwargs: object) -> None:
        publish(*args, **kwargs)
        seen.append(_open_descriptors())

    monkeypatch.setattr(checkpoint_store, "publish_restored_file", counting)

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert len(seen) == 30 and max(seen) - seen[0] < 5


@pytest.mark.parametrize("name", ["a.txt", "new.txt"])
@requires_checkpoint_creation
def test_a_rollback_leaves_an_edit_made_in_a_restored_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "saved", "new.txt": "saved", "z.txt": "z"})
    if name == "new.txt":
        (root / name).unlink()  # the undo creates it again
    else:
        (root / name).write_bytes(b"edited")
    (root / "z.txt").write_bytes(b"edited")

    def edit_in_place() -> None:  # same number, size and time: only the content differs
        info = (root / name).stat()
        assert info.st_size == len(b"mine!")
        (root / name).write_bytes(b"mine!")
        os.utime(root / name, ns=(info.st_atime_ns, info.st_mtime_ns))

    _fail_on(monkeypatch, "z.txt", edit_in_place)

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="incomplete"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / name).read_bytes() == b"mine!"


@requires_checkpoint_creation
def test_a_failed_undo_names_its_copies_and_a_retry_adds_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "z.txt": "z"})
    (root / "a.txt").write_bytes(b"edited a")
    (root / "z.txt").write_bytes(b"edited z")
    _fail_on(monkeypatch, "z.txt")
    command = ["checkpoint", "undo", checkpoint_id, str(root)]

    first = CliRunner().invoke(app, command)
    second = CliRunner().invoke(app, command)

    [folder] = _saved_folders(root)
    marker = folder.parent / ".gitignore"
    marker.unlink()
    assert CliRunner().invoke(app, command).exit_code == 1  # reuses the folder
    assert marker.read_bytes() == b"*\n" and _saved_folders(root) == [folder]
    for result in (first, second):
        assert result.exit_code == 1 and str(folder) in result.output, result.output

    (root / "a.txt").write_bytes(b"edited again")
    third = CliRunner().invoke(app, command)

    folders = _saved_folders(root)
    assert len(folders) == 2
    assert {(f / "a.txt").read_bytes() for f in folders} == {b"edited a", b"edited again"}
    [new] = set(folders) - {folder}
    assert str(new) in third.output


@requires_checkpoint_creation
def test_a_link_beside_a_file_named_like_its_copy(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "a.txt.link": "saved"})
    (root / "a.txt").unlink()
    try:
        (root / "a.txt").symlink_to("elsewhere")
    except OSError:
        pytest.skip("symlink creation requires privilege on this platform")
    (root / "a.txt.link").write_bytes(b"edited")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.txt").read_bytes() == b"a"
    assert (root / "a.txt.link").read_bytes() == b"saved"
    copies = {path.read_bytes() for path in Path(result.saved_folder).iterdir()}
    assert copies == {b"elsewhere", b"edited"}


@pytest.mark.parametrize("other", ["a.link", "a.link/b.txt"], ids=["file", "folder"])
@requires_checkpoint_creation
def test_a_changed_link_beside_a_changed_path_named_like_its_copy(
    tmp_path: Path, other: str
) -> None:
    root = tmp_path / "project"
    (root / other).parent.mkdir(parents=True)
    (root / other).write_bytes(b"saved")
    for name in ("one", "two"):  # a link to nothing is not saved at all
        (root / name).write_bytes(name.encode())
    try:
        (root / "a").symlink_to("one")
    except OSError:
        pytest.skip("symlink creation requires privilege on this platform")
    # Only a Git checkpoint saves links.
    for arguments in (["init", "-q"], ["-c", "core.symlinks=true", "add", "--", "."]):
        subprocess.run(["git", *arguments], cwd=root, check=True, capture_output=True)
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    (root / "a").unlink()
    (root / "a").symlink_to("two")
    (root / other).write_bytes(b"edited")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert os.readlink(root / "a") == "one"
    assert (root / other).read_bytes() == b"saved"
    folder = Path(result.saved_folder)
    copies = {
        p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()
    }
    assert copies == {other: b"edited", "a.1.link": b"two"}


LONG = ["n" * 235, "é" * (235 if sys.platform == "win32" else 120)]


@pytest.mark.parametrize("name", LONG, ids=["ascii", "accented"])
@requires_checkpoint_creation
def test_a_new_file_with_a_long_name_is_removed(tmp_path: Path, name: str) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a"})
    (root / name).write_bytes(b"new")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert not (root / name).exists()
    assert (Path(result.saved_folder) / name).read_bytes() == b"new"


@pytest.mark.parametrize("name", LONG, ids=["ascii", "accented"])
@requires_checkpoint_creation
def test_a_changed_file_with_a_long_name_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    root, checkpoint_id = _project(tmp_path, {name: "saved", "z.txt": "z"})
    (root / name).write_bytes(b"edited")
    (root / "z.txt").write_bytes(b"edited")
    with monkeypatch.context() as patched:
        _fail_on(patched, "z.txt")  # the rollback writes the long name too
        with pytest.raises(OSError, match="disk full"):
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    assert (root / name).read_bytes() == b"edited"

    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / name).read_bytes() == b"saved"


def _said(exc: BaseException) -> str:
    return " ".join([str(exc), *getattr(exc, "__notes__", ())])


@requires_checkpoint_creation
def test_a_saved_copy_shares_no_file_with_a_project_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "z.txt": "z"})
    (root / "a.txt").write_bytes(b"edited a")
    (root / "z.txt").write_bytes(b"edited z")
    with monkeypatch.context() as patched:
        _fail_on(patched, "z.txt")
        with pytest.raises(OSError, match="disk full"):
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
        [first] = _saved_folders(root)
        (root / "a.txt").write_bytes(b"edited again")
        with pytest.raises(OSError, match="disk full"):
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    [second] = set(_saved_folders(root)) - {first}
    os.replace(second / "z.txt", root / "z.txt")
    with (root / "z.txt").open("ab") as handle:
        handle.write(b" and more")

    assert (first / "z.txt").read_bytes() == b"edited z"
    checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
    assert (root / "z.txt").read_bytes() == b"z"


@requires_checkpoint_creation
def test_a_hard_link_to_a_project_file_is_no_copy(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "b.txt": "same"})
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    planted = saved / "99999999999999-ffff"
    checkpoint_scope._private_folder(saved)
    checkpoint_scope._private_folder(planted)
    (root / "a.txt").write_bytes(b"same")
    os.link(root / "b.txt", planted / "a.txt")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert Path(result.saved_folder) != planted
    assert (Path(result.saved_folder) / "a.txt").stat().st_nlink == 1


@requires_checkpoint_creation
def test_a_folder_that_others_can_reach_is_not_reused_as_it_is(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a"})
    saved = root / ".tensor-grep" / "checkpoints" / "saved"
    checkpoint_scope._private_folder(saved)
    planted = saved / "99999999999999-ffff"
    # Made outside, so it has the usual access and not what saved/ passes on.
    lax = tmp_path / "lax"
    lax.mkdir()
    lax.chmod(0o755)
    (lax / "a.txt").write_bytes(b"edited")
    lax.rename(planted)
    (root / "a.txt").write_bytes(b"edited")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    if sys.platform == "win32":
        assert Path(result.saved_folder) != planted
    else:
        assert stat.S_IMODE(Path(result.saved_folder).stat().st_mode) == 0o700


@pytest.mark.skipif(sys.platform == "win32", reason="Windows asks the access list")
def test_a_folder_of_another_user_is_not_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "getuid", lambda: tmp_path.stat().st_uid + 1)

    assert not checkpoint_scope._is_private(tmp_path)


@requires_checkpoint_creation
def test_a_changed_mode_alone_is_restored(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "a.txt").write_bytes(b"a")
    (root / "a.txt").chmod(0o444)
    checkpoint_id = checkpoint_store.create_checkpoint(str(root)).checkpoint_id
    (root / "a.txt").chmod(0o644)

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert result.restored_files == 1
    assert not (root / "a.txt").stat().st_mode & stat.S_IWUSR


def _swap_for_a_link(root: Path) -> None:
    """``sub`` becomes a link to a folder of the project that holds the same content."""
    (root / "sub").rename(root / "moved")
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(root / "moved"), str(root / "sub"))
    else:
        (root / "sub").symlink_to(root / "moved", target_is_directory=True)


@requires_checkpoint_creation
def test_a_folder_that_became_a_link_refuses_even_when_nothing_differs(tmp_path: Path) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "sub/c.txt": "c"})
    (root / "a.txt").write_bytes(b"edited")
    _swap_for_a_link(root)

    with pytest.raises(checkpoint_store.CheckpointUndoUnsafeError, match="'sub' is now"):
        checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    assert (root / "a.txt").read_bytes() == b"edited"


@pytest.mark.parametrize("mapping", [True, False], ids=["policy", "failed-apply"])
@requires_checkpoint_creation
def test_a_rollback_ignores_a_link_elsewhere(tmp_path: Path, mapping: bool) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "sub/c.txt": "c"})
    (root / "a.txt").write_bytes(b"edited")
    _swap_for_a_link(root)
    ours = {os.path.normcase(str(root.resolve() / "a.txt")): hashlib.sha256(b"edited").digest()}

    checkpoint_store.undo_checkpoint(
        checkpoint_id, str(root), only_rewritten=ours if mapping else True
    )

    assert (root / "a.txt").read_bytes() == b"a"


@pytest.mark.parametrize("ending", ["success", "failure", "incomplete"])
@requires_checkpoint_creation
def test_a_staging_folder_that_stays_does_not_hide_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    root, checkpoint_id = _project(tmp_path, {"held.txt": "saved", "z.txt": "z"})
    (root / "held.txt").write_bytes(b"edited")
    (root / "z.txt").write_bytes(b"edited")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    unlink = os.unlink

    def held(path: str, *args: object, **kwargs: object) -> None:
        if os.path.basename(path) == "held.txt":  # what another program holds open
            raise OSError(errno.EBUSY, "in use")
        unlink(path, *args, **kwargs)

    if ending != "success":
        edit = (
            (lambda: (root / "held.txt").write_bytes(b"mine!")) if ending == "incomplete" else None
        )
        _fail_on(monkeypatch, "z.txt", edit or (lambda: None))
    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", held)
        if ending == "success":
            result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))
            assert result.restored_files == 2 and result.saved_folder
            return
        with pytest.raises(OSError if ending == "failure" else RuntimeError) as caught:
            checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    [folder] = _saved_folders(root)
    assert str(folder) in _said(caught.value)
    assert ("disk full" if ending == "failure" else "incomplete") in str(caught.value)


@pytest.mark.parametrize("ending", ["failure", "incomplete"])
@requires_checkpoint_creation
def test_a_failed_rollback_names_the_copies_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    root, checkpoint_id = _project(tmp_path, {"a.txt": "a", "z.txt": "z"})
    (root / "a.txt").write_bytes(b"edited")
    (root / "z.txt").write_bytes(b"edited")
    mine = (root / "a.txt").write_bytes
    _fail_on(
        monkeypatch, "z.txt", (lambda: mine(b"mine!")) if ending == "incomplete" else lambda: None
    )
    payload = {"error": {"message": "apply failed."}}

    roll_back_failed_apply(payload, {"checkpoint_id": checkpoint_id}, str(root), set())

    [folder] = _saved_folders(root)
    assert str(folder) in payload["error"]["message"]


@pytest.mark.parametrize("name", ["n" * 252])
@requires_checkpoint_creation
def test_a_cut_link_copy_name_is_reported(tmp_path: Path, name: str) -> None:
    root, checkpoint_id = _project(tmp_path, {name: "saved"})
    (root / name).unlink()
    try:
        (root / name).symlink_to("elsewhere")
    except OSError:
        pytest.skip("symlink creation requires privilege on this platform")

    result = checkpoint_store.undo_checkpoint(checkpoint_id, str(root))

    [copy] = [path.name for path in Path(result.saved_folder).iterdir()]
    assert result.saved_files == [f"{name} (kept as {copy})"]
