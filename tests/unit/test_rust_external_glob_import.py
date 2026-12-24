"""An external-crate Rust glob import must never resolve to a local file."""

from __future__ import annotations

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map

_IMPORTER = """\
use rayon::prelude::*;
use std::collections::*;
use undeclared::*;
use inline::*;
use crate::missing::*;
use super::helpers::*;
use crate::helpers::*;
use nested::*;
use self::nested::*;
use shared::*;

mod nested;
pub(crate) mod inline {
    pub fn f() {}
}
"""


@pytest.fixture
def crate(tmp_path: Path) -> Path:
    files = {
        "Cargo.toml": '[package]\nname = "demo"\n[dependencies]\nrayon = "1"\n',
        "src/shared.rs": "pub fn target() {}\n",
        "src/lib.rs": "mod gpu;\nmod helpers;\npub mod shared;\n",
        "src/gpu/mod.rs": _IMPORTER,
        "src/gpu/nested/mod.rs": "pub fn target() {}\n",
        # Exists on disk with no `mod` line: that is not evidence of an external crate.
        "src/gpu/undeclared.rs": "pub fn target() {}\n",
        "src/gpu/shared.rs": "pub fn target() {}\n",
        "src/helpers.rs": "pub fn target() {}\n",
    }
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path.resolve()


def _resolve(root: Path, module: str) -> str | None:
    binding = repo_map._rust_use_bindings(f"use {module}::*;")[0]
    resolved = repo_map._rust_resolve_use_binding(
        root / "src" / "gpu" / "mod.rs", binding, "target", root
    )
    if resolved is None:
        return None
    return Path(resolved["definition_file"]).relative_to(root).as_posix()


@pytest.mark.parametrize(
    "module",
    [
        "rayon::prelude",
        "std::collections",
        "inline",
        "crate::missing",
    ],
)
def test_glob_without_a_local_module_file_is_unresolved(crate: Path, module: str) -> None:
    importer = crate / "src" / "gpu" / "mod.rs"
    assert repo_map._rust_module_candidates(importer, module, crate) == []
    assert _resolve(crate, module) is None


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("super::helpers", "src/helpers.rs"),
        ("crate::helpers", "src/helpers.rs"),
        # Declared in the importing file, in `<name>/mod.rs` layout.
        ("nested", "src/gpu/nested/mod.rs"),
        ("self::nested", "src/gpu/nested/mod.rs"),
        # Declared in the crate root only: 2015-style, so the root's file.
        ("shared", "src/shared.rs"),
        ("undeclared", "src/gpu/undeclared.rs"),
    ],
)
def test_local_glob_still_resolves(crate: Path, module: str, expected: str) -> None:
    assert _resolve(crate, module) == expected


@pytest.mark.parametrize(("path", "kept"), [("std::fs::create", None), ("rayon::create", 0.2)])
def test_only_a_sysroot_import_is_dropped_when_unresolved(
    crate: Path, path: str, kept: float | None
) -> None:
    binding = repo_map._rust_use_bindings(f"use {path} as mk;")[0]
    # No glob in this file: a top-level local glob could bring a like-named module into scope.
    importer = crate / "src" / "helpers.rs"
    resolved = repo_map._rust_resolve_use_binding(importer, binding, "create", crate)
    assert (resolved and resolved["confidence"]) == kept
