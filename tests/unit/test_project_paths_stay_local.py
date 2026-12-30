"""A path written in a project or source file stays on the project's drive and host.

Every filesystem probe is intercepted, so nothing here touches the network.
"""

import builtins
import io
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tensor_grep.cli import (
    apply_policy,
    ast_workflow_rules,
    audit_manifest,
    checkpoint_retention,
    checkpoint_store,
    coverage,
    lang_go,
    predictive_test_selector,
    repo_map,
    session_daemon_trust,
)
from tensor_grep.cli.lang_c_cpp_include import resolve_include_target
from tensor_grep.io.project_path import join_project_path

SHARE = "\\\\foreign-host\\share"
SLASHED = "//foreign-host/share"
_PACKAGE = '[package]\nname = "app"\nversion = "0.1.0"\n'


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    if os.name != "nt":
        pytest.skip("only Windows names other computers and drives in a path")
    seen: list[str] = []

    def guard(real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(path: Any, *args: Any, **kwargs: Any) -> Any:
            text = "" if isinstance(path, int) else os.fsdecode(os.fspath(path))
            if "foreign-host" in text or text.upper().startswith("Z:"):
                seen.append(text)
                raise FileNotFoundError(text)
            return real(path, *args, **kwargs)

        return wrapper

    for module, names in (
        (os, ("stat", "lstat", "scandir", "open", "listdir")),
        (os.path, ("realpath", "exists", "isfile", "isdir")),
        (io, ("open",)),
        (builtins, ("open",)),
    ):
        for name in names:
            monkeypatch.setattr(module, name, guard(getattr(module, name)))
    yield seen


def _write(root: Path, files: dict[str, str]) -> Path:
    (root / ".git").mkdir(exist_ok=True)
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("files", "source"),
    [
        (
            {
                "Cargo.toml": _PACKAGE + f"[lib]\npath = '{SHARE}\\x.rs'\n",
                "src/main.rs": "use app::x;\n",
            },
            "src/main.rs",
        ),
        (
            {
                "Cargo.toml": f"[workspace]\nmembers = ['{SHARE}', '{SLASHED}/*']\n",
                "src/main.rs": "use a::x;\n",
            },
            "src/main.rs",
        ),
        (
            {
                "tsconfig.json": f'{{"compilerOptions": {{"baseUrl": "{SLASHED}"}}}}',
                "a.ts": "import x from 'm';\n",
            },
            "a.ts",
        ),
        (
            {
                "tsconfig.json": f'{{"compilerOptions": {{"paths": {{"@/*": ["{SLASHED}/*"]}}}}}}',
                "a.ts": "import x from '@/m';\n",
            },
            "a.ts",
        ),
        (
            {
                "Cargo.toml": _PACKAGE + f"[dependencies]\nu = {{ path = '{SHARE}' }}\n",
                "src/main.rs": "use u::x;\n",
            },
            "src/main.rs",
        ),
        ({"a.py": f"import importlib\nimportlib.import_module(r'{SHARE}')\n"}, "a.py"),
        ({"a.py": f"import sys\nsys.path.insert(0, r'{SHARE}')\nimport m\n"}, "a.py"),
        ({"a.py": "import sys\nsys.path.append('Z:lib')\nimport m\n"}, "a.py"),
    ],
    ids=[
        "rust-lib-path",
        "cargo-members",
        "rust-path-dependency",
        "ts-base-url",
        "ts-paths",
        "py-dynamic",
        "py-sys-path",
        "py-drive",
    ],
)
def test_imports(tmp_path: Path, probed: list[str], files: dict[str, str], source: str) -> None:
    root = _write(tmp_path.resolve(), files)

    repo_map.build_file_imports(root / source)

    assert probed == []


def test_go(tmp_path: Path, probed: list[str]) -> None:
    root = _write(tmp_path.resolve(), {"go.work": f"go 1.22\nuse (\n  {SHARE}\n)\n"})

    lang_go.prime_go_repo_context(root)
    lang_go._go_import_path_to_dir(f"m/{SHARE}", {"module_dirs": {"m": str(root)}})

    assert probed == []


@pytest.mark.parametrize("target", ["Z:lib.h", f"{SLASHED}/x.h", f"{SHARE}\\x.h"])
def test_c_include(tmp_path: Path, probed: list[str], target: str) -> None:
    root = _write(tmp_path.resolve(), {"a.c": ""})

    resolve_include_target(root / "a.c", target, is_system=False, repo_root=root)

    assert probed == []


_ON_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="drives and shares are Windows names")


@pytest.mark.parametrize("named", [SHARE, "Z:base.json"])
def test_files_that_name_files(tmp_path: Path, probed: list[str], named: str) -> None:
    root = _write(tmp_path.resolve(), {})

    assert not ast_workflow_rules._path_confined_to_root(named, root)
    with pytest.raises(ValueError):
        checkpoint_store._resolve_within_root(root, root, named)
    assert join_project_path(root, named) is None

    assert probed == []


