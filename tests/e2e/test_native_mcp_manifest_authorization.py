"""Cross-runtime MCP manifest authorization against the real native binary.

The native-build-smoke job sets ``TG_REQUIRE_RG_PARITY=1`` and runs every
``test_native_*.py`` file, so this cannot silently become a no-op in CI.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))


def _require_native_tg() -> Path:
    spec = importlib.util.find_spec("helpers.rg_parity")
    assert spec is not None
    helpers = __import__("helpers.rg_parity", fromlist=["resolve_native_tg_binary"])
    native = helpers.resolve_native_tg_binary()
    required = os.environ.get("TG_REQUIRE_RG_PARITY", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    if native is None:
        message = "MCP manifest authorization needs the compiled native tg binary"
        if required:
            pytest.fail(f"TG_REQUIRE_RG_PARITY=1 but {message}")
        pytest.skip(message)
    return Path(native)


def _configure_native_mcp(monkeypatch: pytest.MonkeyPatch, root: Path, native: Path) -> object:
    from tensor_grep.cli import mcp_server

    monkeypatch.setenv("TG_MCP_ROOT", str(root))
    monkeypatch.setenv("TG_MCP_TG_BINARY", str(native))
    mcp_server.resolve_native_tg_binary.cache_clear()
    return mcp_server


def test_native_mcp_rewrite_rebases_scope_and_restores_public_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    original = "value = 1\n"
    source.write_text(original, encoding="utf-8")
    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)

    planned = json.loads(
        mcp_server.tg_rewrite_plan(
            pattern="value = 1",
            replacement="value = 2",
            lang="python",
            path=str(source),
        )
    )
    assert planned["total_edits"] == 1
    assert planned["edits"][0]["file"] == str(source)

    if os.name != "nt":
        return

    applied = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="value = 1",
            replacement="value = 2",
            lang="python",
            path=str(source),
        )
    )
    assert "error" not in applied
    assert applied["plan"]["edits"][0]["file"] == str(source)
    assert source.read_text(encoding="utf-8") == "value = 2\n"


@pytest.mark.skipif(os.name != "nt", reason="native apply containment requires Windows Job Object")
def test_native_mcp_manifest_authorization_creates_missing_nested_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    manifest = tmp_path / "missing" / "nested" / "audit.json"
    source.write_text('print("x")\n', encoding="utf-8")
    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)

    payload = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="print($A)",
            replacement="logger.info($A)",
            lang="python",
            path=str(source),
            audit_manifest=str(manifest),
        )
    )

    assert "error" not in payload
    assert source.read_text(encoding="utf-8") == 'logger.info("x")\n'
    assert json.loads(manifest.read_text(encoding="utf-8"))["kind"] == ("rewrite-audit-manifest")


@pytest.mark.skipif(os.name != "nt", reason="native apply containment requires Windows Job Object")
def test_native_mcp_manifest_authorization_refusal_precedes_source_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    manifest = tmp_path / "audit.json"
    original = 'print("x")\n'
    source.write_text(original, encoding="utf-8")
    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)
    from tensor_grep.cli import mcp_rewrite_tools

    serialize = mcp_rewrite_tools._manifest_authorization_json

    def mismatched_authorization(authorization: object) -> str:
        payload = json.loads(serialize(authorization))
        payload["parent_identity"] = ["0", "0"]
        return json.dumps(payload)

    monkeypatch.setattr(
        mcp_rewrite_tools,
        "_manifest_authorization_json",
        mismatched_authorization,
    )

    payload = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="print($A)",
            replacement="logger.info($A)",
            lang="python",
            path=str(source),
            audit_manifest=str(manifest),
        )
    )

    assert payload["error"]["code"] == "invalid_input"
    assert source.read_text(encoding="utf-8") == original
    assert not manifest.exists()


@pytest.mark.skipif(os.name != "nt", reason="native apply containment requires Windows Job Object")
def test_native_mcp_preexisting_manifest_hardlink_is_rejected_before_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    manifest = tmp_path / "audit.json"
    alias = tmp_path / "audit-alias.json"
    validation_ran = tmp_path / "validation-ran"
    original_source = 'print("x")\n'
    original_manifest = b'{"kind":"rewrite-audit-manifest"}'
    source.write_text(original_source, encoding="utf-8")
    manifest.write_bytes(original_manifest)
    os.link(manifest, alias)
    lint_parts = [
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(validation_ran)!r}).write_text('ran')",
    ]
    lint_cmd = subprocess.list2cmdline(lint_parts) if os.name == "nt" else shlex.join(lint_parts)
    monkeypatch.setenv("TG_MCP_ALLOW_VALIDATION_COMMANDS", "1")
    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)

    payload = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="print($A)",
            replacement="logger.info($A)",
            lang="python",
            path=str(source),
            audit_manifest=str(manifest),
            lint_cmd=lint_cmd,
        )
    )

    assert "error" in payload
    assert source.read_text(encoding="utf-8") == original_source
    assert not validation_ran.exists()
    assert manifest.read_bytes() == original_manifest
    assert alias.read_bytes() == original_manifest


@pytest.mark.parametrize("race_kind", ["appeared", "changed", "hardlink"])
@pytest.mark.skipif(os.name != "nt", reason="native apply containment requires Windows Job Object")
def test_native_mcp_late_manifest_race_preserves_attacker_owned_objects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race_kind: str,
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    manifest_dir = tmp_path / "manifests"
    manifest = manifest_dir / "audit.json"
    alias = tmp_path / "attacker-alias.json"
    original_source = 'print("x")\n'
    original_manifest = b'{"kind":"rewrite-audit-manifest"}'
    attacker = b"attacker-owned-manifest"
    source.write_text(original_source, encoding="utf-8")
    manifest_dir.mkdir()
    if race_kind in {"changed", "hardlink"}:
        manifest.write_bytes(original_manifest)

    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)
    from tensor_grep.cli import process_containment

    real_run_contained_command = process_containment.run_contained_command
    raced = False

    def run_after_manifest_swap(command: object, **kwargs: object):
        nonlocal raced
        if not raced:
            raced = True
            if race_kind in {"appeared", "changed"}:
                manifest.write_bytes(attacker)
            else:
                os.link(manifest, alias)
        return real_run_contained_command(command, **kwargs)

    monkeypatch.setattr(process_containment, "run_contained_command", run_after_manifest_swap)

    payload = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="print($A)",
            replacement="logger.info($A)",
            lang="python",
            path=str(source),
            audit_manifest=str(manifest),
        )
    )

    assert raced
    assert payload["error"]["code"] in {"invalid_input", "io_error"}
    assert source.read_text(encoding="utf-8") == original_source
    if race_kind == "hardlink":
        assert alias.read_bytes() == original_manifest
        assert manifest.read_bytes() == original_manifest
    else:
        assert manifest.read_bytes() == attacker


@pytest.mark.skipif(os.name != "nt", reason="native apply containment requires Windows Job Object")
def test_native_mcp_parent_swap_after_python_authorization_preserves_source_and_attacker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    manifest_dir = tmp_path / "manifests"
    displaced = tmp_path / "authorized-manifests"
    manifest = manifest_dir / "audit.json"
    original_source = 'print("x")\n'
    attacker = b"attacker-owned-manifest"
    source.write_text(original_source, encoding="utf-8")
    manifest_dir.mkdir()
    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)
    from tensor_grep.cli import process_containment

    real_run_contained_command = process_containment.run_contained_command
    raced = False

    def run_after_parent_swap(command: object, **kwargs: object):
        nonlocal raced
        if not raced:
            raced = True
            manifest_dir.rename(displaced)
            manifest_dir.mkdir()
            manifest.write_bytes(attacker)
        return real_run_contained_command(command, **kwargs)

    monkeypatch.setattr(process_containment, "run_contained_command", run_after_parent_swap)

    payload = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="print($A)",
            replacement="logger.info($A)",
            lang="python",
            path=str(source),
            audit_manifest=str(manifest),
        )
    )

    assert raced
    assert payload["error"]["code"] == "invalid_input"
    assert source.read_text(encoding="utf-8") == original_source
    assert manifest.read_bytes() == attacker


@pytest.mark.skipif(os.name != "nt", reason="native apply containment requires Windows Job Object")
def test_native_mcp_identical_manifest_replacement_is_refused_before_source_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    native = _require_native_tg()
    source = tmp_path / "sample.py"
    manifest = tmp_path / "audit.json"
    replacement = tmp_path / "replacement.json"
    original_source = 'print("x")\n'
    original_manifest = b'{"kind":"rewrite-audit-manifest"}'
    source.write_text(original_source, encoding="utf-8")
    manifest.write_bytes(original_manifest)
    replacement.write_bytes(original_manifest)
    mcp_server = _configure_native_mcp(monkeypatch, tmp_path, native)
    from tensor_grep.cli import process_containment

    real_run_contained_command = process_containment.run_contained_command
    replaced = False

    def run_after_leaf_replacement(command: object, **kwargs: object):
        nonlocal replaced
        if not replaced:
            replaced = True
            os.replace(replacement, manifest)
        return real_run_contained_command(command, **kwargs)

    monkeypatch.setattr(process_containment, "run_contained_command", run_after_leaf_replacement)

    payload = json.loads(
        mcp_server.tg_rewrite_apply(
            pattern="print($A)",
            replacement="logger.info($A)",
            lang="python",
            path=str(source),
            audit_manifest=str(manifest),
        )
    )

    assert replaced
    assert payload["error"]["code"] == "invalid_input"
    assert source.read_text(encoding="utf-8") == original_source
    assert manifest.read_bytes() == original_manifest
