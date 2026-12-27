"""Rust module path rules: where `mod`, `self::`, `super::` and external names resolve."""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tensor_grep.cli import (
    repo_map,
    repo_map_lang_rust,
    session_resume_service,
    session_store,
    symbols_cache,
)
from tensor_grep.cli.agent import context_pack
from tensor_grep.cli.repo_map_cache import request_graph_memo
from tensor_grep.cli.symbols_cache import collect_content_receipts


def _crate(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root.resolve()


def test_mod_declarations_cover_visibility_attributes_and_inline_nesting(tmp_path: Path) -> None:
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
    path = tmp_path / "lib.rs"
    path.write_text(source, encoding="utf-8")
    assert repo_map._rust_file_facts(path)[1][0] == [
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


@pytest.mark.parametrize("name", ["inline", "commented"])
def test_a_file_no_mod_line_names_is_only_a_guess(tmp_path: Path, name: str) -> None:
    lib = "mod inline {}\n// mod commented;\n"
    root = _crate(tmp_path, {"src/lib.rs": lib, f"src/{name}.rs": ""})
    assert _resolve(root, "src/lib.rs", name) == {f"src/{name}.rs": 0.2}


def _match(root: Path, module: str, definition: str) -> dict[str, Any]:
    return repo_map._rust_module_match_details(
        root / "src" / "app.rs", module, str(root / definition), root
    )


@pytest.mark.parametrize(
    ("statement", "definition", "confidence"),
    [
        ("use std::info;", "src/util/std.rs", 0.0),
        # `core` is an ordinary local name, so the guess stays.
        ("use core::de::info;", "src/core/de.rs", 0.2),
    ],
)
def test_only_std_never_partially_matches_a_file_of_this_crate(
    tmp_path: Path, statement: str, definition: str, confidence: float
) -> None:
    files = {"src/lib.rs": "mod app;\n", "src/app.rs": f"{statement}\n"}
    root = _crate(tmp_path, {**files, definition: "pub fn info() {}\n"})
    importer, target = root / "src" / "app.rs", str(root / definition)

    match = _match(root, statement[4:].rsplit("::", 1)[0], definition)
    assert (match["matched"], match["confidence"]) == (confidence > 0, confidence)
    assert repo_map._file_imports_symbol_from_definition(str(importer), "info", target, root) is (
        confidence > 0
    )


@pytest.mark.parametrize(
    "shadow",
    ["mod std {}", "use crate::util::std;", "use a::b as std;", "use super::*;"],
)
def test_a_local_name_shadows_the_sysroot(tmp_path: Path, shadow: str) -> None:
    files = {"src/lib.rs": "", "src/app.rs": f"{shadow}\nuse std::info;\n"}
    root = _crate(tmp_path, {**files, "src/util/std.rs": ""})
    assert _match(root, "std", "src/util/std.rs")["confidence"] == 0.2


def test_a_declared_dependency_is_not_proof_of_an_external_crate(tmp_path: Path) -> None:
    manifest = '[package]\nname = "demo"\n[dependencies]\nlog = "0.4"\n'
    files = {"Cargo.toml": manifest, "src/lib.rs": "", "src/app.rs": "use log::info;\n"}
    root = _crate(tmp_path, {**files, "src/util/log.rs": "pub fn info() {}\n"})
    assert _match(root, "log", "src/util/log.rs")["confidence"] == 0.2


@pytest.mark.parametrize(
    ("manifest", "crate_name"),
    [
        ('[package]\nname = "my-demo"\n', "my_demo"),
        ('[package]\nname = "demo"\n[lib]\nname = "core_api"\n', "core_api"),
    ],
)
def test_the_packages_own_library_name_resolves(
    tmp_path: Path, manifest: str, crate_name: str
) -> None:
    files = {"Cargo.toml": manifest, "src/lib.rs": "mod billing;\n", "src/billing.rs": ""}
    root = _crate(tmp_path, {**files, "src/main.rs": ""})
    assert _resolve(root, "src/main.rs", f"{crate_name}::billing") == {"src/billing.rs": 0.92}


_DEF = "pub fn create() {}\n"
_USE_MK = "use core::create as mk;\nfn main() { mk(); }\n"


def _renamed_core(main: str, lib: str, definition: str) -> dict[str, str]:
    return {
        "app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\n'
        'core = { package = "my-core", path = "../core" }\n',
        "app/src/main.rs": main,
        "core/Cargo.toml": '[package]\nname = "my-core"\n',
        "core/src/lib.rs": lib,
        definition: _DEF,
    }


@pytest.mark.parametrize(
    ("files", "importer", "definition"),
    [
        (_renamed_core(_USE_MK, _DEF, "core/src/lib.rs"), "app/src/main.rs", "core/src/lib.rs"),
        (
            _renamed_core(
                "use core::billing::create;\nfn main() { create(); }\n",
                "pub mod billing;\n",
                "core/src/billing.rs",
            ),
            "app/src/main.rs",
            "core/src/billing.rs",
        ),
        (
            {
                "Cargo.toml": '[workspace]\nmembers = ["app", "test"]\n',
                "app/Cargo.toml": '[package]\nname = "app"\n'
                '[dependencies]\ntest = { path = "../test" }\n',
                "app/src/main.rs": "use test::create as mk;\nfn main() { mk(); }\n",
                "test/Cargo.toml": '[package]\nname = "test"\n',
                "test/src/lib.rs": _DEF,
            },
            "app/src/main.rs",
            "test/src/lib.rs",
        ),
        # 2015 edition: only main.rs declares the module, and a lib.rs exists too.
        (
            {
                "src/lib.rs": "",
                "src/main.rs": "mod core;\nmod app;\nfn main() {}\n",
                "src/core.rs": _DEF,
                "src/app/mod.rs": "use core::create as mk;\nfn run() { mk(); }\n",
            },
            "src/app/mod.rs",
            "src/core.rs",
        ),
    ],
    ids=["renamed_dependency", "renamed_dependency_module", "library_named_test", "main_rs_mod"],
)
def test_a_local_crate_named_like_the_sysroot_keeps_its_caller_and_edge(
    tmp_path: Path, files: dict[str, str], importer: str, definition: str
) -> None:
    root = _crate(tmp_path, files)
    callers = repo_map.build_symbol_callers("create", root)["callers"]
    assert any(Path(str(row["file"])).resolve() == root / importer for row in callers)
    assert repo_map._file_imports_symbol_from_definition(
        str(root / importer), "create", str(root / definition), root
    )


@pytest.mark.parametrize("use", ["use test::prelude::create as mk;"])
def test_a_workspace_library_named_test_keeps_a_re_exported_caller(
    tmp_path: Path, use: str
) -> None:
    root = _crate(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["app", "test"]\n',
            "app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\ntest = { path = "../test" }\n',
            "app/src/main.rs": f"{use}\nfn main() {{ mk(); }}\n",
            "test/Cargo.toml": '[package]\nname = "test"\n',
            "test/src/lib.rs": "mod billing;\npub mod prelude { pub use super::billing::create; }\n",
            "test/src/billing.rs": _DEF,
        },
    )
    callers = repo_map.build_symbol_callers("create", root)["callers"]
    assert any(Path(str(row["file"])).resolve() == root / "app/src/main.rs" for row in callers)


def _std_or_core_root(root_file: str, manifest: str) -> tuple[dict[str, str], str, str]:
    """A 2015-edition crate root that no file name reveals, declaring its own `core`."""
    directory = root_file.rpartition("/")[0]
    importer, definition = f"{directory}/app/mod.rs", f"{directory}/core.rs"
    files = {
        "Cargo.toml": manifest,
        "src/lib.rs": "",
        root_file: "mod core;\nmod app;\nfn main() {}\n",
        definition: _DEF,
        importer: "use core::create as mk;\nfn run() { mk(); }\n",
    }
    return files, importer, definition


_DEMO = '[package]\nname = "demo"\n'
_USE_STD = "use std::create as mk;\nfn run() { mk(); }\n"


@pytest.mark.parametrize(
    ("files", "importer", "definition"),
    [
        _std_or_core_root("src/bin/tool/main.rs", _DEMO),
        _std_or_core_root("tests/it/main.rs", _DEMO),
        _std_or_core_root("code/demo.rs", _DEMO + '[lib]\npath = "code/demo.rs"\n'),
    ],
    ids=["bin_directory_root", "tests_directory_root", "custom_lib_path"],
)
def test_core_is_never_external_whatever_the_crate_root_is(
    tmp_path: Path, files: dict[str, str], importer: str, definition: str
) -> None:
    root = _crate(tmp_path, files)
    callers = repo_map.build_symbol_callers("create", root)["callers"]
    assert any(Path(str(row["file"])).resolve() == root / importer for row in callers)
    assert repo_map._file_imports_symbol_from_definition(
        str(root / importer), "create", str(root / definition), root
    )


@pytest.mark.parametrize(
    ("files", "importer"),
    [
        (
            {
                "app/Cargo.toml": '[package]\nname = "app"\n'
                '[dependencies]\nbilling = { path = "../billing" }\n',
                "app/src/main.rs": "use core::create as mk;\nfn run() { mk(); }\n",
                "billing/Cargo.toml": '[package]\nname = "billing"\n[lib]\nname = "core"\n',
                "billing/src/lib.rs": _DEF,
            },
            "app/src/main.rs",
        ),
        (
            {
                "app/Cargo.toml": '[package]\nname = "app"\n'
                '[dependencies]\ncompat = { path = "../compat" }\n',
                "app/src/lib.rs": "#![no_std]\nextern crate compat as std;\nmod app;\n",
                "app/src/app.rs": _USE_STD,
                "compat/Cargo.toml": '[package]\nname = "compat"\n',
                "compat/src/lib.rs": _DEF,
            },
            "app/src/app.rs",
        ),
        (
            {
                "app/Cargo.toml": '[package]\nname = "app"\n'
                '[dependencies]\nstd = { package = "shim", path = "../shim" }\n',
                "app/src/main.rs": _USE_STD,
                "shim/Cargo.toml": '[package]\nname = "shim"\n',
                "shim/src/lib.rs": _DEF,
            },
            "app/src/main.rs",
        ),
    ],
    ids=["dependency_lib_named_core", "extern_crate_as_std", "dependency_renamed_std"],
)
def test_a_crate_reached_through_a_sysroot_name_keeps_its_caller(
    tmp_path: Path, files: dict[str, str], importer: str
) -> None:
    root = _crate(tmp_path, files)
    callers = repo_map.build_symbol_callers("create", root)["callers"]
    assert any(Path(str(row["file"])).resolve() == root / importer for row in callers)


_DEF_PUB = "pub fn create() {}\n"


@pytest.mark.parametrize(
    ("files", "module", "definition"),
    [
        (
            {"a.rs": "mod b;\nuse b::create;\n", "a/b.rs": _DEF_PUB, "b.rs": _DEF_PUB},
            "b",
            "a/b.rs",
        ),
        ({"a.rs": "mod b;\nuse b::create;\n", "a/b.rs": _DEF_PUB}, "b", "a/b.rs"),
        ({"a.rs": "use super::b::create;\n", "b.rs": _DEF_PUB}, "super::b", "b.rs"),
    ],
    ids=["both_files", "child_only", "super"],
)
def test_a_session_rooted_in_src_tests_keeps_the_right_edge(
    tmp_path: Path, files: dict[str, str], module: str, definition: str
) -> None:
    layout = {"Cargo.toml": "", "src/lib.rs": "mod tests;\n", "src/tests.rs": "mod a;\nmod b;\n"}
    layout |= {f"src/tests/{name}": text for name, text in files.items()}
    session = _crate(tmp_path, layout) / "src" / "tests"
    target = session / definition
    with collect_content_receipts(authenticated_root=session):
        found = repo_map._rust_module_candidates(session / "a.rs", module, session)
        existing = [(c["path"], c["confidence"]) for c in found if Path(c["path"]).is_file()]
        assert existing == [(str(target), 1.0)]
        assert repo_map._file_imports_symbol_from_definition(
            str(session / "a.rs"), "create", str(target), session
        )


_STD_SHIM = 'std = { package = "shim", path = "../shim" }\n'


@pytest.mark.parametrize(
    ("manifest", "kept"),
    [
        (_DEMO + '[features]\ndefault = ["std"]\nstd = []\n', False),
        (_DEMO + "[dependencies]\n" + _STD_SHIM, True),
        (_DEMO + "[dev-dependencies]\n" + _STD_SHIM, True),
        (_DEMO + "[build-dependencies]\n" + _STD_SHIM, True),
        (_DEMO + "[target.'cfg(unix)'.dependencies]\n" + _STD_SHIM, True),
        (_DEMO + '[lib]\nname = "std"\n', True),
        ('[package]\nname = "std"\n', True),
        (_DEMO + "[dependencies]\n" + _STD_SHIM + "broken =\n", True),
    ],
    ids=["feature", "dependency", "dev", "build", "target", "lib_name", "package", "unparseable"],
)
def test_the_manifest_decides_whether_std_may_be_local(
    tmp_path: Path, manifest: str, kept: bool
) -> None:
    files = {
        "Cargo.toml": manifest,
        "src/lib.rs": "pub mod os { pub fn create() {} }\n",
        "tests/t.rs": "use std::os::create as mk;\nfn run() { mk(); }\n",
    }
    root = _crate(tmp_path, files)
    callers = repo_map.build_symbol_callers("create", root)["callers"]
    assert any(Path(str(r["file"])).resolve() == root / "tests/t.rs" for r in callers) is kept


def test_module_files_are_read_once_across_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _crate(tmp_path, {"Cargo.toml": "", "src/lib.rs": "mod a;\n", "src/a.rs": ""})
    reads: list[str] = []
    real = repo_map._read_text_with_receipt
    monkeypatch.setattr(
        repo_map,
        "_read_text_with_receipt",
        lambda path: reads.append(Path(path).name) or real(path),
    )
    for _ in range(25):
        repo_map._rust_module_candidates(root / "src" / "a.rs", "b::c", root)
    modules = [name for name in reads if name.endswith(".rs")]
    assert len(modules) == len(set(modules)), reads


@pytest.mark.parametrize("search", ["build_symbol_callers", "build_symbol_refs"])
def test_one_search_lists_a_target_directory_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, search: str
) -> None:
    source = "mod common;\nuse common::create;\nfn t() { create(); }\n"
    files = {"Cargo.toml": "", "src/lib.rs": "", "tests/common/mod.rs": "pub fn create() {}\n"}
    root = _crate(tmp_path, {**files, **{f"tests/t{n}.rs": source for n in range(6)}})
    listings: list[Path] = []
    real_glob = Path.glob

    def counting_glob(self: Path, pattern: str) -> Any:
        if self == root / "tests" and pattern == "*.rs":
            listings.append(self)
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", counting_glob)
    # Once per search and again for the next one: nothing outlives a search.
    for searches in (1, 2):
        getattr(repo_map, search)("create", root)
        assert len(listings) == searches


