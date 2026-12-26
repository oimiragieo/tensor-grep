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
    monkeypatch.setattr(lsp_hints.sys, "platform", "linux")
    monkeypatch.setattr(lsp_hints, "resolved_provider_command", lambda *_a, **_kw: None)
    monkeypatch.setenv("PATH", "")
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
    small_compact = format_prepare_compact_json({
        "prepare_version": 1,
        "lsp_hint": prepare_missing["lsp_hint"],
    })
    assert "lsp_hint" in json.loads(small_compact)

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


def test_real_resolver_all_13_languages_spawns_zero_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from tensor_grep.cli.lsp_provider_setup import supported_lsp_languages

    _forbid_subprocesses(monkeypatch)
    empty_root = tmp_path / "empty_managed"
    empty_root.mkdir()
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo"))
    monkeypatch.setenv("GOPATH", str(tmp_path / "go"))
    monkeypatch.setenv("TG_MANAGED_LSP_ROOT", str(empty_root))
    monkeypatch.setattr(shutil, "which", lambda *_args, **_kwargs: None)
    # A Mac with Xcode has sourcekit-lsp at a fixed path that no environment variable hides.
    monkeypatch.setattr(lsp_hints, "_DARWIN_SWIFT_PATHS", ())

    supported = supported_lsp_languages()
    assert len(supported) == 13
    for lang in supported:
        resolved = lsp_hints.resolve_lsp_command(lang, managed_root=empty_root)
        assert resolved["language"] == lang
        assert resolved["available"] is False


def test_macos_swift_with_xcrun_is_indeterminate_not_false_positive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _forbid_subprocesses(monkeypatch)
    xcrun = tmp_path / "bin" / "xcrun"  # the name looked up once the platform reads darwin
    xcrun.parent.mkdir()
    xcrun.write_bytes(b"not a program")
    xcrun.chmod(0o755)
    monkeypatch.setenv("PATH", str(xcrun.parent))
    monkeypatch.setattr(lsp_hints.sys, "platform", "darwin")
    monkeypatch.setattr(lsp_hints, "_DARWIN_SWIFT_PATHS", ())

    resolved = lsp_hints.resolve_lsp_command("swift", workspace_root=tmp_path / "repo")
    assert resolved["available"] is False
    assert resolved.get("indeterminate") is True
    assert lsp_hints.build_missing_lsp_hint(["swift"]) is None


