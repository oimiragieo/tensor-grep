"""A Rust path dependency is local code to `tg imports` and `tg importers`."""

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map_rust_modules
from tensor_grep.cli.repo_map import build_file_importers, build_file_imports

_PACKAGE = '[package]\nname = "{}"\nversion = "0.1.0"\n'


def _project(root: Path, dependency: str, use: str, crate: str = "util", extra: str = "") -> None:
    files = {
        "app/Cargo.toml": _PACKAGE.format("app") + f"[dependencies]\n{dependency}\n",
        "app/src/main.rs": f"use {use};\nfn main() {{}}\n",
        f"{crate}/Cargo.toml": _PACKAGE.format(crate),
        f"{crate}/src/lib.rs": "pub fn helper() {}\n",
    }
    if extra:
        files["Cargo.toml"] = extra
    (root / ".git").mkdir()
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")


@pytest.mark.parametrize(
    ("dependency", "use", "crate", "extra"),
    [
        ('util = { path = "../util" }', "util::helper", "util", ""),
        ('u = { package = "util", path = "../util" }', "u::helper", "util", ""),
        ('my-util = { path = "../my-util" }', "my_util::helper", "my-util", ""),
        (
            "util.workspace = true",
            "util::helper",
            "util",
            '[workspace]\nmembers = ["app"]\n[workspace.dependencies]\nutil = { path = "util" }\n',
        ),
    ],
    ids=["plain", "renamed", "hyphen", "workspace-true"],
)
def test_path_dependency(tmp_path: Path, dependency: str, use: str, crate: str, extra: str) -> None:
    root = tmp_path.resolve()
    _project(root, dependency, use, crate, extra)
    library = root / crate / "src" / "lib.rs"

    (entry,) = build_file_imports(root / "app/src/main.rs")["imports"]
    importers = build_file_importers(library, root)["importers"]

    assert not entry["external"]
    assert Path(entry["resolved"]) == library
    assert [Path(edge["file"]) for edge in importers] == [root / "app/src/main.rs"]


@pytest.mark.parametrize(
    "dependency", ['util = "1"', 'util = { git = "https://example.invalid/util" }']
)
def test_dependency_without_a_path_stays_external(tmp_path: Path, dependency: str) -> None:
    root = tmp_path.resolve()
    _project(root, dependency, "util::helper")

    (entry,) = build_file_imports(root / "app/src/main.rs")["imports"]

    assert entry["external"]
    assert entry["resolved"] is None


def test_library_named_differently_from_its_package(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _project(root, 'util = { path = "../util" }', "toolbox::helper")
    with (root / "util/Cargo.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('[lib]\nname = "toolbox"\n')

    (entry,) = build_file_imports(root / "app/src/main.rs")["imports"]

    assert Path(entry["resolved"]) == root / "util/src/lib.rs"


def test_a_normal_dependency_wins_over_a_build_dependency(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    _project(root, "", "util::helper")
    with (root / "app/Cargo.toml").open("a", encoding="utf-8") as manifest:
        manifest.write('[build-dependencies]\nutil = { path = "../other" }\n')
        manifest.write("[target.'cfg(unix)'.dependencies]\n")
        manifest.write('util = { path = "../util" }\n')

    (entry,) = build_file_imports(root / "app/src/main.rs")["imports"]

    assert Path(entry["resolved"]) == root / "util/src/lib.rs"


@pytest.mark.parametrize(
    ("build", "script"),
    [("", "build.rs"), ("build = true", "build.rs"), ('build = "tools/make.rs"', "tools/make.rs")],
)
def test_a_build_script_uses_the_build_dependencies(
    tmp_path: Path, build: str, script: str
) -> None:
    root = tmp_path.resolve()
    files = {
        "app/Cargo.toml": f'[package]\nname = "app"\n{build}\n'
        '[dependencies]\nhelper = { path = "../normal" }\n'
        '[build-dependencies]\nhelper = { path = "../builder" }\n',
        "app/src/main.rs": "use helper::run;\n",
        f"app/{script}": "use helper::run;\n",
        "normal/Cargo.toml": '[package]\nname = "helper"\n',
        "normal/src/lib.rs": "pub fn run() {}\n",
        "builder/Cargo.toml": '[package]\nname = "helper"\n',
        "builder/src/lib.rs": "pub fn run() {}\n",
    }
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")

    def used_by(name: str) -> str:
        (entry,) = build_file_imports(root / "app" / name)["imports"]
        return Path(entry["resolved"]).relative_to(root).parts[0]

    assert used_by(script) == "builder"
    assert used_by("src/main.rs") == "normal"


def test_a_normal_library_name_beats_a_dev_dependency_key(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    files = {
        "app/Cargo.toml": '[package]\nname = "app"\n[dependencies]\nutil = { path = "../util" }\n'
        '[dev-dependencies]\ntoolbox = { path = "../other" }\n',
        "app/src/main.rs": "use toolbox::helper;\n",
        "util/Cargo.toml": '[package]\nname = "util"\n[lib]\nname = "toolbox"\n',
        "util/src/lib.rs": "pub fn helper() {}\n",
        "other/Cargo.toml": '[package]\nname = "other"\n',
        "other/src/lib.rs": "pub fn helper() {}\n",
    }
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")

    found = repo_map_rust_modules._rust_own_library_entry(root / "app/src/main.rs", "toolbox", root)

    assert found == root / "util/src/lib.rs"
