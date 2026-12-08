from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app
from tensor_grep.cli.navigation import lsp_hints
from tensor_grep.cli.prepare_format import PREPARE_COMPACT_MAX_BYTES, format_prepare_compact_json
from tensor_grep.cli.prepare_service import _build_prepare_payload
from tensor_grep.cli.repo_map import (
    build_symbol_blast_radius,
    build_symbol_callers,
    build_symbol_defs,
    build_symbol_refs,
)


def _forbid_subprocesses(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("lsp_hints must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _fail)
    monkeypatch.setattr(subprocess, "run", _fail)


def _mock_availability(monkeypatch: pytest.MonkeyPatch, available_languages: set[str]) -> None:
    def _fake_resolve(language: str, *, managed_root: Path | None = None) -> dict[str, Any]:
        available = language in available_languages
        return {
            "language": language,
            "available": available,
            "command": [f"/fake/{language}-lsp"] if available else None,
        }

    monkeypatch.setattr(lsp_hints, "resolve_lsp_command", _fake_resolve)


@pytest.mark.parametrize("lang", ["rust", "go", "csharp"])
def test_missing_toolchain_opt_in_hint_zero_subprocess(
    monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    _forbid_subprocesses(monkeypatch)
    monkeypatch.setattr(lsp_hints, "resolved_provider_command", lambda *_a, **_kw: None)
    hint = lsp_hints.build_missing_lsp_hint([lang, lang.upper(), "unknown-lang"])
    assert hint is not None
    assert lang in hint
    assert "tg lsp-setup --include-toolchain-providers" in hint
    assert "tg doctor --with-lsp" in hint


@pytest.mark.parametrize("lang", ["kotlin", "swift"])
def test_missing_external_sdk_hint_zero_subprocess(
    monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    _forbid_subprocesses(monkeypatch)
    monkeypatch.setattr(lsp_hints, "resolved_provider_command", lambda *_a, **_kw: None)
    monkeypatch.setattr(lsp_hints.shutil, "which", lambda *_a, **_kw: None)
    hint = lsp_hints.build_missing_lsp_hint([lang])
    assert hint is not None
    assert lang in hint
    assert "Install the language server on PATH" in hint
    assert "tg doctor --with-lsp" in hint
    assert "--include-toolchain-providers" not in hint


def test_missing_managed_language_hint_zero_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_subprocesses(monkeypatch)
    monkeypatch.setattr(lsp_hints, "resolved_provider_command", lambda *_a, **_kw: None)
    hint = lsp_hints.build_missing_lsp_hint(["python", "ts"])
    assert hint is not None
    assert "python, typescript" in hint
    assert "Run 'tg lsp-setup' or 'tg doctor --with-lsp'" in hint


def test_available_lsp_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, {"rust", "go"})
    assert lsp_hints.build_missing_lsp_hint(["rust", "go"]) is None


def test_attach_omits_hint_when_lsp_proof_is_true(monkeypatch: pytest.MonkeyPatch) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    payload: dict[str, Any] = {"lsp_proof": True, "lsp_hint": "stale"}
    lsp_hints.attach_missing_lsp_hint(payload, languages=["rust"])
    assert "lsp_hint" not in payload


def test_detect_languages_from_paths() -> None:
    langs = lsp_hints.detect_languages_from_paths([
        "src/main.rs",
        "pkg/server.go",
        "pkg/other.go",
        "README.md",
    ])
    assert langs == ["go", "rust"]


def _write_rust_fixture(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "lib.rs").write_text(
        "pub fn greet_user() -> usize {\n    42\n}\n\n"
        "pub fn run_app() -> usize {\n    greet_user()\n}\n",
        encoding="utf-8",
    )
    return tmp_path


def test_navigation_builders_attach_and_omit_lsp_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_rust_fixture(tmp_path)
    _forbid_subprocesses(monkeypatch)

    _mock_availability(monkeypatch, set())
    defs_missing = build_symbol_defs("greet_user", repo)
    refs_missing = build_symbol_refs("greet_user", repo)
    callers_missing = build_symbol_callers("greet_user", repo)
    blast_missing = build_symbol_blast_radius("greet_user", repo)
    prepare_missing = _build_prepare_payload(path=str(repo), query="greet_user", claim=False)

    for payload in (defs_missing, refs_missing, callers_missing, blast_missing, prepare_missing):
        assert "lsp_hint" in payload
        assert "rust" in payload["lsp_hint"]
        assert "--include-toolchain-providers" in payload["lsp_hint"]

    compact_json = format_prepare_compact_json(prepare_missing)
    assert len(compact_json.encode("utf-8")) <= PREPARE_COMPACT_MAX_BYTES

    _mock_availability(monkeypatch, {"rust"})
    defs_ok = build_symbol_defs("greet_user", repo)
    refs_ok = build_symbol_refs("greet_user", repo)
    callers_ok = build_symbol_callers("greet_user", repo)
    blast_ok = build_symbol_blast_radius("greet_user", repo)
    prepare_ok = _build_prepare_payload(path=str(repo), query="greet_user", claim=False)

    for payload in (defs_ok, refs_ok, callers_ok, blast_ok, prepare_ok):
        assert "lsp_hint" not in payload


def test_cli_text_and_json_rendering_for_lsp_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _write_rust_fixture(tmp_path)
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    runner = CliRunner()

    for args in (
        ["defs", str(repo), "greet_user"],
        ["refs", str(repo), "greet_user"],
        ["callers", str(repo), "greet_user"],
        ["blast-radius", str(repo), "greet_user"],
        ["prepare", str(repo), "greet_user"],
    ):
        text_res = runner.invoke(app, args)
        assert text_res.exit_code == 0, f"{args} failed: {text_res.output}"
        assert "Hint: Optional rust LSP not installed" in text_res.output

        json_res = runner.invoke(app, [*args, "--json"])
        assert json_res.exit_code == 0, f"{args} --json failed: {json_res.output}"
        parsed = json.loads(json_res.output)
        assert "lsp_hint" in parsed
        assert "Hint:" not in json_res.output
