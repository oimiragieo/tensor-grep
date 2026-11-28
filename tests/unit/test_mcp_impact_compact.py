"""Tests for IMP3-01: tg_impact compact=True and impact/blast_radius compaction profiles."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from tensor_grep.cli import mcp_compact, mcp_server


def _make_impact_repo(root: Path) -> Path:
    project = root / "impact_pkg"
    project.mkdir()
    (project / "core.py").write_text(
        "def compute_invoice(amount: float, tax_rate: float) -> float:\n"
        "    return round(amount * (1.0 + tax_rate), 2)\n",
        encoding="utf-8",
    )
    for idx in range(1, 7):
        (project / f"caller_{idx}.py").write_text(
            "from core import compute_invoice\n\n"
            f"def bill_customer_{idx}(amount: float) -> float:\n"
            f'    """Caller {idx} with notes {"n" * 180}."""\n'
            "    return compute_invoice(amount, 0.08)\n",
            encoding="utf-8",
        )
    (project / "test_core.py").write_text(
        "from core import compute_invoice\n"
        "from caller_1 import bill_customer_1\n\n"
        "def test_compute_invoice() -> None:\n"
        "    assert compute_invoice(10.0, 0.1) == 11.0\n\n"
        "def test_bill_customer_1() -> None:\n"
        "    assert bill_customer_1(10.0) == 11.0\n",
        encoding="utf-8",
    )
    return project


def test_tg_impact_schema_exposes_compact_parameter() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    by_name = {t.name: t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools}
    assert "tg_impact" in by_name
    props = by_name["tg_impact"]["inputSchema"]["properties"]
    assert "compact" in props
    assert props["compact"]["type"] == "boolean"


@pytest.mark.parametrize(
    "action",
    ["impact", "blast_radius", "blast_radius_plan", "blast_radius_render"],
)
def test_tg_impact_compact_bounds_all_actions_under_4000_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    project = _make_impact_repo(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    raw = mcp_server.tg_impact(
        action=action,  # type: ignore[arg-type]
        symbol="compute_invoice",
        path=str(project),
        max_files=6,
        max_sources=6,
        compact=True,
    )
    assert len(raw.encode("utf-8")) <= 4000
    payload = json.loads(raw)
    assert "error" not in payload
    assert payload.get("mcp_contract_version") == mcp_server._TG_MCP_SERVER_CONTRACT_VERSION
    assert payload.get("symbol") == "compute_invoice"
    assert payload.get("definitions")
    assert payload.get("files")
    if action == "blast_radius_plan":
        assert payload.get("edit_order")
    if action in {"blast_radius", "blast_radius_plan"}:
        assert payload.get("callers")


def test_tg_impact_compact_preserves_edit_order_and_top_callers_on_oversized_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _make_impact_repo(tmp_path)
    monkeypatch.setenv("TG_MCP_ROOT", str(tmp_path))

    oversized_payload = {
        "mcp_contract_version": mcp_server._TG_MCP_SERVER_CONTRACT_VERSION,
        "routing_backend": "RepoMap",
        "routing_reason": "symbol-blast-radius-plan",
        "sidecar_used": False,
        "symbol": "compute_invoice",
        "path": str(project),
        "risk_tier": "high",
        "changed_symbols": [{"name": "compute_invoice", "file": "core.py", "line": 1}],
        "definitions": [{"file": "core.py", "line": 1, "name": "compute_invoice"}],
        "files": ["core.py", "caller_1.py", "caller_2.py"],
        "edit_order": [
            {"file": "core.py", "role": "definition", "line": 1},
            {"file": "caller_1.py", "role": "caller", "line": 4},
        ],
        "callers": [
            {
                "file": f"caller_{i}.py",
                "line": 4 + i,
                "caller": f"bill_customer_{i}",
                "snippet": f"compute_invoice(amount, 0.08) # {'x' * 160}",
            }
            for i in range(1, 35)
        ],
        "coverage": {"files": ["c" * 300 for _ in range(10)]},
        "file_summaries": [{"file": f"caller_{i}.py", "summary": "s" * 200} for i in range(10)],
        "edit_plan_seed": {"blob": "y" * 2000},
        "navigation_pack": {"blob": "z" * 2000},
    }

    monkeypatch.setattr(
        mcp_server,
        "tg_symbol_blast_radius_plan",
        lambda **kwargs: json.dumps(oversized_payload),
    )

    raw = mcp_server.tg_impact(
        action="blast_radius_plan",
        symbol="compute_invoice",
        path=str(project),
        compact=True,
    )
    assert len(raw.encode("utf-8")) <= mcp_compact.COMPACT_RESULT_MAX_BYTES
    compacted = json.loads(raw)
    assert compacted["compact_truncated"] is True
    assert compacted["edit_order"] == oversized_payload["edit_order"]
    assert compacted["definitions"] == oversized_payload["definitions"]
    assert compacted["files"] == oversized_payload["files"]
    assert compacted["changed_symbols"] == oversized_payload["changed_symbols"]
    assert compacted["risk_tier"] == "high"
    assert 1 <= len(compacted["callers"]) < len(oversized_payload["callers"])
    assert compacted["callers"][0] == oversized_payload["callers"][0]
    for dropped in ("coverage", "file_summaries", "edit_plan_seed", "navigation_pack"):
        assert dropped not in compacted
