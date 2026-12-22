from __future__ import annotations

import json
from pathlib import Path

import pytest

from tensor_grep.cli.agent_installer import (
    END_SENTINEL,
    GUIDANCE_BLOCK,
    START_SENTINEL,
    _update_markdown_guidance,
)
from tensor_grep.cli.bootstrap import _run_requires_ast_workflow
from tensor_grep.cli.checkpoint_store import (
    _CHECKPOINT_MAX_ENV,
    _index_path,
    create_checkpoint,
)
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


def test_checkpoint_retention_sorts_epoch_and_iso_chronologically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retention through the Python writer compares epoch and ISO-8601 timestamps chronologically."""
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    index = _index_path(tmp_path)
    index.parent.mkdir(parents=True, exist_ok=True)
    # 1798761600 is 2027-01-01T00:00:00Z, newer than the 2026 ISO timestamp despite sorting lower as text.
    seeded = [
        {
            "version": 1,
            "checkpoint_id": "ckpt-iso-2026",
            "mode": "filesystem-snapshot",
            "root": str(tmp_path.resolve()),
            "created_at": "2026-06-10T06:13:20+00:00",
            "file_count": 1,
            "label": "iso-2026",
        },
        {
            "version": 1,
            "checkpoint_id": "ckpt-epoch-2027",
            "mode": "filesystem-snapshot",
            "root": str(tmp_path.resolve()),
            "created_at": "1798761600",
            "file_count": 1,
            "label": "epoch-2027",
        },
    ]
    index.write_text(json.dumps(seeded), encoding="utf-8")
    monkeypatch.setenv(_CHECKPOINT_MAX_ENV, "2")

    created = create_checkpoint(tmp_path, label="new")
    retained = json.loads(index.read_text(encoding="utf-8"))
    retained_ids = {entry["checkpoint_id"] for entry in retained}
    assert retained_ids == {created.checkpoint_id, "ckpt-epoch-2027"}


def test_markdown_guidance_preserves_nested_list_code_fence(tmp_path: Path) -> None:
    """Sentinel examples inside a 4-space-indented fenced block in a list are ignored."""
    md = tmp_path / "AGENTS.md"
    original = (
        "- Example:\n\n"
        "    ```markdown\n"
        f"    {START_SENTINEL}\n"
        "    nested example inside list fence\n"
        f"    {END_SENTINEL}\n"
        "    ```\n"
    )
    md.write_bytes(original.encode("utf-8"))

    assert _update_markdown_guidance(md, add_entry=True) is True
    installed = md.read_bytes().decode("utf-8")
    assert installed.startswith(original)
    assert "nested example inside list fence" in installed
    assert GUIDANCE_BLOCK in installed

    assert _update_markdown_guidance(md, add_entry=False) is True
    assert md.read_bytes() == original.encode("utf-8")


def test_markdown_guidance_round_trips_no_trailing_newline(tmp_path: Path) -> None:
    """Install followed by uninstall restores exact bytes when no trailing newline exists."""
    md = tmp_path / "AGENTS.md"
    original_bytes = b"# Heading"
    md.write_bytes(original_bytes)

    assert _update_markdown_guidance(md, add_entry=True) is True
    assert GUIDANCE_BLOCK.encode("utf-8") in md.read_bytes()

    assert _update_markdown_guidance(md, add_entry=False) is True
    assert md.read_bytes() == original_bytes


def test_markdown_guidance_round_trips_crlf(tmp_path: Path) -> None:
    """Install followed by uninstall restores exact CRLF bytes without LF normalization."""
    md = tmp_path / "AGENTS.md"
    original_bytes = b"# Heading\r\n\r\nLine two.\r\n"
    md.write_bytes(original_bytes)

    assert _update_markdown_guidance(md, add_entry=True) is True
    installed_bytes = md.read_bytes()
    assert installed_bytes.startswith(original_bytes)
    assert b"\r\n" in installed_bytes
    assert b"\n" not in installed_bytes.replace(b"\r\n", b"")

    assert _update_markdown_guidance(md, add_entry=False) is True
    assert md.read_bytes() == original_bytes
