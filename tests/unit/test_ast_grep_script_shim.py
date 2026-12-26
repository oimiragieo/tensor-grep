"""A search pattern must never reach ast-grep through a batch file: cmd.exe re-reads it."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tensor_grep.backends import ast_wrapper_backend
from tensor_grep.backends.ast_wrapper_backend import AstGrepWrapperBackend
from tensor_grep.backends.base import BackendExecutionError
from tensor_grep.core.config import SearchConfig

pytestmark = pytest.mark.skipif(os.name != "nt", reason="batch shims are a Windows matter")

_STUB_CS = """
using System; using System.IO;
class Stub {
  static int Main(string[] args) {
    if (args.Length == 1 && args[0] == "--version") { Console.WriteLine("ast-grep 0.0.0"); return 0; }
    File.WriteAllText(System.Reflection.Assembly.GetExecutingAssembly().Location + ".args",
                      string.Join("\\n--\\n", args));
    Console.Write("[]");
    return 0;
  }
}
"""


@pytest.fixture(scope="module")
def stub_exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    compiler = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        pytest.skip("no C# compiler to build a stand-in ast-grep.exe")
    build = tmp_path_factory.mktemp("stub")
    (build / "stub.cs").write_text(_STUB_CS, encoding="utf-8")
    subprocess.run(
        [str(compiler), "/nologo", "/out:ast-grep.exe", "stub.cs"],
        cwd=build,
        check=True,
        capture_output=True,
        timeout=60,
    )
    return build / "ast-grep.exe"


def _npm_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A global npm directory as npm writes it: a shell script and a .cmd, alone on PATH."""
    shims = tmp_path / "npm"
    shims.mkdir()
    (shims / "ast-grep").write_text("#!/bin/sh\n", encoding="utf-8")
    (shims / "ast-grep.cmd").write_text(
        '@echo off\r\necho x> "%~dp0ran.txt"\r\necho ast-grep 0.0.0\r\n', encoding="utf-8"
    )
    monkeypatch.setenv("PATH", str(shims))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return shims


def _skip_version_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real check allows two seconds, which a busy machine can exceed."""
    monkeypatch.setattr(ast_wrapper_backend, "_is_ast_grep_sg_binary", lambda _binary: True)


def _search(tmp_path: Path, pattern: str) -> AstGrepWrapperBackend:
    source = tmp_path / "work" / "a.py"
    source.write_text("x = 1\n", encoding="utf-8")
    backend = AstGrepWrapperBackend()
    backend.search(str(source), pattern, SearchConfig(ast=True, lang="python"))
    return backend


@pytest.mark.parametrize(
    "location",
    [
        "ast-grep.exe",
        # Since npm 12 the install script that copies the program up is blocked by default.
        "node_modules/@ast-grep/cli-win32-x64-msvc/ast-grep.exe",
    ],
)
def test_an_npm_shim_is_replaced_by_the_program_it_starts(
    location: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_exe: Path
) -> None:
    shims = _npm_bin(tmp_path, monkeypatch)
    _skip_version_check(monkeypatch)
    program = shims / "node_modules" / "@ast-grep" / "cli" / location
    program.parent.mkdir(parents=True)
    program.write_bytes(stub_exe.read_bytes())
    pattern = 'f("a & echo x > marker") | %PATH% ^ "'

    backend = _search(tmp_path, pattern)

    assert Path(backend._get_binary_name()) == program.resolve()
    seen = Path(f"{program.resolve()}.args").read_text(encoding="utf-8").split("\n--\n")
    assert pattern in seen
    assert not (shims / "ran.txt").exists()


def test_a_program_later_on_path_is_used_without_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stub_exe: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    shims = _npm_bin(tmp_path, monkeypatch)
    _skip_version_check(monkeypatch)
    monkeypatch.setenv("PATH", os.pathsep.join([str(shims), str(stub_exe.parent)]))

    assert Path(AstGrepWrapperBackend()._get_binary_name()) == stub_exe.resolve()
    assert not caplog.records


def test_an_exe_that_links_to_a_batch_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shims = _npm_bin(tmp_path, monkeypatch)
    target = shims / "real.cmd"
    (shims / "ast-grep.cmd").rename(target)
    (shims / "ast-grep").unlink()
    try:
        (shims / "ast-grep.exe").symlink_to(target)
    except OSError:
        pytest.skip("creating a file link needs a privilege this account lacks")

    assert not AstGrepWrapperBackend().is_available()
    assert not (shims / "ran.txt").exists()


def test_a_batch_file_with_no_program_behind_it_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    shims = _npm_bin(tmp_path, monkeypatch)
    backend = AstGrepWrapperBackend()

    assert not backend.is_available()
    assert "cannot be used" in caplog.text
    with pytest.raises(BackendExecutionError, match=r"install a real ast-grep\.exe"):
        backend.search(str(tmp_path / "a.py"), "x", SearchConfig(ast=True, lang="python"))
    assert not (shims / "ran.txt").exists()


def test_a_program_that_resolves_into_the_current_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_exe: Path
) -> None:
    shims = _npm_bin(tmp_path, monkeypatch)
    package = tmp_path / "work" / "cli"
    package.mkdir()
    (package / "ast-grep.exe").write_bytes(stub_exe.read_bytes())
    scope = shims / "node_modules" / "@ast-grep"
    scope.mkdir(parents=True)
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(scope / "cli"), str(package)],
        check=True,
        capture_output=True,
    )

    assert not AstGrepWrapperBackend().is_available()
