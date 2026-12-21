from __future__ import annotations

from pathlib import Path

from tensor_grep.cli.agent_installer import (
    END_SENTINEL,
    GUIDANCE_BLOCK,
    START_SENTINEL,
    _update_markdown_guidance,
)
from tensor_grep.cli.bootstrap import _run_requires_ast_workflow
from tensor_grep.cli.mcp_server import _normalize_apply_result_payload


def test_normalize_apply_result_preserves_checkpoint_id_for_rollback() -> None:
    """Epoch-string created_at is normalized to ISO-8601 without mutating checkpoint_id."""
    epoch = "1718000000"
    native_id = f"ckpt-{epoch}-DeadBeef"
    payload = {
        "edits": [],
        "checkpoint": {
            "created_at": epoch,
            "checkpoint_id": native_id,
        },
    }
    result = _normalize_apply_result_payload(payload)
    ckpt = result["checkpoint"]
    assert ckpt["checkpoint_id"] == native_id
    assert ckpt["created_at"] == "2024-06-10T06:13:20+00:00"


def test_bootstrap_routes_run_policy_flag_to_ast_workflow() -> None:
    """--policy and --policy=<path> must stay in the Python AST workflow."""
    assert _run_requires_ast_workflow(["-p", "foo", "--policy", "policy.json", "."])
    assert _run_requires_ast_workflow(["-p", "foo", "--policy=policy.json", "."])
    assert not _run_requires_ast_workflow(["-p", "foo", "."])


def test_markdown_guidance_preserves_unrelated_user_markdown(tmp_path: Path) -> None:
    """Install/uninstall only touches the managed block outside fenced code blocks."""
    md = tmp_path / "AGENTS.md"
    original = (
        "\n# Heading\n\n\n\n"
        "Paragraph with intentional spacing.\n\n"
        "```markdown\n"
        f"{START_SENTINEL}\n"
        "example inside code fence\n"
        f"{END_SENTINEL}\n"
        "```\n"
    )
    md.write_text(original, encoding="utf-8")

    assert _update_markdown_guidance(md, add_entry=True) is True
    installed = md.read_text(encoding="utf-8")
    assert installed.startswith(original)
    assert "example inside code fence" in installed
    assert GUIDANCE_BLOCK in installed

    assert _update_markdown_guidance(md, add_entry=False) is True
    assert md.read_text(encoding="utf-8") == original
