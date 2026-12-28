from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tensor_grep.backends.ripgrep_backend import RipgrepBackend
from tensor_grep.cli import main as cli_main
from tensor_grep.cli import windows_launcher
from tensor_grep.core.config import SearchConfig

_SAMPLE_STDIN = "foo foo\nbar\nfoo\n"


def _run_wheel_cli(args: list[str], *, stdin_text: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["TG_DISABLE_NATIVE_TG"] = "1"
    repo_src = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = (
        f"{repo_src}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else repo_src
    )
    return subprocess.run(
        [sys.executable, "-m", "tensor_grep.cli.bootstrap", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )


def _require_rg() -> None:
    if shutil.which("rg") is None:
        pytest.skip("ripgrep (rg) is required for stdin forwarding CLI checks")


def test_wheel_json_stdin_matches_and_preserves_stdin_source() -> None:
    _require_rg()
    proc = _run_wheel_cli(["search", "--json", "foo", "-"], stdin_text=_SAMPLE_STDIN)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["total_matches"] == 2
    assert payload["total_files"] == 1
    assert payload["matched_file_paths"] == ["<stdin>"]
    assert [m["line_number"] for m in payload["matches"]] == [1, 3]


def test_wheel_ndjson_stdin_emits_match_events() -> None:
    _require_rg()
    proc = _run_wheel_cli(["search", "--ndjson", "foo", "-"], stdin_text=_SAMPLE_STDIN)
    assert proc.returncode == 0, proc.stderr
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert len(events) == 2
    assert all(event["file"] == "<stdin>" for event in events)
    assert [event["line_number"] for event in events] == [1, 3]


def test_wheel_json_count_only_matching_stdin_counts_occurrences() -> None:
    _require_rg()
    proc = _run_wheel_cli(["search", "--json", "-c", "-o", "foo", "-"], stdin_text=_SAMPLE_STDIN)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["total_matches"] == 3
    assert payload["total_files"] == 1
    assert payload["match_counts_by_file"] == {"<stdin>": 3}


def test_wheel_json_mixed_stdin_and_file_reports_both_sources(tmp_path: Path) -> None:
    _require_rg()
    sample_file = tmp_path / "sample.txt"
    sample_file.write_text(_SAMPLE_STDIN, encoding="utf-8")
    proc = _run_wheel_cli(
        ["search", "--json", "foo", "-", str(sample_file)], stdin_text=_SAMPLE_STDIN
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["total_matches"] == 4
    assert payload["total_files"] == 2
    # ripgrep searches the two sources in parallel, so their order is not fixed.
    assert sorted(payload["matched_file_paths"]) == sorted(["<stdin>", str(sample_file)])


def test_wheel_json_empty_stdin_exits_one() -> None:
    _require_rg()
    proc = _run_wheel_cli(["search", "--json", "foo", "-"], stdin_text="")
    assert proc.returncode == 1, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["total_matches"] == 0
    assert payload["total_files"] == 0
    assert payload["matched_file_paths"] == []


def test_ripgrep_backend_keeps_devnull_default_without_stdin_operand() -> None:
    backend = RipgrepBackend()
    mock_result = MagicMock(returncode=1, stdout=b"", stderr=b"")
    with (
        patch.object(backend, "_get_binary_name", return_value="rg"),
        patch(
            "tensor_grep.backends.ripgrep_backend.run_subprocess", return_value=mock_result
        ) as run,
    ):
        backend.search("sample.txt", "foo", config=SearchConfig())
    assert run.call_args.kwargs.get("stdin") == subprocess.DEVNULL


def _stub_windows_repair(
    monkeypatch: pytest.MonkeyPatch, managed_native: Path, path_value: str
) -> list[Path]:
    executed: list[Path] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", path_value)
    monkeypatch.setattr(cli_main, "_doctor_installed_version", lambda: "2.1.19")
    monkeypatch.setattr(cli_main, "_native_tg_version_matches", lambda exp, act: True)
    monkeypatch.setattr(windows_launcher, "_managed_native_frontdoor_path", lambda: managed_native)
    monkeypatch.setattr(
        "tensor_grep.cli.native_frontdoor._native_tg_version_from_verified_bytes",
        lambda _bytes, _path: "tg 2.1.19",
    )

    def _forbid_exec(path: Path) -> str:
        executed.append(Path(path))
        pytest.fail(f"PATH candidate must not be executed: {path}")

    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _forbid_exec)
    return executed


def test_windows_repair_skips_empty_path_dir_before_managed_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    managed_dir = tmp_path / "managed-bin"
    managed_dir.mkdir()
    managed_native = managed_dir / "tg.exe"
    managed_native.write_bytes(b"managed")

    executed = _stub_windows_repair(monkeypatch, managed_native, f"{empty_dir};{managed_dir}")

    result = windows_launcher._repair_windows_python_subprocess_launcher(allow_foreign_rename=False)
    assert result["status"] == "already_ok"
    assert result["foreign_path"] is None
    assert executed == []


def test_windows_repair_reports_real_conflicting_exe_before_managed_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign_dir = tmp_path / "foreign-bin"
    foreign_dir.mkdir()
    foreign_tg = foreign_dir / "tg.exe"
    foreign_tg.write_bytes(b"foreign")
    managed_dir = tmp_path / "managed-bin"
    managed_dir.mkdir()
    managed_native = managed_dir / "tg.exe"
    managed_native.write_bytes(b"managed")

    executed = _stub_windows_repair(monkeypatch, managed_native, f"{foreign_dir};{managed_dir}")

    result = windows_launcher._repair_windows_python_subprocess_launcher(allow_foreign_rename=True)
    assert result["status"] == "blocked_untrusted_path_candidate"
    assert result["foreign_path"] == str(foreign_tg)
    assert executed == []
    assert foreign_tg.read_bytes() == b"foreign"


def test_windows_fresh_shell_blocker_skips_empty_dir_before_managed_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "empty-bin"
    empty_dir.mkdir()
    managed_dir = tmp_path / "managed-bin"
    managed_dir.mkdir()
    monkeypatch.setattr(windows_launcher.sys, "platform", "win32")

    blocker = windows_launcher._windows_python_subprocess_resolution_blocker(
        managed_dir=managed_dir,
        path_value=f"{empty_dir};{managed_dir}",
    )
    assert blocker is None


def test_windows_fixed_dir_lacks_tg_exe_refuses_reparse_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "junction-parent"
    child = parent / "sub"
    child.mkdir(parents=True)
    candidate = child / "tg.exe"

    real_lstat = os.lstat

    def _fake_lstat(path: os.PathLike[str] | str) -> os.stat_result:
        res = real_lstat(path)
        if Path(path) == parent:

            class _ReparseStat:
                st_mode = res.st_mode
                st_file_attributes = getattr(res, "st_file_attributes", 0) | 0x400

            return _ReparseStat()  # type: ignore[return-value]
        return res

    monkeypatch.setattr(windows_launcher.os, "lstat", _fake_lstat)
    assert windows_launcher._windows_fixed_dir_lacks_tg_exe(child, candidate) is False
