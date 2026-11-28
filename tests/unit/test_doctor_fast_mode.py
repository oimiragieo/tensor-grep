"""Startup budget and deferred-import tests for `tg doctor --fast` (DF3-09)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tensor_grep.cli import bootstrap, doctor_payload, doctor_report

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"

_FORBIDDEN_DOCTOR_FAST_MODULES = (
    "tensor_grep.core.reranker",
    "tensor_grep.cli.tdad_kg_ast",
    "tensor_grep.cli.ast_scan",
    "tensor_grep.cli.main",
    "torch",
    "numpy",
    "tree_sitter",
)


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{existing}" if existing else str(SRC_DIR)
    return env


def test_import_doctor_payload_defers_heavy_ml_and_ast_modules() -> None:
    probe = (
        "import json, sys, tensor_grep.cli.doctor_payload\n"
        f"forbidden = {_FORBIDDEN_DOCTOR_FAST_MODULES!r}\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "print(json.dumps({'loaded': loaded}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert json.loads(proc.stdout)["loaded"] == []


def test_cold_doctor_fast_json_runs_within_budget_without_heavy_modules() -> None:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-m", "tensor_grep", "doctor", "--fast", "--json"],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0, f"cold doctor --fast took {elapsed:.2f}s (budget < 3.0s)"
    payload = json.loads(proc.stdout)
    assert payload["lsp"]["enabled"] is False
    assert payload["pypi_latest"] is None

    # Also verify in a clean interpreter that `tg doctor --fast --json` does not import heavy ML/AST modules.
    inproc_probe = (
        "import io, json, sys\n"
        "from contextlib import redirect_stdout\n"
        "from tensor_grep.cli.bootstrap import main_entry\n"
        "sys.argv = ['tg', 'doctor', '--fast', '--json']\n"
        "buf = io.StringIO()\n"
        "try:\n"
        "    with redirect_stdout(buf):\n"
        "        main_entry()\n"
        "except SystemExit:\n"
        "    pass\n"
        f"forbidden = {_FORBIDDEN_DOCTOR_FAST_MODULES!r}\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "parsed = json.loads(buf.getvalue())\n"
        "print(json.dumps({'loaded': loaded, 'lsp_enabled': parsed['lsp']['enabled']}))\n"
    )
    inproc = subprocess.run(
        [sys.executable, "-c", inproc_probe],
        cwd=REPO_ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    inproc_data = json.loads(inproc.stdout)
    assert inproc_data["loaded"] == []
    assert inproc_data["lsp_enabled"] is False


def test_doctor_fast_mode_reuses_candidate_version_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_tg = tmp_path / ("tg.exe" if sys.platform.startswith("win") else "tg")
    fake_tg.write_text("exe", encoding="utf-8")

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("tensor_grep.cli.main._doctor_installed_version", lambda: "2.0.2")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: fake_tg)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_binary_version", lambda _b: "tg 2.0.2")
    monkeypatch.setattr(
        "tensor_grep.cli.main.inspect_native_tg_binary",
        lambda _b, **_kw: {"native_frontdoor_flavor": "cpu"},
    )
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_core_extension_available", lambda: False)
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_value", lambda: str(tmp_path)
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_session_daemon_status", lambda _p: {"running": False}
    )

    probe_calls: list[Path] = []
    real_probe = doctor_report._doctor_tg_candidate_version

    def _counting_probe(candidate: Path) -> str | None:
        if candidate.resolve() == fake_tg.resolve():
            # Exercise the ContextVar cache by delegating to the real probe wrapper
            # only after mocking capture_probe below.
            return real_probe(candidate)
        return None

    def _fake_capture_probe(
        argv: list[str], *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        probe_calls.append(Path(argv[0]))
        return (b"tg 2.0.2\n", b"")

    monkeypatch.setattr("tensor_grep.cli.main._doctor_tg_candidate_version", _counting_probe)
    monkeypatch.setattr(doctor_report, "capture_probe", _fake_capture_probe)

    payload = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert payload["path_tg_first_version"] == "tg 2.0.2"
    assert payload["fresh_shell_path_tg_first_version"] == "tg 2.0.2"
    assert payload["python_subprocess_path_tg_first_version"] == "tg 2.0.2"
    assert len(probe_calls) == 1


def test_doctor_double_dash_fast_does_not_trigger_fast_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_build(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("fast doctor path must not run when --fast is not an option")

    monkeypatch.setattr(doctor_payload, "_build_doctor_payload", _fail_build)

    assert doctor_payload._try_fast_doctor_cli(["--", "--fast"]) is False
    assert doctor_payload._try_fast_doctor_cli(["--config", "--fast"]) is False
    assert doctor_payload._try_fast_doctor_cli(["-c", "--fast"]) is False
    assert doctor_payload._try_fast_doctor_cli(["--fast", "--help"]) is False
    assert doctor_payload._try_fast_doctor_cli(["--fast", "--unknown-flag"]) is False

    full_cli_calls: list[list[str]] = []

    def _fake_full_cli() -> None:
        full_cli_calls.append(list(sys.argv))

    monkeypatch.setattr(bootstrap, "_run_full_cli", _fake_full_cli)
    monkeypatch.setattr(
        doctor_payload,
        "_try_fast_doctor_cli",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("bootstrap must not invoke fast doctor for -- --fast")
        ),
    )
    monkeypatch.setattr(sys, "argv", ["tg", "doctor", "--", "--fast"])
    bootstrap.main_entry()
    assert full_cli_calls == [["tg", "doctor", "--", "--fast"]]


def _patch_candidate_probe_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version_holder: list[str]
) -> list[Path]:
    fake_tg = tmp_path / ("tg.exe" if sys.platform.startswith("win") else "tg")
    fake_tg.write_text("exe", encoding="utf-8")
    probe_calls: list[Path] = []
    real_probe = doctor_report._doctor_tg_candidate_version

    def _counting_probe(candidate: Path) -> str | None:
        if candidate.resolve() == fake_tg.resolve():
            return real_probe(candidate)
        return None

    def _fake_capture_probe(
        argv: list[str], *_args: object, **_kwargs: object
    ) -> tuple[bytes, bytes]:
        probe_calls.append(Path(argv[0]))
        return (f"{version_holder[0]}\n".encode(), b"")

    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("tensor_grep.cli.main._doctor_installed_version", lambda: "2.0.2")
    monkeypatch.setattr("tensor_grep.cli.main.resolve_native_tg_binary", lambda: fake_tg)
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_binary_version", lambda _b: "tg 2.0.2")
    monkeypatch.setattr(
        "tensor_grep.cli.main.inspect_native_tg_binary",
        lambda _b, **_kw: {"native_frontdoor_flavor": "cpu"},
    )
    monkeypatch.setattr("tensor_grep.cli.main._doctor_rust_core_extension_available", lambda: False)
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_fresh_shell_path_value", lambda: str(tmp_path)
    )
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_session_daemon_status", lambda _p: {"running": False}
    )
    monkeypatch.setattr("tensor_grep.cli.main._latest_pypi_tensor_grep_version", lambda: None)
    monkeypatch.setattr(
        "tensor_grep.cli.main._doctor_gpu_search_runtime_probe",
        lambda _b: {"status": "skipped_fast_cpu_flavor"},
    )
    monkeypatch.setattr("tensor_grep.cli.main._doctor_tg_candidate_version", _counting_probe)
    monkeypatch.setattr(doctor_report, "capture_probe", _fake_capture_probe)
    return probe_calls


def test_doctor_fast_mode_candidate_version_cache_resets_on_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_candidate_probe_environment(monkeypatch, tmp_path, ["tg 2.0.2"])

    def _explode() -> list[dict[str, str | None]]:
        assert doctor_report._FAST_CANDIDATE_VERSION_CACHE.get() is not None
        raise RuntimeError("probe boom")

    monkeypatch.setattr("tensor_grep.cli.main._doctor_fresh_shell_path_tg_candidates", _explode)

    assert doctor_report._FAST_CANDIDATE_VERSION_CACHE.get() is None
    with pytest.raises(RuntimeError, match="probe boom"):
        doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert doctor_report._FAST_CANDIDATE_VERSION_CACHE.get() is None


def test_doctor_fast_mode_cache_isolated_across_builds_and_non_fast_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    version_holder = ["tg 2.0.2"]
    probe_calls = _patch_candidate_probe_environment(monkeypatch, tmp_path, version_holder)

    first = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert first["path_tg_first_version"] == "tg 2.0.2"
    assert len(probe_calls) == 1
    assert doctor_report._FAST_CANDIDATE_VERSION_CACHE.get() is None

    version_holder[0] = "tg 2.0.3"
    second = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=True)
    assert second["path_tg_first_version"] == "tg 2.0.3"
    assert len(probe_calls) == 2
    assert doctor_report._FAST_CANDIDATE_VERSION_CACHE.get() is None

    version_holder[0] = "tg 2.0.4"
    non_fast = doctor_payload._build_doctor_payload(str(tmp_path), with_lsp=False, fast=False)
    assert non_fast["path_tg_first_version"] == "tg 2.0.4"
    assert non_fast["fresh_shell_path_tg_first_version"] == "tg 2.0.4"
    assert non_fast["python_subprocess_path_tg_first_version"] == "tg 2.0.4"
    assert len(probe_calls) == 5
    assert doctor_report._FAST_CANDIDATE_VERSION_CACHE.get() is None
