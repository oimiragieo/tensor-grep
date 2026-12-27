import inspect
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


def _resolve(flags: list[str]) -> Any:
    from tensor_grep.cli.routers import search_flag_resolution as module

    given = dict.fromkeys(inspect.signature(module.resolve_search_flags).parameters, False)
    given |= {"raw_search_args": flags, "color_source_name": None, "color": "auto"}
    return module.resolve_search_flags(**given)


def test_ignore_resets_the_narrow_switches_but_not_files() -> None:
    assert not _resolve(["--no-ignore-dot", "--ignore"]).no_ignore_dot
    assert _resolve(["--no-ignore-files", "--ignore"]).no_ignore_files
    state = _resolve(["--no-ignore", "--ignore-dot"])
    assert (state.no_ignore, state.ignore_dot, state.no_ignore_vcs) == (False, True, True)


# (count, count_matches, files_with_matches, files_without_match), as rg 14.1.1 decides them.
@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["-l", "--files-without-match"], (False, False, False, True)),
        (["--files-without-match", "-l"], (False, False, True, False)),
        (["-l", "-c"], (True, False, False, False)),
        (["-c", "-l"], (False, False, True, False)),
        (["-c", "--count-matches"], (False, True, False, False)),
        (["--count-matches", "-c"], (True, False, False, False)),
        (["-lc"], (True, False, False, False)),
    ],
)
def test_later_output_mode_wins(flags: list[str], expected: tuple[bool, ...]) -> None:
    from tensor_grep.cli.routers.search_flag_resolution import resolve_output_mode

    assert resolve_output_mode(flags, True, True, True, True) == expected


def _search(folder: Path, *flags: str) -> str:
    """rg writes to the process's own stdout, which CliRunner cannot see."""
    (folder / "a.txt").write_text("needle\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "tensor_grep", "search", *flags, "needle"],
        cwd=folder,
        env={**os.environ, "TG_DISABLE_NATIVE_TG": "1"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_no_json_after_json_turns_the_aggregate_envelope_off(tmp_path: Path) -> None:
    assert json.loads(_search(tmp_path, "--no-json", "--json"))["total_matches"] == 1
    assert _search(tmp_path, "--json", "--no-json") == "a.txt:needle"


@pytest.mark.parametrize(
    ("flags", "expected"),
    [(["-a", "--no-binary"], (False, True)), (["--no-binary", "-a"], (True, False))],
)
def test_text_and_binary_flags_are_one_mode(flags: list[str], expected: tuple[bool, bool]) -> None:
    resolved = _resolve(flags)
    assert (resolved.text, resolved.no_binary) == expected


def test_each_u_counts_as_the_flag_it_stands_for() -> None:
    state = _resolve(["-uuu"])
    assert (state.no_ignore, state.hidden, state.binary) == (True, True, True)
    assert _resolve(["-u", "--ignore"]).ignore and not _resolve(["-u", "--ignore"]).no_ignore
    state = _resolve(["-u", "--ignore-vcs"])
    assert (state.no_ignore, state.no_ignore_dot, state.ignore_vcs) == (False, True, True)
    assert not _resolve(["-uu", "--no-hidden"]).hidden
    assert not _resolve(["-uuu", "--no-binary"]).binary


@pytest.mark.parametrize(
    ("flags", "git", "dot"),
    [
        (["--no-ignore-vcs", "--ignore"], True, True),
        (["--no-ignore", "--ignore-vcs"], True, False),
        (["-u", "--ignore"], True, True),
        (["--ignore", "-u"], False, False),
    ],
)
def test_text_search_outside_git_keeps_the_root_ignore_files_of_the_last_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, flags: list[str], git: bool, dot: bool
) -> None:
    from tensor_grep.cli import bootstrap

    for name in (".gitignore", ".ignore"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    argv: list[str] = []
    monkeypatch.setattr(
        bootstrap,
        "_streaming_passthrough_returncode",
        lambda command, **_: argv.extend(command) or 0,
    )
    bootstrap._run_rg_passthrough("rg", [*flags, "needle", str(tmp_path)])
    used = {Path(value).name for value in argv[: argv.index(flags[0])] if value.endswith("ignore")}
    assert used == {n for n, on in ((".gitignore", git), (".ignore", dot)) if on}


def test_text_search_does_not_load_the_heavy_flag_resolver() -> None:
    """`dataclasses` pulls in `inspect`: about 20 ms on every text search."""
    code = (
        "import sys; from tensor_grep.cli import bootstrap as b; "
        "b._streaming_passthrough_returncode = lambda *a, **k: 0; "
        "b._run_rg_passthrough('rg', ['-u', 'needle', 'no-such-folder']); "
        "print('dataclasses' in sys.modules)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "False", done.stderr


@pytest.mark.parametrize(
    ("flags", "expected"), [(["-l", "-c"], "a.txt:1"), (["-c", "-l"], "a.txt")]
)
def test_the_later_of_count_and_files_modes_decides_the_output(
    flags: list[str], expected: str, tmp_path: Path
) -> None:
    assert _search(tmp_path, *flags) == expected
