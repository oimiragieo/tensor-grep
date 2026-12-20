from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any


def _load_script_module() -> Any:
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "agent_readiness.py"
    spec = importlib.util.spec_from_file_location("agent_readiness", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_agent_readiness_reports_nested_pytest_skips_in_summary(monkeypatch, tmp_path) -> None:
    module = _load_script_module()

    def _fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="18 passed, 2 skipped in 1.23s\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)
    check = module.Check(
        name="agent-capsule-hardcases",
        command=[sys.executable, "-c", "pass"],
        description="nested skips test",
        timeout_s=5,
    )
    result = module.run_check(check, repo_root=tmp_path, expected_version="2.1.17")
    assert result["status"] == "passed"
    assert result["nested_skipped"] == 2
    assert result["message"] == "ok (2 skipped)"

    report = module.build_report(results=[result], expected_version="2.1.17", repo_root=tmp_path)
    assert report["summary"] == {
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "nested_skipped": 2,
    }