@pytest.mark.parametrize(
    "exc_cls",
    [OSError, RuntimeError, ValueError, RecursionError],
)
def test_provider_lookup_errors_fail_soft_without_breaking_navigation(
    monkeypatch: pytest.MonkeyPatch, exc_cls: type[Exception]
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise exc_cls("inaccessible managed root")

    monkeypatch.setattr(lsp_hints, "resolved_provider_command", _boom)
    payload: dict[str, object] = {"definitions": [{"name": "foo"}]}
    lsp_hints.attach_missing_lsp_hint(payload, languages=["rust"])
    assert "lsp_hint" not in payload
    assert payload["definitions"] == [{"name": "foo"}]


def test_mixed_language_hint_names_both_remediations(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_availability(monkeypatch, set())
    rust_kotlin = lsp_hints.build_missing_lsp_hint(["rust", "kotlin"])
    assert rust_kotlin is not None
    assert "run 'tg lsp-setup --include-toolchain-providers' for rust" in rust_kotlin
    assert "install the language server on PATH for kotlin" in rust_kotlin
    assert "tg doctor --with-lsp" in rust_kotlin

    py_kotlin = lsp_hints.build_missing_lsp_hint(["python", "kotlin"])
    assert py_kotlin is not None
    assert "run 'tg lsp-setup' for python" in py_kotlin
    assert "install the language server on PATH for kotlin" in py_kotlin

    cpp_only = lsp_hints.build_missing_lsp_hint(["cpp"])
    assert cpp_only is not None
    assert "Install the language server on PATH" in cpp_only


def test_compact_symbol_output_preserves_lsp_hint_on_normal_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli.symbol_compact import trim_symbol_compact_payload

    repo = _write_rust_fixture(tmp_path)
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())

    defs_payload = build_symbol_defs("greet_user", repo)
    trimmed = trim_symbol_compact_payload(defs_payload, result_key="definitions")
    assert "lsp_hint" in trimmed
    assert len(json.dumps(trimmed, separators=(",", ":")).encode("utf-8")) <= 4000


@pytest.mark.parametrize("lang", ["kotlin", "swift", "lua"])
def test_non_parser_backed_languages_disclose_text_regex_fallback(
    monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    hint = lsp_hints.build_missing_lsp_hint([lang])
    assert hint is not None
    assert "(using text/regex fallback)" in hint
    assert "tree-sitter fallback" not in hint


@pytest.mark.parametrize("lang", ["go", "rust", "python"])
def test_parser_backed_languages_still_disclose_tree_sitter_fallback(
    monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    hint = lsp_hints.build_missing_lsp_hint([lang])
    assert hint is not None
    assert "(using tree-sitter fallback)" in hint


def test_mixed_parser_and_non_parser_languages_disclose_mixed_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    hint = lsp_hints.build_missing_lsp_hint(["go", "kotlin"])
    assert hint is not None
    assert "(using tree-sitter/text fallback)" in hint


def test_resolution_gaps_with_no_registered_extractor_forces_text_regex_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    gaps = [
        {
            "language": "python",
            "reason": "no registered language extractor for this file suffix",
        }
    ]
    hint = lsp_hints.build_missing_lsp_hint(["python"], resolution_gaps=gaps)
    assert hint is not None
    assert "(using text/regex fallback)" in hint
    assert "tree-sitter fallback" not in hint

    payload: dict[str, Any] = {"resolution_gaps": gaps}
    lsp_hints.attach_missing_lsp_hint(payload, languages=["python"])
    assert "(using text/regex fallback)" in payload["lsp_hint"]
    assert "tree-sitter fallback" not in payload["lsp_hint"]

    mixed_payload: dict[str, Any] = {"resolution_gaps": gaps}
    lsp_hints.attach_missing_lsp_hint(mixed_payload, languages=["python", "go"])
    assert "(using tree-sitter/text fallback)" in mixed_payload["lsp_hint"]


def test_rust_broken_proxy_alongside_go_keeps_rustup_remediation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)

    def _fake_resolve(
        language: str,
        *,
        managed_root: Path | None = None,
        workspace_root: Path | None = None,
    ) -> dict[str, Any]:
        if language == "rust":
            return {
                "language": "rust",
                "available": False,
                "command": None,
                "command_source": "rustup_proxy_missing_component",
                "remediation": "Run 'rustup component add rust-analyzer'",
            }
        return {"language": language, "available": False, "command": None}

    monkeypatch.setattr(lsp_hints, "resolve_lsp_command", _fake_resolve)

    rust_go = lsp_hints.build_missing_lsp_hint(["rust", "go"])
    assert rust_go is not None
    assert "rustup component add rust-analyzer" in rust_go
    assert "tg lsp-setup --include-toolchain-providers" in rust_go
    assert "(rustup proxy lacks 'rust-analyzer' component; using tree-sitter fallback)" in rust_go

    rust_go_kotlin = lsp_hints.build_missing_lsp_hint(["rust", "go", "kotlin"])
    assert rust_go_kotlin is not None
    assert "rustup component add rust-analyzer" in rust_go_kotlin
    assert "tg lsp-setup --include-toolchain-providers" in rust_go_kotlin
    assert "(using tree-sitter/text fallback)" in rust_go_kotlin


def test_defs_no_match_attaches_lsp_hint_after_resolution_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    (tmp_path / "main.py").write_text("def real_fn():\n    return 1\n", encoding="utf-8")

    # Force a no-registered-extractor resolution gap for python so the hint reflects
    # resolution_gaps even on the defs no_match branch.
    from tensor_grep.cli import repo_map as _rm

    monkeypatch.setattr(
        _rm,
        "_language_coverage_gaps_for_universe",
        lambda *_a, **_kw: [
            {
                "language": "python",
                "reason": "no registered language extractor for this file suffix",
                "files_affected": 1,
                "remediation": "fallback",
                "affects_completeness": "never",
            }
        ],
    )
    defs_payload = build_symbol_defs("nonexistent_symbol", tmp_path)
    assert defs_payload["no_match"] is True
    assert "lsp_hint" in defs_payload
    assert "(using text/regex fallback)" in defs_payload["lsp_hint"]


def test_refs_polyglot_go_definition_with_rust_caller_includes_both_languages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    (tmp_path / "main.go").write_text(
        "package main\n\nfunc calcMix(x int) int {\n\treturn x + 1\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.rs").write_text(
        "pub fn run() -> i32 {\n    calcMix(41)\n}\n",
        encoding="utf-8",
    )

    payload = build_symbol_refs("calcMix", tmp_path)
    assert payload["definitions"]
    assert any(str(ref.get("file", "")).endswith("caller.rs") for ref in payload["references"])
    assert "lsp_hint" in payload
    hint = payload["lsp_hint"]
    assert "go" in hint
    assert "rust" in hint
    assert "tree-sitter fallback" in hint


def test_attach_missing_lsp_hint_merges_go_definition_and_kotlin_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    payload: dict[str, Any] = {
        "definitions": [{"name": "calcMix", "file": "main.go", "line": 3}],
        "references": [{"name": "calcMix", "file": "Main.kt", "line": 2}],
        "resolution_gaps": [
            {
                "language": "kotlin",
                "reason": "no registered language extractor for this file suffix",
            }
        ],
    }

    lsp_hints.attach_missing_lsp_hint(payload, languages=["go"])
    assert "lsp_hint" in payload
    hint = payload["lsp_hint"]
    assert "go" in hint
    assert "kotlin" in hint
    assert "tree-sitter/text fallback" in hint


def test_refs_unrelated_kotlin_file_does_not_trigger_false_positive_lsp_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, {"python"})
    (tmp_path / "app.py").write_text(
        "def invoice_total(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from app import invoice_total\n\nresult = invoice_total(1, 2)\n",
        encoding="utf-8",
    )
    (tmp_path / "Unrelated.kt").write_text(
        "fun unrelatedHelper(): Int = 7\n",
        encoding="utf-8",
    )

    payload = build_symbol_refs("invoice_total", tmp_path)
    assert payload["definitions"]
    assert payload["references"]
    assert any(gap.get("language") == "kotlin" for gap in payload.get("resolution_gaps", []))
    assert "lsp_hint" not in payload


def test_defs_no_match_kotlin_repo_still_emits_text_regex_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    (tmp_path / "Main.kt").write_text(
        'fun greet(): String = "hi"\n',
        encoding="utf-8",
    )

    defs_payload = build_symbol_defs("nonexistent_kotlin_symbol", tmp_path)
    assert defs_payload["no_match"] is True
    assert "lsp_hint" in defs_payload
    assert "kotlin" in defs_payload["lsp_hint"]
    assert "(using text/regex fallback)" in defs_payload["lsp_hint"]


def test_resolve_lsp_command_rust_single_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import lsp_provider_setup as provider_setup
    from tensor_grep.cli import rustup_proxy

    rustup_proxy.clear_rustup_proxy_caches()
    _forbid_subprocesses(monkeypatch)
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    empty_managed = tmp_path / "empty_managed"
    empty_managed.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo"))
    monkeypatch.setenv("RUSTUP_HOME", str(tmp_path / "rustup"))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(empty_managed))
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)

    calls = 0
    orig_state = rustup_proxy._resolve_rust_analyzer_path_state

    def _counting_state(workspace_root: Path | None = None) -> tuple[str | None, bool]:
        nonlocal calls
        calls += 1
        return orig_state(workspace_root=workspace_root)

    monkeypatch.setattr(rustup_proxy, "_resolve_rust_analyzer_path_state", _counting_state)
    resolved = lsp_hints.resolve_lsp_command(
        "rust", managed_root=empty_managed, workspace_root=tmp_path
    )
    assert resolved["available"] is False
    assert calls == 1
    assert provider_setup.canonical_language("rust") == "rust"