_ITEM_CRATE = {
    "Cargo.toml": '[package]\nname = "x"\n',
    "src/lib.rs": "pub mod billing;\nmod client;\n",
    "src/billing.rs": "pub fn create() {}\n",
}


@pytest.mark.parametrize(
    "statement",
    [
        "use crate::billing::create;",
        "use crate::billing::create as mk;",
        "use crate::billing;",
        "use crate::billing::{create, other};",
        "use crate::billing::{self as b, create};",
        "use crate::{billing::create};",
        "use crate::billing::*;",
        "use super::billing::create;",
        "mod t {\n    use super::super::billing::create;\n}",
    ],
)
def test_an_item_import_reaches_the_module_that_declares_it(tmp_path: Path, statement: str) -> None:
    root = _crate(tmp_path, {**_ITEM_CRATE, "src/client.rs": f"{statement}\n"})
    client, billing = root / "src" / "client.rs", root / "src" / "billing.rs"

    imports = repo_map.build_file_imports(client)
    assert imports["resolved_files"] == [str(billing)]
    assert imports["unresolved"] == []
    importers = repo_map.build_file_importers(billing, root)
    assert importers["importer_files"] == [str(client)]


@pytest.mark.parametrize("statement", ["use super::*;", "use super::create;"])
def test_super_in_an_inline_module_is_not_an_import_of_the_parent_file(
    tmp_path: Path, statement: str
) -> None:
    body = f"pub fn create() {{}}\nmod billing_tests {{\n    {statement}\n}}\n"
    root = _crate(tmp_path, {**_ITEM_CRATE, "src/billing.rs": body, "src/client.rs": "\n"})

    importers = repo_map.build_file_importers(root / "src" / "lib.rs", root)
    assert importers["importer_files"] == []
    assert importers["resolution_gaps"] == []


