from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import typer
from typer.testing import CliRunner

import tensor_grep.cli.repo_map as _repo_map  # noqa: F401
from tensor_grep.backends.ast_backend import AstBackend
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import citations
from tensor_grep.cli.agent.context_render_budget import (
    _fallback_file_source,
    _truncate_source_text_to_budget,
    _ts_ast_omitted_relative_lines,
)
from tensor_grep.cli.agent_capsule_gpu_support import _line_map
from tensor_grep.cli.agent_capsule_outbound import (
    _outbound_dependency_call_tokens,
    _outbound_dependency_line_preview,
)
from tensor_grep.cli.agent_capsule_snippets import _expanded_line_map
from tensor_grep.cli.focused_rendering import focus_source
from tensor_grep.cli.main import app
from tensor_grep.cli.repo_map_output_budget import (
    _apply_source_output_budget,
    _render_source_block,
)
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.result import MatchLine, SearchResult


def test_c8_05_ast_wrapper_backend_sets_citation_matched_and_emits_citations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sample.py"
    target.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")

    payload = json.dumps([
        {
            "file": str(target),
            "lines": "    return x + 1",
            "text": "return x + 1",
            "range": {
                "byteOffset": {"start": 14, "end": 26},
                "start": {"line": 1, "column": 4},
                "end": {"line": 1, "column": 16},
            },
            "metaVariables": {"single": {"A": {"text": "x + 1"}}},
        }
    ])
    backend = AstGrepWrapperBackend()
    monkeypatch.setattr(backend, "is_available", lambda: True)
    monkeypatch.setattr(backend, "_get_binary_name", lambda: "ast-grep")
    monkeypatch.setattr(
        backend,
        "_run_ast_grep_command",
        lambda args, input_text=None: subprocess.CompletedProcess(
            args=args, returncode=0, stdout=payload, stderr=""
        ),
    )

    result = backend.search(str(target), "return $A", SearchConfig(lang="python"))
    assert len(result.matches) == 1
    assert result.matches[0].citation_matched is True

    envelope = citations.result_citations(result, tmp_path, query_pattern="return $A")
    assert envelope["citations"] == [{"path": "sample.py", "start_line": 2, "end_line": 2}]
    assert envelope["omitted"] == 0


def test_c8_05_ast_backend_fresh_node_cache_and_persistent_cache_preserve_citation_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "sample.py"
    target.write_text("def f(x):\n    return x + 1\n", encoding="utf-8")

    cache_dir = tmp_path / "ast-cache"
    monkeypatch.setenv("TENSOR_GREP_AST_RESULT_CACHE_DIR", str(cache_dir))

    AstBackend._clear_shared_caches()
    try:
        backend = AstBackend()
        if not backend.is_available():
            pytest.skip("tree-sitter not installed")

        pattern = "(return_statement) @ret"
        config = SearchConfig(lang="python")

        fresh = backend.search(str(target), pattern, config)
        assert fresh.routing_reason == "ast_structural_match"
        assert len(fresh.matches) == 1
        assert fresh.matches[0].citation_matched is True
        assert citations.result_citations(fresh, tmp_path, query_pattern=pattern)["citations"] == [
            {"path": "sample.py", "start_line": 2, "end_line": 2}
        ]

        # Exercise node-type index path (`_build_matches_from_node_spans`) fresh and cached
        node_pattern = "return_statement"
        node_first = backend.search(str(target), node_pattern, config)
        assert len(node_first.matches) == 1
        assert node_first.matches[0].citation_matched is True
        assert citations.result_citations(node_first, tmp_path, query_pattern=node_pattern)[
            "citations"
        ] == [{"path": "sample.py", "start_line": 2, "end_line": 2}]

        node_cached = backend.search(str(target), node_pattern, config)
        assert len(node_cached.matches) == 1
        assert node_cached.matches[0].citation_matched is True
        assert citations.result_citations(node_cached, tmp_path, query_pattern=node_pattern)[
            "citations"
        ] == [{"path": "sample.py", "start_line": 2, "end_line": 2}]

        # Force persistent cache reload on a fresh backend with empty in-memory caches
        AstBackend._clear_shared_caches()
        backend2 = AstBackend()
        persisted = backend2.search(str(target), pattern, config)
        assert persisted.routing_reason == "ast_structural_match_cached"
        assert len(persisted.matches) == 1
        assert persisted.matches[0].citation_matched is True
        assert citations.result_citations(persisted, tmp_path, query_pattern=pattern)[
            "citations"
        ] == [{"path": "sample.py", "start_line": 2, "end_line": 2}]
    finally:
        AstBackend._clear_shared_caches()


