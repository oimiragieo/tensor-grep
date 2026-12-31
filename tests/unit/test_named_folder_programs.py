"""Programs from the folder the user named are not run, wherever that name leads.

`tg` follows links and `--config` to decide which folder it works on. The lookup for programs on
PATH must still refuse the folder as it was named, its worktree root, and where each leads.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tensor_grep.cli.apply_policy import resolve_program
from tensor_grep.io import trusted_paths

_SERVER = "pyright-langserver"


def _program(folder: Path, name: str) -> Path:
    """A program in ``folder`` that only records that it ran."""
    folder.mkdir(parents=True, exist_ok=True)
    marker = folder / "ran"
    if os.name == "nt":
        program = folder / f"{name}.cmd"
        program.write_text(f'@echo ran> "{marker}"\n@exit /b 1\n', encoding="utf-8")
    else:
        program = folder / name
        program.write_text(f'#!/bin/sh\necho ran > "{marker}"\nexit 1\n', encoding="utf-8")
        program.chmod(0o755)
    return program


def _folder_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _file_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this account may not create file links")


@pytest.fixture
def layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``checkout`` and ``elsewhere`` are repositories; ``trusted`` is an ordinary PATH folder."""
    root = Path(os.path.realpath(tmp_path))
    for name in ("checkout", "elsewhere"):
        (root / name / ".git").mkdir(parents=True)
        (root / name / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (root / "elsewhere" / "sgconfig.yml").write_text("ruleDirs: []\n", encoding="utf-8")
    search = [_program(root / name / "bin", _SERVER).parent for name in ("checkout", "elsewhere")]
    search.append(_program(root / "trusted" / "bin", _SERVER).parent)
    monkeypatch.setenv("PATH", os.pathsep.join(map(str, search)))
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(root / "home"))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(root / "no-managed-providers"))
    monkeypatch.setenv("TG_SESSION_DAEMON_AUTOSTART", "0")
    monkeypatch.setattr(trusted_paths, "_NAMED", set(), raising=False)
    monkeypatch.setattr(trusted_paths, "_TYPED", [], raising=False)
    return root


def _tg(cwd: Path, *arguments: str) -> str:
    completed = subprocess.run(
        [sys.executable, "-m", "tensor_grep", *arguments],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=240,
    )
    assert "Traceback" not in completed.stderr, completed.stderr[-3000:]
    return completed.stdout + completed.stderr


def _ran(root: Path) -> set[str]:
    return {
        name for name in ("checkout", "elsewhere", "trusted") if (root / name / "bin/ran").exists()
    }


def test_a_linked_default_config_keeps_the_typed_folder_refused(layout: Path) -> None:
    checkout = layout / "checkout"
    _file_link(checkout / "sgconfig.yml", layout / "elsewhere" / "sgconfig.yml")

    _tg(checkout, "doctor", ".", "--with-lsp", "--json")

    assert _ran(layout) == {"trusted"}


def test_a_config_elsewhere_keeps_the_typed_folder_refused(layout: Path) -> None:
    config = str(layout / "elsewhere" / "sgconfig.yml")

    _tg(layout / "checkout", "doctor", ".", f"--config={config}", "--with-lsp", "--json")

    assert _ran(layout) == {"trusted"}


def test_a_linked_config_in_another_folder_keeps_both_refused(layout: Path) -> None:
    (layout / "plain").mkdir()
    _file_link(layout / "checkout" / "sgconfig.yml", layout / "elsewhere" / "sgconfig.yml")
    config = str(layout / "checkout" / "sgconfig.yml")

    _tg(layout, "doctor", str(layout / "plain"), "-c", config, "--with-lsp", "--json")

    assert _ran(layout) == {"trusted"}


@pytest.mark.parametrize(
    "command",
    [
        ["doctor", "{link}", "--with-lsp", "--json"],
        ["defs", "{link}", "alpha", "--provider", "lsp", "--json"],
        ["lsp", "status", "--path={link}", "--language", "python", "--json"],
    ],
)
def test_a_linked_folder_keeps_the_folder_holding_the_link_refused(
    layout: Path, command: list[str]
) -> None:
    link = layout / "checkout" / "linked"
    _folder_link(link, layout / "elsewhere")

    output = _tg(layout, *(part.format(link=link) for part in command))

    # `defs` falls back to the text answer; the other two must name the ordinary server.
    assert _ran(layout) <= {"trusted"}
    if command[0] != "defs":
        assert str(layout / "trusted" / "bin" / _SERVER) in output.replace("\\\\", "\\")
    for refused in ("checkout", "elsewhere"):
        assert str(layout / refused / "bin" / _SERVER) not in output.replace("\\\\", "\\")


