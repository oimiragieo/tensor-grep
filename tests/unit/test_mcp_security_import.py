from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_mcp_security_can_be_imported_before_mcp_server() -> None:
    """Importing tensor_grep.cli.mcp.security directly in a fresh interpreter must not raise
    KeyError on sys.modules['tensor_grep.cli.mcp_server'].
    """
    src_root = Path(__file__).resolve().parents[2] / "src"
    env = {
        **os.environ,
        "PYTHONPATH": str(src_root),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import tensor_grep.cli.mcp.security as s; "
                "import tensor_grep.cli.mcp.explore as e; "
                "assert hasattr(s, '_self') and hasattr(e, 'tg_explore'); "
                "assert bool(s._self._TG_MCP_SERVER_CONTRACT_VERSION)"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        env=env,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
