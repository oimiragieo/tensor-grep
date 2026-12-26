from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tensor_grep.backends import ripgrep_backend as rb
from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli.formatters.csv_fmt import CsvFormatter
from tensor_grep.cli.formatters.table_fmt import TableFormatter
from tensor_grep.cli.runtime_paths import resolve_ripgrep_binary
from tensor_grep.core.config import SearchConfig
from tensor_grep.core.dependency_grounding import dependency_grounding
from tensor_grep.core.result import MatchLine, SearchResult

_REPO_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _run_python_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = _REPO_SRC
    env.pop("TG_DISABLE_NATIVE_FRONTDOOR", None)
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep.cli.bootstrap", "search", *args],
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_m1_search_counts_forces_with_filename_and_no_color(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        seen_cmds.append(list(cmd))
        return SimpleNamespace(
            returncode=0,
            stdout=f"{tmp_path / 'hit.txt'}\x002\n".encode(),
            stderr=b"",
        )

    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")
    monkeypatch.setattr(rb, "run_subprocess", _fake_run)

    config = SearchConfig(count_matches=True, no_filename=True, color="always")
    result = RipgrepBackend()._search_counts(str(tmp_path), "needle", config)

    assert len(seen_cmds) == 1
    cmd = seen_cmds[0]
    assert "--with-filename" in cmd
    assert "--no-filename" not in cmd
    assert "-0" in cmd or "--null" in cmd
    color_idx = cmd.index("--color")
    assert cmd[color_idx + 1] == "never"
    assert result.total_matches == 2
    assert result.total_files == 1
    assert result.matched_file_paths == [str(tmp_path / "hit.txt")]
    assert result.match_counts_by_file == {str(tmp_path / "hit.txt"): 2}


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_m1_cli_files_without_match_count_matches_no_filename_and_color(
    tmp_path: Path,
) -> None:
    hit = tmp_path / "hit.txt"
    miss = tmp_path / "miss.txt"
    hit.write_text("needle line\n", encoding="utf-8")
    miss.write_text("other line\n", encoding="utf-8")

    proc = _run_python_cli(
        "--files-without-match",
        "--count-matches",
        "--no-filename",
        "--color",
        "always",
        "needle",
        str(hit),
        str(miss),
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    plain_stdout = re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout).strip()
    assert plain_stdout == str(miss)

    # All files match: must exit 1 and emit nothing.
    proc_all_match = _run_python_cli(
        "--files-without-match",
        "--count-matches",
        "--no-filename",
        "--color",
        "always",
        "needle",
        str(hit),
    )
    assert proc_all_match.returncode == 1, (proc_all_match.stdout, proc_all_match.stderr)
    assert proc_all_match.stdout == ""


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_m2_equivalent_operands_do_not_double_count_and_hardlinks_remain_distinct(
    tmp_path: Path,
) -> None:
    readme = tmp_path / "README.md"
    readme.write_text("tensor alpha\ntensor beta\n", encoding="utf-8")

    proc = _run_python_cli("--json", "tensor", "README.md", "./README.md", cwd=tmp_path)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["total_matches"] == 2
    assert payload["total_files"] == 1
    assert len(payload["matches"]) == 2

    # Distinct hardlink filenames must both remain visible.
    hardlink = tmp_path / "README_LINK.md"
    try:
        os.link(readme, hardlink)
    except OSError:
        pytest.skip("hardlinks not supported on filesystem")
    proc_link = _run_python_cli("--json", "tensor", "README.md", "README_LINK.md", cwd=tmp_path)
    assert proc_link.returncode == 0, (proc_link.stdout, proc_link.stderr)
    link_payload = json.loads(proc_link.stdout)
    assert link_payload["total_matches"] == 4
    assert link_payload["total_files"] == 2


def test_m3_build_cmd_resolves_context_overrides_independently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(RipgrepBackend, "_get_binary_name", lambda self: "rg")
    backend = RipgrepBackend()

    cmd_after = backend._build_cmd(
        str(tmp_path), "x", SearchConfig(context=1, after_context=4), json_mode=False
    )
    assert "-C" not in cmd_after
    assert cmd_after[cmd_after.index("-B") + 1] == "1"
    assert cmd_after[cmd_after.index("-A") + 1] == "4"

    cmd_before = backend._build_cmd(
        str(tmp_path), "x", SearchConfig(context=1, before_context=3), json_mode=False
    )
    assert "-C" not in cmd_before
    assert cmd_before[cmd_before.index("-B") + 1] == "3"
    assert cmd_before[cmd_before.index("-A") + 1] == "1"

    cmd_same = backend._build_cmd(str(tmp_path), "x", SearchConfig(context=2), json_mode=False)
    assert cmd_same[cmd_same.index("-C") + 1] == "2"
    assert "-B" not in cmd_same
    assert "-A" not in cmd_same


def test_m4_csv_and_table_formatters_emit_count_rows() -> None:
    result = SearchResult(
        matches=[],
        matched_file_paths=["a.py", "b.py"],
        match_counts_by_file={"a.py": 3, "b.py": 1},
        total_files=2,
        total_matches=4,
    )

    csv_out = CsvFormatter().format(result)
    assert csv_out.splitlines() == ["file,count", "a.py,3", "b.py,1"]

    table_out = TableFormatter().format(result)
    assert table_out.splitlines() == ["File\tCount", "a.py\t3", "b.py\t1"]


def test_m5_csv_formatter_preserves_trailing_whitespace_on_final_match() -> None:
    result = SearchResult(
        matches=[MatchLine(file="a.py", line_number=1, text="hello   \n")],
        total_files=1,
        total_matches=1,
    )

    csv_out = CsvFormatter().format(result)
    assert csv_out.splitlines() == ["file,line_number,text", "a.py,1,hello   "]


@pytest.mark.parametrize("flag", ["-l", "--files-without-match"])
def test_m6_format_json_refuses_path_list_modes(tmp_path: Path, flag: str) -> None:
    target = tmp_path / "a.txt"
    target.write_text("alpha\n", encoding="utf-8")

    proc = _run_python_cli("--format", "json", flag, "alpha", str(target))
    assert proc.returncode == 2, (proc.stdout, proc.stderr)
    payload = json.loads(proc.stdout)
    assert payload["error"] == "unsupported_flag"


def test_m7_dependency_grounding_canonicalizes_pypi_package_names(
    tmp_path: Path, frozen_grounding_clock
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["zope.interface>=6.0"]\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "zope-interface"\nversion = "7.0"\n',
        encoding="utf-8",
    )

    evidence = dependency_grounding(tmp_path, mode="local")
    assert evidence is not None
    deps = evidence["dependencies"]
    pypi_deps = [d for d in deps if d["ecosystem"] == "pypi"]
    assert len(pypi_deps) == 1
    dep = pypi_deps[0]
    assert dep["constraints"]
    assert [v["value"] for v in dep["resolved_versions"]] == ["7.0"]
    assert dep["resolution_status"] == "lockfile"


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_m1_cli_files_without_match_count_matches_path_separator(
    tmp_path: Path,
) -> None:
    nested = tmp_path / "pkg" / "sub"
    nested.mkdir(parents=True)
    hit = nested / "hit.txt"
    miss = nested / "miss.txt"
    hit.write_text("needle line\n", encoding="utf-8")
    miss.write_text("other line\n", encoding="utf-8")

    proc = _run_python_cli(
        "--files-without-match",
        "--count-matches",
        "--path-separator=@",
        "needle",
        str(tmp_path),
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    lines = [line for line in proc.stdout.splitlines() if line]
    assert len(lines) == 1
    assert lines[0].endswith("miss.txt")


@pytest.mark.skipif(resolve_ripgrep_binary() is None, reason="rg not installed")
def test_l1_quiet_json_no_match_emits_no_stdout_and_exits_1(tmp_path: Path) -> None:
    target = tmp_path / "README.md"
    target.write_text("tensor grep\n", encoding="utf-8")

    proc = _run_python_cli("--json", "-q", "xyzNoSuchWord", str(target))
    assert proc.returncode == 1, (proc.stdout, proc.stderr)
    assert proc.stdout == ""