def test_an_unresolved_local_import_leaves_an_empty_importers_answer_incomplete(
    tmp_path: Path,
) -> None:
    client = "use crate::generated::billing::Kind::Card;\n"
    root = _crate(tmp_path, {**_ITEM_CRATE, "src/client.rs": client})

    importers = repo_map.build_file_importers(root / "src" / "billing.rs", root)
    assert importers["importer_files"] == []
    assert importers["result_incomplete"] is True
    assert [gap["files_sample"] for gap in importers["resolution_gaps"]] == [["src/client.rs"]]


@pytest.mark.parametrize(
    "statement",
    [
        "use tracing::info;",
        "use tracing::{info, warn};",
        "use tracing::{self};",
        "use tracing::*;",
        "use serde::Serialize;",
    ],
)
def test_an_external_crate_import_is_not_an_item_of_a_local_file(
    tmp_path: Path, statement: str
) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n[dependencies]\ntracing = "1"\nserde = "1"\n',
        "src/lib.rs": "mod tracing;\nmod svc;\n",
        "src/tracing.rs": "pub fn info() {}\n",
        "src/svc/mod.rs": "mod h;\n",
        "src/svc/serde.rs": "pub struct Serialize;\n",
        "src/svc/h.rs": f"{statement}\n",
    }
    root = _crate(tmp_path, files)

    imports = repo_map.build_file_imports(root / "src" / "svc" / "h.rs")
    assert imports["resolved_files"] == []
    assert imports["external_modules"] and imports["unresolved"] == []
    for target in ("src/tracing.rs", "src/svc/serde.rs"):
        edges = repo_map.build_file_importers(root / target, root)["importers"]
        # A glob keeps the older 0.2 name-suffix guess; it never becomes a resolved edge.
        guess = [0.2] if statement == "use tracing::*;" and target == "src/tracing.rs" else []
        assert [edge["resolution_confidence"] for edge in edges] == guess


