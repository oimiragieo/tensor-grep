import hashlib
import importlib
import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from tensor_grep.cli._index_lock import WriteAuthorization, dir_identity, file_identity


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO replacement requires POSIX")
def test_manifest_authorization_refuses_fifo_swap_before_open(tmp_path: Path, monkeypatch) -> None:
    importlib.import_module("tensor_grep.cli.mcp_server")
    from tensor_grep.cli import mcp_rewrite_tools

    manifest = tmp_path / "rewrite-audit.json"
    manifest.write_text('{"kind":"rewrite-audit-manifest"}', encoding="utf-8")
    authorization = WriteAuthorization(
        path=str(manifest),
        identity=file_identity(manifest),
        parent_identity=dir_identity(tmp_path),
        label="audit_manifest",
    )
    real_read = mcp_rewrite_tools.read_confined

    def swap_then_read(*args, **kwargs):
        manifest.unlink()
        os.mkfifo(manifest)
        return real_read(*args, **kwargs)

    monkeypatch.setattr(mcp_rewrite_tools, "read_confined", swap_then_read)
    with pytest.raises(OSError):
        mcp_rewrite_tools._manifest_authorization_json(authorization)


def test_rewrite_child_receives_only_the_guarded_manifest_authorization(
    tmp_path: Path, monkeypatch
) -> None:
    # Importing mcp_server first establishes the late-bound module seam used by mcp_rewrite_tools.
    mcp_server = importlib.import_module("tensor_grep.cli.mcp_server")
    from tensor_grep.cli import mcp_rewrite_tools, process_containment

    manifest = tmp_path / "rewrite-audit.json"
    content = b'{"kind":"rewrite-audit-manifest"}'
    manifest.write_bytes(content)
    authorization = WriteAuthorization(
        path=str(manifest),
        identity=file_identity(manifest),
        parent_identity=dir_identity(tmp_path),
        label="audit_manifest",
    )
    captured_envs: list[dict[str, str]] = []

    def fake_run(command, **kwargs):
        captured_envs.append(dict(kwargs["env"]))
        return CompletedProcess(command, 0, stdout=b"{}", stderr=b"")

    monkeypatch.setenv(mcp_rewrite_tools._MCP_AUDIT_MANIFEST_AUTH_ENV, "forged")
    monkeypatch.setattr(process_containment, "run_contained_command", fake_run)

    mcp_server._run_rewrite_subprocess(["native-tg", "run"], write_authorization=authorization)
    payload = json.loads(captured_envs[-1][mcp_rewrite_tools._MCP_AUDIT_MANIFEST_AUTH_ENV])
    expected_parent_identity = list(
        mcp_rewrite_tools._native_directory_identity(
            tmp_path,
            dir_identity(tmp_path),
            label="parent",
        )
    )
    assert payload == {
        "ancestor": None,
        "expected_file_identity": list(
            mcp_rewrite_tools._native_file_identity(
                manifest,
                file_identity(manifest),
                label="file",
            )
        ),
        "expected_sha256": hashlib.sha256(content).hexdigest(),
        "parent_identity": expected_parent_identity,
        "path": str(manifest),
        "version": 2,
    }

    mcp_server._run_rewrite_subprocess(["native-tg", "run"])
    assert mcp_rewrite_tools._MCP_AUDIT_MANIFEST_AUTH_ENV not in captured_envs[-1]
