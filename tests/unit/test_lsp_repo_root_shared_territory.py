"""A stray manifest in the home or temp folder must not turn that folder into an LSP project."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("lsprotocol.types")
pytest.importorskip("pygls.lsp.server")

from tensor_grep.cli.lsp_server import _resolve_repo_root


def _shared_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str) -> Path:
    """A private folder that is the home directory and carries a stray project marker."""
    shared = tmp_path / "shared"
    (shared / "x" / "ws").mkdir(parents=True)
    (shared / marker).write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(shared))
    monkeypatch.setenv("USERPROFILE", str(shared))
    return shared


@pytest.mark.parametrize("marker", ["Cargo.toml", "package.json", "pyproject.toml", ".git"])
def test_marker_in_shared_folder_is_not_a_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: str
) -> None:
    ws = _shared_folder(tmp_path, monkeypatch, marker) / "x" / "ws"
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")

    assert _resolve_repo_root(ws / "a.py") == ws.resolve()


def test_project_below_shared_folder_is_still_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _shared_folder(tmp_path, monkeypatch, "Cargo.toml") / "x"
    (project / "pyproject.toml").write_text("", encoding="utf-8")

    assert _resolve_repo_root(project / "ws") == project.resolve()
