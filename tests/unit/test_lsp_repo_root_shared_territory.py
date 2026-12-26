"""The home and temp folders are shared: a stray marker there must not define an LSP project.

Every "shared folder" here is a throwaway directory named through HOME or ``tempfile.tempdir``.
The walk for a root stops there, but an unmarked shared folder is also searched ABOVE for a skipped
marker, which can reach the real home. A test that expects nothing skipped from an unmarked one
must hide the folders above ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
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

from tensor_grep.cli import lsp_repo_root, session_root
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


def test_widest_opened_folder_wins_and_a_nearer_marker_beats_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    _write(shared / "package.json")
    inner = shared / "outer" / "inner"
    source = _write(inner / "lib" / "a.py")
    ls = _server(shared, shared / "outer", inner)

    assert _resolve_repo_root(source, ls) == shared.resolve()
    assert _resolve_repo_root(source, _server(shared / "outer", inner)) == inner.parent.resolve()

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


def _two_packages(base: Path) -> Path:
    """``bin/a.py`` defines ``helper`` and ``lib2/b.py`` imports it; returns ``bin/a.py``."""
    _write(base / "lib2" / "b.py", "from bin.a import helper\n\nhelper()\n")
    return _write(base / "bin" / "a.py", "def helper():\n    return 1\n")


BOTH = {"a.py", "b.py"}


@pytest.mark.parametrize(
    "marker, base, opened, edited, warned",
    [
        pytest.param(".git", ".", ["bin"], None, False, id="git-home-subfolder-open"),
        pytest.param(".git", ".", [".", "bin"], BOTH, False, id="git-home-and-subfolder-open"),
        pytest.param(None, "work", ["work", "work/bin"], BOTH, False, id="widest-of-two-open"),
        pytest.param(".git", ".", ["bin", "lib2"], None, False, id="git-home-two-subfolders-open"),
        pytest.param("pyproject.toml", ".", ["bin"], {"a.py"}, True, id="manifest-home-bin-open"),
    ],
)
def test_review_table(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker: str | None,
    base: str,
    opened: list[str],
    edited: set[str] | None,
    warned: bool,
) -> None:
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    if marker is None:  # the search above this home must not see a stray file in the real one
        marked = lsp_repo_root._marked
        monkeypatch.setattr(
            lsp_repo_root, "_marked", lambda f: f.is_relative_to(tmp_path) and marked(f)
        )
    if marker == ".git":
        (shared / ".git").mkdir()
    elif marker:
        _write(shared / marker)
    source = _two_packages(shared / base)
    ls = _server(*[shared / folder for folder in opened])
    warnings: list[str] = []
    monkeypatch.setattr(ls, "window_show_message", lambda params: warnings.append(params.message))

    if edited is None:
        with pytest.raises(JsonRpcException, match="rename refused") as refused:
            _rename(ls, source.as_uri())
        assert "add a project marker" in refused.value.message
        assert f"open {shared.resolve()} as the workspace" in refused.value.message
        return
    edit = _rename(ls, source.as_uri())
    assert edit is not None
    assert {c.text_document.uri.rsplit("/", 1)[-1] for c in edit.document_changes} == edited
    assert len(warnings) == int(warned)


@pytest.mark.parametrize("marker", [".git", "pyproject.toml"])
def test_temp_folder_inside_a_project_is_a_skipped_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True) if marker == ".git" else _write(repo / marker)
    temp = _make_shared(repo / "tmp", "temp", monkeypatch)
    source = _two_packages(temp / "scratch")

    assert _resolve_repo_root(source) == source.parent.resolve()
    with pytest.raises(JsonRpcException, match="rename refused") as refused:
        _rename(_server(), source.as_uri())
    assert str(repo.resolve()) in refused.value.message
    assert _resolve_repo_root(source, _server(repo)) == repo.resolve()


class _Client:
    """The real server in a child process, spoken to in framed JSON-RPC over stdio."""

    def __init__(self, home: Path) -> None:
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "tensor_grep.cli.lsp_server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            cwd=home.parent,
            env=env,
        )
        self.replies: queue.Queue[dict] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.ids = 0

    def _read(self) -> None:
        stream = self.process.stdout
        assert stream is not None
        while True:
            headers = b""
            while not headers.endswith(b"\r\n\r\n"):
                byte = stream.read(1)
                if not byte:
                    return
                headers += byte
            length = int(headers.split(b"Content-Length:")[1].split(b"\r\n")[0])
            self.replies.put(json.loads(stream.read(length)))

    def send(self, method: str, params: dict, *, request: bool = False) -> dict:
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request:
            self.ids += 1
            message["id"] = self.ids
        body = json.dumps(message).encode()
        assert self.process.stdin is not None
        self.process.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.process.stdin.flush()
        while request:
            reply = self.replies.get(timeout=600)  # a loaded runner starts slowly
            if reply.get("id") == self.ids and "method" not in reply:
                return reply
        return {}


def test_folder_closed_during_the_session_no_longer_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = _make_shared(tmp_path / "shared", "home", monkeypatch)
    (shared / ".git").mkdir()
    source = _two_packages(shared)

    def folder(path: Path) -> dict:
        return {"uri": path.as_uri(), "name": path.name}

    rename_params = {
        "textDocument": {"uri": source.as_uri()},
        "position": {"line": 0, "character": 5},
        "newName": "fresh",
    }
    client = _Client(shared)
    try:
        client.send(
            "initialize",
            {
                "capabilities": {"workspace": {"workspaceFolders": True}},
                "rootUri": shared.as_uri(),
                "workspaceFolders": [folder(shared), folder(shared / "bin")],
            },
            request=True,
        )
        client.send("initialized", {})
        assert "result" in client.send("textDocument/rename", rename_params, request=True)

        client.send(
            "workspace/didChangeWorkspaceFolders",
            {"event": {"added": [], "removed": [folder(shared)]}},
        )
        reply = client.send("textDocument/rename", rename_params, request=True)

        assert "rename refused" in reply.get("error", {}).get("message", ""), reply
    finally:
        # EOF ends the server itself; kill() alone only reaches a venv launcher on Windows.
        assert client.process.stdin is not None
        client.process.stdin.close()
        try:
            client.process.wait(timeout=600)
        finally:
            client.process.kill()


def test_git_above_a_temp_folder_with_a_stray_manifest_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    temp = _make_shared(repo / "tmp", "temp", monkeypatch)
    _write(temp / "package.json")
    source = _two_packages(temp / "scratch")
    ls = _server(source.parent)
    monkeypatch.setattr(ls, "window_show_message", lambda _params: None)

    with pytest.raises(JsonRpcException, match="rename refused") as refused:
        _rename(ls, source.as_uri())
    assert str(repo.resolve()) in refused.value.message