@pytest.mark.parametrize("statement", ["use crate::billing::create;", "use crate::billing;"])
def test_a_mod_rs_target_finds_its_importers(tmp_path: Path, statement: str) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": "pub mod billing;\nmod client;\n",
        "src/billing/mod.rs": "pub fn create() {}\n",
        "src/client.rs": f"{statement}\n",
    }
    root = _crate(tmp_path, files)

    importers = repo_map.build_file_importers(root / "src" / "billing" / "mod.rs", root)
    assert importers["importer_files"] == [str(root / "src" / "client.rs")]


@pytest.mark.parametrize("crate_root", ["lib.rs", "main.rs"])
def test_a_crate_root_target_finds_its_item_importers(tmp_path: Path, crate_root: str) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        f"src/{crate_root}": "mod client;\npub fn create() {}\n",
        "src/client.rs": "use crate::create;\n",
    }
    root = _crate(tmp_path, files)

    importers = repo_map.build_file_importers(root / "src" / crate_root, root)
    assert importers["importer_files"] == [str(root / "src" / "client.rs")]


def test_a_raw_identifier_module_resolves(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": "mod r#type;\nmod client;\n",
        "src/type.rs": "pub fn f() {}\n",
        "src/client.rs": "use crate::r#type::f;\n",
    }
    root = _crate(tmp_path, files)

    imports = repo_map.build_file_imports(root / "src" / "client.rs")
    assert imports["resolved_files"] == [str(root / "src" / "type.rs")]
    importers = repo_map.build_file_importers(root / "src" / "type.rs", root)
    assert importers["importer_files"] == [str(root / "src" / "client.rs")]


