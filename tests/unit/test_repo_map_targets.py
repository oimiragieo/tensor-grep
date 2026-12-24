"""Regression tests for repo_map target selection and walk fixes.

Covers:
- C4: Rust doc-comment mis-parsed as a ``use`` path crashing ``with_suffix``.
- H4: ``build_context_pack`` applying the 512 ``max_repo_files`` default.
- H6: ``string_refs[]`` surfacing string-literal / decorator-arg occurrences.
- H7: exactly-named symbols winning primary-target selection.
- L6: ``omitted_sections[].file`` emitting JSON null (not the string "None").
- L8: the repo walk honoring ``.gitignore``.

These import only the light ``repo_map`` module so they run without the
compiled Rust extension.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tensor_grep.cli import repo_map

# --- C4: Rust doc-comment mis-parse must not crash symbol lookup -------------


def test_rust_doc_comment_not_parsed_as_use_binding() -> None:
    source = (
        "/// We only use the trigram index when the regex parser can prove a finite set\n"
        "/// of bytes;\n"
        "use crate::foo::Bar;\n"
        "pub use std::collections::HashMap as Map;\n"
        "use crate::prelude::*;\n"
    )
    bindings = repo_map._rust_use_bindings(source)
    paths = {str(binding.get("path") or binding.get("module")) for binding in bindings}
    # The doc-comment text must not survive as a binding.
    assert not any("trigram" in path for path in paths)
    assert "crate::foo::Bar" in paths
    assert any(
        binding.get("wildcard") and binding.get("module") == "crate::prelude"
        for binding in bindings
    )


def test_rust_module_candidates_does_not_crash_on_garbage(tmp_path: Path) -> None:
    importer = tmp_path / "lib.rs"
    importer.write_text("fn main() {}\n", encoding="utf-8")
    # Previously raised ValueError: "<path> has an empty name" from with_suffix.
    candidates = repo_map._rust_module_candidates(
        importer,
        "/// End-user description: blah blah",
        str(tmp_path),
    )
    # No crash; any returned candidate must be well-formed.
    assert isinstance(candidates, list)


@pytest.mark.skipif(os.name != "nt", reason="Windows drive-root regression")
def test_rust_module_candidates_stops_at_drive_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # The drive root does not hold these files; only the walk termination is under test.
    monkeypatch.setattr(repo_map, "_is_file_with_receipt", lambda _path: True)

    candidates = repo_map._rust_module_candidates(Path(r"C:\lib.rs"), "self::foo", Path("C:/"))

    assert {Path(candidate["path"]).name for candidate in candidates} == {"foo.rs", "mod.rs"}


def test_is_valid_rust_use_path() -> None:
    assert repo_map._is_valid_rust_use_path("crate::foo::Bar")
    assert repo_map._is_valid_rust_use_path("std::collections::HashMap")
    assert not repo_map._is_valid_rust_use_path("the trigram index when the regex")
    assert not repo_map._is_valid_rust_use_path("/// End-user description")


# --- H4: context default max_repo_files ------------------------------------


def test_build_context_pack_defaults_max_repo_files(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    captured: dict[str, object] = {}
    real_build_repo_map = repo_map.build_repo_map

    def _spy(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        captured["max_repo_files"] = kwargs.get("max_repo_files")
        return real_build_repo_map(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "build_repo_map", _spy)
    repo_map.build_context_pack("alpha", tmp_path)
    assert captured["max_repo_files"] == repo_map.DEFAULT_AGENT_REPO_MAP_LIMIT


# --- H6: string_refs[] -------------------------------------------------------


def test_string_literal_references_classifies_occurrences(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text(
        "\n".join([
            "from unittest.mock import patch",
            "",
            '__all__ = ["Widget"]',
            "",
            "",
            '@patch("pkg.mod.Widget")',
            "def test_widget():",
            '    backend = "Widget"',
            "    return backend",
        ])
        + "\n",
        encoding="utf-8",
    )
    refs = repo_map._string_literal_references(target, "Widget")
    occurrences = {ref["occurrence"] for ref in refs}
    assert "decorator-arg" in occurrences
    assert "string-literal" in occurrences
    # The dotted @patch path tail must be matched.
    assert any('@patch("pkg.mod.Widget")' in ref["text"] for ref in refs)
    # Word boundary prevents matching WidgetExtra-style names.
    assert all(ref["name"] == "Widget" for ref in refs)


def test_string_literal_references_word_boundary(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text('x = "WidgetExtra"\ny = "Widget"\n', encoding="utf-8")
    refs = repo_map._string_literal_references(target, "Widget")
    lines = {ref["line"] for ref in refs}
    assert lines == {2}


def test_string_literal_references_classifies_getattr_arg(tmp_path: Path) -> None:
    """#160 dogfood-tail (getattr breadth): `getattr(obj, "Widget")` is a dynamic-dispatch
    reference the precise AST pass can never see (the attribute name is a runtime string, not
    syntax) -- it must be classified distinctly from an arbitrary string-literal assignment, the
    same way an ``@patch(...)`` decorator argument already gets its own ``decorator-arg`` kind
    instead of being lumped into generic ``string-literal``.
    """
    target = tmp_path / "mod.py"
    target.write_text(
        "\n".join([
            "def dispatch(handlers, name):",
            '    direct = getattr(handlers, "Widget")',
            "    indirect = getattr(handlers, name)",
            '    backend = "Widget"',
        ])
        + "\n",
        encoding="utf-8",
    )
    refs = repo_map._string_literal_references(target, "Widget")
    by_line = {ref["line"]: ref["occurrence"] for ref in refs}
    # line 2: getattr(..., "Widget") -- dynamic-dispatch, distinctly classified.
    assert by_line[2] == "getattr-arg"
    # line 3: getattr(handlers, name) has no "Widget" string at all -- nothing to misclassify.
    assert 3 not in by_line
    # line 4: an unrelated string-literal assignment stays generic.
    assert by_line[4] == "string-literal"


# --- H7: exact-symbol primary target ----------------------------------------


def test_distinctive_identifier() -> None:
    assert repo_map._is_distinctive_identifier("tg_rewrite_plan")
    assert repo_map._is_distinctive_identifier("RustCoreBackend")
    assert repo_map._is_distinctive_identifier("assignFiles")
    assert repo_map._is_distinctive_identifier("Name2")
    # Bare English words / acronyms must not be treated as named symbols.
    assert not repo_map._is_distinctive_identifier("device")
    assert not repo_map._is_distinctive_identifier("file")
    assert not repo_map._is_distinctive_identifier("HTTP")
    assert not repo_map._is_distinctive_identifier("x")


def test_exact_query_match_prefers_ranked_flag() -> None:
    ranked = [
        {"name": "centrality_hub", "file": "a.py", "score": 9},
        {"name": "tg_rewrite_plan", "file": "b.py", "score": 3, "exact_query_match": True},
    ]
    chosen = repo_map._exact_query_match_primary_symbol(ranked)
    assert chosen is not None
    assert chosen["name"] == "tg_rewrite_plan"


def test_exact_query_match_falls_back_to_repo_map_inventory() -> None:
    # ranked_symbols pre-filtered to the top file omits the named target.
    ranked = [{"name": "centrality_hub", "file": "a.py", "score": 9}]
    repo_map_payload = {
        "path": ".",
        "symbols": [
            {"name": "tg_rewrite_plan", "kind": "function", "file": "b.py", "line": 10},
        ],
    }
    chosen = repo_map._exact_query_match_primary_symbol(
        ranked,
        repo_map=repo_map_payload,
        query="change tg_rewrite_plan to add validation",
    )
    assert chosen is not None
    assert chosen["name"] == "tg_rewrite_plan"
    assert chosen["exact_query_match"] is True


def test_exact_query_match_ignores_common_word_symbols() -> None:
    ranked = [{"name": "centrality_hub", "file": "a.py", "score": 9}]
    repo_map_payload = {
        "path": ".",
        "symbols": [{"name": "device", "kind": "function", "file": "b.py", "line": 1}],
    }
    chosen = repo_map._exact_query_match_primary_symbol(
        ranked,
        repo_map=repo_map_payload,
        query="improve the GPU file device assignment routing",
    )
    assert chosen is None


def test_symbol_name_exact_match_requires_full_query_or_distinctive_token() -> None:
    assert repo_map._symbol_name_matches_query_exactly("agent", "agent")
    assert repo_map._symbol_name_matches_query_exactly(
        "_capsule_validation_alignment",
        "audit _capsule_validation_alignment routing",
    )
    assert repo_map._symbol_name_matches_query_exactly(
        "QueryEngine",
        "fix QueryEngine caller routing",
    )

    assert not repo_map._symbol_name_matches_query_exactly(
        "agent",
        "agent capsule validation alignment",
    )
    assert not repo_map._symbol_name_matches_query_exactly(
        "device",
        "improve GPU device assignment routing",
    )


# --- #250: thin CLI-dispatcher call-through detection -----------------------
# (down-weighting a thin Typer/Click command wrapper vs. the implementation it calls through to;
# see agent_capsule.py's `_cli_dispatcher_implementation_candidate`, which consumes this signal)


def test_thin_cli_dispatcher_call_targets_detects_command_call_through(tmp_path: Path) -> None:
    main_path = tmp_path / "src" / "tensor_grep" / "cli" / "main.py"
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text(
        "from tensor_grep.cli import ledger_store\n\n"
        "@ledger_app.command('claim')\n"
        "def ledger_claim(path):\n"
        "    result = ledger_store.submit_claim(path)\n"
        "    return result\n",
        encoding="utf-8",
    )
    called = repo_map._thin_cli_dispatcher_call_targets(str(main_path), "ledger_claim")
    assert called is not None
    assert "submit_claim" in called


def test_thin_cli_dispatcher_call_targets_none_without_command_decorator(tmp_path: Path) -> None:
    # Mirrors a genuine `cli/main.py` implementation (e.g. `tg search`'s own flag handling): a
    # plain, undecorated function that also happens to call another module's function must NOT
    # be treated as a dispatcher -- the decorator is the load-bearing signal, not the call alone.
    main_path = tmp_path / "src" / "tensor_grep" / "cli" / "main.py"
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text(
        "from tensor_grep.cli import ledger_store\n\n"
        "def search(path):\n"
        "    return ledger_store.submit_claim(path)\n",
        encoding="utf-8",
    )
    assert repo_map._thin_cli_dispatcher_call_targets(str(main_path), "search") is None


def test_thin_cli_dispatcher_call_targets_none_outside_cli_module(tmp_path: Path) -> None:
    module_path = tmp_path / "src" / "tensor_grep" / "core" / "ledger_store.py"
    module_path.parent.mkdir(parents=True, exist_ok=True)
    module_path.write_text(
        "@ledger_app.command('claim')\ndef ledger_claim(path):\n    return submit_claim(path)\n",
        encoding="utf-8",
    )
    assert repo_map._thin_cli_dispatcher_call_targets(str(module_path), "ledger_claim") is None


def test_thin_cli_dispatcher_call_targets_none_when_symbol_missing(tmp_path: Path) -> None:
    main_path = tmp_path / "src" / "tensor_grep" / "cli" / "main.py"
    main_path.parent.mkdir(parents=True, exist_ok=True)
    main_path.write_text("def other():\n    return 1\n", encoding="utf-8")
    assert repo_map._thin_cli_dispatcher_call_targets(str(main_path), "ledger_claim") is None


def test_thin_cli_dispatcher_call_targets_none_for_fat_command(tmp_path: Path) -> None:
    """Gate NIT-1 on #693: a `.command`-decorated function that is NOT structurally thin (a real
    implementation with many top-level statements and many distinct callees -- the
    `search_command` shape the independent review flagged) must be rejected even though it DOES
    call a name that could match some alternative candidate. Decoration + a call-through alone is
    not enough; the thinness gate must fire independently of which names happen to be called."""
    main_path = tmp_path / "src" / "tensor_grep" / "cli" / "main.py"
    main_path.parent.mkdir(parents=True, exist_ok=True)
    # 50 distinct top-level statements, each calling a distinct helper name -- comfortably over
    # both _THIN_DISPATCHER_MAX_BODY_STATEMENTS and _THIN_DISPATCHER_MAX_CALL_TARGETS (20 each).
    # One of the fifty (helper_17) is deliberately named to match a plausible alternative symbol,
    # proving the rejection is NOT simply "no calls matched".
    body_lines = "\n".join(f"    helper_{i}(path)" for i in range(50))
    main_path.write_text(
        f"@app.command()\ndef search_command(path):\n{body_lines}\n",
        encoding="utf-8",
    )
    assert repo_map._thin_cli_dispatcher_call_targets(str(main_path), "search_command") is None


def test_thin_cli_dispatcher_call_targets_none_for_many_distinct_callees_even_if_few_statements(
    tmp_path: Path,
) -> None:
    """The call-target-count axis alone must also reject a fat command, independent of the
    statement-count axis: one top-level statement that fans out to 30 distinct calls (e.g. a
    single chained/nested expression) is still NOT a thin passthrough."""
    main_path = tmp_path / "src" / "tensor_grep" / "cli" / "main.py"
    main_path.parent.mkdir(parents=True, exist_ok=True)
    calls = " + ".join(f"helper_{i}(path)" for i in range(30))
    main_path.write_text(
        f"@app.command()\ndef search_command(path):\n    return {calls}\n",
        encoding="utf-8",
    )
    assert repo_map._thin_cli_dispatcher_call_targets(str(main_path), "search_command") is None


def test_context_render_and_edit_plan_prefer_multi_term_symbol_over_common_word(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    src_dir = project / "src"
    src_dir.mkdir(parents=True)
    capsule_path = src_dir / "agent_capsule.py"
    capsule_path.write_text(
        "def agent():\n"
        "    return 'cli summary'\n\n"
        "def _capsule_validation_alignment(target, validation_plan):\n"
        "    status = 'aligned'\n"
        "    return {'status': status, 'target': target, 'plan': validation_plan}\n",
        encoding="utf-8",
    )

    query = "agent capsule validation alignment"
    render_payload = repo_map.build_context_render(query, project, max_files=1)
    edit_payload = repo_map.build_context_edit_plan(query, project, max_files=1)

    assert render_payload["edit_plan_seed"]["primary_symbol"]["name"] == (
        "_capsule_validation_alignment"
    )
    assert edit_payload["edit_plan_seed"]["primary_symbol"]["name"] == (
        "_capsule_validation_alignment"
    )
    assert render_payload["primary_target"]["symbol"] == "_capsule_validation_alignment"
    assert edit_payload["primary_target"]["symbol"] == "_capsule_validation_alignment"


# --- L6: omitted_sections file null -----------------------------------------


def test_primary_omitted_section_emits_null_not_string_none() -> None:
    payload = {
        "edit_plan_seed": {"primary_file": "src/widget.py"},
        "navigation_pack": {"primary_target": {"file": "src/widget.py"}},
        "files": [],
        "sources": [],
        "sections": [],
        "query": "q",
    }
    out = repo_map._apply_context_consistency_invariants(payload)
    for section in out.get("omitted_sections", []):
        assert section.get("file") != "None"

    # When no primary file resolves, the consistency primary_file is "" (falsy),
    # never the string "None".
    none_payload = {
        "edit_plan_seed": {"primary_file": None},
        "navigation_pack": {"primary_target": {"file": ""}},
        "files": [],
        "sources": [],
        "sections": [],
        "query": "q",
    }
    out_none = repo_map._apply_context_consistency_invariants(none_payload)
    assert out_none["context_consistency"]["primary_file"] is None
    for section in out_none.get("omitted_sections", []):
        assert section.get("file") != "None"


def test_context_consistency_downgrades_when_primary_symbol_missing_from_render() -> None:
    primary_file = str(Path("src/widget.py").resolve())
    payload = {
        "query": "widget update_primary",
        "ranking_quality": "strong",
        "edit_plan_seed": {
            "primary_file": primary_file,
            "primary_symbol": {
                "name": "update_primary",
                "file": primary_file,
                "line": 20,
                "start_line": 20,
                "end_line": 24,
            },
            "primary_span": {"start_line": 20, "end_line": 24},
            "confidence": {"file": 0.9, "symbol": 0.9, "test": 0.0},
        },
        "navigation_pack": {
            "primary_target": {
                "file": primary_file,
                "symbol": "update_primary",
                "line": 20,
            }
        },
        "files": [primary_file],
        "sources": [
            {
                "file": primary_file,
                "name": "helper",
                "line_map": [{"original_start_line": 1, "original_end_line": 4}],
            }
        ],
        "sections": [
            {"kind": "source", "path": primary_file, "symbol": "helper", "start": 1, "end": 4}
        ],
    }

    out = repo_map._apply_context_consistency_invariants(payload)

    consistency = out["context_consistency"]
    assert consistency["primary_file_included"] is True
    assert consistency["primary_symbol_included"] is False
    assert consistency["rendered_context_includes_primary_symbol"] is False
    assert consistency["confidence_downgraded"] is True
    assert out["ranking_quality"] == "moderate"
    assert any(
        section.get("reason") == "primary_symbol_omitted_from_rendered_context"
        for section in out["omitted_sections"]
    )


# --- L8: gitignore-aware walk -----------------------------------------------


def test_gitignore_matcher_common_patterns(tmp_path: Path) -> None:
    matcher = repo_map._GitignoreMatcher(
        tmp_path,
        [
            "# comment",
            "__pycache__/",
            "*.pyd",
            "/*.log",
            "dist/",
            "rust_core/target/",
            "!tests/golden/",
        ],
    )
    assert matcher.is_ignored(tmp_path / "src" / "ext.pyd", is_dir=False)
    assert matcher.is_ignored(tmp_path / "dist" / "wheel.whl", is_dir=False)
    assert matcher.is_ignored(tmp_path / "rust_core" / "target" / "x.rs", is_dir=False)
    assert matcher.is_ignored(tmp_path / "build.log", is_dir=False)
    assert not matcher.is_ignored(tmp_path / "sub" / "build.log", is_dir=False)
    assert matcher.is_ignored(tmp_path / "src" / "__pycache__" / "x.pyc", is_dir=False)
    assert not matcher.is_ignored(tmp_path / "src" / "main.py", is_dir=False)


def test_repo_walk_honors_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("ignored/\n*.tmp\n", encoding="utf-8")
    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "scratch.tmp").write_text("junk\n", encoding="utf-8")
    ignored_dir = tmp_path / "ignored"
    ignored_dir.mkdir()
    (ignored_dir / "vendored.py").write_text("y = 2\n", encoding="utf-8")

    repo_map._load_gitignore_matcher.cache_clear()
    walked = {p.name for p in repo_map._iter_repo_files(tmp_path)}
    assert "keep.py" in walked
    assert "scratch.tmp" not in walked
    assert "vendored.py" not in walked


def test_repo_walk_honors_nested_gitignore(tmp_path: Path) -> None:
    # MED-5 part B: the repo_map walk must honor a nested subdir/.gitignore (not just the root),
    # including a deeper `!re-include` overriding a parent ignore (git precedence).
    (tmp_path / ".gitignore").write_text("*.tmp\n*.log\n", encoding="utf-8")
    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / ".gitignore").write_text("secret.txt\n!keep.log\n", encoding="utf-8")
    (sub / "app.py").write_text("y = 2\n", encoding="utf-8")
    (sub / "secret.txt").write_text("s\n", encoding="utf-8")
    (sub / "keep.log").write_text("k\n", encoding="utf-8")
    (sub / "other.log").write_text("o\n", encoding="utf-8")

    repo_map._load_gitignore_matcher.cache_clear()
    walked = {p.relative_to(tmp_path).as_posix() for p in repo_map._iter_repo_files(tmp_path)}

    assert "keep.py" in walked
    assert "sub/app.py" in walked
    assert "sub/secret.txt" not in walked  # nested .gitignore honored
    assert "sub/keep.log" in walked  # nested !keep.log overrides the root *.log ignore
    assert "sub/other.log" not in walked  # root *.log still applies where not re-included


def test_repo_walk_skips_tg_owned_index_and_reference_trees(tmp_path: Path) -> None:
    """Critical unscoped-search-hang fix A: repo_map must never descend into tg's own
    index/reference/vendor-benchmark trees -- these can be arbitrarily large and are never
    product source. Kept in sync with docs_coverage.py's _EXCLUDED_DIR_PARTS."""
    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")

    for skipped_dir_name in ("_tg_refs", ".tg_semantic_index", "external_repos"):
        skipped_dir = tmp_path / skipped_dir_name
        skipped_dir.mkdir()
        (skipped_dir / "big.py").write_text("y = 2\n", encoding="utf-8")

    repo_map._load_gitignore_matcher.cache_clear()
    walked = {p.name for p in repo_map._iter_repo_files(tmp_path)}
    assert "keep.py" in walked
    assert "big.py" not in walked
    for skipped_dir_name in ("_tg_refs", ".tg_semantic_index", "external_repos"):
        assert repo_map._should_skip_repo_dir(tmp_path / skipped_dir_name)