def test_extract_matched_result_paths_handles_deep_and_cyclic_payloads_without_recursion_error() -> (
    None
):
    deep_root: dict[str, Any] = {"file": "root.py", "references": []}
    cur = deep_root
    for idx in range(1200):
        nxt: dict[str, Any] = {"file": f"nested_{idx}.py", "references": []}
        cur["references"] = [nxt]
        cur = nxt

    deep_paths = lsp_hints._extract_matched_result_paths({"definitions": [deep_root]})
    assert "root.py" in deep_paths
    assert len(deep_paths) <= 33  # bounded by _MAX_MATCHED_RESULT_DEPTH = 32

    cyclic_a: dict[str, Any] = {"file": "a.py"}
    cyclic_b: dict[str, Any] = {"file": "b.py", "callers": [cyclic_a]}
    cyclic_a["references"] = [cyclic_b]
    cyclic_paths = lsp_hints._extract_matched_result_paths({"definitions": [cyclic_a]})
    assert cyclic_paths == ["a.py", "b.py"]


def test_refs_real_go_and_kotlin_fixture_is_truthful_without_false_kotlin_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())
    (tmp_path / "main.go").write_text(
        "package main\n\nfunc calcMix(x int) int {\n\treturn x + 1\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "Main.kt").write_text(
        "fun caller(): Int = calcMix(41)\n",
        encoding="utf-8",
    )

    payload = build_symbol_refs("calcMix", tmp_path)
    assert any(str(item.get("file", "")).endswith("main.go") for item in payload["definitions"])
    assert any(gap.get("language") == "kotlin" for gap in payload.get("resolution_gaps", []))
    assert "lsp_hint" in payload
    assert "go" in payload["lsp_hint"]
    assert "tree-sitter fallback" in payload["lsp_hint"]


