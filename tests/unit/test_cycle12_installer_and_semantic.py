"""Cycle 12 regression tests for H3 (Codex TOML), M7 (uninstall OSError), and M8 (semantic index integrity)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
import typer

from tensor_grep.cli import agent_installer
from tensor_grep.cli.agent_installer import (
    GUIDANCE_BLOCK,
    install_agent_integration,
    uninstall_agent_integration,
    uninstall_command,
)
from tensor_grep.core.semantic_index import (
    _CHUNKS_NAME,
    _META_NAME,
    build_and_save,
    load_or_warn,
)


def test_codex_install_and_uninstall_replace_dotted_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "/new/tg")
    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        'model = "gpt-5"\n'
        'mcp_servers.tensor_grep.command = "old"\n'
        "mcp_servers.tensor_grep.args = [\n"
        '  "mcp",\n'
        "]\n"
        'mcp_servers."tensor_grep".env.FOO = "bar"\n'
        'mcp_servers.other.command = "keep"\n',
        encoding="utf-8",
    )

    res = install_agent_integration("codex", home_dir=tmp_path)
    assert res["status"] == "installed"
    parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other"] == {"command": "keep"}
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "/new/tg", "args": ["mcp"]}

    res_un = uninstall_agent_integration("codex", home_dir=tmp_path)
    assert res_un["status"] == "uninstalled"
    after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert after["model"] == "gpt-5"
    assert after["mcp_servers"]["other"] == {"command": "keep"}
    assert "tensor_grep" not in after["mcp_servers"]


def test_codex_install_and_uninstall_replace_inline_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "/new/tg")
    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        'model = "gpt-5"\n'
        'mcp_servers.tensor_grep = { command = "old", args = ["mcp"] }\n'
        'mcp_servers.other = { command = "keep" }\n',
        encoding="utf-8",
    )

    install_agent_integration("codex", home_dir=tmp_path)
    parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other"] == {"command": "keep"}
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "/new/tg", "args": ["mcp"]}

    uninstall_agent_integration("codex", home_dir=tmp_path)
    after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert after["model"] == "gpt-5"
    assert after["mcp_servers"]["other"] == {"command": "keep"}
    assert "tensor_grep" not in after["mcp_servers"]


def test_codex_install_and_uninstall_inside_mcp_servers_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "/new/tg")
    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        "[mcp_servers]\n"
        'tensor_grep = { command = "old", args = ["mcp"] }\n'
        'other = { command = "keep" }\n',
        encoding="utf-8",
    )

    install_agent_integration("codex", home_dir=tmp_path)
    parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["other"] == {"command": "keep"}
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "/new/tg", "args": ["mcp"]}

    uninstall_agent_integration("codex", home_dir=tmp_path)
    after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert after["mcp_servers"]["other"] == {"command": "keep"}
    assert "tensor_grep" not in after["mcp_servers"]


def test_codex_install_and_uninstall_enclosing_inline_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "/new/tg")
    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        'model = "gpt-5"\n'
        'mcp_servers = { tensor_grep = { command = "old" }, other = { command = "o" } }\n',
        encoding="utf-8",
    )

    res = install_agent_integration("codex", home_dir=tmp_path)
    assert res["status"] == "installed"
    parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["other"] == {"command": "o"}
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "/new/tg", "args": ["mcp"]}

    res_un = uninstall_agent_integration("codex", home_dir=tmp_path)
    assert res_un["status"] == "uninstalled"
    after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert after["model"] == "gpt-5"
    assert after["mcp_servers"]["other"] == {"command": "o"}
    assert "tensor_grep" not in after["mcp_servers"]


def test_codex_install_and_uninstall_single_entry_enclosing_inline_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_installer, "_resolve_tg_command", lambda _home=None: "/new/tg")
    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        'model = "gpt-5"\nmcp_servers = { tensor_grep = { command = "old" } }\n',
        encoding="utf-8",
    )

    res = install_agent_integration("codex", home_dir=tmp_path)
    assert res["status"] == "installed"
    parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["tensor_grep"] == {"command": "/new/tg", "args": ["mcp"]}

    res_un = uninstall_agent_integration("codex", home_dir=tmp_path)
    assert res_un["status"] == "uninstalled"
    after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert after["model"] == "gpt-5"
    assert "mcp_servers" not in after


def test_uninstall_propagates_permission_error_on_empty_guidance_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_md = tmp_path / ".claude" / "CLAUDE.md"
    claude_md.parent.mkdir(parents=True, exist_ok=True)
    claude_md.write_text(GUIDANCE_BLOCK, encoding="utf-8")

    real_unlink = Path.unlink

    def failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == claude_md:
            raise PermissionError("access denied")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)

    with pytest.raises(PermissionError, match="access denied"):
        uninstall_agent_integration("claude", home_dir=tmp_path)

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(typer.Exit) as exc_info:
        uninstall_command(target="claude", dry_run=False, yes=True, json_output=True)
    assert exc_info.value.exit_code == 2


def test_semantic_index_rejects_mismatched_chunks_sha256(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "a.py"
    src.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    idx_dir = tmp_path / ".tg_semantic_index"
    build_and_save([str(src)], idx_dir)

    meta = json.loads((idx_dir / _META_NAME).read_text(encoding="utf-8"))
    assert isinstance(meta.get("chunks_sha256"), str)
    assert len(meta["chunks_sha256"]) == 64

    # Simulate an interrupted publication where new chunks landed before metadata was replaced.
    tampered_chunks = [
        {
            "file_path": str(src),
            "start_line": 1,
            "end_line": 2,
            "text": "def beta():\n    return 2\n",
        }
    ]
    (idx_dir / _CHUNKS_NAME).write_bytes(json.dumps(tampered_chunks).encode("utf-8"))

    assert load_or_warn(idx_dir) is None
    err = capsys.readouterr().err.lower()
    assert "chunks_sha256" in err or "integrity" in err


def test_semantic_index_rejects_missing_chunks_sha256(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    src = tmp_path / "a.py"
    src.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    idx_dir = tmp_path / ".tg_semantic_index"
    build_and_save([str(src)], idx_dir)

    meta_path = idx_dir / _META_NAME
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    del meta["chunks_sha256"]
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    assert load_or_warn(idx_dir) is None
    err = capsys.readouterr().err.lower()
    assert "chunks_sha256" in err or "integrity" in err


def test_codex_uninstall_preserves_empty_inline_mcp_servers_table(tmp_path: Path) -> None:
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    cfg = codex_dir / "config.toml"
    original = 'model = "gpt-5"\nmcp_servers = {}\n'
    cfg.write_text(original, encoding="utf-8")

    uninstall_agent_integration("codex", home_dir=tmp_path)
    assert cfg.read_text(encoding="utf-8") == original
