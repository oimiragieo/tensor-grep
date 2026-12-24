"""The home and temp folders are shared: a stray marker there must not define an LSP project.

Every "shared folder" here is a throwaway directory named through HOME or ``tempfile.tempdir``,
and the walk stops there, so no test depends on what the real home or temp folder holds.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from lsprotocol.types import (
    DidOpenTextDocumentParams,
    Position,
    PrepareRenameParams,
    ReferenceContext,
    ReferenceParams,
    RenameParams,
    TextDocumentIdentifier,
    TextDocumentItem,
)
from pygls.exceptions import JsonRpcException

from tensor_grep.cli import session_root
from tensor_grep.cli.lsp_server import (
    TensorGrepLSPServer,
    _resolve_repo_root,
    did_open,
    prepare_rename,
    references,
    rename,
)

KINDS = ["home", "temp"]


def _make_shared(folder: Path, kind: str, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    if kind == "home":
        monkeypatch.setenv("HOME", str(folder))
        monkeypatch.setenv("USERPROFILE", str(folder))
    else:
        monkeypatch.setattr(tempfile, "tempdir", str(folder))
        for name in ("TMPDIR", "TEMP", "TMP"):
            monkeypatch.setenv(name, str(folder))
    return folder


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("marker", ["Cargo.toml", "package.json", "pyproject.toml", ".git"])
def test_marker_in_shared_folder_is_not_a_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, marker: str
) -> None:
    shared = _make_shared(tmp_path / "shared", kind, monkeypatch)
    _write(shared / marker)
    source = _write(shared / "x" / "ws" / "a.py")

    assert _resolve_repo_root(source) == source.parent.resolve()


@pytest.mark.parametrize("kind", KINDS)
def test_search_stops_at_the_shared_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    _write(tmp_path / "Cargo.toml")  # a stray marker ABOVE the shared folder
    shared = _make_shared(tmp_path / "shared", kind, monkeypatch)
    source = _write(shared / "x" / "a.py")

    assert _resolve_repo_root(source) == source.parent.resolve()


def test_project_below_shared_folder_is_still_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    _write(shared / "Cargo.toml")
    _write(shared / "x" / "pyproject.toml")

    assert _resolve_repo_root(_write(shared / "x" / "ws" / "a.py")) == (shared / "x").resolve()


def _project_in_shared_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, *, opened: bool
) -> tuple[TensorGrepLSPServer, str, Path, list[str]]:
    """A project whose root IS the shared folder, with a definition and an importer."""
    shared = _make_shared(tmp_path / "shared", kind, monkeypatch)
    _write(shared / "pyproject.toml", "[project]\nname='demo'\n")
    source = _write(shared / "pkg" / "mod.py", "def old():\n    return 1\n")
    _write(shared / "main.py", "from pkg.mod import old\n\nold()\n")
    ls = TensorGrepLSPServer("test", "v0")
    warnings: list[str] = []
    monkeypatch.setattr(ls, "window_show_message", lambda params: warnings.append(params.message))
    if opened:
        ls.workspace_root_uris = [shared.as_uri()]
    uri = source.as_uri()
    item = TextDocumentItem(
        uri=uri, language_id="python", version=1, text=source.read_text(encoding="utf-8")
    )
    did_open(ls, DidOpenTextDocumentParams(text_document=item))
    return ls, uri, shared, warnings


def _rename(ls: TensorGrepLSPServer, uri: str):
    return rename(
        ls,
        RenameParams(
            text_document=TextDocumentIdentifier(uri=uri),
            position=Position(line=0, character=5),
            new_name="fresh",
        ),
    )


@pytest.mark.parametrize("kind", KINDS)
def test_rename_is_refused_not_partial_when_the_shared_marker_was_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ls, uri, shared, _ = _project_in_shared_folder(tmp_path, monkeypatch, kind, opened=False)

    with pytest.raises(JsonRpcException, match="rename refused") as refused:
        _rename(ls, uri)
    assert str(shared.resolve()) in refused.value.message

    with pytest.raises(JsonRpcException, match="rename refused"):
        prepare_rename(
            ls,
            PrepareRenameParams(
                text_document=TextDocumentIdentifier(uri=uri),
                position=Position(line=0, character=5),
            ),
        )


@pytest.mark.parametrize("kind", KINDS)
def test_opened_shared_folder_is_the_root_and_rename_covers_importers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ls, uri, _, warnings = _project_in_shared_folder(tmp_path, monkeypatch, kind, opened=True)

    edit = _rename(ls, uri)

    assert edit is not None
    edited = {change.text_document.uri.rsplit("/", 1)[-1] for change in edit.document_changes}
    assert edited == {"mod.py", "main.py"}
    assert warnings == []


def test_partial_references_are_announced_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ls, uri, shared, warnings = _project_in_shared_folder(
        tmp_path, monkeypatch, "home", opened=False
    )
    params = ReferenceParams(
        text_document=TextDocumentIdentifier(uri=uri),
        position=Position(line=0, character=5),
        context=ReferenceContext(include_declaration=True),
    )

    found = references(ls, params)
    references(ls, params)

    assert not any(location.uri.endswith("main.py") for location in found)
    assert len(warnings) == 1 and str(shared.resolve()) in warnings[0]


@pytest.mark.parametrize("named", [False, True])
def test_current_folder_fallback_is_not_shared_territory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """With no writable temp folder, ``tempfile.gettempdir()`` answers with the current folder."""
    monkeypatch.chdir(tmp_path)
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.delenv(name, raising=False)
    if named:
        monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", os.getcwd())

    assert (tmp_path.resolve() in session_root._shared_territory_roots()) is named


def _server(*opened: Path) -> TensorGrepLSPServer:
    ls = TensorGrepLSPServer("test", "v0")
    ls.workspace_root_uris = [folder.as_uri() for folder in opened]
    return ls


def test_opened_folder_without_a_marker_is_the_root_and_rename_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    _write(shared / "package.json")  # the common stray marker
    project = shared / "work" / "demo"
    source = _write(project / "pkg" / "mod.py", "def old():\n    return 1\n")
    _write(project / "main.py", "from pkg.mod import old\n\nold()\n")
    ls = _server(project)

    assert _resolve_repo_root(source, ls) == project.resolve()
    edit = _rename(ls, source.as_uri())
    assert edit is not None
    edited = {change.text_document.uri.rsplit("/", 1)[-1] for change in edit.document_changes}
    assert edited == {"mod.py", "main.py"}


def test_deepest_opened_folder_wins_and_a_nearer_marker_beats_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    _write(shared / "package.json")
    inner = shared / "outer" / "inner"
    source = _write(inner / "lib" / "a.py")
    ls = _server(shared, shared / "outer", inner)

    assert _resolve_repo_root(source, ls) == inner.resolve()

    _write(inner / "lib" / "pyproject.toml")
    assert _resolve_repo_root(source, ls) == (inner / "lib").resolve()


def test_marker_above_an_opened_subfolder_still_defines_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_shared(tmp_path / "shared", "home", monkeypatch)
    _write(tmp_path / "repo" / "pyproject.toml")
    source = _write(tmp_path / "repo" / "src" / "a.py")

    assert _resolve_repo_root(source, _server(source.parent)) == (tmp_path / "repo").resolve()


@pytest.mark.parametrize("opened", [False, True])
def test_file_outside_every_opened_folder_is_told_to_open_its_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened: bool
) -> None:
    """``opened=False`` is a single-file client that sends no folder at all."""
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    _write(shared / "package.json")
    source = _write(shared / "scripts" / "lib" / "a.py", "def old():\n    return 1\n")
    other = shared / "elsewhere"
    other.mkdir()
    ls = _server(other) if opened else _server()

    with pytest.raises(JsonRpcException, match="open your project folder"):
        _rename(ls, source.as_uri())
