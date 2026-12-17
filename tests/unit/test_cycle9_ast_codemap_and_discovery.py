"""Cycle 9 PR 6 tests: C9-16 (ast_scan physical lines), C9-17 (codemap), C9-18 (discovery)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend


def _scan_single_file(
    tmp_path: Path,
    *,
    content: str | bytes,
    rules: list[dict[str, str]],
) -> dict[str, object]:
    from tensor_grep.cli.main import _run_ast_scan_payload

    target = tmp_path / "sample.py"
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")

    project_cfg = {
        "config_path": "builtin:test-pack",
        "root_dir": tmp_path,
        "rule_dirs": [],
        "test_dirs": [],
        "language": "python",
    }
    return _run_ast_scan_payload(
        project_cfg,
        rules,
        routing_reason="builtin-ruleset-scan",
        candidate_files=[str(target)],
        project_scan_fast_path=False,
    )


@pytest.mark.parametrize(
    "source",
    [
        "# title\fcontinued\nhit() # tg-ignore: R\n",
        "# title\u2028continued\nhit() # tg-ignore: R\n",
        b"# title\rcontinued\nhit() # tg-ignore: R\n",
    ],
)
def test_c9_16_regex_ruleset_and_inline_suppression_use_physical_lines(
    tmp_path: Path, source: str | bytes
) -> None:
    from tensor_grep.cli.ast_scan import _occurrence_has_inline_suppression

    payload = _scan_single_file(
        tmp_path,
        content=source,
        rules=[{"id": "R", "language": "python", "engine": "regex", "pattern": "hit"}],
    )
    findings = payload["findings"]  # type: ignore[index]
    assert len(findings) == 1
    finding = findings[0]
    assert finding["status"] == "inline-suppressed"
    assert finding["occurrences"] == [
        {"file": str(tmp_path / "sample.py"), "line": 2, "status": "inline-suppressed"}
    ]
    assert payload["suppressions"]["inline_suppressed_occurrences"] == 1  # type: ignore[index]

    assert _occurrence_has_inline_suppression(
        occurrence_file=str(tmp_path / "sample.py"),
        occurrence_line=2,
        rule_id="R",
        language="python",
        root_dir=tmp_path,
        source_cache={},
    )


def test_c9_16_unsuppressed_physical_line_two_remains_active(tmp_path: Path) -> None:
    from tensor_grep.cli.ast_scan import _occurrence_has_inline_suppression

    payload = _scan_single_file(
        tmp_path,
        content="# title\fcontinued\nhit()\n",
        rules=[{"id": "R", "language": "python", "engine": "regex", "pattern": "hit"}],
    )
    finding = payload["findings"][0]  # type: ignore[index]
    assert finding["status"] == "new"
    assert finding["matches"] == 1
    assert "suppressions" not in payload
    assert not _occurrence_has_inline_suppression(
        occurrence_file=str(tmp_path / "sample.py"),
        occurrence_line=2,
        rule_id="R",
        language="python",
        root_dir=tmp_path,
        source_cache={},
    )


@pytest.mark.skipif(
    not AstGrepWrapperBackend().is_available(),
    reason="requires ast-grep wrapper binary",
)
@pytest.mark.parametrize(
    "source",
    [
        "# title\fcontinued\nhit() # tg-ignore: R\n",
        "# title\u2028continued\nhit() # tg-ignore: R\n",
    ],
)
def test_c9_16_ast_and_regex_rules_agree_on_physical_lines_and_suppression(
    tmp_path: Path, source: str
) -> None:
    payload = _scan_single_file(
        tmp_path,
        content=source,
        rules=[
            {"id": "R", "language": "python", "engine": "regex", "pattern": "hit"},
            {"id": "R", "language": "python", "pattern": "hit()"},
        ],
    )
    findings = payload["findings"]  # type: ignore[index]
    assert len(findings) == 2
    for finding in findings:
        assert finding["status"] == "inline-suppressed"
        assert finding["occurrences"] == [
            {"file": str(tmp_path / "sample.py"), "line": 2, "status": "inline-suppressed"}
        ]


@pytest.mark.parametrize(
    "source",
    [
        "// banner\u2028WRONG\n/// Real docs.\npub fn fetch() {}\n",
        "// banner\fWRONG\n/// Real docs.\npub fn fetch() {}\n",
    ],
)
def test_c9_17_codemap_rust_enrichment_uses_physical_lines(tmp_path: Path, source: str) -> None:
    from tensor_grep.cli.codemap import _enrichment_for_file

    rs_file = tmp_path / "lib.rs"
    rs_file.write_text(source, encoding="utf-8")
    enrichment, _ = _enrichment_for_file(
        str(rs_file),
        [{"name": "fetch", "kind": "function", "file": str(rs_file), "start_line": 3, "line": 3}],
    )
    assert enrichment[3]["signature"] == "pub fn fetch() {}"
    assert enrichment[3]["docstring"] == "Real docs."


@pytest.mark.requires_grammar
def test_c9_17_codemap_end_to_end_rust_with_unicode_separator(tmp_path: Path) -> None:
    from tensor_grep.cli.codemap import build_codemap

    rs_file = tmp_path / "src.rs"
    rs_file.write_text(
        "// banner\u2028WRONG\n/// Real docs.\npub fn fetch() {}\n", encoding="utf-8"
    )
    payload = build_codemap(
        tmp_path,
        _revision_identity=lambda _root: {
            "status": "present",
            "git_sha": "deadbeef",
            "git_dirty": False,
            "dirty_file_count": 0,
        },
        _now=lambda: datetime(2026, 1, 1, tzinfo=UTC),
    )
    root_page = (Path(payload["out"]) / "_root.md").read_text(encoding="utf-8")
    assert "`pub fn fetch() {}`" in root_page
    assert "Real docs." in root_page
    assert "`/// Real docs.`" not in root_page


def test_c9_17_markdown_heading_uses_physical_lines(tmp_path: Path) -> None:
    from tensor_grep.cli.codemap import _first_markdown_heading

    md_file = tmp_path / "notes.md"
    md_file.write_text("Intro\u2028# Not a heading\n# Real Heading\n", encoding="utf-8")
    assert _first_markdown_heading(str(md_file)) == "Real Heading"


def test_c9_18_mcp_discovery_discloses_unavailable_index_search() -> None:
    from tensor_grep.cli import mcp_server

    raw = mcp_server.tg_discover_tools(intent="trigram index", limit=5)
    payload = json.loads(raw)
    index_tools = [t for t in payload["tools"] if "index" in t["summary"].lower()]
    assert index_tools, f"expected index-mentioning tools, got {payload['tools']}"
    for tool in index_tools:
        assert "unavailable" in tool["summary"].lower(), (
            f"{tool['name']} summary must disclose index unavailability: {tool['summary']!r}"
        )

    for intent in ("text search regex", "structural ast search", "semantic find"):
        pos = json.loads(mcp_server.tg_discover_tools(intent=intent, limit=5))
        names = [tool["name"] for tool in pos["tools"]]
        assert "tg_query" in names[:2], (
            f"expected tg_query in top 2 for {intent!r}, got {pos['tools']}"
        )
