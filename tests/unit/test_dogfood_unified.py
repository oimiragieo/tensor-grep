from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tensor_grep.cli import dogfood_unified as unified
from tensor_grep.cli.main import app


def _feature_result(status: str = "passed") -> dict[str, object]:
    return {
        "results": [{"name": "SQL query file", "status": status}],
        "summary": {status: 1},
        "artifact_identity": {"version": "2.0.0"},
    }


def test_mutually_exclusive_modes_before_testing() -> None:
    result = CliRunner().invoke(app, ["dogfood", "--features", "--all"])
    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_features_uses_packaged_runner_outside_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = []
    monkeypatch.setenv("TG_NATIVE_TG_BINARY", "selected-tg.exe")

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(command)
        assert kwargs["cwd"] == tmp_path
        assert kwargs["env"]["TG_BIN"] == "selected-tg.exe"  # type: ignore[index]
        return subprocess.CompletedProcess(command, 0, json.dumps(_feature_result()).encode(), b"")

    monkeypatch.setattr(unified.subprocess, "run", run)
    code, report = unified.run_unified_dogfood(root=tmp_path, features=True)
    assert code == 0
    assert commands[0][1:4] == ["-I", "-m", "tensor_grep.cli.dogfood_features"]
    assert report["mode"] == "features"
    assert report["selected_checks"] == ["SQL query file"]
    assert not (tmp_path / "scripts").exists()


def test_all_deduplicates_union(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        unified.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(_feature_result()).encode(), b""
        ),
    )
    readiness = {
        "agent_readiness": {
            "results": [
                {"name": "SQL query file", "status": "passed"},
                {"name": "readiness", "status": "passed"},
            ]
        }
    }
    monkeypatch.setattr(unified, "run_dogfood_readiness", lambda **kwargs: (0, readiness))
    code, report = unified.run_unified_dogfood(root=tmp_path, all_checks=True)
    assert code == 0
    assert report["selected_checks"] == ["SQL query file", "readiness"]
    assert report["agent_readiness"]["summary"]["passed"] == 2


def test_artifact_refusal_prevents_readiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    refused = _feature_result("failed")
    refused.pop("artifact_identity")
    monkeypatch.setattr(
        unified.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, json.dumps(refused).encode(), b""
        ),
    )
    monkeypatch.setattr(
        unified,
        "run_dogfood_readiness",
        lambda **kwargs: pytest.fail("readiness ran after artifact refusal"),
    )
    code, report = unified.run_unified_dogfood(root=tmp_path, all_checks=True)
    assert code == 1
    assert report["verdict"]["status"] == "FAIL"


def test_features_timeout_is_separate_from_skip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(unified.subprocess, "run", run)
    code, report = unified.run_unified_dogfood(root=tmp_path, features=True, timeout_s=1)
    assert code == 1
    assert report["agent_readiness"]["summary"]["timed_out"] == 1
    assert report["agent_readiness"]["summary"]["skipped"] == 0
    assert report["verdict"]["failed_checks"] == ["packaged-feature-runner"]


def test_features_default_expected_version_from_selected_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="tensor-grep"\nversion="2.0.0"\n', encoding="utf-8"
    )

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert command[command.index("--expected-version") + 1] == "2.0.0"
        return subprocess.CompletedProcess(command, 0, json.dumps(_feature_result()).encode(), b"")

    monkeypatch.setattr(unified.subprocess, "run", run)
    code, report = unified.run_unified_dogfood(root=tmp_path, features=True)
    assert code == 0
    assert report["expected_version_source"] == "selected-checkout-pyproject"


def test_duplicate_pass_cannot_hide_feature_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        unified.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, json.dumps(_feature_result("failed")).encode(), b""
        ),
    )
    readiness = {"agent_readiness": {"results": [{"name": "SQL query file", "status": "passed"}]}}
    monkeypatch.setattr(unified, "run_dogfood_readiness", lambda **kwargs: (0, readiness))
    code, report = unified.run_unified_dogfood(root=tmp_path, all_checks=True)
    assert code == 1
    assert report["agent_readiness"]["summary"]["failed"] == 1
    evidence = report["agent_readiness"]["results"][0]["duplicate_evidence"]
    assert [item["status"] for item in evidence] == ["failed", "passed"]


