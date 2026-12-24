import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_governance_doc_size_ratchet() -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_governance_doc_size.py")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"Governance doc size budget exceeded:\n{result.stdout}\n{result.stderr}"
    )


@pytest.mark.parametrize("rel_path", ["AGENTS.md", "CLAUDE.md"])
def test_c20_e17_agents_md_limit_is_within_3x_of_its_size(rel_path: str) -> None:
    """A limit many times the file's size can never fail."""
    spec = importlib.util.spec_from_file_location(
        "check_governance_doc_size", REPO_ROOT / "scripts" / "check_governance_doc_size.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    content = (REPO_ROOT / rel_path).read_bytes()
    budget = module.PINNED_BUDGETS[rel_path]

    assert budget["max_bytes"] <= 3 * len(content)
    assert budget["max_lines"] <= 3 * len(content.splitlines())
