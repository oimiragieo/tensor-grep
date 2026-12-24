from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tensor_grep.cli import dogfood

_POISONED_KEYS = (
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "__PYVENV_LAUNCHER__",
    "TG_FRONTDOOR_HOPS",
)


def _load_agent_readiness_module() -> Any:
    root = Path(__file__).resolve().parents[2]
    module_path = root / "scripts" / "agent_readiness.py"
    spec = importlib.util.spec_from_file_location("agent_readiness_script", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_isolated_subprocess_env_preserves_unrelated_vars_and_sets_pythonutf8() -> None:
    base = {
        "PATH": r"C:\Windows\System32;C:\Python311",
        "SYSTEMROOT": r"C:\Windows",
        "TG_CUSTOM_KEEP": "keep-value",
        "PYTHONHOME": r"C:\Python312",
        "PYTHONPATH": r"C:\other\site-packages",
        "VIRTUAL_ENV": r"C:\other\.venv",
        "__PYVENV_LAUNCHER__": r"C:\Python312\python.exe",
        "TG_FRONTDOOR_HOPS": "2",
    }

    isolated = dogfood._isolated_subprocess_env(base)

    assert isolated["PATH"] == base["PATH"]
    assert isolated["SYSTEMROOT"] == base["SYSTEMROOT"]
    assert isolated["TG_CUSTOM_KEEP"] == "keep-value"
    assert isolated["PYTHONUTF8"] == "1"
    for key in _POISONED_KEYS:
        assert key not in isolated


def test_dogfood_readiness_strips_poisoned_python_env_for_child_subprocesses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    readiness_script = tmp_path / "scripts" / "agent_readiness.py"
    readiness_script.parent.mkdir(parents=True, exist_ok=True)
    readiness_script.write_text("# stub readiness script\n", encoding="utf-8")

    monkeypatch.setenv("PATH", r"C:\Windows\System32")
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("TG_CUSTOM_DOGFOOD_KEEP", "preserved")
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    for key in _POISONED_KEYS:
        monkeypatch.setenv(key, f"poison-{key}")

    seen_envs: list[dict[str, str] | None] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if Path(command[0]).stem.lower() == "git" and command[1] == "-C":
            assert Path(command[0]).is_absolute()
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        seen_envs.append(kwargs.get("env"))
        payload = json.dumps({"budget_s": 42.0}).encode("utf-8")
        return subprocess.CompletedProcess(command, 0, stdout=payload, stderr=b"")

    def fake_popen(command: list[str], **kwargs: Any) -> SimpleNamespace:
        seen_envs.append(kwargs.get("env"))
        payload = json.dumps({
            "artifact": "agent_readiness_report",
            "root": str(tmp_path),
            "summary": {"passed": 1, "failed": 0, "skipped": 0},
            "results": [{"name": "ok", "status": "passed"}],
        }).encode("utf-8")
        return SimpleNamespace(
            pid=12345,
            returncode=0,
            communicate=lambda timeout=None: (payload, b""),
        )

    monkeypatch.setattr(dogfood.subprocess, "run", fake_run)
    monkeypatch.setattr(dogfood.subprocess, "Popen", fake_popen)

    code, _report = dogfood.run_dogfood_readiness(
        root=tmp_path,
        include_shell_probes=False,
        include_wsl_probe=False,
        progress_mode="never",
        json_output=True,
    )

    assert code == 0
    assert len(seen_envs) == 2
    for env in seen_envs:
        assert env is not None
        assert env["PYTHONUTF8"] == "1"
        assert env["TG_CUSTOM_DOGFOOD_KEEP"] == "preserved"
        for key in _POISONED_KEYS:
            assert key not in env


def test_agent_readiness_subprocess_env_strips_python_and_hop_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_agent_readiness_module()
    monkeypatch.setenv("PATH", r"C:\Windows\System32")
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("TG_CUSTOM_PROBE_KEEP", "still-here")
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    for key in _POISONED_KEYS:
        monkeypatch.setenv(key, f"poison-{key}")

    monkeypatch.setattr(module.shutil, "which", lambda _cmd: "uv")

    seen_envs: list[dict[str, str] | None] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess(command, 0, stdout="ok", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    check = module.Check(
        name="uv-probe",
        command=["uv", "run", "python", "--version"],
        description="Verify uv child inherits clean environment.",
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="1.0.0")

    assert result["status"] == "passed"
    assert len(seen_envs) == 1
    env = seen_envs[0]
    assert env is not None
    assert env["PYTHONUTF8"] == "1"
    assert env["TG_CUSTOM_PROBE_KEEP"] == "still-here"
    assert env["PATH"] == r"C:\Windows\System32"
    assert env["SYSTEMROOT"] == r"C:\Windows"
    for key in _POISONED_KEYS:
        assert key not in env
