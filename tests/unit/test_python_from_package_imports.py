"""`from package import submodule` is an edge to the submodule and to the package."""

from pathlib import Path

import pytest

from tensor_grep.cli import repo_map


def _project(tmp_path: Path, statement: str, importer: str = "main.py") -> Path:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (tmp_path / "app" / "core.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / importer).write_text(statement + "\n", encoding="utf-8")
    return tmp_path


def _importers(root: Path, target: str) -> list[str]:
    result = repo_map.build_file_importers(root / target, root)
    return sorted({Path(edge["file"]).name for edge in result["importers"]})


@pytest.mark.parametrize(
    ("statement", "importer"),
    [
        ("from app import core", "main.py"),
        ("from app import helper, core as c", "main.py"),
        ("from . import core", "app/use.py"),
        ("from .app import core as c", "main.py"),
    ],
)
def test_the_submodule_and_the_package_are_imported(
    tmp_path: Path, statement: str, importer: str
) -> None:
    root = _project(tmp_path, statement, importer)
    assert _importers(root, "app/core.py") == [Path(importer).name]
    assert _importers(root, "app/__init__.py") == [Path(importer).name]


@pytest.mark.parametrize(
    ("statement", "importer"),
    [
        ("from app import helper", "main.py"),
        ("from app import *", "main.py"),
        ("from . import helper", "app/use.py"),
        ("from .. import helper", "app/sub/use.py"),
    ],
)
def test_a_name_that_is_not_a_module_imports_only_the_package(
    tmp_path: Path, statement: str, importer: str
) -> None:
    root = _project(tmp_path, "", "unused.py")
    (root / importer).parent.mkdir(exist_ok=True)
    (root / importer).write_text(statement + "\n", encoding="utf-8")
    assert _importers(root, "app/__init__.py") == [Path(importer).name]
    assert _importers(root, "app/core.py") == []


def test_forward_imports_name_the_submodule(tmp_path: Path) -> None:
    root = _project(tmp_path, "from app import core")
    result = repo_map.build_file_imports(root / "main.py")
    assert [Path(item).name for item in result["resolved_files"]] == ["core.py"]


@pytest.mark.parametrize(
    ("statement", "importer"),
    [("from app import helper", "main.py"), ("from . import helper", "app/use.py")],
)
def test_forward_imports_resolve_a_package_name_to_the_package(
    tmp_path: Path, statement: str, importer: str
) -> None:
    root = _project(tmp_path, statement, importer)
    (entry,) = repo_map.build_file_imports(root / importer)["imports"]
    assert Path(entry["resolved"]).name == "__init__.py"
