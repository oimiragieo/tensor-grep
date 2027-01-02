"""`from package import name` resolves as Python does."""

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import repo_map
from tensor_grep.cli.main import app


def _project(tmp_path: Path, init: str, statement: str, *modules: str) -> Path:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text(init, encoding="utf-8")
    for module in modules:
        (tmp_path / "app" / module).write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "main.py").write_text(statement + "\n", encoding="utf-8")
    return tmp_path


def _resolved(root: Path, importer: str = "main.py") -> list[str]:
    result = repo_map.build_file_imports(root / importer)
    return sorted(Path(item).name for item in result["resolved_files"])


def _importers(root: Path, target: str) -> list[str]:
    result = repo_map.build_file_importers(root / target, root)
    return sorted({Path(edge["file"]).name for edge in result["importers"]})


@pytest.mark.parametrize("init", ["class Server:\n    pass\n", ""])
def test_the_name_must_match_the_case_on_disk(tmp_path: Path, init: str) -> None:
    root = _project(tmp_path, init, "from app import Server", "server.py")
    assert _resolved(root) == ["__init__.py"]
    assert _importers(root, "app/server.py") == []
    assert _importers(root, "app/__init__.py") == ["main.py"]


def test_the_case_rule_applies_inside_the_package(tmp_path: Path) -> None:
    root = _project(tmp_path, "class Server:\n    pass\n", "", "server.py")
    (root / "app" / "use.py").write_text("from . import Server\n", encoding="utf-8")
    assert _resolved(root, "app/use.py") == ["__init__.py"]
    assert _importers(root, "app/server.py") == []


@pytest.mark.parametrize("init", ["from . import impl as dup\n", "import math as dup\n"])
def test_an_import_in_the_package_wins_over_a_submodule(tmp_path: Path, init: str) -> None:
    root = _project(tmp_path, init, "from app import dup", "dup.py", "impl.py")
    assert _resolved(root) == ["__init__.py"]
    assert _importers(root, "app/dup.py") == []


@pytest.mark.parametrize(
    "init",
    [
        "from . import dup\n",
        "from . import dup as dup\n",
        "import app.dup as dup\n",
        "try:\n    import fast as dup\nexcept ImportError:\n    from . import dup\n",
        "try:\n    from . import _c as dup\nexcept ImportError:\n    from . import dup\n",
    ],
)
def test_a_package_that_imports_its_submodule_keeps_it(tmp_path: Path, init: str) -> None:
    root = _project(tmp_path, init, "from app import dup", "dup.py")
    assert _resolved(root) == ["dup.py"]


def test_a_package_file_over_the_parse_limit_is_not_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path, "x = 1\n" * 200, "from app import dup", "dup.py")
    monkeypatch.setenv("TENSOR_GREP_MAX_PARSE_BYTES", "500")
    parsed: list[int] = []
    parse = repo_map._cached_ast_parse
    monkeypatch.setattr(
        repo_map, "_cached_ast_parse", lambda text: parsed.append(len(text)) or parse(text)
    )
    assert _resolved(root) == ["dup.py"]
    assert max(parsed) <= 500


def test_every_submodule_is_listed(tmp_path: Path) -> None:
    root = _project(tmp_path, "", "from app import core, util", "core.py", "util.py")
    assert _resolved(root) == ["core.py", "util.py"]


def test_a_name_from_the_package_lists_the_package_too(tmp_path: Path) -> None:
    root = _project(
        tmp_path, "def helper():\n    return 1\n", "from app import core, helper", "core.py"
    )
    assert _resolved(root) == ["__init__.py", "core.py"]


@pytest.mark.parametrize(
    "init", ["def dup():\n    return 1\n", "from .impl import dup\n", "dup = 1\n"]
)
def test_a_binding_in_the_package_wins_over_a_submodule(tmp_path: Path, init: str) -> None:
    root = _project(tmp_path, init, "from app import dup", "dup.py", "impl.py")
    assert _resolved(root) == ["__init__.py"]
    assert _importers(root, "app/dup.py") == []


def test_a_package_that_imports_its_submodule_still_names_it(tmp_path: Path) -> None:
    root = _project(tmp_path, "from . import dup\n", "from app import dup", "dup.py")
    assert _resolved(root) == ["dup.py"]


def test_sql_imports_has_one_row_per_submodule(tmp_path: Path) -> None:
    root = _project(tmp_path, "", "from app import core, util", "core.py", "util.py")
    result = CliRunner().invoke(
        app, ["sql", "SELECT resolved_file FROM imports", str(root), "--json"]
    )
    assert result.exit_code == 0, result.output
    text = json.dumps(json.loads(result.stdout))
    assert "core.py" in text and "util.py" in text


def test_package_files_are_not_read_after_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tensor_grep.cli.navigation import imports

    root = _project(tmp_path, "", "from app import core", "core.py", "use.py")
    repo = repo_map.build_repo_map(root)
    read: list[str] = []
    monkeypatch.setattr(imports, "_may_import_its_own_package", lambda path: not read.append(path))
    result = repo_map.build_file_importers_from_map(
        repo, root / "app" / "__init__.py", deadline_monotonic=0.0
    )
    assert read == []
    assert result["deadline_limit"]["deadline_exceeded"] is True


def test_package_wins_over_a_module_of_the_same_name(tmp_path: Path) -> None:
    (tmp_path / "both").mkdir()
    (tmp_path / "both" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "both.py").write_text("", encoding="utf-8")
    (tmp_path / "main.py").write_text("import both\n", encoding="utf-8")

    imports = repo_map.build_file_imports(tmp_path / "main.py")["imports"]

    assert Path(imports[0]["resolved"]).parent.name == "both"