def test_importers_resolves_each_import_path_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = "use crate::billing::create;\nuse crate::billing::other;\n"
    root = _crate(tmp_path, {**_ITEM_CRATE, "src/client.rs": client})
    built: list[tuple[str, str]] = []
    real = repo_map_lang_rust._rust_build_module_candidates

    def counting(importer: Path, module: str, repo_root: Any = None) -> Any:
        built.append((str(importer), module))
        return real(importer, module, repo_root)

    monkeypatch.setattr(repo_map_lang_rust, "_rust_build_module_candidates", counting)
    repo_map.build_file_importers(root / "src" / "billing.rs", root)

    assert built and len(built) == len(set(built))


_OWN_PACKAGE = {
    "Cargo.toml": '[package]\nname = "my-app"\n',
    "src/lib.rs": "pub mod billing;\n",
    "src/billing.rs": "pub fn create() {}\n",
}


@pytest.mark.parametrize(
    "statement",
    [
        "use my_app::billing::create;",
        "use my_app::billing::create as mk;",
        "use my_app::billing::{create, other};",
        "use my_app::billing::{\n    create, // one\n    other,\n};",
    ],
)
def test_the_packages_own_name_reaches_the_item_from_its_targets(
    tmp_path: Path, statement: str
) -> None:
    targets = {"src/main.rs": f"{statement}\n", "tests/it.rs": f"{statement}\n"}
    root = _crate(tmp_path, {**_OWN_PACKAGE, **targets})

    importers = repo_map.build_file_importers(root / "src" / "billing.rs", root)
    assert importers["importer_files"] == sorted(str(root / name) for name in targets)


def test_a_workspace_member_name_reaches_the_item(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app", "dep"]\n',
        "app/Cargo.toml": '[package]\nname = "app"\n',
        "app/src/lib.rs": "use dep::billing::{\n    create,\n};\n",
        "dep/Cargo.toml": '[package]\nname = "dep"\n',
        "dep/src/lib.rs": "pub mod billing;\n",
        "dep/src/billing.rs": "pub fn create() {}\n",
    }
    root = _crate(tmp_path, files)

    importers = repo_map.build_file_importers(root / "dep" / "src" / "billing.rs", root)
    assert importers["importer_files"] == [str(root / "app" / "src" / "lib.rs")]


