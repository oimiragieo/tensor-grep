from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_JS_TEST = _REPO_ROOT / "tests" / "unit" / "test_npm_launcher.mjs"


def test_npm_launcher_exit_contract_via_node() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    proc = subprocess.run(
        [node, "--test", str(_JS_TEST)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
