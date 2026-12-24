"""Rust module path rules: where `mod`, `self::`, `super::` and external names resolve."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import repo_map, session_resume_service, session_store
from tensor_grep.cli.repo_map_cache import request_graph_memo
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


@pytest.mark.parametrize("directory", ["tests", "examples", "benches"])
def test_a_session_rooted_in_a_target_directory_can_prepare(tmp_path: Path, directory: str) -> None:
    root = _crate(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "demo"\n',
            "src/lib.rs": "",
            f"{directory}/it.rs": "mod common;\nuse common::create;\nfn t() { create(); }\n",
            f"{directory}/common/mod.rs": "pub fn create() {}\n",
        },
    )
    session_root = str(root / directory)
    opened = session_store.open_session(session_root)
    prepared = session_resume_service.session_prepare(opened.session_id, "create", session_root)
    assert prepared["session_id"] == opened.session_id


@pytest.mark.parametrize("directory", ["tests", "examples", "benches"])
def test_a_session_root_without_a_visible_manifest_is_a_target_directory(
    tmp_path: Path, directory: str
) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "demo"\n',
        f"{directory}/it.rs": "mod common;\n",
        f"{directory}/common/mod.rs": "",
    }
    session = _crate(tmp_path, files) / directory
    with collect_content_receipts(authenticated_root=session):
        assert repo_map._rust_module_base_dir(session / "it.rs") == session
        found = repo_map._rust_module_candidates(session / "it.rs", "common", session)
        assert [c["confidence"] for c in found if Path(c["path"]).is_file()] == [1.0]


@pytest.mark.parametrize("beside", [True, False], ids=["both_files", "child_only"])
def test_a_session_rooted_in_a_module_folder_named_tests_is_not_a_target(
    tmp_path: Path, beside: bool
) -> None:
    files = {"Cargo.toml": "", "src/lib.rs": "mod tests;\n", "src/tests.rs": "mod a;\n"}
    files |= {"src/tests/a.rs": "mod b;\n", "src/tests/a/b.rs": ""}
    if beside:
        files["src/tests/b.rs"] = ""
    session = _crate(tmp_path, files) / "src" / "tests"
    with collect_content_receipts(authenticated_root=session):
        found = repo_map._rust_module_file_for_declaration(session / "a.rs", "b")
        assert found == session / "a" / "b.rs"


_TREE = {
    "src/lib.rs": "mod foo;\nmod dir;\n",
    "src/foo.rs": "mod bar;\nmod nest;\n",
    "src/foo/bar.rs": "mod deep;\n",
    "src/foo/bar/deep.rs": "",
    "src/foo/nest/mod.rs": "mod leaf;\n",
    "src/foo/nest/leaf/mod.rs": "",
    "src/dir/mod.rs": "mod sub;\n",
    "src/dir/sub.rs": "mod inner;\n",
    "src/dir/sub/inner.rs": "",
    # Decoys beside a non-mod.rs file: Rust never looks here for its children.
    "src/bar.rs": "",
    "src/nest.rs": "",
    "src/dir/inner.rs": "",
}


def _declared(root: Path, importer: str, name: str) -> str | None:
    found = repo_map._rust_module_file_for_declaration(root / importer, name)
    return found.relative_to(root).as_posix() if found else None


@pytest.mark.parametrize(
    ("importer", "name", "expected"),
    [
        ("src/lib.rs", "foo", "src/foo.rs"),
        ("src/foo.rs", "bar", "src/foo/bar.rs"),
        ("src/foo.rs", "nest::leaf", "src/foo/nest/leaf/mod.rs"),
        ("src/foo/bar.rs", "deep", "src/foo/bar/deep.rs"),
        ("src/dir/mod.rs", "sub::inner", "src/dir/sub/inner.rs"),
        ("src/dir/sub.rs", "inner", "src/dir/sub/inner.rs"),
        ("src/foo.rs", "missing", None),
    ],
)
def test_children_resolve_under_the_module_directory(
    tmp_path: Path, importer: str, name: str, expected: str | None
) -> None:
    assert _declared(_crate(tmp_path, _TREE), importer, name) == expected


@pytest.mark.parametrize(
    "crate_root", ["tests/it.rs", "examples/demo.rs", "benches/b.rs", "src/bin/tool.rs", "build.rs"]
)
def test_other_crate_roots_keep_their_modules_beside_them(tmp_path: Path, crate_root: str) -> None:
    parent = crate_root.rpartition("/")[0]
    helper = f"{parent}/common/mod.rs" if parent else "common/mod.rs"
    root = _crate(tmp_path, {"Cargo.toml": "", crate_root: "mod common;\n", helper: ""})
    assert _declared(root, crate_root, "common") == helper


def test_a_custom_target_keeps_its_sibling_modules(tmp_path: Path) -> None:
    root = _crate(tmp_path, {"Cargo.toml": "", "src/tool.rs": "mod b;\n", "src/b.rs": ""})
    assert _declared(root, "src/tool.rs", "b") == "src/b.rs"


def test_a_declared_file_in_a_target_directory_is_not_a_crate_root(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": "",
        "tests/it.rs": "mod helper;\n",
        "tests/helper.rs": "mod sub;\n",
        "tests/sub.rs": "",
        "tests/helper/sub.rs": "",
    }
    root = _crate(tmp_path, files)
    assert _declared(root, "tests/helper.rs", "sub") == "tests/helper/sub.rs"


@pytest.mark.parametrize("scope", [collect_content_receipts, request_graph_memo])
def test_a_target_directory_is_listed_and_scanned_once_per_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: Callable[[], Any]
) -> None:
    files = {"Cargo.toml": "", **{f"tests/t{n}.rs": "mod common;\n" for n in range(30)}}
    root = _crate(tmp_path, files)
    scans = _count_scans(monkeypatch)
    listings: list[Path] = []
    real_glob = Path.glob
    monkeypatch.setattr(
        Path, "glob", lambda self, *args: listings.append(self) or real_glob(self, *args)
    )
    with scope():
        for n in range(30):
            repo_map._rust_module_file_for_declaration(root / "tests" / f"t{n}.rs", "common")
    assert len(scans) == 30
    assert len(listings) == 1


@pytest.mark.parametrize("directory", ["tests", "examples", "benches", "src/bin"])
def test_session_prepare_survives_an_ignored_rust_file(tmp_path: Path, directory: str) -> None:
    root = _crate(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "demo"\n',
            ".gitignore": "scratch.rs\n",
            "src/lib.rs": "",
            f"{directory}/it.rs": "mod common;\nuse common::create;\nfn t() { create(); }\n",
            f"{directory}/common/mod.rs": "pub fn create() {}\n",
            f"{directory}/scratch.rs": "mod it;\n",
        },
    )
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    opened = session_store.open_session(str(root))
    prepared = session_resume_service.session_prepare(opened.session_id, "create", str(root))
    assert prepared["session_id"] == opened.session_id


def _resolve(root: Path, importer: str, module: str) -> dict[str, float]:
    """Existing candidate files and their confidence."""
    candidates = repo_map._rust_module_candidates(root / importer, module, root)
    return {
        Path(item["path"]).relative_to(root).as_posix(): item["confidence"]
        for item in candidates
        if Path(item["path"]).is_file()
    }


@pytest.mark.parametrize(
    ("importer", "module", "expected"),
    [
        ("src/foo/bar.rs", "super", "src/foo.rs"),
        ("src/foo/bar.rs", "super::nest", "src/foo/nest/mod.rs"),
        ("src/foo/bar/deep.rs", "super", "src/foo/bar.rs"),
        ("src/foo/bar/deep.rs", "super::super", "src/foo.rs"),
        ("src/foo/bar/deep.rs", "super::super::super", "src/lib.rs"),
        ("src/foo/bar/deep.rs", "super::super::nest::leaf", "src/foo/nest/leaf/mod.rs"),
        ("src/foo/nest/mod.rs", "super", "src/foo.rs"),
        ("src/foo/nest/leaf/mod.rs", "super", "src/foo/nest/mod.rs"),
        ("src/dir/mod.rs", "super", "src/lib.rs"),
        ("src/foo.rs", "super", "src/lib.rs"),
        ("src/foo.rs", "super::dir", "src/dir/mod.rs"),
        ("src/foo.rs", "self", "src/foo.rs"),
        ("src/foo.rs", "self::bar::deep", "src/foo/bar/deep.rs"),
        ("src/foo/bar.rs", "self::super::super::dir", "src/dir/mod.rs"),
        ("src/foo/bar.rs", "super::missing", None),
        ("src/foo/bar.rs", "super::bar::missing", None),
        # There is nothing above a crate root.
        ("src/lib.rs", "super", None),
        ("src/foo.rs", "super::super", None),
        ("src/foo.rs", "super::super::outside", None),
    ],
)
def test_super_and_self_walk_modules_not_directories(
    tmp_path: Path, importer: str, module: str, expected: str | None
) -> None:
    root = _crate(tmp_path, {**_TREE, "Cargo.toml": "", "outside.rs": ""})
    assert _resolve(root, importer, module) == ({expected: 1.0} if expected else {})


@pytest.mark.parametrize(
    ("lib", "main", "expected"),
    [
        ("", "mod cli;\n", {"src/main.rs": 1.0}),
        ("mod cli;\n", "", {"src/lib.rs": 1.0}),
        ("", "", {"src/lib.rs": 0.2, "src/main.rs": 0.2}),
    ],
)
def test_super_picks_the_root_that_declares_the_child(
    tmp_path: Path, lib: str, main: str, expected: dict[str, float]
) -> None:
    root = _crate(tmp_path, {"src/lib.rs": lib, "src/main.rs": main, "src/cli.rs": ""})
    assert _resolve(root, "src/cli.rs", "super") == expected


def test_super_inside_an_inline_module_counts_the_inline_levels(tmp_path: Path) -> None:
    source = """\
use super::nest;
mod tests {
    use super::*;
    use super::bar;
    use super::super::dir;
    mod more {
        use super::super::*;
        use self::helper::x;
    }
}
use self::bar as after;
"""
    modules = [item["module"] for item in repo_map._rust_use_bindings(source)]
    assert modules == [
        "super",
        "self",
        "self",
        "super",
        "self",
        "self::tests::more::helper",
        "self",
    ]
    root = _crate(tmp_path, {**_TREE, "src/foo.rs": source})
    assert _resolve(root, "src/foo.rs", modules[1]) == {"src/foo.rs": 1.0}


def test_inline_spans_are_scanned_once_per_file(monkeypatch: pytest.MonkeyPatch) -> None:
    from tensor_grep.cli import repo_map_lang_rust

    scans: list[int] = []
    real = repo_map_lang_rust._rust_scan_modules
    monkeypatch.setattr(
        repo_map_lang_rust, "_rust_scan_modules", lambda code: scans.append(1) or real(code)
    )
    source = "".join(f"pub mod m{n} {{ use super::root; }}\n" for n in range(50))
    assert len(repo_map._rust_use_bindings(source)) == 50
    assert len(scans) == 1