def test_a_multi_line_brace_import_is_extracted(tmp_path: Path) -> None:
    client = "use crate::billing::{\n    create,\n    other,\n};\n"
    root = _crate(tmp_path, {**_ITEM_CRATE, "src/client.rs": client})

    importers = repo_map.build_file_importers(root / "src" / "billing.rs", root)
    assert importers["importer_files"] == [str(root / "src" / "client.rs")]


@pytest.mark.parametrize("bin_root", ["src/main.rs", "src/bin/tool.rs", "src/bin/tool/main.rs"])
def test_crate_in_a_bin_root_is_not_the_library(tmp_path: Path, bin_root: str) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": "pub fn create() {}\n",
        bin_root: "use crate::create;\nfn create() {}\n",
    }
    root = _crate(tmp_path, files)

    assert repo_map.build_file_importers(root / "src" / "lib.rs", root)["importer_files"] == []
    assert repo_map.build_file_imports(root / bin_root)["resolved_files"] == []


def test_the_symbol_cache_key_carries_the_extractor_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def key() -> str:
        return symbols_cache.entry_key_for_digest(
            tmp_path,
            tmp_path / "a.rs",
            "0" * 64,
            scope=tmp_path,
            max_bytes=1,
            ignore_policy=[],
        )

    def options() -> dict[str, Any]:
        generation = symbols_cache.SymbolGeneration(
            tmp_path,
            scope=tmp_path,
            max_bytes=1,
            ignore_policy=[],
            deadline=None,
            persist_cache=False,
        )
        return generation._options(tmp_path / "a.rs")

    before = key(), options()
    monkeypatch.setattr(symbols_cache, "_EXTRACTOR_VERSION", -1)
    assert key() != before[0]
    assert options() != before[1]


@pytest.mark.parametrize(
    "statement",
    ["use tracing::info;", "use tracing::*;", "use tracing::{self, info};", "use tracing;"],
)
def test_beside_a_module_of_that_name_a_sibling_file_sees_the_workspace_member(
    tmp_path: Path, statement: str
) -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app", "tracing"]\n',
        "app/Cargo.toml": '[package]\nname = "app"\n',
        "app/src/lib.rs": "mod tracing;\nmod user;\n",
        "app/src/tracing.rs": "pub fn other() {}\n",
        "app/src/user.rs": f"{statement}\n",
        "tracing/Cargo.toml": '[package]\nname = "tracing"\n',
        "tracing/src/lib.rs": "pub fn info() {}\n",
    }
    root = _crate(tmp_path, files)

    local = repo_map.build_file_importers(root / "app" / "src" / "tracing.rs", root)
    assert str(root / "app" / "src" / "user.rs") not in local["importer_files"]
    member = repo_map.build_file_importers(root / "tracing" / "src" / "lib.rs", root)
    assert member["importer_files"] == [str(root / "app" / "src" / "user.rs")]


@pytest.mark.parametrize("member", ["config", "other"])
@pytest.mark.parametrize(
    "statement",
    [
        "use config::Settings;",
        "use config::*;",
        "use config::{self, Settings};",
        "use config as c;",
    ],
)
def test_a_module_the_file_declares_wins_over_a_crate_of_that_name(
    tmp_path: Path, statement: str, member: str
) -> None:
    files = {
        "Cargo.toml": f'[workspace]\nmembers = ["app", "{member}"]\n',
        "app/Cargo.toml": '[package]\nname = "app"\n',
        "app/src/main.rs": f"mod config;\n{statement}\nfn main() {{}}\n",
        "app/src/config.rs": "pub struct Settings;\n",
        f"{member}/Cargo.toml": f'[package]\nname = "{member}"\n',
        f"{member}/src/lib.rs": "pub struct Settings;\n",
    }
    root = _crate(tmp_path, files)

    crate = repo_map.build_file_importers(root / member / "src" / "lib.rs", root)
    assert crate["importer_files"] == []
    local = repo_map.build_file_importers(root / "app" / "src" / "config.rs", root)
    confidence = [e["resolution_confidence"] for e in local["importers"] if e["line"] == 2]
    assert confidence == [1.0]


def test_an_inline_module_does_not_see_the_module_its_parent_declares(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app", "config"]\n',
        "app/Cargo.toml": '[package]\nname = "app"\n',
        "app/src/lib.rs": "mod config;\nmod tests {\n    use config::Settings;\n}\n",
        "app/src/config.rs": "\n",
        "config/Cargo.toml": '[package]\nname = "config"\n',
        "config/src/lib.rs": "pub struct Settings;\n",
    }
    root = _crate(tmp_path, files)

    crate = repo_map.build_file_importers(root / "config" / "src" / "lib.rs", root)
    assert [edge["line"] for edge in crate["importers"]] == [3]