def test_c8_05_ast_citation_negative_control_context_row_remains_omitted(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("return 1\n", encoding="utf-8")
    result = SearchResult(
        matches=[
            MatchLine(
                line_number=1,
                text="return 1",
                file=str(target),
                citation_matched=False,
            )
        ],
        total_matches=1,
        total_files=1,
    )
    envelope = citations.result_citations(result, tmp_path, query_pattern="return")
    assert envelope["citations"] == []
    assert envelope["omitted"] == 1


def test_c8_08_ripgrep_ndjson_multiline_sets_end_line_and_citations_range(tmp_path: Path) -> None:
    sample = tmp_path / "README.md"
    sample.write_text("\n".join(f"line {i}" for i in range(1, 20)) + "\n", encoding="utf-8")

    ndjson = "\n".join([
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "line 5\nline 6\nline 7\n"},
                "line_number": 5,
                "absolute_offset": 30,
                "submatches": [
                    {"match": {"text": "line 5\nline 6\nline 7"}, "start": 0, "end": 20}
                ],
            },
        }),
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "PyPI badge\nCI badge\n"},
                "line_number": 11,
                "absolute_offset": 100,
                "submatches": [{"match": {"text": "PyPI badge\nCI badge"}, "start": 0, "end": 19}],
            },
        }),
        json.dumps({
            "type": "match",
            "data": {
                "path": {"text": str(sample)},
                "lines": {"text": "line 13\n"},
                "line_number": 13,
                "absolute_offset": 130,
                "submatches": [{"match": {"text": "line 13"}, "start": 0, "end": 7}],
            },
        }),
    ])

    matches, _, _, total_matches = RipgrepBackend._parse_ndjson_matches(ndjson, str(sample))
    assert total_matches == 3
    assert matches[0].end_line == 7
    assert matches[1].end_line == 12
    assert matches[2].end_line is None

    result = SearchResult(matches=matches, total_matches=total_matches, total_files=1)
    envelope = citations.result_citations(result, tmp_path)
    # 5-7 stays 5-7; 11-12 and 13 merge to 11-13
    assert envelope["citations"] == [
        {"path": "README.md", "start_line": 5, "end_line": 7},
        {"path": "README.md", "start_line": 11, "end_line": 13},
    ]


