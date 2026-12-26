"""The Rust provider-alias call producer must not report a DECLARATION as a call.

This producer answers when no tree-sitter grammar is installed. `\\bname\\s*\\(` also matches
`fn name(`, and it emits rows only when a `use` binding resolves, so the fixture imports the
function legally and also declares a same-named method.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli.repo_map import _rust_provider_alias_calls

_CONSUMER = """\
use {module};

struct Runner;

impl Runner {{
    fn collect_walked_files(&self) {{}}
}}

pub fn run() {{
    collect_walked_files();
}}
"""


@pytest.mark.parametrize(
    "module",
    [
        "crate::walk::collect_walked_files",
        "crate::walk::*",
        "super::super::walk::collect_walked_files",
    ],
)
def test_alias_producer_reports_the_call_and_not_the_declaration(
    tmp_path: Path, module: str
) -> None:
    consumer = _CONSUMER.format(module=module)
    files = {
        "src/lib.rs": "mod walk;\nmod gpu;\n",
        "src/gpu/mod.rs": "mod crossover;\n",
        "src/walk.rs": "pub fn collect_walked_files() {}\n",
        "src/gpu/crossover.rs": consumer,
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    lines = consumer.splitlines()
    declaration = lines.index("    fn collect_walked_files(&self) {}") + 1
    call = lines.index("    collect_walked_files();") + 1

    rows = _rust_provider_alias_calls(
        tmp_path / "src" / "gpu" / "crossover.rs", "collect_walked_files", str(tmp_path)
    )

    call_lines = [row["line"] for row in rows]
    assert call in call_lines
    assert declaration not in call_lines