def test_crate_in_a_file_no_known_root_declares_is_only_a_guess(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n[[bin]]\nname = "s"\npath = "src/s/main.rs"\n',
        "src/lib.rs": "pub struct Opt;\n",
        "src/s/main.rs": "mod args;\nstruct Opt;\nfn main() {}\n",
        "src/s/args.rs": "use crate::Opt;\n",
    }
    root = _crate(tmp_path, files)

    importers = repo_map.build_file_importers(root / "src" / "lib.rs", root)["importers"]
    assert [edge["resolution_confidence"] for edge in importers] == [0.2]


@pytest.mark.parametrize(
    ("beside", "confidence"),
    [
        ("mod config { pub struct Settings; }", 0.2),
        ("use crate::a::config;", 0.2),
        ("use crate::a::{b, config};", 0.2),
        ("use sdk::config;", 0.2),
        ("use crate::config::Other;", 0.92),
        ("fn f() { <X as config::T>::g() }", 0.92),
        ("use super::*;", 0.92),
    ],
)
def test_a_local_name_like_the_crate_makes_the_crate_a_guess(
    tmp_path: Path, beside: str, confidence: float
) -> None:
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["app", "config"]\n',
        "app/Cargo.toml": '[package]\nname = "app"\n',
        "app/src/lib.rs": "mod user;\n",
        "app/src/user.rs": f"{beside}\nuse config::Settings;\n",
        "config/Cargo.toml": '[package]\nname = "config"\n',
        "config/src/lib.rs": "pub struct Settings;\n",
    }
    root = _crate(tmp_path, files)

    importers = repo_map.build_file_importers(root / "config" / "src" / "lib.rs", root)
    assert [e["resolution_confidence"] for e in importers["importers"]] == [confidence]


@pytest.mark.parametrize("module", ["invoice.rs", "invoice/mod.rs"])
def test_a_type_is_not_the_module_file_that_differs_only_in_case(
    tmp_path: Path, module: str
) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": "mod billing;\nmod user;\n",
        "src/billing/mod.rs": "mod invoice;\npub use invoice::Invoice;\n",
        f"src/billing/{module}": "pub struct Invoice;\n",
        "src/user.rs": "use crate::billing::Invoice;\n",
    }
    root = _crate(tmp_path, files)
    user = str(root / "src" / "user.rs")

    found = repo_map.build_file_importers(root / "src" / "billing" / module, root)
    assert user not in found["importer_files"]
    found = repo_map.build_file_importers(root / "src" / "billing" / "mod.rs", root)
    assert user in found["importer_files"]


def test_a_use_of_a_module_at_a_custom_path_is_unresolved_not_external(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": '#[path = "elsewhere.rs"]\nmod imp;\nuse imp::S;\n',
        "src/elsewhere.rs": "pub struct S;\n",
    }
    root = _crate(tmp_path, files)

    imports = repo_map.build_file_imports(root / "src" / "lib.rs")["imports"]
    assert [e["external"] for e in imports if e["module"] == "imp::S"] == [False]


def test_import_aliases_of_a_huge_group_stay_bounded() -> None:
    group = "crate::{" + ", ".join(f"item{index}" for index in range(2000)) + "}"

    assert len(context_pack._import_alias_candidates(group)) < 2000 * 33


def test_crate_in_a_module_only_main_declares_is_the_binary(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": "pub fn f() {}\n",
        "src/main.rs": "mod cli;\nstruct Args;\nfn main() {}\n",
        "src/cli.rs": "use crate::Args;\n",
    }
    root = _crate(tmp_path, files)

    assert repo_map.build_file_importers(root / "src" / "lib.rs", root)["importer_files"] == []
    importers = repo_map.build_file_importers(root / "src" / "main.rs", root)
    assert importers["importer_files"] == [str(root / "src" / "cli.rs")]


@pytest.mark.parametrize("beside", ["src/lib.rs", "src/main.rs"])
@pytest.mark.parametrize(
    ("bin_root", "module"),
    [("src/bin/tool/main.rs", "src/bin/tool/args.rs"), ("src/bin/tool.rs", "src/bin/args.rs")],
)
def test_crate_in_a_module_of_a_src_bin_target_is_that_target(
    tmp_path: Path, bin_root: str, module: str, beside: str
) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        beside: "struct Opt;\nmod cfg;\n",
        "src/cfg.rs": "\n",
        bin_root: "mod args;\nstruct Opt;\n",
        module: "use crate::Opt;\nuse crate::cfg;\n",
    }
    root = _crate(tmp_path, files)

    for other in (beside, "src/cfg.rs"):
        found = repo_map.build_file_importers(root / other, root)["importer_files"]
        assert str(root / module) not in found
    importers = repo_map.build_file_importers(root / bin_root, root)
    assert importers["importer_files"] == [str(root / module)]