def test_c8_08_ripgrep_null_data_and_replacement_negative_controls(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")

    # Single-line replacement `-r 'a\nb'` contains '\n' in rendered text, NOT multiline source lines
    replace_ndjson = json.dumps({
        "type": "match",
        "data": {
            "path": {"text": str(sample)},
            "lines": {"text": "alpha\n"},
            "line_number": 3,
            "absolute_offset": 11,
            "submatches": [
                {
                    "match": {"text": "alpha"},
                    "replacement": {"text": "a\nb"},
                    "start": 0,
                    "end": 5,
                }
            ],
        },
    })
    replace_matches, _, _, _ = RipgrepBackend._parse_ndjson_matches(
        replace_ndjson,
        str(sample),
        render=SearchConfig(replace_str="a\nb"),
    )
    assert len(replace_matches) == 1
    assert replace_matches[0].text == "a\nb"
    assert replace_matches[0].end_line is None
    replace_env = citations.result_citations(
        SearchResult(matches=replace_matches, total_matches=1, total_files=1),
        tmp_path,
    )
    assert replace_env["citations"] == [{"path": "sample.txt", "start_line": 3, "end_line": 3}]

    # `--null-data` (delim=b"\x00") must not interpret embedded '\n' as line increments
    nul_ndjson = json.dumps({
        "type": "match",
        "data": {
            "path": {"text": str(sample)},
            "lines": {"text": "alpha\nbeta\x00"},
            "line_number": 1,
            "absolute_offset": 0,
            "submatches": [{"match": {"text": "alpha\nbeta"}, "start": 0, "end": 10}],
        },
    })
    nul_matches, _, _, _ = RipgrepBackend._parse_ndjson_matches(
        nul_ndjson, str(sample), delim=b"\x00"
    )
    assert len(nul_matches) == 1
    assert nul_matches[0].end_line is None


def test_c8_08_cli_multiline_citations_with_real_rg_when_available(tmp_path: Path) -> None:
    if not RipgrepBackend().is_available():
        pytest.skip("ripgrep binary not available")

    sample = tmp_path / "README.md"
    lines = [f"line {i}" for i in range(1, 11)] + ["PyPI status", "CI status", "after"]
    sample.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = CliRunner().invoke(
        app,
        ["search", "--json", "--citations", "-U", r"PyPI.*\n.*CI", str(sample)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["citations"] == [{"path": "README.md", "start_line": 11, "end_line": 12}]


@pytest.mark.parametrize(
    "argv",
    [
        ["tg", "search", "--rank", "--json", "--citations", "--", "--format=rg", "file.py"],
        ["tg", "search", "--citations", "--", "--format", "rg", "file.py"],
        ["tg", "search", "--citations", "-e", "--format=rg", "file.py"],
        ["tg", "search", "--citations", "-ie", "--format=rg", "file.py"],
    ],
)
def test_c8_11_citation_cli_accepts_format_rg_operand_or_flag_value(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    monkeypatch.setattr("sys.argv", argv)
    explicit_rg = citations.validate_search_citation_cli(
        True,
        False,
        format_type="json",
    )
    assert explicit_rg is False


@pytest.mark.parametrize(
    ("argv", "format_type"),
    [
        (["tg", "search", "--citations", "--format", "rg", "pat", "file.py"], "rg"),
        (["tg", "search", "--citations", "--format=rg", "pat", "file.py"], "rg"),
        (
            ["tg", "search", "--citations", "--format", "json", "--format", "rg", "pat", "file.py"],
            "json",
        ),
    ],
)
def test_c8_11_citation_cli_still_refuses_explicit_rg_format_including_repeated(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], format_type: str
) -> None:
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(typer.Exit) as exc_info:
        citations.validate_search_citation_cli(
            True,
            False,
            format_type=format_type,
        )
    assert exc_info.value.exit_code == 2


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x0c"])
def test_c8_15_fallback_file_source_preserves_physical_lines(tmp_path: Path, sep: str) -> None:
    sample = tmp_path / "sample.py"
    raw = f'value = "a{sep}b"\nneedle = 1\n'
    sample.write_text(raw, encoding="utf-8")

    fallback = _fallback_file_source(sample)
    assert fallback is not None
    assert fallback["end_line"] == 2
    assert fallback["source"] == raw
    assert sep in fallback["source"]


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x0c"])
def test_c8_15_render_source_and_budget_preserve_physical_lines(tmp_path: Path, sep: str) -> None:
    sample = tmp_path / "sample.py"
    raw = f'value = "a{sep}b"\nneedle = 1\n'
    source = {
        "name": "sample.py",
        "kind": "file",
        "file": str(sample),
        "start_line": 1,
        "end_line": 2,
        "source": raw,
    }

    rendered = _render_source_block(source, render_profile="full", optimize_context=False)
    assert rendered["rendered_source"] == raw
    assert rendered["render_diagnostics"]["original_line_count"] == 2
    assert rendered["line_map"] == [
        {
            "rendered_start_line": 1,
            "rendered_end_line": 2,
            "original_start_line": 1,
            "original_end_line": 2,
        }
    ]

    budgeted_sources, budget_meta, omissions = _apply_source_output_budget(
        [rendered], max_tokens=100, max_render_chars=500
    )
    assert omissions == []
    assert budget_meta is not None
    assert budgeted_sources[0]["rendered_source"] == raw

    _, exhausted_meta, exhausted_omissions = _apply_source_output_budget(
        [rendered, rendered], max_tokens=1, max_render_chars=None
    )
    assert exhausted_meta is not None
    assert len(exhausted_omissions) == 2
    assert exhausted_omissions[-1]["reason"] == "source_budget_exhausted"
    assert exhausted_omissions[-1]["omitted_line_count"] == 2

    truncated, selected_indexes, was_truncated = _truncate_source_text_to_budget(
        raw, max_tokens=10_000, max_chars=None
    )
    assert was_truncated is False
    assert truncated == raw
    assert selected_indexes == [1, 2]

    trunc_small, small_indexes, small_was_truncated = _truncate_source_text_to_budget(
        raw + "return needle\n", max_tokens=None, max_chars=25
    )
    assert small_was_truncated is True
    assert sep in trunc_small
    assert all(idx <= 3 for idx in small_indexes)


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x0c"])
def test_c8_15_line_maps_citations_and_outbound_preserve_physical_lines(
    tmp_path: Path, sep: str
) -> None:
    sample = tmp_path / "sample.py"
    raw = f'value = "a{sep}b"\nneedle = 1\n'

    direct_map = _line_map(raw, 1)
    assert direct_map == [
        {"line": 1, "text": f'value = "a{sep}b"'},
        {"line": 2, "text": "needle = 1"},
    ]

    source_with_map = {
        "file": str(sample),
        "start_line": 1,
        "end_line": 2,
        "rendered_source": raw,
        "line_map": [
            {
                "rendered_start_line": 1,
                "rendered_end_line": 2,
                "original_start_line": 1,
                "original_end_line": 2,
            }
        ],
    }
    assert _expanded_line_map(source_with_map, raw) == direct_map
    assert citations._source_match_lines(source_with_map, "needle") == [2]

    call_source = f'value = "a{sep}b"\ncompute_tax()\n'
    assert _outbound_dependency_call_tokens(call_source, 1) == [("compute_tax", 2)]
    assert _outbound_dependency_line_preview(call_source, 1, 2) == "compute_tax()"


def test_c8_15_ts_omitted_lines_and_focused_rendering_align_physical_lines(tmp_path: Path) -> None:
    ts_block = 'const s = "a\u2028b";\nimport type { Foo } from "./foo";\nexport const x = 1;\n'
    _jsdoc, type_imports = _ts_ast_omitted_relative_lines(ts_block)
    assert type_imports == {2}

    py_file = tmp_path / "func.py"
    py_block = (
        "def compute(x):\n"
        '    banner = "a\u2028b"\n'
        "    unused = 123\n"
        "    extra = 456\n"
        "    return x + 1\n"
    )
    py_file.write_text(py_block, encoding="utf-8")
    focused = focus_source(
        {
            "name": "compute",
            "file": str(py_file),
            "start_line": 1,
            "end_line": 5,
            "source": py_block,
        },
        "return",
    )
    assert focused["focus"]["fallback_reason"] is None
    assert "banner" not in focused["rendered_source"]
    assert "return x + 1" in focused["rendered_source"]
    assert focused["line_map"][-1] == {
        "rendered_start_line": len(focused["rendered_source"].split("\n")) - 1,
        "rendered_end_line": len(focused["rendered_source"].split("\n")) - 1,
        "original_start_line": 5,
        "original_end_line": 5,
    }


@pytest.mark.parametrize(
    ("filename", "block", "doc_line", "code_line"),
    [
        (
            "sample.js",
            'const s = "a\u2028b";\n/** doc */\nexport function keepMe() { return 1; }\n',
            "/** doc */",
            "export function keepMe() { return 1; }",
        ),
        (
            "sample.ts",
            'const s = "a\u2028b";\n/** doc */\nexport function keepMe(): number { return 1; }\n',
            "/** doc */",
            "export function keepMe(): number { return 1; }",
        ),
        (
            "sample.rs",
            'let s = "a\u2028b";\n/// doc\npub fn keep_me() -> i32 { 1 }\n',
            "/// doc",
            "pub fn keep_me() -> i32 { 1 }",
        ),
    ],
)
def test_c8_15_compact_rendering_preserves_js_ts_rust_line3_after_unicode_sep(
    tmp_path: Path, filename: str, block: str, doc_line: str, code_line: str
) -> None:
    target = tmp_path / filename
    target.write_text(block, encoding="utf-8")
    rendered = _render_source_block(
        {
            "name": filename,
            "kind": "file",
            "file": str(target),
            "start_line": 1,
            "end_line": 3,
            "source": block,
        },
        render_profile="compact",
        optimize_context=False,
    )
    assert code_line in rendered["rendered_source"]
    assert doc_line not in rendered["rendered_source"]
    assert rendered["line_map"] == [
        {
            "rendered_start_line": 1,
            "rendered_end_line": 1,
            "original_start_line": 1,
            "original_end_line": 1,
        },
        {
            "rendered_start_line": 2,
            "rendered_end_line": 2,
            "original_start_line": 3,
            "original_end_line": 3,
        },
    ]
