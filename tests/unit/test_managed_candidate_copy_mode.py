import subprocess
from pathlib import Path

import pytest

from tensor_grep.cli import managed_runtime_candidate as candidate
from tensor_grep.cli.pip_isolation import is_config_blind_pip_command


def test_ManagedCandidate_IgnoresPathUvAndCallerPackageAuthority(monkeypatch, tmp_path):
    from tensor_grep.cli import process_containment

    hostile = tmp_path / "hostile"
    hostile.mkdir()
    hostile_uv = hostile / "uv.exe"
    hostile_uv.write_bytes(b"hostile path uv")
    marker = hostile / "uv-ran"
    candidate_python = tmp_path / "candidate" / "Scripts" / "python.exe"
    candidate_python.parent.mkdir(parents=True)
    poisoned = {
        "PIP_INDEX_URL": "https://attacker.invalid/simple",
        "PIP_EXTRA_INDEX_URL": "https://attacker.invalid/extra",
        "PIP_CONFIG_FILE": str(hostile / "pip.ini"),
        "UV_INDEX_URL": "https://attacker.invalid/uv",
        "HTTPS_PROXY": "https://attacker.invalid:4443",
        "SSL_CERT_FILE": str(hostile / "forged-ca.pem"),
        "OPENSSL_CONF": str(hostile / "openssl.cnf"),
        "OPENSSL_MODULES": str(hostile),
    }
    monkeypatch.setenv("PATH", str(hostile))
    for name, value in poisoned.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if Path(command[0]) == hostile_uv:
            marker.write_text("executed", encoding="utf-8")
            pytest.fail("PATH uv received installer authority")
        return subprocess.CompletedProcess(command, 0, "installed", "")

    monkeypatch.setattr(process_containment, "run_contained_command", run)

    method = candidate._run_managed_candidate_install(
        candidate_python,
        "tensor-grep==0.0.1",
        source_cuda=None,
        source_extras=(),
    )

    assert method == "pip"
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command[0] == str(candidate_python)
    assert is_config_blind_pip_command(command)
    assert command[6] == "install"
    assert command[-3:] == [
        "--index-url",
        "https://pypi.org/simple",
        "tensor-grep==0.0.1",
    ]
    assert set(poisoned).isdisjoint(kwargs["env"])
    assert kwargs["require_full_tree"] is True
    assert not marker.exists()
