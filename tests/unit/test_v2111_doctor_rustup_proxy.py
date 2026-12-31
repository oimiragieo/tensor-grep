from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

import tensor_grep.cli.lsp_provider_setup as provider_setup
from tensor_grep.cli.doctor_report import _doctor_apply_lsp_missing_component_remediation
from tensor_grep.cli.lsp_external_provider import ExternalLSPProviderManager


def _forbid_subprocesses(monkeypatch: pytest.MonkeyPatch) -> int:
    calls = 0

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise AssertionError("zero-subprocess rustup inspection must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)
    return calls


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if provider_setup.is_windows() else stem


def _workspace(tmp_path: Path) -> Path:
    """The inspected repository: a sibling of the stand-in installs, never their parent."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    return workspace


def _make_executable(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    if not provider_setup.is_windows():
        path.chmod(0o755)
    return path


def _setup_broken_rustup_proxy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    toolchain: str = "stable-x86_64-pc-windows-msvc",
) -> None:
    cargo_home = tmp_path / "cargo"
    cargo_bin = cargo_home / "bin"
    rustup_home = tmp_path / "rustup"
    tc_dir = rustup_home / "toolchains" / toolchain
    (tc_dir / "bin").mkdir(parents=True, exist_ok=True)

    proxy_bytes = b"RUSTUP-PROXY-PAYLOAD-" * 128
    _make_executable(cargo_bin / _exe_name("rustup"), proxy_bytes)
    _make_executable(cargo_bin / _exe_name("rust-analyzer"), proxy_bytes)
    (rustup_home / "settings.toml").write_text(
        f'default_toolchain = "{toolchain}"\n',
        encoding="utf-8",
    )

    managed_root = tmp_path / "empty_managed"
    managed_root.mkdir(exist_ok=True)
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))
    monkeypatch.setenv("RUSTUP_HOME", str(rustup_home))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(managed_root))
    monkeypatch.setenv("PATH", str(cargo_bin))
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)


def test_provider_status_surfaces_rustup_proxy_missing_component_without_subprocesses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spawn_calls: list[Any] = []

    def _boom(*args: Any, **_kwargs: Any) -> Any:
        spawn_calls.append(args)
        raise AssertionError("zero-subprocess rustup inspection must never spawn a subprocess")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)
    _setup_broken_rustup_proxy(monkeypatch, tmp_path)
    monkeypatch.chdir(_workspace(tmp_path))

    status = ExternalLSPProviderManager().provider_status(
        language="rust",
        workspace_root=_workspace(tmp_path),
        verify_health=True,
    )

    assert spawn_calls == []
    assert status["available"] is False
    assert status["health_status"] == "missing"
    assert status["command_source"] == "rustup_proxy_missing_component"
    assert "rustup component add rust-analyzer" in status["lsp_missing_component_remediation"]
    assert "rustup component add rust-analyzer" in status["not_lsp_proof_reason"]


def test_provider_status_reports_missing_rust_analyzer_when_no_proxy_exists(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _forbid_subprocesses(monkeypatch)
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    cargo_home = tmp_path / "cargo"
    rustup_home = tmp_path / "rustup"
    managed_root = tmp_path / "empty_managed"
    cargo_home.mkdir()
    rustup_home.mkdir()
    managed_root.mkdir()

    monkeypatch.setenv("CARGO_HOME", str(cargo_home))
    monkeypatch.setenv("RUSTUP_HOME", str(rustup_home))
    monkeypatch.setenv("TENSOR_GREP_LSP_PROVIDER_HOME", str(managed_root))
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.delenv("RUSTUP_TOOLCHAIN", raising=False)
    monkeypatch.chdir(_workspace(tmp_path))

    status = ExternalLSPProviderManager().provider_status(
        language="rust",
        workspace_root=_workspace(tmp_path),
        verify_health=True,
    )

    assert status["available"] is False
    assert status["health_status"] == "missing"
    assert status["command_source"] == "missing"
    assert "lsp_missing_component_remediation" not in status
    assert status["last_error"] == "rust-analyzer binary not found or not readable"
    assert status["not_lsp_proof_reason"] == "Provider binary is unavailable."


def test_doctor_apply_lsp_missing_component_remediation_is_idempotent_on_proxy_status(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _forbid_subprocesses(monkeypatch)
    _setup_broken_rustup_proxy(monkeypatch, tmp_path)
    monkeypatch.chdir(_workspace(tmp_path))

    status = ExternalLSPProviderManager().provider_status(
        language="rust",
        workspace_root=_workspace(tmp_path),
        verify_health=True,
    )
    first_reason = status["not_lsp_proof_reason"]
    first_remediation = status["lsp_missing_component_remediation"]

    updated = _doctor_apply_lsp_missing_component_remediation([status])[0]
    assert updated["not_lsp_proof_reason"] == first_reason
    assert updated["lsp_missing_component_remediation"] == first_remediation
    assert updated["not_lsp_proof_reason"].count("rustup component add rust-analyzer") == 1


def test_deeply_nested_document_symbol_probe_fails_closed_without_recursion_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import tensor_grep.cli.lsp_external_provider as external_provider

    nested: dict[str, Any] = {"name": "tg_lsp_health_probe", "children": []}
    current = nested
    for idx in range(1200):
        child: dict[str, Any] = {"name": f"sym_{idx}", "children": []}
        current["children"] = [child]
        current = child

    class _FakeClient:
        request_timeout_seconds = 5.0
        initialize_timeout_seconds = 5.0
        stop_grace_seconds: float | None = None
        containment_error: str | None = None
        teardown_error: str | None = None

        def start(self) -> None:
            return None

        def current_session(self) -> Any:
            return type("Session", (), {"lsp_provider_response": True})()

        def ensure_document(self, **_kwargs: Any) -> None:
            return None

        def status(self) -> dict[str, Any]:
            return {
                "language": "python",
                "workspace_root": str(tmp_path),
                "available": True,
                "running": True,
                "initialized": True,
                "capabilities": {},
                "last_error": None,
                "lsp_provider_response": True,
                "stderr_tail": [],
            }

        def stderr_tail(self) -> list[str]:
            return []

        def stop(self) -> None:
            return None

    monkeypatch.setattr(external_provider, "proof_request", lambda *_a, **_kw: [nested])

    status = ExternalLSPProviderManager()._verified_provider_status(
        client=_FakeClient(),  # type: ignore[arg-type]
        language="python",
        workspace_root=_workspace(tmp_path),
        probe_timeout_seconds=5.0,
        stop_after_probe=True,
    )

    assert status["health_status"] == "unhealthy"
    assert status["lsp_proof"] is False
    assert "nesting/node limit" in str(status["last_error"])


def test_wide_200k_document_symbol_list_raises_at_node_cap_without_eager_allocation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import tracemalloc

    import tensor_grep.cli.lsp_external_provider as external_provider
    from tensor_grep.cli import lsp_proof_fields

    shared_symbol: dict[str, Any] = {"name": "tg_lsp_health_probe"}
    wide_payload = [shared_symbol] * 200_000

    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    with pytest.raises(ValueError, match="nesting/node limit"):
        lsp_proof_fields._document_symbol_names(wide_payload)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak - baseline < 2 * 1024 * 1024

    class _FakeClient:
        request_timeout_seconds = 5.0
        initialize_timeout_seconds = 5.0
        stop_grace_seconds: float | None = None
        containment_error: str | None = None
        teardown_error: str | None = None

        def start(self) -> None:
            return None

        def current_session(self) -> Any:
            return type("Session", (), {"lsp_provider_response": True})()

        def ensure_document(self, **_kwargs: Any) -> None:
            return None

        def status(self) -> dict[str, Any]:
            return {
                "language": "python",
                "workspace_root": str(tmp_path),
                "available": True,
                "running": True,
                "initialized": True,
                "capabilities": {},
                "last_error": None,
                "lsp_provider_response": True,
                "stderr_tail": [],
            }

        def stderr_tail(self) -> list[str]:
            return []

        def stop(self) -> None:
            return None

    monkeypatch.setattr(external_provider, "proof_request", lambda *_a, **_kw: wide_payload)
    status = ExternalLSPProviderManager()._verified_provider_status(
        client=_FakeClient(),  # type: ignore[arg-type]
        language="python",
        workspace_root=_workspace(tmp_path),
        probe_timeout_seconds=5.0,
        stop_after_probe=True,
    )
    assert status["health_status"] == "unhealthy"
    assert status["lsp_proof"] is False
    assert "nesting/node limit" in str(status["last_error"])
