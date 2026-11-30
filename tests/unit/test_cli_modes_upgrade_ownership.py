import sys
from pathlib import Path

from tensor_grep.cli import main as cli_main


def test_upgrade_does_not_execute_or_mutate_path_launcher_with_adjacent_python(
    monkeypatch,
    tmp_path,
):
    native_binary = tmp_path / ".tensor-grep" / "bin" / "tg.exe"
    stale_dir = tmp_path / "miniconda3" / "Scripts"
    native_binary.parent.mkdir(parents=True)
    stale_dir.mkdir(parents=True)
    native_binary.write_text("managed native", encoding="utf-8")
    stale_tg = stale_dir / "tg.exe"
    stale_tg.write_text("stale tensor-grep launcher", encoding="utf-8")
    stale_python = stale_dir.parent / "python.exe"
    stale_python.write_text("", encoding="utf-8")
    candidate_probes: list[Path] = []
    subprocess_calls: list[list[str]] = []

    def _fake_candidate_version(path):
        candidate = Path(path)
        candidate_probes.append(candidate)
        if candidate == native_binary:
            return "tg 0.33.0"
        if candidate == stale_tg:
            raise AssertionError("PATH-derived launcher was executed")
        return None

    def _fake_run(cmd, capture_output=True, text=True, timeout=None, **_kwargs):
        command = [str(part) for part in cmd]
        subprocess_calls.append(command)
        raise AssertionError(f"PATH-derived Python was executed: {command}")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATH", f"{stale_dir};{native_binary.parent}")
    monkeypatch.setattr(cli_main, "_doctor_fresh_shell_path_value", lambda: "")
    monkeypatch.setattr(cli_main, "_doctor_tg_candidate_version", _fake_candidate_version)
    monkeypatch.setattr("subprocess.run", _fake_run)

    cli_main._remove_windows_stale_tensor_grep_python_launchers(
        "0.33.0",
        native_binary,
    )

    assert stale_tg.read_text(encoding="utf-8") == "stale tensor-grep launcher"
    assert stale_tg not in candidate_probes
    assert subprocess_calls == []