def test_symbol_cache_rows(
    tmp_path: Path, probed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _write(tmp_path.resolve(), {".tg_cache/symbols_v1/metadata.sqlite3": ""})
    monkeypatch.setattr(session_daemon_trust, "_read_user_secret", lambda _path: b"k" * 32)
    cache = root / ".tg_cache" / "symbols_v1" / "metadata.sqlite3"
    with closing(sqlite3.connect(cache)) as connection, connection:
        connection.executescript("""
            CREATE TABLE generations(id INTEGER PRIMARY KEY, scope TEXT, merkle TEXT,
                complete INTEGER, created REAL);
            CREATE TABLE files(scope TEXT, path TEXT, content TEXT, entry_key TEXT,
                generation INTEGER, PRIMARY KEY(scope,path));
            CREATE TABLE entries(key TEXT PRIMARY KEY, payload TEXT, receipt TEXT,
                generation INTEGER);
            PRAGMA user_version=1;
        """)
        connection.execute("INSERT INTO generations VALUES(1, ?, '', 1, 1)", (str(root),))
        connection.execute(
            "INSERT INTO files VALUES(?, ?, '', '', 1)", (str(root), f"{SHARE}\\a.py")
        )

    assert coverage._ast_cache_entries(root) == {}
    assert probed == []


def test_checkpoint_metadata(tmp_path: Path, probed: list[str]) -> None:
    metadata = {"scope": "file", "original_path": f"{SHARE}\\a.py"}
    root = _write(
        tmp_path.resolve(), {".tensor-grep/checkpoints/c1/metadata.json": json.dumps(metadata)}
    )
    record = SimpleNamespace(checkpoint_id="c1", mode="filesystem-snapshot")

    found = checkpoint_retention.select_latest_checkpoint_record(
        root,
        [record],  # type: ignore[list-item]
        requested_path=root / "a.py",
        is_file_target=True,
        expected_tree_mode=record.mode,
    )

    assert found is None
    assert probed == []


@pytest.mark.skipif(os.name == "nt", reason="names of drives and shares there")
@pytest.mark.parametrize("name", ["a:b.h", SHARE, SLASHED])
def test_windows_names_are_ordinary_elsewhere(tmp_path: Path, name: str) -> None:
    assert join_project_path(tmp_path, name) == tmp_path / name


@_ON_WINDOWS
def test_a_project_on_a_share() -> None:
    plain, extended = Path(r"\\host\share\p"), Path(r"\\?\UNC\host\share\p")

    assert join_project_path(plain, "../x") == plain / "../x"
    for base in (plain, extended):
        for value in (r"\\host\share\p\a.py", r"\\?\UNC\host\share\p\a.py"):
            assert join_project_path(base, value) == Path(value)
        assert join_project_path(base, r"\\other\share\a.py") is None
        assert join_project_path(base, r"\\?\UNC\other\share\a.py") is None
        assert join_project_path(base, r"\\?\UNC\host\share\..\..\other\share\a.py") is None
        assert join_project_path(base, r"\\?\Volume{0}\a.py") is None
    assert join_project_path(extended, "../../../other/share") is None
    assert join_project_path(Path(r"\\?\unc\host\share\p"), r"\UNC\other\share\a.py") is None
    assert join_project_path(Path("C:\\p"), r"\\?\C:\..\UNC\other\share") is None


def test_policy_baseline(tmp_path: Path, probed: list[str]) -> None:
    root = _write(tmp_path.resolve(), {})

    with pytest.raises(apply_policy.PolicyValidationError):
        apply_policy._validate_ruleset_scan(
            {"enabled": False, "baseline": f"{SHARE}\\b.json"}, policy_dir=root
        )

    assert probed == []


def test_git_pointer_and_audit_manifest(tmp_path: Path, probed: list[str]) -> None:
    root = tmp_path.resolve()
    (root / ".git").write_text(f"gitdir: {SHARE}\\repo\n", encoding="utf-8")

    predictive_test_selector._git_head_token(root)
    audit_manifest._resolve_outside_manifest_repo_root(root / "m.json", {"files": [f"{SHARE}\\f"]})

    assert probed == []


@pytest.mark.parametrize("value", ["lib", "../lib", "a/b.rs"])
def test_relative_values_are_joined(tmp_path: Path, value: str) -> None:
    assert join_project_path(tmp_path, value) == tmp_path / value


def test_absolute_value_on_the_same_drive_is_kept(tmp_path: Path) -> None:
    inside = str(tmp_path / "src")

    assert join_project_path(tmp_path, inside) == Path(inside)
