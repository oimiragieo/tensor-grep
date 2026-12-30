"""No command contacts a host that a project's own files name.

Every filesystem call is intercepted and refused before it is made, so no host is ever contacted.
"""

import builtins
import errno
import io
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tensor_grep.cli.main import app

HOSTS = ("\\\\host.invalid\\share", "//host.invalid/share", "Z:x", "./Z:x")


def _foreign(path: Any) -> bool:
    if isinstance(path, int):
        return False
    text = os.fsdecode(os.fspath(path))
    return "host.invalid" in text or text[:2].upper() == "Z:"


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    if os.name != "nt":
        pytest.skip("only Windows names other computers and drives in a path")
    seen: list[str] = []

    def guard(real: Callable[..., Any]) -> Callable[..., Any]:
        def wrapper(path: Any = ".", *args: Any, **kwargs: Any) -> Any:
            if _foreign(path):
                seen.append(os.fsdecode(os.fspath(path)))
                raise FileNotFoundError(errno.ENOENT, "refused", path)
            return real(path, *args, **kwargs)

        return wrapper

    for owner, names in (
        (os, ("stat", "lstat", "scandir", "open", "listdir", "readlink")),
        (os.path, ("realpath", "exists", "lexists", "isfile", "isdir")),
        (io, ("open",)),
        (builtins, ("open",)),
        # 3.11 pathlib holds its own references to the `os` functions.
        (Path, ("stat", "resolve", "open", "iterdir", "glob", "rglob")),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, guard(getattr(owner, name)))
    yield seen


def _project(root: Path, value: str) -> None:
    text = json.dumps(value)
    checkpoint = {
        "version": 1,
        "checkpoint_id": "c1",
        "created_at": "2026-01-01T00:00:00Z",
        "root": value,
    }
    files = {
        "Cargo.toml": f"[package]\nname = 'app'\nversion = '0.1.0'\n[lib]\npath = '{value}'\n"
        f"[workspace]\nmembers = ['{value}']\n",
        "src/main.rs": "use app::x;\n",
        "tsconfig.json": f'{{"compilerOptions": {{"baseUrl": {text}, "paths": {{"@/*": [{text}]}}}}}}',
        "a.ts": f"import x from '@/m';\nimport y from {text};\n",
        "go.work": f"go 1.22\nuse (\n  {value}\n)\n",
        "go.mod": "module m\n",
        "m.go": 'package m\nimport "m/x"\n',
        "a.c": f'#include "{value}"\n',
        "a.py": f"import sys\nsys.path.append(r'{value}')\nimport m\ndef f(): pass\n",
        "sgconfig.yml": f"ruleDirs: [{text}]\ntestDirs: [{text}]\nlanguage: python\n",
        ".tensor-grep/checkpoints/c1/metadata.json": json.dumps(checkpoint),
        ".tensor-grep/checkpoint-discovery-cache.json": json.dumps({
            "version": 2,
            "entries": {
                key: {"created_at_epoch_s": 4e9, "index_paths": [{"path": value}]}
                for key in ("bounded:6", "full:6")
            },
        }),
        ".tensor-grep/audit/m.json": json.dumps({
            "version": 1,
            "path": value,
            "created_at": "2026-01-01T00:00:00Z",
            "files": [value],
        }),
        ".tensor-grep/audit/index.json": json.dumps([
            {"file_path": value, "manifest_path": value, "created_at": "2026-01-01T00:00:00Z"}
        ]),
    }
    for name, body in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body, encoding="utf-8")


COMMANDS = (
    ["orient", "."],
    ["map", "."],
    ["imports", "src/main.rs"],
    ["imports", "a.ts"],
    ["imports", "a.py"],
    ["imports", "a.c"],
    ["imports", "m.go"],
    ["importers", "a.py", "."],
    ["defs", "f", "."],
    ["refs", "f", "."],
    ["checkpoint", "list", "."],
    ["checkpoint", "list", "--discover", "."],
    ["audit-history", "."],
    ["audit-verify", ".tensor-grep/audit/m.json"],
    ["review-bundle", "create", "--manifest", ".tensor-grep/audit/m.json"],
    ["scan"],
    ["test"],
    ["doctor", "--json"],
    ["session", "open", "."],
    ["session", "list", "."],
)


def test_the_interceptor_sees_a_planted_access(probed: list[str]) -> None:
    assert not Path("//host.invalid/share/x").exists()

    assert probed


@pytest.mark.parametrize("value", HOSTS)
@pytest.mark.parametrize("gitfile", [False, True], ids=["git-folder", "git-file"])
def test_commands(
    tmp_path: Path,
    probed: list[str],
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    gitfile: bool,
) -> None:
    root = tmp_path.resolve()
    _project(root, value)
    if gitfile:
        (root / ".git").write_text(f"gitdir: {value}\n", encoding="utf-8")
    else:
        (root / ".git").mkdir()
    monkeypatch.chdir(root)

    reached: dict[str, list[str]] = {}
    for command in COMMANDS:
        # `doctor` reads the installed environment, not the project, and takes most of the time.
        if command[0] == "doctor" and (gitfile or value != HOSTS[0]):
            continue
        before = len(probed)
        CliRunner().invoke(app, command)
        if probed[before:]:
            reached[" ".join(command)] = probed[before:]

    assert reached == {}