@pytest.mark.parametrize("malformed_stdout", [False, True])
def test_runner_protocol_and_diagnostics_decode_independently(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, malformed_stdout: bool
) -> None:
    original = subprocess.run
    output = b"\xff" if malformed_stdout else json.dumps(_feature_result()).encode()

    def child(command, **kwargs):
        script = f"import sys;sys.stderr.buffer.write(b'\\xff');sys.stdout.buffer.write({output!r})"
        return original([unified.sys.executable, "-I", "-c", script], **kwargs)

    monkeypatch.setattr(unified.subprocess, "run", child)
    code, report = unified.run_unified_dogfood(root=tmp_path, features=True)
    assert code == int(malformed_stdout)
    assert report["verdict"]["status"] == ("FAIL" if malformed_stdout else "PASS")


def test_features_prefers_invoked_argv0_over_sibling_and_stale_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    exe_name = "tg.exe" if os.name == "nt" else "tg"
    invoked_dir = tmp_path / "invoked"
    invoked_dir.mkdir()
    invoked_tg = invoked_dir / exe_name
    invoked_tg.write_bytes(b"invoked-tg")

    venv_dir = tmp_path / "venv" / "Scripts"
    venv_dir.mkdir(parents=True)
    venv_py = venv_dir / ("python.exe" if os.name == "nt" else "python")
    venv_tg = venv_dir / exe_name
    venv_py.write_bytes(b"py")
    venv_tg.write_bytes(b"venv-tg")

    stale_dir = tmp_path / "stale_global"
    stale_dir.mkdir()
    (stale_dir / exe_name).write_bytes(b"stale-tg")

    monkeypatch.delenv("TG_BIN", raising=False)
    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.setenv("PATH", str(stale_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(unified.sys, "executable", str(venv_py))
    monkeypatch.setattr(unified.sys, "argv", [str(invoked_tg), "dogfood", "--features"])

    captured_env: dict[str, str] = {}

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured_env.update(kwargs["env"])  # type: ignore[arg-type]
        return subprocess.CompletedProcess(command, 0, json.dumps(_feature_result()).encode(), b"")

    monkeypatch.setattr(unified.subprocess, "run", run)
    code, _report = unified.run_unified_dogfood(root=tmp_path, features=True)
    assert code == 0
    assert captured_env["TG_BIN"] == os.path.abspath(invoked_tg)


def test_features_normalizes_relative_invoked_argv0_across_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    exe_name = "tg.exe" if os.name == "nt" else "tg"
    invoked_dir = tmp_path / "caller_cwd"
    invoked_dir.mkdir()
    invoked_tg = invoked_dir / exe_name
    invoked_tg.write_bytes(b"invoked-tg")

    target_root = tmp_path / "other_repo"
    target_root.mkdir()

    monkeypatch.chdir(invoked_dir)
    monkeypatch.delenv("TG_BIN", raising=False)
    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.setattr(unified.sys, "argv", [f".{os.sep}{exe_name}", "dogfood", "--features"])

    captured_env: dict[str, str] = {}

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured_env.update(kwargs["env"])  # type: ignore[arg-type]
        return subprocess.CompletedProcess(command, 0, json.dumps(_feature_result()).encode(), b"")

    monkeypatch.setattr(unified.subprocess, "run", run)
    code, _report = unified.run_unified_dogfood(root=target_root, features=True)
    assert code == 0
    assert os.path.isabs(captured_env["TG_BIN"])
    assert captured_env["TG_BIN"] == os.path.abspath(invoked_tg)


def test_features_falls_back_to_sibling_then_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    exe_name = "tg.exe" if os.name == "nt" else "tg"
    venv_dir = tmp_path / "venv" / "Scripts"
    venv_dir.mkdir(parents=True)
    venv_py = venv_dir / ("python.exe" if os.name == "nt" else "python")
    venv_tg = venv_dir / exe_name
    venv_py.write_bytes(b"py")
    venv_tg.write_bytes(b"venv-tg")

    monkeypatch.delenv("TG_BIN", raising=False)
    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.setattr(unified.sys, "executable", str(venv_py))
    monkeypatch.setattr(unified.sys, "argv", [str(venv_py), "-m", "tensor_grep", "dogfood"])

    captured_envs: list[dict[str, str]] = []

    def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        captured_envs.append(dict(kwargs["env"]))  # type: ignore[arg-type]
        return subprocess.CompletedProcess(command, 0, json.dumps(_feature_result()).encode(), b"")

    monkeypatch.setattr(unified.subprocess, "run", run)
    code, _report = unified.run_unified_dogfood(root=tmp_path, features=True)
    assert code == 0
    assert captured_envs[-1]["TG_BIN"] == os.path.abspath(venv_tg)

    # Remove sibling binary -> TG_BIN is not forced, allowing PATH discovery in dogfood_features.
    venv_tg.unlink()
    code, _report = unified.run_unified_dogfood(root=tmp_path, features=True)
    assert code == 0
    assert "TG_BIN" not in captured_envs[-1]
