from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parents[1]
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from helpers import rg_parity  # noqa: E402

from tensor_grep.cli import runtime_paths  # noqa: E402


def test_explicit_native_selection_precedes_checkout_build(monkeypatch, tmp_path):
    selected = tmp_path / "selected.exe"
    selected.write_bytes(b"selected")
    checkout = tmp_path / "checkout"
    built = (
        checkout
        / "rust_core"
        / "target"
        / "release"
        / ("tg.exe" if sys.platform == "win32" else "tg")
    )
    built.parent.mkdir(parents=True)
    built.write_bytes(b"stale")
    monkeypatch.setenv("TG_NATIVE_TG_BINARY", str(selected))
    monkeypatch.setattr(rg_parity, "_candidate_repo_roots", lambda: (checkout,))
    monkeypatch.setattr(runtime_paths, "_native_tg_version", lambda p: "tg 1.125.0")
    monkeypatch.setattr(runtime_paths, "_expected_tg_version", lambda: "1.125.0")
    assert rg_parity.resolve_native_tg_binary() == selected.resolve()


def test_stale_explicit_native_selection_refuses_before_tests(monkeypatch, tmp_path):
    selected = tmp_path / "stale.exe"
    selected.write_bytes(b"stale")
    monkeypatch.setenv("TG_NATIVE_TG_BINARY", str(selected))
    monkeypatch.setattr(rg_parity, "_candidate_repo_roots", lambda: ())
    monkeypatch.setattr(runtime_paths, "_native_tg_version", lambda p: "tg 1.124.0")
    monkeypatch.setattr(runtime_paths, "_expected_tg_version", lambda: "1.125.0")
    with pytest.raises(RuntimeError, match="stale"):
        rg_parity.resolve_native_tg_binary()


def test_missing_explicit_native_selection_does_not_fall_back(monkeypatch, tmp_path):
    monkeypatch.setenv("TG_NATIVE_TG_BINARY", str(tmp_path / "missing.exe"))
    monkeypatch.setattr(rg_parity, "_candidate_repo_roots", lambda: ())
    with pytest.raises(FileNotFoundError, match="Configured"):
        rg_parity.resolve_native_tg_binary()


@pytest.mark.parametrize(
    "version, sidecar_version, accepted",
    [
        ("1.125.0", "1.124.0", False),
        ("1.126.0rc1", "1.126.0rc1", True),
        ("1.126.0.dev1", "1.126.0.dev1", True),
    ],
)
def test_harness_checks_explicit_sidecar_version(
    monkeypatch, tmp_path, version, sidecar_version, accepted
):
    from tensor_grep.cli import dogfood_features as harness

    binary = tmp_path / "tg.exe"
    binary.write_bytes(b"native")
    monkeypatch.setattr(harness, "TG", str(binary))
    monkeypatch.setattr(harness, "_run", lambda args: (0, f"tg {version}", ""))
    monkeypatch.setattr(harness.importlib.metadata, "version", lambda name: version)
    monkeypatch.setenv("TG_SIDECAR_PYTHON", "selected-sidecar-python")
    monkeypatch.delenv("TG_NATIVE_TG_BINARY", raising=False)
    monkeypatch.delenv("TG_MCP_TG_BINARY", raising=False)

    def probe(command, **kwargs):
        assert command[0] == "selected-sidecar-python"
        assert kwargs["capture_output"] is True and not kwargs.get("text", False)
        return subprocess.CompletedProcess(
            command,
            0,
            json.dumps({
                "package_origin": "sidecar/tensor_grep/__init__.py",
                "extension_origin": "sidecar/tensor_grep/rust_core.pyd",
                "package_version": sidecar_version,
            }).encode("utf-8"),
            b"",
        )

    monkeypatch.setattr(harness.subprocess, "run", probe)
    if accepted:
        assert harness._artifact_identity()["version"] == sidecar_version
    else:
        with pytest.raises(RuntimeError, match="sidecar"):
            harness._artifact_identity()


def test_dogfood_features_prefers_sibling_venv_binary_over_stale_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    from tensor_grep.cli import dogfood_features as harness

    exe_name = "tg.exe" if os.name == "nt" else "tg"
    venv_dir = tmp_path / "venv" / "Scripts"
    venv_dir.mkdir(parents=True)
    venv_py = venv_dir / ("python.exe" if os.name == "nt" else "python")
    venv_tg = venv_dir / exe_name
    venv_py.write_bytes(b"py")
    venv_tg.write_bytes(b"venv-tg")

    stale_dir = tmp_path / "stale_global"
    stale_dir.mkdir()
    stale_tg = stale_dir / exe_name
    stale_tg.write_bytes(b"stale-tg")

    monkeypatch.delenv("TG_BIN", raising=False)
    monkeypatch.setattr(harness.sys, "executable", str(venv_py))
    monkeypatch.setattr(harness.shutil, "which", lambda _name: str(stale_tg))

    assert Path(harness._resolve_default_tg_binary()) == venv_tg


def test_dogfood_features_honors_explicit_tg_bin_over_sibling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    from tensor_grep.cli import dogfood_features as harness

    exe_name = "tg.exe" if os.name == "nt" else "tg"
    venv_dir = tmp_path / "venv" / "Scripts"
    venv_dir.mkdir(parents=True)
    venv_py = venv_dir / ("python.exe" if os.name == "nt" else "python")
    venv_tg = venv_dir / exe_name
    venv_py.write_bytes(b"py")
    venv_tg.write_bytes(b"venv-tg")

    explicit = tmp_path / "explicit_tg"
    explicit.write_bytes(b"explicit")

    monkeypatch.setenv("TG_BIN", str(explicit))
    monkeypatch.setattr(harness.sys, "executable", str(venv_py))

    assert harness._resolve_default_tg_binary() == str(explicit)


def test_dogfood_features_cli_inventory_uses_help_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tensor_grep.cli import dogfood_features as harness
    from tensor_grep.cli import dogfood_regressions

    invoked_args: list[list[str]] = []

    def fake_run(
        args: list[str], *, extra_env: dict[str, str] | None = None
    ) -> tuple[int, str, str]:
        invoked_args.append(list(args))
        if args == ["--version"]:
            return 0, "tg 2.0.0\n", ""
        if args == ["--help"]:
            return 0, "Commands:\n  search\n", ""
        if args == ["--help-all"]:
            return 0, "Commands:\n  search\n  dogfood\n", ""
        return 0, "{}", ""

    monkeypatch.setattr(harness, "_artifact_identity", lambda: {"version": "2.0.0"})
    monkeypatch.setattr(
        harness.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd,
            0,
            json.dumps({"mcp_tools": ["tg_search"], "mcp_actions": ["search"]}).encode("utf-8"),
            b"",
        ),
    )
    monkeypatch.setattr(harness, "_run", fake_run)
    monkeypatch.setattr(dogfood_regressions, "run_regressions", lambda *args, **kwargs: None)

    harness.main()

    assert ["--help"] in invoked_args
    assert ["--help-all"] in invoked_args
    results_by_name = {desc: ok for ok, desc, _code, _detail in harness._RESULTS}
    assert results_by_name["CLI core help"] is True
    assert results_by_name["CLI command inventory"] is True