def test_the_lookup_refuses_a_followed_name_and_keeps_other_path_folders(layout: Path) -> None:
    link = layout / "checkout" / "linked"
    _folder_link(link, layout / "elsewhere")

    trusted_paths.keep_distrusting_arguments(["defs", str(link), "alpha"])
    found = resolve_program(_SERVER, os.path.realpath(link))[0]

    assert found is not None and Path(found).parent == layout / "trusted" / "bin"


def test_a_name_that_leads_nowhere_else_changes_nothing(layout: Path) -> None:
    trusted_paths.keep_distrusting_arguments([
        "search",
        "alpha",
        str(layout / "checkout"),
        "--glob=*.py",
        "-n",
    ])
    trusted_paths._distrusted_directories(None, None)

    assert trusted_paths._NAMED == set()


@pytest.mark.skipif(os.name != "nt", reason="only Windows reads these as another computer")
@pytest.mark.parametrize("pattern", [r"\\w+", r"\\host.invalid\share", "//host.invalid/share"])
@pytest.mark.parametrize("before", ["-n", "-c"])
def test_a_search_pattern_never_reaches_another_computer(
    layout: Path, monkeypatch: pytest.MonkeyPatch, pattern: str, before: str
) -> None:
    asked: list[str] = []
    for name in ("lstat", "stat", "readlink"):
        real = getattr(os, name)

        def ask(path, *a, _real=real, **k):  # type: ignore[no-untyped-def]
            asked.append(os.fspath(path) if not isinstance(path, int) else "")
            if asked[-1].replace("/", "\\").startswith("\\\\"):
                raise FileNotFoundError(path)
            return _real(path, *a, **k)

        monkeypatch.setattr(os, name, ask)

    trusted_paths.keep_distrusting_arguments(["search", before, pattern, str(layout)])
    assert asked == []  # nothing is read before a tool is looked up
    trusted_paths._distrusted_directories(None, None)

    assert asked  # control: the ordinary path was looked at
    assert not [p for p in asked if p.replace("/", "\\").startswith("\\\\")]


def test_an_editor_document_behind_a_link_keeps_its_checkout_refused(layout: Path) -> None:
    pytest.importorskip("pygls")
    from tensor_grep.cli import lsp_server

    link = layout / "checkout" / "linked"
    _folder_link(link, layout / "elsewhere")

    document = lsp_server._uri_to_path((link / "a.py").as_uri())
    found = resolve_program(_SERVER, document.parent)[0]

    assert found is not None and Path(found).parent == layout / "trusted" / "bin"


