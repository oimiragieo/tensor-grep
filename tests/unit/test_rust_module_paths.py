"""Rust module path rules: where `mod`, `self::`, `super::` and external names resolve."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map
from tensor_grep.cli.symbols_cache import collect_content_receipts


def _crate(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root.resolve()


def test_mod_declarations_cover_visibility_attributes_and_inline_nesting() -> None:
    source = """\
pub(crate) mod a;
pub(super) mod b;
pub(in crate::a) mod c;
#[cfg(test)]
mod d;
#[allow(dead_code)] pub mod e;
cfg_if! { if #[cfg(unix)] { mod f; } }
// mod commented;
/*
mod blocked;
*/
const S: &str = "
mod stringed;
";
const R: &str = r#"
mod rawed;
"#;
const Q: char = '{';
const T: [char; 2] = ['\\'', '"'];
fn lifetimes<'a>(x: &'a str) {}
mod inline {
    mod child;
    pub mod deeper { pub(crate) mod leaf; }
}
#[path = "elsewhere.rs"]
mod moved;
"""
    assert repo_map._rust_mod_declarations(source) == [
        *"abcdef",
        "inline::child",
        "inline::deeper::leaf",
        "moved",
    ]


def test_a_path_attribute_keeps_the_declared_module_name(tmp_path: Path) -> None:
    root = _crate(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["app", "dep"]\n',
            "app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\ndep = { path = "../dep" }\n',
            "app/src/lib.rs": "use dep::foo::create;\nfn t() { create(); }\n",
            "dep/Cargo.toml": '[package]\nname = "dep"\n',
            "dep/src/lib.rs": '#[path = "foo.rs"]\npub mod foo;\n',
            "dep/src/foo.rs": "pub fn create() {}\n",
        },
    )
    importer, target = root / "app" / "src" / "lib.rs", root / "dep" / "src" / "foo.rs"
    found = repo_map._rust_module_candidates(importer, "dep::foo", root)
    existing = [(c["path"], c["confidence"]) for c in found if Path(c["path"]).is_file()]
    assert existing == [(str(target), 0.92)]
    assert repo_map._file_imports_symbol_from_definition(str(importer), "create", str(target), root)


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from tensor_grep.cli import repo_map_rust_modules

    scans: list[str] = []
    real = repo_map_rust_modules._rust_scan_modules
    monkeypatch.setattr(
        repo_map_rust_modules,
        "_rust_scan_modules",
        lambda code: scans.append(code) or real(code),
    )
    return scans


def test_file_facts_are_scanned_once_per_receipt_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli import repo_map_rust_modules

    path = _crate(tmp_path, {"a.rs": "mod b;\n"}) / "a.rs"
    scans = _count_scans(monkeypatch)
    for _ in range(2):
        with collect_content_receipts() as receipts:
            for _ in range(10):
                assert repo_map_rust_modules._rust_file_facts(path)[1][0] == ["b"]
        assert receipts, "a memo hit must never replace the receipted first read"
    assert len(scans) == 2
