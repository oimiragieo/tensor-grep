"""The checkout's pyproject version is read in one place; each caller keeps its own placeholder."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tensor_grep.cli import (
    bootstrap,
    evidence_receipt,
    output_envelope,
    runtime_paths,
    version_info,
)

_CALLERS: list[tuple[Callable[[], str], str]] = [
    (bootstrap._read_project_version_fallback, "0.0.0-unavailable"),
    (evidence_receipt._read_project_version_fallback, "0.0.0-unavailable"),
    (output_envelope._read_project_version_fallback, "0.0.0-unavailable"),
    (runtime_paths._read_project_version_fallback, "0.0.0"),
]


@pytest.mark.parametrize(("caller", "placeholder"), _CALLERS)
def test_callers_share_the_lookup_and_keep_their_placeholder(
    caller: Callable[[], str], placeholder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(version_info, "read_project_version", lambda: "9.8.7")
    assert caller() == "9.8.7"
    monkeypatch.setattr(version_info, "read_project_version", lambda: None)
    assert caller() == placeholder


def test_the_shared_lookup_reads_this_checkout() -> None:
    assert version_info.read_project_version() == bootstrap._read_project_version_fallback()
    assert version_info.read_project_version() != "0.0.0"


@pytest.mark.parametrize(
    "pyproject",
    ["[project]\nversion = 1.2.3\n", '[project]\nname = "tensor-grep"\n'],
    ids=["malformed-version-line", "no-version-line"],
)
def test_the_shared_lookup_returns_none_without_a_readable_version(
    pyproject: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    module = tmp_path / "src" / "tensor_grep" / "cli" / "version_info.py"
    monkeypatch.setattr(version_info, "__file__", str(module))
    assert version_info.read_project_version() is None