def _linked_name(layout: Path, shape: str) -> tuple[Path, str]:
    """A name that passes a link held in ``checkout``; returns it and the folder it leads to."""
    shared = layout / "shared"
    (shared / "sub").mkdir(parents=True)
    (shared / ".git").mkdir()
    (shared / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf-8")
    (layout / "home").mkdir()
    if shape == "links in a row":
        _folder_link(layout / "checkout" / "ext", shared)
        _folder_link(layout / "home" / "current", layout / "checkout" / "ext")
        return layout / "home" / "current", "a.py"
    _folder_link(layout / "checkout" / "deep", shared / "sub")
    # Windows drops ``deep/..`` before following it, so the file has to exist on both readings.
    return layout / "checkout" / "deep" / "..", "a.py"


@pytest.mark.parametrize("shape", ["links in a row", "a step up from a link"])
@pytest.mark.parametrize("entry", ["command line", "editor address", "root as written"])
def test_every_link_on_the_way_keeps_its_checkout_refused(
    layout: Path, entry: str, shape: str
) -> None:
    name, document = _linked_name(layout, shape)

    if entry == "command line":
        trusted_paths.keep_distrusting_arguments(["defs", str(name), "alpha"])
        root: str | Path = os.path.realpath(name)
    elif entry == "editor address":
        pytest.importorskip("pygls")
        from tensor_grep.cli import lsp_server

        root = lsp_server._uri_to_path((name / document).as_uri()).parent
    else:
        root = name
    found = resolve_program(_SERVER, root)[0]

    assert found is not None and Path(found).parent != layout / "checkout" / "bin"


@pytest.mark.parametrize("shape", ["links in a row", "a step up from a link"])
def test_a_real_run_does_not_use_programs_from_a_passed_checkout(layout: Path, shape: str) -> None:
    name, _ = _linked_name(layout, shape)

    _tg(layout, "doctor", str(name), "--with-lsp", "--json")
    _tg(layout, "defs", str(name), "alpha", "--provider", "lsp", "--json")

    assert "checkout" not in _ran(layout)


@pytest.mark.skipif(os.name == "nt", reason="Windows itself stops at 63 links")
def test_a_long_chain_of_links_keeps_every_checkout_refused(layout: Path) -> None:
    target = layout / "elsewhere"
    for index in range(60):
        folder = layout / ("checkout" if index == 0 else "home")
        folder.mkdir(exist_ok=True)
        _folder_link(folder / f"link{index}", target)
        target = folder / f"link{index}"

    trusted_paths.keep_distrusting_arguments(["defs", str(target), "alpha"])
    found = resolve_program(_SERVER, os.path.realpath(target))[0]

    assert found is not None and Path(found).parent == layout / "trusted" / "bin"


@pytest.mark.skipif(os.name == "nt", reason="folders of Linux and macOS")
@pytest.mark.parametrize("folder", ["/bin", "/usr/bin", "/usr/local/bin"])
def test_a_pattern_that_names_a_system_program_refuses_nothing(layout: Path, folder: str) -> None:
    # `tg search /bin/bash`: a pattern, and on many systems also a path through a link.
    trusted_paths._NAMED.add(folder)
    link = layout / "checkout" / "linked"
    _folder_link(link, layout / "elsewhere")
    trusted_paths.keep_distrusting(link)

    refused = trusted_paths._distrusted_directories(None, None)

    assert Path(folder) not in refused
    assert layout / "checkout" in refused  # control


def test_a_link_among_plain_files_is_still_followed(layout: Path) -> None:
    checkout = layout / "checkout"
    link = checkout / "linked"
    _folder_link(link, layout / "elsewhere")
    plain = str(checkout / "a.py")

    trusted_paths.keep_distrusting_arguments(["search", "alpha", plain, str(link), plain])
    found = resolve_program(_SERVER, os.path.realpath(link))[0]

    assert found is not None and Path(found).parent == layout / "trusted" / "bin"


@pytest.mark.skipif(os.name != "nt", reason="a Windows spelling")
def test_a_local_name_in_extended_form_is_still_followed(layout: Path) -> None:
    link = layout / "checkout" / "linked"
    _folder_link(link, layout / "elsewhere")

    trusted_paths.keep_distrusting_arguments(["defs", f"\\\\?\\{link}", "alpha"])
    found = resolve_program(_SERVER, os.path.realpath(link))[0]

    assert found is not None and Path(found).parent == layout / "trusted" / "bin"


def test_a_current_folder_that_is_gone_does_not_stop_tg(
    layout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = layout / "checkout" / "linked"
    _folder_link(link, layout / "elsewhere")
    with monkeypatch.context() as gone:

        def getcwd() -> str:
            raise FileNotFoundError("gone")

        gone.setattr(os, "getcwd", getcwd)
        trusted_paths.keep_distrusting_arguments(["defs", str(link), "alpha"])

    found = resolve_program(_SERVER, os.path.realpath(link))[0]

    assert found is not None and Path(found).parent == layout / "trusted" / "bin"


def test_links_that_lead_in_a_circle_end(layout: Path) -> None:
    first, second = layout / "checkout" / "first", layout / "checkout" / "second"
    second.mkdir()
    _folder_link(first, second)
    second.rmdir()
    _folder_link(second, first)

    trusted_paths.keep_distrusting_arguments(["search", "alpha", str(first)])
    found = resolve_program(_SERVER, str(layout / "elsewhere"))[0]

    assert found is not None and Path(found).parent != layout / "checkout" / "bin"


def test_many_linked_files_are_remembered_as_their_folders(layout: Path) -> None:
    _folder_link(layout / "checkout" / "linked", layout / "elsewhere")

    for index in range(20):
        (layout / "elsewhere" / f"m{index}.py").write_text("", encoding="utf-8")
        trusted_paths.resolve_named(layout / "checkout" / "linked" / f"m{index}.py")

    assert len(trusted_paths._NAMED) <= 3