def test_crate_in_a_module_both_roots_declare_is_either_root(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "x"\n',
        "src/lib.rs": "mod shared;\nstruct A;\n",
        "src/main.rs": "mod shared;\nstruct A;\nfn main() {}\n",
        "src/shared.rs": "use crate::A;\n",
    }
    root = _crate(tmp_path, files)

    for name in ("lib.rs", "main.rs"):
        importers = repo_map.build_file_importers(root / "src" / name, root)
        assert importers["importer_files"] == [str(root / "src" / "shared.rs")]


def test_a_library_name_is_looked_up_once_per_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = "".join(f"use my_app::billing::item{index};\n" for index in range(20))
    root = _crate(tmp_path, {**_OWN_PACKAGE, "src/main.rs": client})
    looked_up: list[str] = []
    real = repo_map._rust_names_library

    def counting(name: str, *args: Any) -> bool:
        looked_up.append(name)
        return real(name, *args)

    monkeypatch.setattr(repo_map, "_rust_names_library", counting)
    importers = repo_map.build_file_importers(root / "src" / "billing.rs", root)

    assert importers["importer_files"] == [str(root / "src" / "main.rs")]
    assert looked_up.count("my_app") == len(looked_up) == 1


def test_hostile_use_groups_neither_crash_nor_stall(tmp_path: Path) -> None:
    nested = "use crate" + "::{b" * 1100 + "}" * 1100 + ";\n"
    root = _crate(tmp_path, {**_ITEM_CRATE, "src/client.rs": nested})
    assert repo_map.build_file_imports(root / "src" / "client.rs")["resolved_files"] == []

    line = "use " + "{" * 65536 + ";"  # the former pattern needed about 20 s of CPU
    started = time.process_time()
    assert repo_map._rust_join_use_lines([line]) == [line]
    assert time.process_time() - started < 2


def test_joining_use_lines_stays_linear_in_the_input() -> None:
    lines = ["use a {"] * 4000 + ["};"]

    joined = repo_map._rust_join_use_lines(lines)

    assert sum(map(len, joined)) <= 3 * sum(map(len, lines))
    assert repo_map._rust_join_use_lines(["use a {"] * 4000) == ["use a {"] * 4000


def test_unresolved_imports_read_no_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _crate(tmp_path, {**_OWN_PACKAGE, "src/main.rs": "use my_app::{billing};\n"})

    def refuse(*_args: Any) -> None:
        raise AssertionError("read a manifest")

    monkeypatch.setattr(repo_map_lang_rust, "_rust_own_library_entry", refuse)
    monkeypatch.setattr(repo_map_lang_rust, "_rust_workspace_entry_for_crate", refuse)
    source = (root / "src" / "main.rs").read_bytes()

    payload = repo_map.build_file_imports(
        root / "src" / "main.rs",
        _source_bytes=source,
        _source_root=root,
        _resolve_import_targets=False,
    )
    assert [entry["module"] for entry in payload["imports"]] == ["my_app::{billing}"]


def test_a_library_finds_the_module_imports_made_by_crate_name(tmp_path: Path) -> None:
    files = {
        "Cargo.toml": '[package]\nname = "server"\n',
        "src/lib.rs": "pub fn run() {}\n",
        "src/main.rs": "use server::run;\n",
    }
    root = _crate(tmp_path, files)

    importers = repo_map.build_file_importers(root / "src" / "lib.rs", root)
    assert importers["importer_files"] == [str(root / "src" / "main.rs")]


def test_one_imports_query_reads_the_manifest_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = "".join(f"use my_app::billing::item{index};\n" for index in range(20))
    root = _crate(tmp_path, {**_OWN_PACKAGE, "src/main.rs": client})
    read: list[str] = []
    real = repo_map._read_text_with_receipt

    def counting(path: Path, *args: Any, **kwargs: Any) -> Any:
        read.append(Path(path).name)
        return real(path, *args, **kwargs)

    monkeypatch.setattr(repo_map, "_read_text_with_receipt", counting)
    repo_map.build_file_imports(root / "src" / "main.rs")

    assert read.count("Cargo.toml") <= 2
