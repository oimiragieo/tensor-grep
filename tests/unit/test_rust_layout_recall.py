"""Layouts where a caller or import edge that was once reported must stay reported.

Each floor is what the resolver reported before the module-path rework: a missed caller is
worse than an extra one, so an uncertain path keeps its row (at low confidence).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map

_DEF = "pub fn create() {}\n"
_MK = "fn run() { mk(); }\n"
_PACKAGE = '[package]\nname = "demo"\nversion = "0.1.0"\n'


def _main(use: str, extra: str = "") -> str:
    return f"{extra}use {use} as mk;\nfn main() {{ mk(); }}\n"


def _sibling(manifest: str, directory: str, extra: dict[str, str] | None = None) -> tuple:
    """`app` calls the renamed `billing::create`, redirected to ``directory`` by ``manifest``."""
    files = {
        "app/Cargo.toml": manifest,
        "app/src/main.rs": _main("billing::create"),
        f"{directory}/Cargo.toml": '[package]\nname = "billing"\nversion = "1.0.0"\n',
        f"{directory}/src/lib.rs": _DEF,
    }
    return {**files, **(extra or {})}, "app/src/main.rs", f"{directory}/src/lib.rs"


_APP = '[package]\nname = "app"\n'
_DEPENDS = _APP + '[dependencies]\nbilling = "1"\n'


# name -> (files, importer, definition file)
LAYOUTS: dict[str, tuple[dict[str, str], str, str]] = {
    "lib_and_main": (
        {
            "src/lib.rs": "pub mod billing;\n",
            "src/main.rs": _main("demo::billing::create"),
            "src/billing.rs": _DEF,
        },
        "src/main.rs",
        "src/billing.rs",
    ),
    "inline_prelude": (
        {
            "src/lib.rs": "mod billing;\nmod prelude { pub use super::billing::create; }\n"
            "use prelude::create as mk;\n" + _MK,
            "src/billing.rs": _DEF,
        },
        "src/lib.rs",
        "src/billing.rs",
    ),
    "inline_glob_api": (
        {
            "src/lib.rs": "mod billing;\nmod api { pub use super::billing::*; }\n"
            "use api::create as mk;\n" + _MK,
            "src/billing.rs": _DEF,
        },
        "src/lib.rs",
        "src/billing.rs",
    ),
    "renamed_workspace_dependency": (
        {
            "Cargo.toml": '[workspace]\nmembers = ["app", "billing"]\n',
            "app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\n'
            'money = { package = "billing", path = "../billing" }\n',
            "app/src/main.rs": _main("money::create"),
            "billing/Cargo.toml": '[package]\nname = "billing"\n',
            "billing/src/lib.rs": _DEF,
        },
        "app/src/main.rs",
        "billing/src/lib.rs",
    ),
    "extern_crate_self": (
        {
            "src/lib.rs": "extern crate self as me;\nmod billing;\n"
            "use me::billing::create as mk;\n" + _MK,
            "src/billing.rs": _DEF,
        },
        "src/lib.rs",
        "src/billing.rs",
    ),
    "crate_path_in_multi_file_bin": (
        {
            "src/lib.rs": "",
            "src/bin/tool/main.rs": "mod util;\nmod x;\n",
            "src/bin/tool/x.rs": "use crate::util::create as mk;\n" + _MK,
            "src/bin/tool/util.rs": _DEF,
        },
        "src/bin/tool/x.rs",
        "src/bin/tool/util.rs",
    ),
    "self_super_chain": (
        {
            "src/lib.rs": "mod a;\nmod billing;\n",
            "src/a/mod.rs": "mod b;\n",
            "src/a/b.rs": "use self::super::super::billing::create as mk;\n" + _MK,
            "src/billing.rs": _DEF,
        },
        "src/a/b.rs",
        "src/billing.rs",
    ),
    "edition_2015_path": (
        {
            "src/lib.rs": "mod billing;\nmod app;\n",
            "src/app/mod.rs": "use billing::create as mk;\n" + _MK,
            "src/billing.rs": _DEF,
        },
        "src/app/mod.rs",
        "src/billing.rs",
    ),
    "path_attribute": (
        {
            "src/lib.rs": '#[path = "imp/unix.rs"]\nmod net;\nuse net::create as mk;\n' + _MK,
            "src/imp/unix.rs": _DEF,
        },
        "src/lib.rs",
        "src/imp/unix.rs",
    ),
    "cfg_attr_path": (
        {
            "src/lib.rs": '#[cfg_attr(unix, path = "imp/unix.rs")]\nmod net;\n'
            "use net::create as mk;\n" + _MK,
            "src/imp/unix.rs": _DEF,
        },
        "src/lib.rs",
        "src/imp/unix.rs",
    ),
    "macro_declared_module": (
        {
            "src/lib.rs": 'automod::dir!("src/models");\nuse models::billing::create as mk;\n'
            + _MK,
            "src/models/billing.rs": _DEF,
        },
        "src/lib.rs",
        "src/models/billing.rs",
    ),
    "name_from_super_glob": (
        {
            "src/lib.rs": "mod foo;\n",
            "src/foo/mod.rs": "mod models;\nmod app;\n",
            "src/foo/app/mod.rs": "use super::*;\nuse models::create as mk;\n" + _MK,
            "src/foo/models.rs": _DEF,
        },
        "src/foo/app/mod.rs",
        "src/foo/models.rs",
    ),
    "name_from_crate_glob": (
        {
            "src/lib.rs": "mod foo;\nmod app;\n",
            "src/foo/mod.rs": "pub mod models;\n",
            "src/foo/models.rs": _DEF,
            "src/app.rs": "use crate::foo::*;\nuse models::create as mk;\n" + _MK,
        },
        "src/app.rs",
        "src/foo/models.rs",
    ),
    "name_from_super_use": (
        {
            "src/lib.rs": "mod foo;\n",
            "src/foo/mod.rs": "mod models;\nmod app;\n",
            "src/foo/app/mod.rs": "use super::models;\nuse models::create as mk;\n" + _MK,
            "src/foo/models.rs": _DEF,
        },
        "src/foo/app/mod.rs",
        "src/foo/models.rs",
    ),
    "custom_bin_target": (
        {
            "Cargo.toml": _PACKAGE + '[[bin]]\nname = "tool"\npath = "src/tool.rs"\n',
            "src/tool.rs": "mod billing;\nuse billing::create as mk;\n" + _MK,
            "src/billing.rs": _DEF,
        },
        "src/tool.rs",
        "src/billing.rs",
    ),
    "fuzz_target": (
        {
            "Cargo.toml": _PACKAGE,
            "fuzz/fuzz_targets/f.rs": "mod common;\nuse self::common::create as mk;\n" + _MK,
            "fuzz/fuzz_targets/common.rs": _DEF,
        },
        "fuzz/fuzz_targets/f.rs",
        "fuzz/fuzz_targets/common.rs",
    ),
    "custom_lib_path": (
        {
            "Cargo.toml": _PACKAGE + '[lib]\npath = "demo.rs"\n',
            "demo.rs": "mod billing;\nuse billing::create as mk;\n" + _MK,
            "billing.rs": _DEF,
        },
        "demo.rs",
        "billing.rs",
    ),
    "declared_file_under_tests": (
        {
            "Cargo.toml": _PACKAGE,
            "tests/it.rs": "mod helper;\n",
            "tests/helper.rs": "mod billing;\nuse self::billing::create as mk;\n" + _MK,
            "tests/helper/billing.rs": _DEF,
        },
        "tests/helper.rs",
        "tests/helper/billing.rs",
    ),
    "patch_rename": _sibling(
        _APP + '[dependencies]\nbilling = { package = "money", version = "1" }\n'
        '[patch.crates-io]\nmoney = { path = "../billing-fork" }\n',
        "billing-fork",
    ),
    "cargo_config_patch": _sibling(
        _DEPENDS,
        "local/billing",
        {".cargo/config.toml": '[patch.crates-io]\nbilling = { path = "local/billing" }\n'},
    ),
    "replace_section": _sibling(
        _DEPENDS + '[replace]\n"billing:1.0.0" = { path = "../billing-fork" }\n', "billing-fork"
    ),
    "sibling_by_version": _sibling(_DEPENDS, "billing"),
}

# Layouts where the old resolver reported no import edge, so none is required.
_NO_EDGE_BEFORE = {
    "lib_and_main",
    "inline_prelude",
    "inline_glob_api",
    "renamed_workspace_dependency",
    "extern_crate_self",
    "crate_path_in_multi_file_bin",
    "self_super_chain",
    "path_attribute",
    "cfg_attr_path",
    "patch_rename",
    "cargo_config_patch",
    "replace_section",
}


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root.resolve()


def observe(root: Path, importer: str, definition: str) -> tuple[bool, bool]:
    """(a caller row for the renamed call, an import edge) as the public seams report them."""
    callers = repo_map.build_symbol_callers("create", root)["callers"]
    called = any(
        Path(str(row["file"])).resolve() == root / importer and "mk()" in str(row["text"])
        for row in callers
    )
    edge = repo_map._file_imports_symbol_from_definition(
        str(root / importer), "create", str(root / definition), root
    )
    return called, edge


@pytest.mark.parametrize("name", LAYOUTS)
def test_layout_keeps_its_caller_and_import_edge(tmp_path: Path, name: str) -> None:
    files, importer, definition = LAYOUTS[name]
    root = write(tmp_path, files)
    called, edge = observe(root, importer, definition)
    assert called, "caller lost"
    assert edge or name in _NO_EDGE_BEFORE, "import edge lost"