def test_extract_matched_result_paths_shallow_alias_after_max_depth_and_wide_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tracemalloc

    _forbid_subprocesses(monkeypatch)
    _mock_availability(monkeypatch, set())

    # Shared node reached first at depth 32 (where children are depth-pruned),
    # then later at depth 0 (where hidden.kt must still be discovered).
    shared_node: dict[str, Any] = {
        "file": "shared.go",
        "references": [{"file": "hidden.kt"}],
    }
    deep_chain: dict[str, Any] = {"file": "root.go", "references": []}
    cur = deep_chain
    for idx in range(31):
        nxt: dict[str, Any] = {"file": f"hop_{idx}.go", "references": []}
        cur["references"] = [nxt]
        cur = nxt
    cur["references"] = [shared_node]

    payload: dict[str, Any] = {
        "definitions": [deep_chain],
        "references": [shared_node],
    }
    paths = lsp_hints._extract_matched_result_paths(payload)
    assert "shared.go" in paths
    assert "hidden.kt" in paths

    lsp_hints.attach_missing_lsp_hint(payload)
    assert "lsp_hint" in payload
    assert "kotlin" in payload["lsp_hint"]
    assert "tree-sitter/text fallback" in payload["lsp_hint"]

    # Wide 200,000-entry list stays bounded without eager stack allocation.
    wide_entry = {"file": "wide.py"}
    wide_payload = {"definitions": [wide_entry] * 200_000}
    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    wide_paths = lsp_hints._extract_matched_result_paths(wide_payload)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert wide_paths == ["wide.py"]
    assert peak - baseline < 2 * 1024 * 1024
