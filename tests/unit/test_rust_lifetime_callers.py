"""A Rust lifetime or label must not blank the rest of the line in the no-grammar caller arms."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map

_USE = "use crate::billing::create_invoice;\n"
_FILES = {
    "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\n',
    "src/lib.rs": "pub mod billing;\npub mod plain;\npub mod generic;\npub mod labelled;\n",
    "src/billing.rs": "pub fn create_invoice(id: u32) -> u32 {\n    id\n}\n",
    "src/plain.rs": _USE + "pub fn a() {\n    create_invoice(1);\n}\n",
    "src/generic.rs": _USE
    + "pub fn b() {\n    let r: Wrap<'a> = Wrap::new(create_invoice(1));\n}\n",
    "src/labelled.rs": _USE
    + "pub fn c<'a>(x: &'a str) { create_invoice(1); }\n"
    + "pub fn d() {\n"
    + "    let c = 'x'; create_invoice(2);\n"
    + "    let q = '\\''; create_invoice(3);\n"
    + "    let n = '\\n'; create_invoice(4);\n"
    + "    let u = '\\u{1F600}'; create_invoice(5);\n"
    + "    let d = '\"'; create_invoice(6);\n"
    + "    'outer: loop { create_invoice(7); break 'outer; }\n"
    + '    let s = "it\'s"; create_invoice(8);\n'
    + '    let t = "create_invoice(9)";\n'
    + "    // create_invoice(10)\n"
    + '    let v: &\'a str = "create_invoice(11)";\n'
    + '    let w = \'"\'; let y = "create_invoice(12)";\n'
    + "}\n",
}
_EXPECTED = {
    ("plain.rs", 3),
    ("generic.rs", 3),
    ("labelled.rs", 2),
    *(("labelled.rs", line) for line in range(4, 11)),
}


def _project(root: Path) -> Path:
    for name, text in _FILES.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    return root


def _sites(rows: list[dict[str, object]]) -> set[tuple[str, int]]:
    return {(Path(str(row["file"])).name, int(str(row["line"]))) for row in rows}


@pytest.mark.parametrize("grammar", [False, True], ids=["no-grammar", "grammar"])
def test_callers_on_lines_with_a_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grammar: bool
) -> None:
    if grammar:
        pytest.importorskip("tree_sitter_rust")
    else:
        monkeypatch.setattr(repo_map, "_rust_parser", lambda: None)

    payload = repo_map.build_symbol_callers("create_invoice", _project(tmp_path))

    assert _sites(payload["callers"]) == _EXPECTED


def test_text_fallback_reads_lifetimes_the_same_way(tmp_path: Path) -> None:
    source = _project(tmp_path) / "src" / "labelled.rs"

    _, calls = repo_map._regex_references_and_calls(source, "create_invoice")

    assert _sites(calls) == {site for site in _EXPECTED if site[0] == "labelled.rs"}


def test_text_fallback_keeps_single_quoted_js_strings_masked(tmp_path: Path) -> None:
    source = tmp_path / "a.js"
    source.write_text("const s = 'create_invoice(1)';\ncreate_invoice(2);\n", encoding="utf-8")

    _, calls = repo_map._regex_references_and_calls(source, "create_invoice")

    assert _sites(calls) == {("a.js", 2)}
